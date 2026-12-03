"""The acceptance page as minty-web draws it: ``GET /api/me/terms`` and ``POST /api/me/terms/accept`` -
Flask's ``legal/routes/hub.py``, ``services/gate.terms_owed`` and ``services/consent`` (Phase 5 of
the Flask retirement, 2026-11-06), extended to every legal document by the T&C rework (slice 3,
2026-12-03).

**What is owed.** The live Terms and the live Privacy Policy, plus the Beta Transition Terms for a
beta account (``user.beta_account``, set only by the cutover load). A document is agreed when a
``terms_consent`` row names it (``document``) at its live version. This service names the versions;
minty-web holds the text.

**Fail closed** (2026-12-02): :func:`owes_terms` is the one yes/no every door asks - the cookie gate,
the hub's bearer routes, the onboarding door and the session touch every other API relies on. A live
document with no manifest fingerprint, or any failure of the check, is "owed": an error is never read
as "nothing owed".

**Accepting** (``{accepted: true, documents: {kind: {version, sha256}}, marketing?: bool}``) records
every owed document, and the marketing choice, in one transaction - or nothing: not ticked is 400; an
owed document missing or at another version is 409 ``version_changed`` (the page re-reads); a
fingerprint that differs from the manifest's is 409 ``document_mismatch`` (two deploys out of step).
The recorded fingerprint is always the manifest's, never the client's. A page from before slice 3
sends ``{accepted, terms_version, document_hash}``; that still records the Terms alone.

Each row says where the agreement was given (``source``: ``beta_transition`` for a beta account's
first acceptance, else ``terms_update``; sign-up writes its own) and keeps the first
``X-Forwarded-For`` address and the user agent as supporting detail only: that header is
client-supplied. Idempotent: one row per person, document and version (the unique key catches a
double click).

**Marketing** (``marketing_consent``): the person's setting is their latest row; no row means Off.
The first choice is saved either way, so a "no" is on record; after that a row is written only when
the choice changes.
"""

from __future__ import annotations

import json
import logging

from django.db import IntegrityError, transaction
from django.http import HttpRequest, HttpResponse
from django.utils import timezone
from minty_db.models import MarketingConsent, TermsConsent, User

from hub import registry
from hub.transport import guard, refuse, respond

logger = logging.getLogger("minty-accounts-api")

SOURCE_HUB = "hub"
SOURCE_BETA_TRANSITION = "beta_transition"
SOURCE_TERMS_UPDATE = "terms_update"
#: ``marketing_consent.source`` values (minty-db v0.23's check).
MARKETING_SIGNUP = "signup"
MARKETING_PROFILE = "profile"


class TermsUnavailableError(RuntimeError):
    """A live document cannot be asked for (no manifest entry or fingerprint)."""


def owes_terms(user_id) -> bool:
    """Whether ``user_id`` still owes any live document - True also when that cannot be told (fail
    closed, logged at ERROR)."""
    try:
        return bool(documents_owed(user_id))
    except Exception:
        logger.exception("Terms check failed for user=%s; treated as owed", user_id)
        return True


def required_kinds(user_id) -> list[str]:
    """The documents this person must hold, in the order the page shows them."""
    beta = User.objects.filter(id=user_id).values_list("beta_account", flat=True).first()
    kinds = [registry.TERMS, registry.PRIVACY]
    return [registry.BETA_TRANSITION, *kinds] if beta else kinds


def _live_entry(kind: str) -> registry.ManifestEntry:
    entry = registry.get_current(kind)
    if entry is None or not entry.sha256:
        raise TermsUnavailableError(
            f"the live {kind} {registry.current_version(kind)!r} has no manifest fingerprint")
    return entry


def documents_owed(user_id) -> list[registry.ManifestEntry]:
    """The live documents this person has not agreed to, in page order (empty = nothing owed). A
    live document with no manifest fingerprint raises (:class:`TermsUnavailableError`): it can be
    neither agreed to nor waved through."""
    entries = [_live_entry(kind) for kind in required_kinds(user_id)]
    held = set(TermsConsent.objects.filter(
        user_id=user_id, terms_version__in={e.version for e in entries},
        document__in=[registry.DB_DOCUMENT[e.kind] for e in entries],
    ).values_list("document", "terms_version"))
    return [e for e in entries if (registry.DB_DOCUMENT[e.kind], e.version) not in held]


