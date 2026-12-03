"""The documents a person owes and how agreeing records them (the T&C rework on Daily Minty, slice 3,
2026-12-03; its plan's sections a, b and d).

- Everyone owes the live Terms and Privacy Policy; a beta account (``user.beta_account``, set only by
  the cutover load) also owes the Beta Transition Terms. One ``terms_consent`` row per person,
  document and version (``document``: terms / privacy / beta_transition).
- ``GET /api/me/terms`` lists what is owed; ``POST /api/me/terms/accept`` with ``documents`` records
  every owed one and the marketing choice together, or nothing: a stale or missing version is 409
  ``version_changed``, a fingerprint that differs is 409 ``document_mismatch``.
- A marketing row is written for the first choice either way, and after that only when it changes.
- Sign-up records the Terms and the Privacy Policy (one "Terms and Privacy" tick) with the account,
  and the marketing choice beside them.
"""

from __future__ import annotations

import json

import pytest
from django.test import Client
from minty_db.models import MarketingConsent, TermsConsent, User

from hub import registry, terms, transport
from hub.tests.test_public_and_transport import make_user, token

LIVE = {kind: registry.current_version(kind) for kind in registry.DOCUMENT_KINDS}


@pytest.fixture(autouse=True)
def _fresh_memory():
    transport.forget_cleared_terms()
    yield
    transport.forget_cleared_terms()


def call(user, path, method="get", body=None):
    client = getattr(Client(), method)
    extra = {"content_type": "application/json", "data": json.dumps(body)} if body is not None else {}
    return client(path, HTTP_AUTHORIZATION=f"Bearer {token(user.id)}", **extra)


def owing(*, beta=False):
    user = make_user(agreed=False)
    if beta:
        User.objects.filter(id=user.id).update(beta_account=True)
    return user


def documents(*kinds):
    return {k: {"version": LIVE[k], "sha256": registry.get_current(k).sha256} for k in kinds}


def recorded(user):
    return sorted(TermsConsent.objects.filter(user_id=user.id).values_list("document", "terms_version", "source"))


# ---- what is owed ----------------------------------------------------------------------------------


def test_a_new_account_owes_the_terms_and_the_privacy_policy(db):
    me = owing()
    assert [d.kind for d in terms.documents_owed(me.id)] == [registry.TERMS, registry.PRIVACY]
    body = call(me, "/api/me/terms").json()
    assert body["owed"] is True and body["is_beta"] is False
    assert [d["kind"] for d in body["documents"]] == [registry.TERMS, registry.PRIVACY]
    assert body["documents"][1]["sha256"] == registry.get_current(registry.PRIVACY).sha256


def test_a_beta_account_also_owes_the_beta_transition_terms(db, monkeypatch):
    monkeypatch.setattr(registry, "BETA_TRANSITION_DEADLINE", "31 January 2027")
    me = owing(beta=True)
    body = call(me, "/api/me/terms").json()
    assert [d["kind"] for d in body["documents"]] == [registry.BETA_TRANSITION, registry.TERMS, registry.PRIVACY]
    assert body["is_beta"] is True and body["deadline"] == "31 January 2027"


def test_a_blank_deadline_is_none(db, monkeypatch):
    monkeypatch.setattr(registry, "BETA_TRANSITION_DEADLINE", None)
    assert call(owing(beta=True), "/api/me/terms").json()["deadline"] is None


def test_the_terms_alone_still_leave_the_privacy_policy_owed(db):
    me = owing()
    TermsConsent.objects.create(user_id=me.id, document="terms", terms_version=LIVE["terms"], document_hash="h",
                                source="hub")
    assert terms.owes_terms(me.id) is True
    assert [d["kind"] for d in call(me, "/api/me/terms").json()["documents"]] == [registry.PRIVACY]


def test_nothing_is_owed_once_every_document_is_recorded(db):
    me = owing(beta=True)
    for kind in (registry.BETA_TRANSITION, registry.TERMS, registry.PRIVACY):
        TermsConsent.objects.create(user_id=me.id, document=registry.DB_DOCUMENT[kind], terms_version=LIVE[kind],
                                    document_hash="h", source="beta_transition")
    assert terms.owes_terms(me.id) is False
    assert call(me, "/api/me/terms").json() == {"owed": False}


def test_a_live_document_with_no_fingerprint_counts_as_owed(db, monkeypatch):
    me = make_user()  # agreed to everything
    monkeypatch.setattr(registry, "CURRENT_PRIVACY_VERSION", "2099-01-01")
    assert terms.owes_terms(me.id) is True


def test_the_manifest_names_every_live_document(monkeypatch):
    assert registry.manifest_problems() == []
    monkeypatch.setattr(registry, "CURRENT_BETA_TRANSITION_VERSION", "2099-01-01")
    assert any("beta-transition" in p for p in registry.manifest_problems())


# ---- accepting -------------------------------------------------------------------------------------


def test_accepting_records_every_owed_document_and_the_first_marketing_choice(db):
    me = owing()
    answer = call(me, "/api/me/terms/accept", "post",
                  {"accepted": True, "documents": documents(registry.TERMS, registry.PRIVACY), "marketing": False})
    assert answer.status_code == 200, answer.content
    assert recorded(me) == [("privacy", LIVE["privacy"], "terms_update"), ("terms", LIVE["terms"], "terms_update")]
    row = MarketingConsent.objects.get(user_id=me.id)  # a "no" is on record too
    assert (row.opted_in, row.source, row.scope, row.wording_version) == (False, "terms_update", "email", "2026-11-28")
    assert terms.owes_terms(me.id) is False


