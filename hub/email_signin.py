"""Signing in with an emailed code - Flask's ``blueprints/auth/routes/email_auth.py`` and
``services/email_auth.py`` (Phase 6 of the Flask retirement, 2026-11-06).

1. ``POST /auth/email/request-code`` ``{email, mode?, invite?}``: a 6-digit code, valid 3
   minutes, with a 60 s resend cooldown; a new code replaces the earlier one at once. Failed tries
   carry across resends; at 5 the address is locked for 15 minutes. In login mode an unknown
   address is refused (404, ``action: "signup"``: the page asks and Continue opens the sign-up)
   before a code goes out. A code whose email fails to send is rolled back (400) so the person can
   retry at once.
2. ``POST /auth/email/verify-code`` ``{email, code, invite?, first_name?, last_name?, next?,
   terms_accepted?, terms_version?}``: signs an existing person in, or makes the account for a new
   address that came with a name (with its Terms agreement in the same transaction). The answer
   carries a hand-off URL.
3. ``GET /auth/email/handoff?h=``: the same-origin landing that sets the session cookie.
   **Single use (gap 1, 2026-11-06):** the verify step parks the hand-off as a pending session row
   (5 minutes) and the URL carries its key, signed; the landing deletes that row and signs in only
   when the delete removed it - a replay, a second tab or a copied link finds nothing.
4. ``POST /auth/xero/signup-details|signup|signup-cancel`` ``{key, ...}`` (2026-11-26): a Xero
   login nobody holds makes nothing at the callback; it is parked for 10 minutes and the sign-in
   page asks first. Continue -> the sign-up form (names, Terms) -> the account, with no code (Xero
   proved the address) -> the hand-off above. Cancel drops it.

The routes are cross-origin JSON with no cookie (the sign-in page sends ``credentials: "omit"``):
open CORS, no CSRF, as in Flask. Codes are stored as werkzeug's ``pbkdf2:sha256`` hashes, so a code
Flask issued verifies here and back while both run.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.db.models.functions import Lower
from django.http import HttpRequest, HttpResponse, HttpResponseNotAllowed, HttpResponseRedirect
from minty_db.models import EmailOtp, User

from core.flask_json import flask_json
from hub import invitations, parked, registry
from hub.mail_dark import DARK_META, DARK_STYLE
from hub.public import _open_cors
from hub.rules import EMAIL_ASCII_MESSAGE, is_ascii_email
from hub.session import flash, safe_internal_path, sign_in
from hub.terms import MARKETING_SIGNUP, record_consent, record_marketing

logger = logging.getLogger("minty-accounts-api")

OTP_EXPIRY_SECONDS = 180
MAX_OTP_ATTEMPTS = 5
RESEND_COOLDOWN_SECONDS = 60
LOCKOUT_MINUTES = 15
HANDOFF_SALT = "auth-email-handoff"
HANDOFF_MAX_AGE = 5 * 60
SOURCE_SIGNUP_OTP = "signup_otp"
SOURCE_SIGNUP_INVITE = "signup_invite"
SOURCE_SIGNUP_XERO = "signup_xero"
PBKDF2_ITERATIONS = 600_000
NOT_SIGNED_UP = "You haven't signed up yet. Click Continue to start sign-up."
ALREADY_SIGNED_UP = "You already have an account. Log in instead."
XERO_SIGNUP_SALT = "xero-signup"
XERO_SIGNUP_MAX_AGE = 10 * 60
XERO_SIGNUP_GONE = "That Xero sign-in has timed out. Log in with Xero again to continue."
FIRST_NAME_EMPTY = "The first name is still empty. Add your first name to continue."
LAST_NAME_EMPTY = "The last name is still empty. Add your last name to continue."


# ---- codes --------------------------------------------------------------------------------------


def hash_code(code: str) -> str:
    """werkzeug's ``generate_password_hash(code, method="pbkdf2:sha256")`` format."""
    salt = secrets.token_urlsafe(12)[:16]
    digest = hashlib.pbkdf2_hmac("sha256", code.encode(), salt.encode(), PBKDF2_ITERATIONS).hex()
    return f"pbkdf2:sha256:{PBKDF2_ITERATIONS}${salt}${digest}"