def terms_owed(user_id) -> dict | None:
    """What the person still has to agree to, or None when nothing is owed."""
    owed = documents_owed(user_id)
    if not owed:
        return None
    previous = TermsConsent.objects.filter(user_id=user_id).order_by("-accepted_at").first()
    return {"documents": owed, "is_beta": _beta_owed(owed),
            "is_update": previous is not None,
            "previous_version": previous.terms_version if previous else None}


def _beta_owed(owed: list[registry.ManifestEntry]) -> bool:
    return any(e.kind == registry.BETA_TRANSITION for e in owed)


def marketing_choice(user_id) -> bool | None:
    """The person's marketing setting - their latest row - or None when they have never chosen."""
    return MarketingConsent.objects.filter(user_id=user_id).order_by("-changed_at", "-id") \
        .values_list("opted_in", flat=True).first()


def _client_details(request: HttpRequest) -> tuple[str | None, str | None]:
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    ip = forwarded or request.META.get("REMOTE_ADDR")
    agent = request.headers.get("User-Agent")
    return (ip[:45] if ip else None, agent[:512] if agent else None)


def record_consent(request: HttpRequest, user_id, version: str, source: str = SOURCE_HUB,
                   kind: str = registry.TERMS) -> bool:
    """The person's agreement to ``kind`` at ``version`` (already there counts). False when that
    version has no manifest entry or fingerprint. Call inside the caller's transaction to record
    several documents together."""
    entry = registry.get_version(kind, version)
    if entry is None or not entry.sha256:
        logger.error("Refusing to record consent for %s: no manifest fingerprint for %s %r", user_id, kind, version)
        return False
    document = registry.DB_DOCUMENT[kind]
    if TermsConsent.objects.filter(user_id=user_id, document=document, terms_version=version).exists():
        return True
    ip, agent = _client_details(request)
    try:
        with transaction.atomic():
            TermsConsent.objects.create(user_id=user_id, document=document, terms_version=version,
                                        document_hash=entry.sha256, source=source, ip_address=ip, user_agent=agent)
    except IntegrityError:  # two tabs raced: the other one recorded it
        if not TermsConsent.objects.filter(user_id=user_id, document=document, terms_version=version).exists():
            raise
    return True


def record_marketing(request: HttpRequest, user_id, opted_in: bool, source: str) -> bool:
    """The marketing choice, written only when it is the first or a change. True when a row was written."""
    if marketing_choice(user_id) is opted_in:
        return False
    ip, agent = _client_details(request)
    # The app's clock, not the column's now(): Postgres freezes now() for a whole transaction, so two
    # choices in one would tie and "the latest" would be a coin toss.
    MarketingConsent.objects.create(user_id=user_id, opted_in=opted_in, changed_at=timezone.now(),
                                    wording_version=registry.MARKETING_WORDING_VERSION,
                                    scope=registry.MARKETING_SCOPE, source=source, ip_address=ip, user_agent=agent)
    return True


def _document_body(entry: registry.ManifestEntry) -> dict:
    return {"kind": entry.kind, "version": entry.version, "effective_date": entry.effective_date,
            "sha256": entry.sha256, "show_draft_notice": entry.show_draft_notice}


def terms_status(request: HttpRequest) -> HttpResponse:
    early, user = guard(request)
    if early is not None:
        return early
    try:
        owed = terms_owed(user.id)
        marketing = marketing_choice(user.id) if owed else None
    except Exception:
        logger.exception("Terms status failed for user=%s", user.id)
        return refuse(request, "The Terms didn't load. Mind trying again?", 500)
    if owed is None:
        return respond(request, {"owed": False})
    documents = owed["documents"]
    beta = _beta_owed(documents)
    # ``document`` (the first owed) is what a page from before slice 3 reads.
    terms_entry = next((e for e in documents if e.kind == registry.TERMS), documents[0])
    return respond(request, {
        "owed": True,
        "documents": [_document_body(e) for e in documents],
        "is_beta": beta,
        "deadline": registry.BETA_TRANSITION_DEADLINE if beta else None,
        "effective_date": registry.BETA_TRANSITION_EFFECTIVE_DATE if beta else None,
        "marketing": marketing,
        "document": _document_body(terms_entry),
        "is_update": owed["is_update"],
        "previous_version": owed["previous_version"],
    })