def test_a_beta_account_accepts_all_three_as_its_beta_transition(db):
    me = owing(beta=True)
    answer = call(me, "/api/me/terms/accept", "post", {
        "accepted": True, "marketing": True,
        "documents": documents(registry.BETA_TRANSITION, registry.TERMS, registry.PRIVACY)})
    assert answer.status_code == 200, answer.content
    assert {r[0] for r in recorded(me)} == {"beta_transition", "terms", "privacy"}
    assert {r[2] for r in recorded(me)} == {"beta_transition"}
    assert MarketingConsent.objects.get(user_id=me.id).source == "beta_transition"


def test_a_missing_document_records_nothing(db):
    me = owing(beta=True)
    answer = call(me, "/api/me/terms/accept", "post",
                  {"accepted": True, "documents": documents(registry.TERMS, registry.PRIVACY)})
    assert answer.status_code == 409 and answer.json()["error"] == "version_changed"
    assert recorded(me) == [] and not MarketingConsent.objects.filter(user_id=me.id).exists()


def test_a_stale_version_records_nothing(db):
    me = owing()
    sent = documents(registry.TERMS, registry.PRIVACY)
    sent[registry.PRIVACY]["version"] = "beta-1"
    answer = call(me, "/api/me/terms/accept", "post", {"accepted": True, "documents": sent})
    assert answer.status_code == 409 and answer.json()["error"] == "version_changed"
    assert recorded(me) == []


def test_a_fingerprint_that_differs_records_nothing(db):
    me = owing()
    sent = documents(registry.TERMS, registry.PRIVACY)
    sent[registry.PRIVACY]["sha256"] = "0" * 64
    answer = call(me, "/api/me/terms/accept", "post", {"accepted": True, "documents": sent})
    assert answer.status_code == 409 and answer.json()["error"] == "document_mismatch"
    assert recorded(me) == []


def test_not_ticked_is_refused(db):
    me = owing()
    answer = call(me, "/api/me/terms/accept", "post", {"documents": documents(registry.TERMS, registry.PRIVACY)})
    assert answer.status_code == 400 and recorded(me) == []


def test_a_retry_writes_no_second_record(db):
    me = owing()
    body = {"accepted": True, "documents": documents(registry.TERMS, registry.PRIVACY), "marketing": True}
    assert call(me, "/api/me/terms/accept", "post", body).status_code == 200
    assert call(me, "/api/me/terms/accept", "post", body).status_code == 200
    assert len(recorded(me)) == 2 and MarketingConsent.objects.filter(user_id=me.id).count() == 1


def test_a_marketing_choice_already_made_is_not_rewritten(db):
    me = owing()
    MarketingConsent.objects.create(user_id=me.id, opted_in=False, wording_version="2026-11-28", scope="email",
                                    source="signup")
    call(me, "/api/me/terms/accept", "post",
         {"accepted": True, "documents": documents(registry.TERMS, registry.PRIVACY), "marketing": False})
    assert MarketingConsent.objects.filter(user_id=me.id).count() == 1  # unchanged: nothing written


def test_the_status_carries_the_marketing_choice(db):
    me = owing()
    assert call(me, "/api/me/terms").json()["marketing"] is None
    MarketingConsent.objects.create(user_id=me.id, opted_in=True, wording_version="2026-11-28", scope="email",
                                    source="signup")
    assert call(me, "/api/me/terms").json()["marketing"] is True


# ---- sign-up ---------------------------------------------------------------------------------------


def test_sign_up_records_the_terms_the_privacy_policy_and_the_marketing_choice(db, monkeypatch):
    from hub import email_signin

    monkeypatch.setattr(email_signin, "verify_email_otp", lambda email, code: (None, None, False))
    answer = Client().post("/auth/email/verify-code", content_type="application/json", data=json.dumps({
        "email": "new@test.com", "code": "123456", "first_name": "New", "last_name": "Person",
        "terms_accepted": True, "terms_version": LIVE["terms"], "privacy_version": LIVE["privacy"],
        "marketing": True}))
    assert answer.status_code == 200, answer.content
    me = User.objects.get(email="new@test.com")
    assert recorded(me) == [("privacy", LIVE["privacy"], "signup_otp"), ("terms", LIVE["terms"], "signup_otp")]
    row = MarketingConsent.objects.get(user_id=me.id)
    assert (row.opted_in, row.source) == (True, "signup")
    assert me.beta_account is False  # only the cutover load marks an account
    assert terms.owes_terms(me.id) is False


def test_sign_up_with_an_old_page_records_only_the_terms(db, monkeypatch):
    from hub import email_signin

    monkeypatch.setattr(email_signin, "verify_email_otp", lambda email, code: (None, None, False))
    Client().post("/auth/email/verify-code", content_type="application/json", data=json.dumps({
        "email": "old@test.com", "code": "123456", "first_name": "Old", "last_name": "Page",
        "terms_accepted": True, "terms_version": LIVE["terms"]}))
    me = User.objects.get(email="old@test.com")
    assert recorded(me) == [("terms", LIVE["terms"], "signup_otp")]
    assert not MarketingConsent.objects.filter(user_id=me.id).exists()
    assert terms.owes_terms(me.id) is True  # the Privacy Policy is asked for at the panel


def test_sign_up_with_a_stale_privacy_version_is_refused(db, monkeypatch):
    from hub import email_signin

    monkeypatch.setattr(email_signin, "verify_email_otp", lambda email, code: (None, None, False))
    answer = Client().post("/auth/email/verify-code", content_type="application/json", data=json.dumps({
        "email": "stale@test.com", "code": "123456", "first_name": "Stale", "last_name": "Page",
        "terms_accepted": True, "terms_version": LIVE["terms"], "privacy_version": "beta-1"}))
    assert answer.status_code == 400
    assert not User.objects.filter(email="stale@test.com").exists()