def check_code(stored: str, code: str) -> bool:
    """werkzeug's ``check_password_hash`` for ``pbkdf2:<hash>[:<iterations>]$salt$hex``."""
    try:
        method, salt, digest = stored.split("$", 2)
        kind, algorithm, *rest = method.split(":")
        if kind != "pbkdf2":
            return False
        iterations = int(rest[0]) if rest else 600_000
        computed = hashlib.pbkdf2_hmac(algorithm, code.encode(), salt.encode(), iterations).hex()
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(computed, digest)


def resolve_user_by_email(address: str | None) -> User | None:
    """The one person owning ``address``, case-insensitively, on an identity column: ``email``,
    ``xero_email`` or ``username`` (owner, 2026-12-10: a v2 account has no ``email``, its address
    is in ``username``). An ``email``/``xero_email`` match wins over a ``username`` one."""
    normalized = (address or "").strip().lower()
    if not normalized:
        return None
    by_identity = Q(_email=normalized) | Q(_xero=normalized)
    return (User.objects.annotate(_email=Lower("email"), _xero=Lower("xero_email"), _username=Lower("username"))
            .filter(by_identity | Q(_username=normalized))
            .annotate(_rank=Case(When(by_identity, then=Value(0)), default=Value(1), output_field=IntegerField()))
            .order_by("_rank", "id").first())


def _lock_remaining(otp: EmailOtp | None) -> int:
    if otp is None or otp.attempts < MAX_OTP_ATTEMPTS or not otp.created_at:
        return 0
    remaining = (otp.created_at + timedelta(minutes=LOCKOUT_MINUTES) - datetime.now(UTC)).total_seconds()
    return int(remaining) if remaining > 0 else 0


def _locked_sentence(seconds: int) -> str:
    return f"Too many attempts. Try again in about {max(1, (seconds + 59) // 60)} minute(s)."


def _latest(email: str) -> EmailOtp | None:
    return EmailOtp.objects.filter(email=email).order_by("-created_at").first()


class _SendFailed(Exception):
    pass


def request_email_otp(email: str) -> tuple[bool, str | None]:
    email = (email or "").strip().lower()
    if not email or "@" not in email:
        return False, "A valid email is required."
    if not is_ascii_email(email):
        return False, EMAIL_ASCII_MESSAGE
    latest = _latest(email)
    if locked := _lock_remaining(latest):
        return False, _locked_sentence(locked)
    if latest and (datetime.now(UTC) - latest.created_at).total_seconds() < RESEND_COOLDOWN_SECONDS:
        return False, "Please wait a moment before requesting another code."
    prior = latest.attempts if latest else 0
    code = f"{secrets.randbelow(1000000):06d}"
    try:
        with transaction.atomic():
            EmailOtp.objects.filter(email=email).delete()
            EmailOtp.objects.create(email=email, code_hash=hash_code(code), attempts=0 if prior >= MAX_OTP_ATTEMPTS
                                    else prior, expires_at=datetime.now(UTC) + timedelta(seconds=OTP_EXPIRY_SECONDS))
            if not _send_code_email(email, code):
                raise _SendFailed
    except _SendFailed:
        return False, "I couldn't send your sign-in code just now. Mind trying again in a moment?"
    return True, None


def verify_email_otp(email: str, code: str) -> tuple[User | None, str | None, bool]:
    """``(user_or_None, error, locked)``; ``(None, None, False)`` = a verified new address."""
    email, code = (email or "").strip().lower(), (code or "").strip()
    if not email or not code:
        return None, "Email and code are required.", False
    otp = _latest(email)
    if otp is None:
        return None, "No code was requested for this email.", False
    if locked := _lock_remaining(otp):
        return None, _locked_sentence(locked), True
    if otp.attempts >= MAX_OTP_ATTEMPTS:
        EmailOtp.objects.filter(id=otp.id).update(attempts=0)
        otp.attempts = 0
    if otp.expires_at and otp.expires_at < datetime.now(UTC):
        return None, "This code has expired. Please request a new one.", False
    if otp.verified_at is not None:
        return None, "This code has already been used. Please request a new one.", False
    if not check_code(otp.code_hash, code):
        otp.attempts += 1
        EmailOtp.objects.filter(id=otp.id).update(attempts=otp.attempts)
        if locked := _lock_remaining(otp):
            return None, _locked_sentence(locked), True
        return None, "Invalid code.", False
    # Single use: only the request that flips verified_at from NULL gets through.
    if not EmailOtp.objects.filter(id=otp.id, verified_at__isnull=True).update(verified_at=datetime.now(UTC),
                                                                               attempts=0):
        return None, "This code has already been used. Please request a new one.", False
    return resolve_user_by_email(email), None, False