def _payload(request: HttpRequest) -> dict:
    try:
        payload = json.loads(request.body or b"null")
    except (ValueError, UnicodeDecodeError):
        payload = None
    return payload if isinstance(payload, dict) else {}


def terms_accept(request: HttpRequest) -> HttpResponse:
    early, user = guard(request)
    if early is not None:
        return early
    payload = _payload(request)
    if not isinstance(payload.get("documents"), dict):
        return _accept_terms_only(request, user, payload)
    if payload.get("accepted") is not True:
        return refuse(request, "Please tick Terms and Privacy to continue.", 400)
    marketing = payload.get("marketing")
    if marketing is not None and not isinstance(marketing, bool):
        return refuse(request, "Please tick Terms and Privacy to continue.", 400)
    sent = payload["documents"]
    try:
        owed = documents_owed(user.id)
    except Exception:
        logger.exception("Terms accept could not tell what is owed for user=%s", user.id)
        return refuse(request, "Could not record your agreement. Please try again.", 500)
    for entry in owed:
        shown = sent.get(entry.kind)
        shown = shown if isinstance(shown, dict) else {}
        if isinstance(shown.get("sha256"), str) and shown["sha256"] and shown["sha256"] != entry.sha256:
            logger.error("%s %r fingerprint mismatch for user=%s: minty-web and this service are deployed out "
                         "of step - nothing recorded", entry.kind, entry.version, user.id)
            return respond(request, {"error": "document_mismatch"}, 409)
        if shown.get("version") != entry.version:
            logger.info("%s changed under user %s: shown %r, live %r", entry.kind, user.id, shown.get("version"),
                        entry.version)
            return respond(request, {"error": "version_changed",
                                     "documents": {e.kind: e.version for e in owed}}, 409)
    source = SOURCE_BETA_TRANSITION if _beta_owed(owed) else SOURCE_TERMS_UPDATE
    try:
        with transaction.atomic():
            for entry in owed:
                if not record_consent(request, user.id, entry.version, source=source, kind=entry.kind):
                    raise RuntimeError(f"{entry.kind} {entry.version} could not be recorded")
            if isinstance(marketing, bool):
                record_marketing(request, user.id, marketing, source)
    except Exception:
        logger.exception("Recording the agreement failed for user=%s; nothing recorded", user.id)
        return refuse(request, "Could not record your agreement. Please try again.", 500)
    logger.info("Accepted %s in minty-web by user=%s (%s)", ", ".join(f"{e.kind} {e.version}" for e in owed) or
                "nothing new", user.id, source)
    return respond(request, {"ok": True, "documents": {e.kind: e.version for e in owed}})


def _accept_terms_only(request: HttpRequest, user, payload: dict) -> HttpResponse:
    """A page from before slice 3: ``{accepted, terms_version, document_hash}`` records the Terms alone."""
    submitted = payload.get("terms_version")
    shown_hash = payload.get("document_hash")
    if isinstance(shown_hash, str) and shown_hash:
        entry = registry.get_version(registry.TERMS, submitted) if isinstance(submitted, str) else None
        if entry and entry.sha256 and shown_hash != entry.sha256:
            logger.error("Terms %r fingerprint mismatch for user=%s: minty-web and this service are deployed out "
                         "of step - nothing recorded", submitted, user.id)
            return respond(request, {"error": "document_mismatch"}, 409)
    live = registry.current_version(registry.TERMS)
    if payload.get("accepted") is not True:
        return refuse(request, "Please tick the box to continue.", 400)
    if (submitted if isinstance(submitted, str) else "").strip() != live:
        logger.info("Terms version changed under user %s: submitted %r, live %r", user.id, submitted, live)
        return respond(request, {"error": "version_changed", "terms_version": live}, 409)
    if not record_consent(request, user.id, live):
        return refuse(request, "Could not record your agreement. Please try again.", 500)
    logger.info("Terms %s accepted in minty-web by user=%s", live, user.id)
    return respond(request, {"ok": True, "terms_version": live})
