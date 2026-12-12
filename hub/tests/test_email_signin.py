"""Signing in by code and the front door (``hub/email_signin.py``, ``hub/front_door.py``) - Flask's
``test_hub_sign_in.py``, ``test_otp_identity_gate.py``, ``test_terms_signup_consent.py`` and the
code rules of ``email_auth.py``, restated; plus the single-use hand-off (gap 1, 2026-11-06). The
code is read from the email in Django's outbox."""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from django.contrib.sessions.models import Session
from django.core import mail
from django.test import Client
from minty_db.models import EmailOtp, Entity, Invitation, TermsConsent, User, UserEntity

from hub import email_signin, invitations, registry
from hub.tests.test_public_and_transport import make_user

HUB = "http://localhost:3000"
LIVE = registry.current_version(registry.TERMS)


@pytest.fixture(autouse=True)
def _fresh():
    invitations.reset_cooldowns()


def ask(client, email, **extra):
    return client.post("/auth/email/request-code", {"email": email, **extra}, content_type="application/json")


def last_code():
    return re.search(r">(\d{6})<", mail.outbox[-1].body).group(1)


def verify(client, email, code=None, **extra):
    return client.post("/auth/email/verify-code", {"email": email, "code": code or last_code(), **extra},
                       content_type="application/json")


def follow_handoff(client, verified):
    url = urlsplit(verified.json()["redirect_url"])
    return client.get(f"{url.path}?{url.query}")


def sign_in_by_code(client, email, **extra):
    assert ask(client, email, mode="login").status_code == 200
    verified = verify(client, email, **extra)
    assert verified.status_code == 200, verified.json()
    return verified, follow_handoff(client, verified)


