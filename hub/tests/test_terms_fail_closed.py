"""The Terms fail closed (the T&C rework, 2026-12-02): whoever owes the live Terms - or cannot be
shown not to - reaches nothing but the acceptance panel, the terms routes and the way out.

- The cookie gate: a broken check, or a live version with no manifest entry, counts as owed.
- The service refuses to start when the version it asks for has no fingerprint.
- The hub's bearer routes and the onboarding door answer 403 ``terms_acceptance_required``
  (``minty_shared.tokens.terms_owed_body``), except ``/api/me/terms`` and its accept.
- ``POST /api/internal/session/touch`` says ``terms_owed``, so every other API refuses too
  (``minty_shared.tokens.TermsOwedError``).
"""

from __future__ import annotations

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import Client
from minty_db.models import TermsConsent
from minty_shared import tokens

from hub import registry, terms, transport
from hub.tests.test_handoffs import login, ref, shop  # noqa: F401, F811 - shop is the fixture
from hub.tests.test_public_and_transport import agree_to_live_terms, make_user, token
from hub.tests.test_session_idle import signed_in_store, touch

REFUSED = {"error": "Accept Minty's terms to continue.", "code": "terms_acceptance_required"}


@pytest.fixture(autouse=True)
def _fresh_memory():
    transport.forget_cleared_terms()
    yield
    transport.forget_cleared_terms()


def owing():
    return make_user(agreed=False)


def agree(user) -> None:
    agree_to_live_terms(user)


def bearer(user, path: str, method: str = "get", **extra):
    call = getattr(Client(), method)
    return call(path, HTTP_AUTHORIZATION=f"Bearer {token(user.id)}", **extra)


# ---- the cookie gate -------------------------------------------------------------------------------


def test_a_broken_check_counts_as_owed(shop, monkeypatch):  # noqa: F811
    def broken(user_id):
        raise RuntimeError("database gone")

    monkeypatch.setattr(terms, "documents_owed", broken)
    client = login(Client(), shop["owner"], agreed=False)
    assert client.get(f"/entity/{ref(shop['entity'])}/modules")["Location"] == "/entity"
    refused = client.get("/handoff/minty-web", HTTP_ACCEPT="application/json")
    assert (refused.status_code, refused.json()["code"]) == (403, "terms_acceptance_required")


def test_a_live_version_with_no_manifest_entry_gates_everyone(shop, monkeypatch):  # noqa: F811
    # It cannot start like this (below); were the version to change under a running service, the
    # gate still holds. The first request starts the app.
    client = login(Client(), shop["owner"])
    path = f"/entity/{ref(shop['entity'])}/modules"
    assert client.get(path)["Location"] != "/entity"
    monkeypatch.setattr(registry, "CURRENT_TERMS_VERSION", "2099-01-01")
    assert client.get(path)["Location"] == "/entity"


def test_the_service_refuses_to_start_when_the_asked_version_has_no_fingerprint(monkeypatch):
    from hub.terms_gate import TermsGateMiddleware

    monkeypatch.setattr(registry, "CURRENT_TERMS_VERSION", "2099-01-01")
    with pytest.raises(ImproperlyConfigured, match="2099-01-01"):
        TermsGateMiddleware(lambda request: None)


def test_the_service_starts_with_the_manifest_as_it_is():
    from hub.terms_gate import TermsGateMiddleware

    TermsGateMiddleware(lambda request: None)


# ---- the hub's bearer routes --------------------------------------------------------------------


def test_a_hub_route_refuses_someone_who_owes_the_terms(db):
    me = owing()
    resp = bearer(me, "/api/me/profile")
    assert (resp.status_code, resp.json()) == (403, REFUSED)
    assert resp["Access-Control-Allow-Origin"]  # readable by the app across origins