def _send_code_email(email: str, code: str) -> bool:
    message = EmailMessage(subject="Your Minty sign-in code", from_email=settings.INVITE_FROM, to=[email],
                           body=_code_email_html(code))
    message.content_subtype = "html"
    try:
        message.send()
    except Exception as exc:  # noqa: BLE001 - the caller rolls back and says so
        logger.error("Failed to send the sign-in code for an address: %s", exc)
        return False
    logger.info("Sign-in code sent")
    return True


def _code_email_html(code: str) -> str:
    return f"""\
<!DOCTYPE html><html><head>
{DARK_META}<style>
{DARK_STYLE}</style>
</head><body class="d-page" style="margin:0;padding:40px 0;font-family:Arial,Helvetica,sans-serif;background:#f5f7fa;">
  <table class="d-page" width="100%" cellpadding="0" cellspacing="0"><tr><td align="center">
    <table class="d-card" width="460" cellpadding="0" cellspacing="0" style="background:#fff;border-radius:16px;padding:36px 40px;box-shadow:0 4px 24px rgba(0,0,0,.08);">
      <tr><td style="text-align:center;">
        <h1 class="d-title" style="color:#16202e;font-size:20px;margin:0 0 8px;">Your sign-in code</h1>
        <p class="d-text" style="color:#6b7380;font-size:14px;margin:0 0 24px;">Enter this code to continue to Minty.</p>
        <div class="d-link" style="font-size:34px;font-weight:700;letter-spacing:8px;color:#2e9b9b;">{code}</div>
        <p class="d-mute" style="color:#8b93a0;font-size:12px;margin:24px 0 0;">This code expires in {OTP_EXPIRY_SECONDS // 60} minutes. If you didn't request it, you can ignore this email.</p>
      </td></tr>
    </table>
  </td></tr></table>
</body></html>"""


# ---- the single-use hand-off --------------------------------------------------------------------


def mint_handoff_url(request: HttpRequest, user_id, invite: str = "", next_path: str = "") -> str:
    key = parked.park({"user_id": str(user_id), "invite": invite, "next": next_path},
                      salt=HANDOFF_SALT, max_age=HANDOFF_MAX_AGE)
    query = urlencode({"h": key})
    base = settings.ACCOUNTS_API_URL or request.build_absolute_uri("/").rstrip("/")
    return f"{base}/auth/email/handoff?{query}"


def redeem_handoff(token: str) -> dict | None:
    """The parked hand-off, once: None for a missing, forged, expired or already used token."""
    return parked.redeem(token, salt=HANDOFF_SALT, max_age=HANDOFF_MAX_AGE, what="Handoff")


# ---- routes -------------------------------------------------------------------------------------


def _answer(request: HttpRequest, payload: dict, status: int = 200) -> HttpResponse:
    response = _open_cors(request, flask_json(payload, status))
    if status >= 400:
        # A refusal is an answer, not a missing page (production, 2026-11-26): Django's
        # "Not Found: /auth/email/request-code" warning on every unknown address read like a
        # broken route. Ours names the sentence (fixed text, never the address); a locked code
        # (429, a possible guessing attack) stays a warning.
        response._has_been_logged = True
        (logger.warning if status == 429 else logger.info)(
            "sign-in refused %s: %s", status, payload.get("message"))
    return response


def _error(request: HttpRequest, message: str, status: int) -> HttpResponse:
    return _answer(request, {"status": "error", "message": message}, status)