def sign_in_page(resp, path="/login"):
    location = urlsplit(resp["Location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == HUB + path, resp["Location"]
    return parse_qs(location.query)


# ---- the front door -----------------------------------------------------------------------------


def test_the_front_door_is_the_hubs_sign_in_page_with_next(db):
    assert sign_in_page(Client().get("/?next=/profile")) == {"next": ["/profile"]}


def test_a_next_that_leaves_the_site_is_dropped(db):
    assert sign_in_page(Client().get("/?next=//evil.example/x")) == {}


def test_signed_in_the_front_door_is_the_entity_list(db):
    client = Client()
    make_user("in@test.com")
    sign_in_by_code(client, "in@test.com")
    assert client.get("/")["Location"] == "/entity"
    assert client.get("/index")["Location"] == "/entity"


def test_a_protected_page_sends_its_message_and_its_address_along(db):
    client = Client()
    door = client.get("/index?x=1")
    assert door["Location"] == "/?next=%2Findex%3Fx%3D1"
    query = sign_in_page(client.get(door["Location"]))
    assert query["next"] == ["/index?x=1"]
    notices = client.get("/auth/notices", {"flash": query["flash"][0]}).json()["notices"]
    assert notices == [{"category": "info", "message": "Please log in to access this page."}]


def test_register_forwards_to_the_hubs_sign_up(db):
    assert sign_in_page(Client().get("/register"), "/signup") == {}
    assert not User.objects.exists()


# ---- asking for a code --------------------------------------------------------------------------


def test_a_code_is_sent_from_invite_from_and_stored_hashed(db, settings):
    make_user("known@test.com")
    resp = ask(Client(), "Known@Test.com", mode="login")
    assert (resp.status_code, resp.json()) == (200, {"status": "success", "message": "A code has been sent to your email."})
    sent, = mail.outbox
    assert (sent.to, sent.from_email, sent.subject) == (["known@test.com"], settings.INVITE_FROM, "Your Minty sign-in code")
    row = EmailOtp.objects.get(email="known@test.com")
    assert row.code_hash.startswith("pbkdf2:sha256:") and last_code() not in row.code_hash
    assert email_signin.check_code(row.code_hash, last_code())


def test_a_flask_issued_code_verifies_here():
    # werkzeug.security.generate_password_hash("123456", method="pbkdf2:sha256") with salt "abcdefghijklmnop"
    stored = ("pbkdf2:sha256:600000$abcdefghijklmnop$"
              + __import__("hashlib").pbkdf2_hmac("sha256", b"123456", b"abcdefghijklmnop", 600000).hex())
    assert email_signin.check_code(stored, "123456") and not email_signin.check_code(stored, "654321")


@pytest.mark.parametrize("column", ["email", "xero_email"])
def test_login_mode_sends_a_code_to_either_identity_and_refuses_an_unknown_address(db, column):
    person = make_user("someone@other.test")
    User.objects.filter(id=person.id).update(**{column: "Owner@Test.com"})
    assert ask(Client(), "owner@test.com", mode="login").status_code == 200
    resp = ask(Client(), "stranger@test.com", mode="login")
    assert (resp.status_code, resp.json()) == (404, {
        "status": "error", "message": "You haven't signed up yet. Click Continue to start sign-up.",
        "action": "signup"})
    assert not EmailOtp.objects.filter(email="stranger@test.com").exists()  # nothing sent
    assert ask(Client(), "stranger@test.com").status_code == 200  # sign-up mode is open


def test_continue_after_the_refusal_is_the_sign_up_by_code(db):
    """The page's Continue opens the sign-up: names, Terms, a new code, then the account."""
    client = Client()
    assert ask(client, "stranger@test.com", mode="login").status_code == 404
    assert ask(client, "stranger@test.com").status_code == 200
    verified = verify(client, "stranger@test.com", first_name="Sam", last_name="Stranger",
                      terms_accepted=True, terms_version=LIVE)
    assert verified.status_code == 200, verified.json()
    person = User.objects.get(email="stranger@test.com")
    assert (person.first_name, person.last_name) == ("Sam", "Stranger")
    assert TermsConsent.objects.filter(user_id=person.id, terms_version=LIVE, source="signup_otp").exists()


def v2_user(username="Handle@Test.com", *, agreed=True):
    """An account loaded from v2: no ``email``, the address only in ``username``."""
    person = make_user("x@other.test", agreed=agreed)
    User.objects.filter(id=person.id).update(email=None, username=username)
    return User.objects.get(id=person.id)


def test_a_username_alone_opens_login_mode_and_signs_in(db):
    """Owner, 2026-12-10: ``username`` is an identity too - a v2 account (no ``email``) logs in."""
    person = v2_user()
    client = Client()
    assert ask(client, "handle@test.com", mode="login").status_code == 200
    verified = verify(client, "handle@test.com")
    assert verified.status_code == 200, verified.json()
    assert follow_handoff(client, verified)["Location"] == "/index"
    assert client.session["user_id"] == str(person.id)


ALREADY = {"status": "error", "message": "You already have an account. Log in instead.", "action": "login"}


@pytest.mark.parametrize("column", ["email", "xero_email", "username"])
def test_sign_up_mode_refuses_an_address_that_has_an_account(db, column):
    person = make_user("someone@other.test")
    User.objects.filter(id=person.id).update(**{column: "Owner@Test.com"})
    if column == "username":
        User.objects.filter(id=person.id).update(email=None)
    resp = ask(Client(), " owner@test.com ", mode="signup")
    assert (resp.status_code, resp.json()) == (409, ALREADY)
    assert not EmailOtp.objects.exists() and mail.outbox == []  # nothing sent
    assert ask(Client(), "stranger@test.com", mode="signup").status_code == 200  # a new address is fine


@pytest.mark.parametrize("by", ["email", "username"])
def test_signing_up_an_address_that_has_an_account_signs_nobody_in(db, by):
    """The server's own guard: names (a sign-up) for a taken address, even with no ``mode``."""
    person = make_user("owner@test.com", agreed=False) if by == "email" else v2_user("OWNER@test.com", agreed=False)
    client = Client()
    assert ask(client, "owner@test.com").status_code == 200
    resp = verify(client, "owner@test.com", first_name="Sam", last_name="Same", terms_accepted=True,
                  terms_version=LIVE)
    assert (resp.status_code, resp.json()) == (409, ALREADY)
    assert "user_id" not in client.session
    assert not TermsConsent.objects.filter(user_id=person.id).exists()
    assert User.objects.count() == 1


def test_a_non_english_address_is_refused_before_anything(db):
    resp = ask(Client(), "홍길동@example.com", mode="login")
    assert resp.status_code == 400 and "English" in resp.json()["message"] and mail.outbox == []


def test_a_resend_waits_out_the_cooldown(db):
    make_user()
    client = Client()
    ask(client, "owner@test.com")
    resp = ask(client, "owner@test.com")
    assert (resp.status_code, resp.json()["message"]) == (400, "Please wait a moment before requesting another code.")


def test_a_failed_send_leaves_nothing_behind_so_a_retry_works_at_once(db, monkeypatch):
    monkeypatch.setattr("django.core.mail.EmailMessage.send", lambda self, *a, **k: (_ for _ in ()).throw(OSError()))
    resp = ask(Client(), "new@test.com")
    assert resp.status_code == 400 and "couldn't send" in resp.json()["message"]
    assert not EmailOtp.objects.filter(email="new@test.com").exists()


def test_the_answers_are_open_cors_for_the_sign_in_page(db):
    resp = Client().options("/auth/email/request-code", HTTP_ORIGIN=HUB, HTTP_ACCESS_CONTROL_REQUEST_HEADERS="content-type")
    assert (resp.status_code, resp["Access-Control-Allow-Origin"], resp["Access-Control-Allow-Headers"]) == (
        200, HUB, "content-type")
    assert Client().get("/auth/email/request-code").status_code == 405


# ---- checking it --------------------------------------------------------------------------------


def test_wrong_codes_lock_the_address_for_15_minutes_across_resends(db):
    make_user()
    client = Client()
    ask(client, "owner@test.com")
    for _ in range(email_signin.MAX_OTP_ATTEMPTS - 1):
        assert verify(client, "owner@test.com", "000000").json()["message"] == "Invalid code."
    locked = verify(client, "owner@test.com", "000000")
    assert locked.status_code == 429 and "Too many attempts" in locked.json()["message"]
    EmailOtp.objects.update(created_at=datetime.now(UTC) - timedelta(minutes=2))  # past the cooldown, still locked
    refused = ask(client, "owner@test.com")
    assert refused.status_code == 400 and "Too many attempts" in refused.json()["message"]


def test_failures_carry_across_a_resend(db):
    make_user()
    client = Client()
    ask(client, "owner@test.com")
    verify(client, "owner@test.com", "000000")
    EmailOtp.objects.update(created_at=datetime.now(UTC) - timedelta(minutes=2))
    ask(client, "owner@test.com")
    assert EmailOtp.objects.get(email="owner@test.com").attempts == 1


def test_an_expired_or_used_code_is_refused(db):
    make_user()
    client = Client()
    ask(client, "owner@test.com")
    code = last_code()
    assert verify(client, "owner@test.com", code).status_code == 200
    again = verify(client, "owner@test.com", code)
    assert again.json()["message"] == "This code has already been used. Please request a new one."
    EmailOtp.objects.update(verified_at=None, expires_at=datetime.now(UTC) - timedelta(seconds=1))
    assert verify(client, "owner@test.com", code).json()["message"] == "This code has expired. Please request a new one."


def test_a_code_lives_three_minutes_and_says_so(db):
    make_user()
    client = Client()
    ask(client, "owner@test.com")
    otp = EmailOtp.objects.get(email="owner@test.com")
    assert otp.expires_at - otp.created_at == pytest.approx(timedelta(minutes=3), abs=timedelta(seconds=2))
    assert "This code expires in 3 minutes." in mail.outbox[-1].body
    EmailOtp.objects.update(expires_at=datetime.now(UTC) + timedelta(seconds=1))  # its last second
    assert verify(client, "owner@test.com").status_code == 200


def test_a_resend_replaces_the_earlier_code_at_once(db):
    make_user()
    client = Client()
    ask(client, "owner@test.com")
    older = last_code()
    EmailOtp.objects.update(created_at=datetime.now(UTC) - timedelta(seconds=61))  # past the cooldown
    assert ask(client, "owner@test.com").status_code == 200
    newer = last_code()
    assert EmailOtp.objects.filter(email="owner@test.com").count() == 1
    if older != newer:  # one in a million the same six digits come out twice
        assert verify(client, "owner@test.com", older).json()["message"] == "Invalid code."
    assert verify(client, "owner@test.com", newer).status_code == 200


def test_an_unapproved_account_is_held(db):
    make_user(approved=False)
    client = Client()
    ask(client, "owner@test.com")
    resp = verify(client, "owner@test.com")
    assert resp.status_code == 403 and "approved" in resp.json()["message"]


def test_a_new_address_with_no_name_is_told_to_sign_up(db):
    client = Client()
    ask(client, "new@test.com")
    resp = verify(client, "new@test.com")
    assert (resp.status_code, resp.json()["message"]) == (404, "No account found for this email — please sign up.")


def test_signing_up_makes_the_account_with_its_terms_agreement(db):
    client = Client()
    ask(client, "new@test.com")
    verified = verify(client, "new@test.com", first_name="Nia", last_name="New", terms_accepted=True,
                      terms_version=LIVE)
    assert verified.status_code == 200
    user = User.objects.get(email="new@test.com")
    assert (user.username, user.first_name, user.approved, str(user.system_role)) == ("new@test.com", "Nia", True, "normal")
    consent, = TermsConsent.objects.filter(user_id=user.id)
    assert (consent.terms_version, consent.source) == (LIVE, "signup_otp")
    landed = follow_handoff(client, verified)
    assert landed["Location"] == "/index"


def test_a_stale_terms_version_is_refused_when_terms_are_required(db, monkeypatch):
    monkeypatch.setattr(registry, "REQUIRE_TERMS_AT_SIGNUP", True)
    client = Client()
    ask(client, "new@test.com")
    resp = verify(client, "new@test.com", first_name="N", last_name="N", terms_accepted=True, terms_version="old")
    assert resp.status_code == 400 and "updated while you were signing up" in resp.json()["message"]
    assert not User.objects.filter(email="new@test.com").exists()


# ---- the hand-off -------------------------------------------------------------------------------


def test_a_code_sign_in_returns_to_where_it_was_headed_with_a_session_cookie(db):
    client = Client()
    me = make_user("headed@test.com")
    _verified, landed = sign_in_by_code(client, "headed@test.com", next="/profile")
    assert (landed.status_code, landed["Location"]) == (302, "/profile")
    cookie = landed.cookies["session"]
    assert cookie["httponly"] and cookie["samesite"] == "Lax"
    stored = Session.objects.get(session_key=cookie.value).get_decoded()
    assert stored["user_id"] == str(me.id) and stored["login_sid"]


def test_a_code_sign_in_never_follows_an_outside_next(db):
    make_user("careful@test.com")
    _verified, landed = sign_in_by_code(Client(), "careful@test.com", next="//evil.example/x")
    assert landed["Location"] == "/index"


def test_the_hand_off_works_once(db):
    """Gap 1: a replayed, copied or second-tab hand-off signs nobody in."""
    make_user()
    client = Client()
    verified, landed = sign_in_by_code(client, "owner@test.com")
    assert landed["Location"] == "/index"
    other = Client()
    replay = follow_handoff(other, verified)
    assert replay["Location"] == "/" and "session" not in replay.cookies
    assert other.get("/")["Location"].startswith(HUB + "/login")


@pytest.mark.parametrize("token", ["", "not-a-token", "x" * 80])
def test_a_missing_or_forged_hand_off_goes_back_to_the_front_door(db, token):
    resp = Client().get("/auth/email/handoff", {"h": token})
    assert resp["Location"] == "/" and "session" not in resp.cookies


def test_an_expired_hand_off_is_refused(db, monkeypatch):
    make_user()
    client = Client()
    ask(client, "owner@test.com")
    verified = verify(client, "owner@test.com")
    monkeypatch.setattr(email_signin, "HANDOFF_MAX_AGE", -1)
    assert follow_handoff(client, verified)["Location"] == "/"


def test_the_hand_off_url_is_on_the_public_address(db, settings):
    make_user()
    client = Client()
    ask(client, "owner@test.com")
    assert verify(client, "owner@test.com").json()["redirect_url"].startswith(
        settings.ACCOUNTS_API_URL + "/auth/email/handoff?h=")


# ---- invitations --------------------------------------------------------------------------------


@pytest.fixture
def invited(db):
    owner = make_user("boss@test.com")
    company = Entity.objects.create(id=uuid.uuid4(), name="Olive & Vine", status="connected")
    UserEntity.objects.create(user_id=owner.id, entity_id=company.id, role="admin", approved=True)
    invitation, error = invitations.create_invitation(company.id, "invitee@test.com", "cashier", owner.id, "Ivy", "Lee")
    assert error is None
    return company, invitation


def test_an_invitation_link_opens_the_hubs_sign_in_for_that_address(invited):
    _company, invitation = invited
    assert sign_in_page(Client().get(f"/invitation/accept/{invitation.token}?fn=Ivy&ln=Lee")) == {
        "invite": [invitation.token], "email": ["invitee@test.com"], "fn": ["Ivy"], "ln": ["Lee"]}


def test_a_used_invitation_says_so_on_the_sign_in_page(db):
    client = Client()
    first = client.get("/invitation/accept/not-a-real-token")
    assert first["Location"] == "/" and first["Cache-Control"] == "no-store"
    query = sign_in_page(client.get("/"))
    notice, = client.get("/auth/notices", {"flash": query["flash"][0]}).json()["notices"]
    assert notice["category"] == "warning" and "doesn't work anymore" in notice["message"]


def test_an_invitee_signs_up_by_code_and_lands_in_the_company(invited):
    company, invitation = invited
    client = Client()
    assert ask(client, "invitee@test.com", invite=invitation.token).status_code == 200
    verified = verify(client, "invitee@test.com", invite=invitation.token, first_name="Ivy", last_name="Lee",
                      terms_accepted=True, terms_version=LIVE)
    assert verified.status_code == 200, verified.json()
    landed = follow_handoff(client, verified)
    assert landed["Location"] == f"/entity/{str(company.id)[:8]}/olive-and-vine/petty-cash"
    user = User.objects.get(email="invitee@test.com")
    member = UserEntity.objects.get(user_id=user.id, entity_id=company.id)
    assert (str(member.role), member.approved) == ("cashier", True)
    assert str(Invitation.objects.get(id=invitation.id).status) == "accepted"
    assert TermsConsent.objects.get(user_id=user.id).source == "signup_invite"


def test_an_invitee_into_a_company_still_onboarding_lands_on_the_company_list(invited):
    """Owner, 2026-12-08: only the creator finishes setup; an invitee is sent to the company list."""
    company, invitation = invited
    Entity.objects.filter(id=company.id).update(status="onboarding")
    client = Client()
    ask(client, "invitee@test.com", invite=invitation.token)
    verified = verify(client, "invitee@test.com", invite=invitation.token, first_name="Ivy", last_name="Lee",
                      terms_accepted=True, terms_version=LIVE)
    assert verified.status_code == 200, verified.json()
    assert follow_handoff(client, verified)["Location"] == "/entity"
    user = User.objects.get(email="invitee@test.com")
    assert UserEntity.objects.filter(user_id=user.id, entity_id=company.id, approved=True).exists()


def test_accepting_an_invitation_while_signed_in_keeps_every_tab_working(invited):
    """The user, 2026-12-12 (production, 11 Dec 21:38 HKT): the app open in one tab, an invitation
    accepted in another tab of the same browser by the same person. Accepting it keeps that sign-in
    (hub/session.py ``sign_in``), so the token the first tab holds still works, and so does the
    accepting tab's own new one - neither says "Your session has expired"."""
    from hub import session as hub_session
    from hub.session_store import touch

    company, invitation = invited
    make_user("invitee@test.com")
    browser = Client()
    sign_in_by_code(browser, "invitee@test.com")  # tab 1: the app is open
    sid = browser.session[hub_session.LOGIN_SID_KEY]

    # tab 2, same browser: the invitation link, then the code sign-in that accepts it
    assert browser.get(f"/invitation/accept/{invitation.token}").status_code == 302
    EmailOtp.objects.update(created_at=datetime.now(UTC) - timedelta(seconds=61))  # past the cooldown
    assert ask(browser, "invitee@test.com", invite=invitation.token).status_code == 200
    verified = verify(browser, "invitee@test.com", invite=invitation.token, terms_accepted=True, terms_version=LIVE)
    assert verified.status_code == 200, verified.json()
    landed = follow_handoff(browser, verified)
    assert landed["Location"] == f"/entity/{str(company.id)[:8]}/olive-and-vine/petty-cash"
    assert str(Invitation.objects.get(id=invitation.id).status) == "accepted"

    assert browser.session[hub_session.LOGIN_SID_KEY] == sid  # the same sign-in
    assert touch(sid)  # tab 1's token, and every hand-off token since, still alive


@pytest.fixture
def transfer_invited(invited):
    """The owner, 2026-12-12 (invite + transfer): an admin invitation sent WITH a pending
    subscription transfer (minty-subscription-api writes both)."""
    from minty_db.models import SubscriptionTransfer

    company, invitation = invited
    Invitation.objects.filter(id=invitation.id).update(role="admin")
    SubscriptionTransfer.objects.create(
        entity_id=company.id, from_user_id=invitation.invited_by, to_user_id=None,
        invitation_id=invitation.id, status="pending", expires_at=datetime.now(UTC) + timedelta(days=7))
    return company, invitation


def test_a_transfer_invitee_signs_up_by_code_and_lands_on_the_request_not_in_the_company(transfer_invited):
    company, invitation = transfer_invited
    client = Client()
    assert ask(client, "invitee@test.com", invite=invitation.token).status_code == 200
    verified = verify(client, "invitee@test.com", invite=invitation.token, first_name="Ivy", last_name="Lee",
                      terms_accepted=True, terms_version=LIVE)
    assert verified.status_code == 200, verified.json()
    landed = follow_handoff(client, verified)
    assert landed["Location"] == "/handoff/minty-web?next=%2Fsubscription%2Fsubscriptions%2Fincoming"
    user = User.objects.get(email="invitee@test.com")
    assert user.approved is True  # signed in through the address the invitation went to
    # Not joined: accepting the transfer is what accepts the invitation.
    assert not UserEntity.objects.filter(user_id=user.id, entity_id=company.id).exists()
    assert str(Invitation.objects.get(id=invitation.id).status) == "pending"


def test_a_transfer_invitation_for_another_address_is_refused(transfer_invited):
    _company, invitation = transfer_invited
    make_user("someone@test.com")
    resp = ask(Client(), "someone@test.com", invite=invitation.token)
    assert resp.status_code == 400 and "different account" in resp.json()["message"]


def test_a_transfer_invitation_whose_transfer_ended_is_an_ordinary_invitation(transfer_invited):
    """A withdrawn transfer revokes its invitation (minty-subscription-api); one left pending
    with no open transfer is accepted the ordinary way."""
    from minty_db.models import SubscriptionTransfer

    company, invitation = transfer_invited
    SubscriptionTransfer.objects.update(status="cancelled")
    client = Client()
    ask(client, "invitee@test.com", invite=invitation.token)
    verified = verify(client, "invitee@test.com", invite=invitation.token, first_name="Ivy", last_name="Lee",
                      terms_accepted=True, terms_version=LIVE)
    assert follow_handoff(client, verified)["Location"].endswith("/petty-cash")
    user = User.objects.get(email="invitee@test.com")
    assert UserEntity.objects.filter(user_id=user.id, entity_id=company.id, approved=True).exists()


def test_an_invitation_for_another_address_is_refused_before_a_code_goes_out(invited):
    _company, invitation = invited
    make_user("someone@test.com")
    resp = ask(Client(), "someone@test.com", invite=invitation.token)
    assert resp.status_code == 400 and "different account" in resp.json()["message"] and mail.outbox[1:] == []


def test_someone_else_signed_in_is_signed_out_before_the_invitation(invited):
    _company, invitation = invited
    client = Client()
    make_user("other@test.com")
    sign_in_by_code(client, "other@test.com")
    query = sign_in_page(client.get(f"/invitation/accept/{invitation.token}"))
    assert query["invite"] == [invitation.token]
    assert client.get("/")["Location"].startswith(HUB + "/login")  # signed out


# ---- a refusal logs its sentence, not Django's "Not Found: <path>" (production, 2026-11-26) ---------


def _signin_lines(caplog):
    """(level, message) of the sign-in refusals, and of anything django.request logged."""
    return [(r.levelname, r.getMessage()) for r in caplog.records
            if r.name == "django.request" or r.getMessage().startswith("sign-in refused")]


def test_an_unknown_address_in_log_in_mode_is_an_info_line_not_a_not_found_warning(db, caplog):
    with caplog.at_level("INFO"):
        assert ask(Client(), "stranger@test.com", mode="login").status_code == 404
    assert _signin_lines(caplog) == [
        ("INFO", "sign-in refused 404: You haven't signed up yet. Click Continue to start sign-up.")]
    assert "stranger@test.com" not in caplog.text, "the address is never logged"


def test_a_new_address_with_no_name_at_the_code_check_is_an_info_line(db, caplog):
    client = Client()
    ask(client, "new@test.com")
    with caplog.at_level("INFO"):
        assert verify(client, "new@test.com").status_code == 404
    assert _signin_lines(caplog) == [("INFO", "sign-in refused 404: No account found for this email — please sign up.")]


def test_a_locked_code_stays_a_warning(db, caplog):
    make_user()
    client = Client()
    ask(client, "owner@test.com")
    for _ in range(email_signin.MAX_OTP_ATTEMPTS - 1):
        verify(client, "owner@test.com", "000000")
    caplog.clear()
    with caplog.at_level("INFO"):
        locked = verify(client, "owner@test.com", "000000")
    assert locked.status_code == 429
    lines = _signin_lines(caplog)
    assert len(lines) == 1 and lines[0][0] == "WARNING" and lines[0][1].startswith("sign-in refused 429: Too many attempts")


def test_a_code_sent_logs_no_refusal(db, caplog):
    make_user()
    with caplog.at_level("INFO"):
        assert ask(Client(), "owner@test.com", mode="login").status_code == 200
    assert _signin_lines(caplog) == []