def test_the_terms_routes_stay_open_to_someone_who_owes_them(db):
    me = owing()
    status = bearer(me, "/api/me/terms")
    assert status.status_code == 200 and status.json()["owed"] is True
    sent = {kind: {"version": registry.current_version(kind), "sha256": registry.get_current(kind).sha256}
            for kind in (registry.TERMS, registry.PRIVACY)}
    accepted = bearer(me, "/api/me/terms/accept", "post", content_type="application/json",
                      data={"accepted": True, "documents": sent})
    assert accepted.status_code == 200
    assert bearer(me, "/api/me/profile").status_code == 200  # straight after accepting


def test_someone_who_agreed_passes(db):
    me = owing()
    agree(me)
    assert bearer(me, "/api/me/profile").status_code == 200


def test_a_broken_check_refuses_the_hub_route(db, monkeypatch):
    me = owing()
    agree(me)

    def broken(user_id):
        raise RuntimeError("database gone")

    monkeypatch.setattr(terms, "documents_owed", broken)
    resp = bearer(me, "/api/me/profile")
    assert (resp.status_code, resp.json()) == (403, REFUSED)


def test_a_cleared_person_is_remembered_but_a_new_version_asks_again(db, monkeypatch):
    me = owing()
    agree(me)
    assert bearer(me, "/api/me/profile").status_code == 200
    TermsConsent.objects.filter(user_id=me.id).delete()
    assert bearer(me, "/api/me/profile").status_code == 200  # remembered for this version
    # A new live version (a new manifest entry) is a new question.
    entry = registry.get_current(registry.TERMS)
    monkeypatch.setitem(registry.MANIFEST, (registry.TERMS, "2099-01-01"),
                        registry.ManifestEntry(kind=registry.TERMS, version="2099-01-01", sha256="f" * 64,
                                               effective_date=entry.effective_date, is_pinned=True))
    monkeypatch.setattr(registry, "CURRENT_TERMS_VERSION", "2099-01-01")
    assert bearer(me, "/api/me/profile").status_code == 403


def test_the_onboarding_door_refuses_someone_who_owes_the_terms(db):
    me = owing()
    resp = bearer(me, "/api/onboarding/invite?entity_id=00000000-0000-0000-0000-000000000000")
    assert (resp.status_code, resp.json()) == (403, REFUSED)


# ---- the touch tells every other API -------------------------------------------------------------


def test_the_touch_says_the_terms_are_owed(db):
    _store, sid = signed_in_store(owing())
    resp = touch(sid)
    assert (resp.status_code, resp.json()) == (200, {"alive": True, "terms_owed": True})


def test_the_touch_says_nothing_is_owed_once_agreed(db):
    me = owing()
    agree(me)
    _store, sid = signed_in_store(me)
    assert touch(sid).json() == {"alive": True, "terms_owed": False}


def test_a_broken_check_tells_the_touch_they_are_owed(db, monkeypatch):
    me = owing()
    agree(me)
    _store, sid = signed_in_store(me)

    def broken(user_id):
        raise RuntimeError("database gone")

    monkeypatch.setattr(terms, "documents_owed", broken)
    assert touch(sid).json() == {"alive": True, "terms_owed": True}


def test_the_refusal_is_the_shared_one():
    assert tokens.terms_owed_body() == REFUSED


def _django_lines(caplog):
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "django.request"]


def test_a_terms_refusal_is_not_logged_again_as_a_django_warning(db, caplog):
    """Production, 2026-12-02: each Terms-owed 403 also wrote Django's ``WARNING Forbidden: /api/me/...``
    (no trace, no user) beside the access line and ``hub call refused: the Terms are owed``."""
    me = owing()
    with caplog.at_level("INFO"):
        assert bearer(me, "/api/me/profile").status_code == 403
    assert _django_lines(caplog) == []
    assert any(r.getMessage() == "hub call refused: the Terms are owed" for r in caplog.records)


def test_a_call_with_no_valid_sign_in_is_not_logged_again_as_a_django_warning(db, caplog):
    """Production, 2026-12-02: an ended sign-in's 401 also wrote ``WARNING Unauthorized: /api/me/profile``."""
    with caplog.at_level("INFO"):
        assert Client().get("/api/me/profile").status_code == 401
    assert _django_lines(caplog) == []