def _body(request: HttpRequest) -> dict:
    try:
        data = json.loads(request.body or b"null")
    except (ValueError, UnicodeDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _text(data: dict, key: str) -> str:
    value = data.get(key)
    return value.strip() if isinstance(value, str) else ""


def _post_only(request: HttpRequest) -> HttpResponse | None:
    if request.method == "OPTIONS":
        return _open_cors(request, HttpResponse(status=200))
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    return None


def email_request_code(request: HttpRequest) -> HttpResponse:
    if (early := _post_only(request)) is not None:
        return early
    data = _body(request)
    email = _text(data, "email").lower()
    if not is_ascii_email(email):
        return _error(request, EMAIL_ASCII_MESSAGE, 400)
    if data.get("mode") == "login" and ("@" not in email or resolve_user_by_email(email) is None):
        # The page asks (Continue opens the sign-up with this address); nothing is sent.
        return _answer(request, {"status": "error", "message": NOT_SIGNED_UP, "action": "signup"}, 404)
    if data.get("mode") == "signup" and not _text(data, "invite") and resolve_user_by_email(email) is not None:
        # Sign-up is for a new address only (2026-12-10): the page offers the log-in; nothing is sent.
        return _already_signed_up(request)
    if (invite := _text(data, "invite")) and (problem := invitations.invite_error_for_email(invite, email)):
        return _error(request, problem, 400)
    ok, error = request_email_otp(email)
    if not ok:
        return _error(request, error or "Could not send a code.", 400)
    return _answer(request, {"status": "success", "message": "A code has been sent to your email."})


def _already_signed_up(request: HttpRequest) -> HttpResponse:
    return _answer(request, {"status": "error", "message": ALREADY_SIGNED_UP, "action": "login"}, 409)


class AddressTaken(Exception):
    """A sign-up for an address that already has an account."""


UPDATED_WHILE_SIGNING_UP = ("Our Minty Terms and Conditions or Privacy Policy were updated while you were signing "
                            "up. Please refresh the page and read the new version.")


def _terms_for_signup(data: dict) -> tuple[list[tuple[str, str]], str | None]:
    """``(documents_to_record, refusal)``: only LIVE versions, ticked, are ever recorded. The one
    "Terms and Privacy" tick covers the Terms (``terms_version``) and, when the page sends it
    (``privacy_version``, the T&C rework 2026-12-03), the Privacy Policy; a page from before that
    sends the Terms alone and the Privacy Policy is asked for at the acceptance page."""
    accepted = data.get("terms_accepted") is True
    submitted = _text(data, "terms_version")
    privacy = _text(data, "privacy_version")
    live = registry.current_version(registry.TERMS)
    live_privacy = registry.current_version(registry.PRIVACY)
    if accepted and submitted == live and privacy in ("", live_privacy):
        documents = [(registry.TERMS, live)]
        return (documents + [(registry.PRIVACY, live_privacy)]) if privacy else documents, None
    if accepted and submitted:
        logger.warning("Sign-up agreed to Terms %r / Privacy %r but %r / %r are live; not recording",
                       submitted, privacy, live, live_privacy)
        if registry.REQUIRE_TERMS_AT_SIGNUP:
            return [], UPDATED_WHILE_SIGNING_UP
        return [], None
    if registry.REQUIRE_TERMS_AT_SIGNUP:
        return [], "You must accept the Minty Terms and Conditions to create an account."
    return [], None


def _marketing_for_signup(data: dict) -> bool | None:
    """The sign-up's marketing box: True or False when the page sent it, else None (not asked)."""
    value = data.get("marketing")
    return value if isinstance(value, bool) else None


def _record_documents(request: HttpRequest, user_id, documents: list[tuple[str, str]], source: str) -> bool:
    return all(record_consent(request, user_id, version, source=source, kind=kind) for kind, version in documents)


def _create_passwordless_user(request: HttpRequest, email: str, first_name: str, last_name: str,
                              source: str | None, documents: list[tuple[str, str]], *, xero: bool = False,
                              marketing: bool | None = None) -> User | None:
    """A new approved, passwordless account, with its agreements (the Terms, the Privacy Policy)
    and its first marketing choice in the same transaction - all or nothing. ``xero``: the address
    came from a Xero login, so it is the account's ``xero_email`` too. ``AddressTaken`` when the
    address already has an account (never handed back: a sign-up signs nobody in)."""
    if resolve_user_by_email(email) is not None:
        raise AddressTaken(email)
    try:
        with transaction.atomic():
            user = User.objects.create(id=uuid.uuid4(), email=email, username=email, first_name=first_name,
                                       last_name=last_name, password=hash_code(secrets.token_urlsafe(32)),
                                       system_role="normal", approved=True,
                                       **({"xero_email": email} if xero else {}))
            if source and not _record_documents(request, user.id, documents, source):
                raise RuntimeError("the Terms agreement could not be recorded")
            if source and marketing is not None:
                record_marketing(request, user.id, marketing, MARKETING_SIGNUP)
    except Exception as exc:  # noqa: BLE001 - answered as a refusal, logged
        logger.error("Failed to create a passwordless user: %s", exc)
        return None
    logger.info("Created passwordless User %s%s", user.id, f" with Terms consent ({source})" if source else "")
    return user


def email_verify_code(request: HttpRequest) -> HttpResponse:
    if (early := _post_only(request)) is not None:
        return early
    data = _body(request)
    invite, first_name, last_name = _text(data, "invite"), _text(data, "first_name"), _text(data, "last_name")
    email = _text(data, "email").lower()
    next_path = safe_internal_path(data.get("next") if isinstance(data.get("next"), str) else None) or ""
    user, error, locked = verify_email_otp(email, _text(data, "code"))
    if error:
        return _error(request, error, 429 if locked else 400)
    if user is not None and not invite and (data.get("mode") == "signup" or (first_name and last_name)):
        # A sign-up (names sent) for an address that has an account: refused, not signed in.
        return _already_signed_up(request)
    if user is not None:
        if invite and (problem := invitations.invite_error_for_email(invite, email)):
            return _error(request, problem, 400)
        if not user.approved and not invite:
            return _error(request, "Your account isn't approved just yet — hang tight!", 403)
        documents, _ = _terms_for_signup(data)
        if documents:
            try:
                _record_documents(request, user.id, documents, SOURCE_SIGNUP_INVITE if invite else SOURCE_SIGNUP_OTP)
            except Exception as exc:  # noqa: BLE001 - never block a valid sign-in
                logger.warning("Could not record login-time Terms consent for %s: %s", user.id, exc)
        url = mint_handoff_url(request, user.id, invite=invite, next_path=next_path)
        return _answer(request, {"status": "success", "action": "login", "redirect_url": url})
    if invite:
        if not (first_name and last_name):
            return _error(request, "Please contact your inviter.", 400)
        documents, refusal = _terms_for_signup(data)
        if refusal:
            return _error(request, refusal, 400)
        try:
            new = _create_passwordless_user(request, email, first_name, last_name,
                                            SOURCE_SIGNUP_INVITE if documents else None, documents,
                                            marketing=_marketing_for_signup(data))
        except AddressTaken:
            return _already_signed_up(request)
        if new is None:
            return _error(request, "Could not create your account. Please contact your inviter.", 400)
        url = mint_handoff_url(request, new.id, invite=invite)
        return _answer(request, {"status": "success", "action": "login", "redirect_url": url})
    if not (first_name and last_name):
        return _error(request, "No account found for this email — please sign up.", 404)
    documents, refusal = _terms_for_signup(data)
    if refusal:
        return _error(request, refusal, 400)
    try:
        new = _create_passwordless_user(request, email, first_name, last_name,
                                        SOURCE_SIGNUP_OTP if documents else None, documents,
                                        marketing=_marketing_for_signup(data))
    except AddressTaken:
        return _already_signed_up(request)
    if new is None:
        return _error(request, "Could not create your account. Please try again.", 400)
    url = mint_handoff_url(request, new.id, next_path=next_path)
    return _answer(request, {"status": "success", "action": "login", "redirect_url": url})


# ---- a Xero login nobody holds: asked first, then signed up (2026-11-26) -------------------------


def park_xero_signup(email: str, first_name: str, last_name: str, next_path: str, invite: str = "") -> str:
    """What the Xero callback knows of a login nobody holds, held for its sign-up; the signed key.
    ``invite``: the invitation it came with (checked against the address already) - the account and
    the membership come only after the sign-up's tick (the T&C rework, 2026-12-03)."""
    return parked.park({"email": email, "first_name": first_name, "last_name": last_name, "next": next_path,
                        "invite": invite}, salt=XERO_SIGNUP_SALT, max_age=XERO_SIGNUP_MAX_AGE)


def _xero_signup(key: str, *, use: bool) -> dict | None:
    if not key:
        return None
    read = parked.redeem if use else parked.peek
    data = read(key, salt=XERO_SIGNUP_SALT, max_age=XERO_SIGNUP_MAX_AGE, what="Xero sign-up")
    return data if data and data.get("email") else None


def xero_signup_details(request: HttpRequest) -> HttpResponse:
    """``{key}`` -> the Xero login's address and names, for the pop-up and the form (not used up)."""
    if (early := _post_only(request)) is not None:
        return early
    held = _xero_signup(_text(_body(request), "key"), use=False)
    if held is None:
        return _error(request, XERO_SIGNUP_GONE, 410)
    return _answer(request, {"status": "success", "email": held["email"],
                             "first_name": held.get("first_name") or "", "last_name": held.get("last_name") or "",
                             "invited": bool(held.get("invite"))})


def xero_signup(request: HttpRequest) -> HttpResponse:
    """``{key, first_name, last_name, terms_accepted, terms_version}``: the account for the Xero
    login (no code: Xero proved the address), then the same hand-off as a code sign-in. A refusal
    leaves the key for another try; the key is used up only once everything checks out."""
    if (early := _post_only(request)) is not None:
        return early
    data = _body(request)
    key, first_name, last_name = _text(data, "key"), _text(data, "first_name"), _text(data, "last_name")
    if _xero_signup(key, use=False) is None:
        return _error(request, XERO_SIGNUP_GONE, 410)
    if not first_name:
        return _error(request, FIRST_NAME_EMPTY, 400)
    if not last_name:
        return _error(request, LAST_NAME_EMPTY, 400)
    documents, refusal = _terms_for_signup(data)
    if refusal:
        return _error(request, refusal, 400)
    held = _xero_signup(key, use=True)  # the single use: a second tab finds nothing
    if held is None:
        return _error(request, XERO_SIGNUP_GONE, 410)
    try:
        new = _create_passwordless_user(request, held["email"], first_name, last_name,
                                        SOURCE_SIGNUP_XERO if documents else None, documents, xero=True,
                                        marketing=_marketing_for_signup(data))
    except AddressTaken:
        return _already_signed_up(request)
    if new is None:
        return _error(request, "Could not create your account. Please try again.", 400)
    url = mint_handoff_url(request, new.id, invite=held.get("invite") or "",
                           next_path=safe_internal_path(held.get("next")) or "")
    return _answer(request, {"status": "success", "action": "login", "redirect_url": url})


def xero_signup_cancel(request: HttpRequest) -> HttpResponse:
    """``{key}``: Cancel on the pop-up - the held login is dropped (already gone is fine)."""
    if (early := _post_only(request)) is not None:
        return early
    _xero_signup(_text(_body(request), "key"), use=True)
    return _answer(request, {"status": "success"})


def email_handoff(request: HttpRequest) -> HttpResponse:
    """Sign in on this origin, then the invited company, the signed ``next``, or the company list."""
    if request.method not in ("GET", "HEAD"):
        return HttpResponseNotAllowed(["GET"])
    home = HttpResponseRedirect("/")
    token = (request.GET.get("h") or "").strip()
    payload = redeem_handoff(token) if token else None
    if payload is None:
        return home
    user = User.objects.filter(id=payload.get("user_id")).first() if payload.get("user_id") else None
    if user is None:
        logger.warning("Handoff: no user for the parked id; to sign-in")
        return home
    if invite := (payload.get("invite") or "").strip():
        # An invitation sent with a subscription transfer: signed in, not joined - accepting
        # the transfer is what brings them in (the owner, 2026-12-12).
        landing, problem = invitations.transfer_landing(invite, user.id)
        if problem:
            logger.error("Handoff: transfer invitation refused for user %s: %s", user.id, problem)
            flash(request, problem, "danger")
            return home
        if landing:
            user.refresh_from_db()
            sign_in(request, user)
            logger.info("Handoff: user %s signed in for a subscription transfer", user.id)
            return HttpResponseRedirect(landing)
        entity_id, problem = invitations.accept_invitation(invite, user.id)
        if problem:
            logger.error("Handoff: invite acceptance failed for user %s: %s", user.id, problem)
            flash(request, problem, "danger")
            return home
        user.refresh_from_db()
        sign_in(request, user)
        logger.info("Handoff: user %s accepted an invite to entity %s", user.id, entity_id)
        return HttpResponseRedirect(invitations.landing_after_accept(entity_id))
    if not user.approved:
        logger.warning("Handoff: user %s is not approved; to sign-in", user.id)
        return home
    sign_in(request, user)
    logger.info("Handoff: signed in user %s", user.id)
    return HttpResponseRedirect(safe_internal_path(payload.get("next")) or "/index")
