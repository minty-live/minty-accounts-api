"""My Profile's Communication preferences (the T&C rework, slice 3c, 2026-12-03): ``GET /api/me/profile``
says whether marketing emails are on (the person's latest ``marketing_consent`` row; none = Off) and
``PATCH /api/me/profile {marketing: bool}`` saves a change at once, as source ``profile``. A choice
that does not change writes nothing; anything but true or false is refused."""

from __future__ import annotations

import json

from django.test import Client
from minty_db.models import MarketingConsent

from hub.tests.test_public_and_transport import make_user, token


def call(user, method="get", body=None):
    client = getattr(Client(), method)
    extra = {"content_type": "application/json", "data": json.dumps(body)} if body is not None else {}
    return client("/api/me/profile", HTTP_AUTHORIZATION=f"Bearer {token(user.id)}", **extra)


def rows(user):
    return list(MarketingConsent.objects.filter(user_id=user.id).order_by("changed_at", "id")
                .values_list("opted_in", "source"))


def test_no_choice_yet_reads_as_off(db):
    assert call(make_user()).json()["user"]["marketing"] is False


def test_switching_on_saves_a_profile_row_and_reads_back_on(db):
    me = make_user()
    answer = call(me, "patch", {"marketing": True})
    assert answer.status_code == 200, answer.content
    assert answer.json()["user"]["marketing"] is True
    assert rows(me) == [(True, "profile")]
    assert call(me).json()["user"]["marketing"] is True


def test_switching_off_after_a_sign_up_yes_keeps_both_rows(db):
    me = make_user()
    MarketingConsent.objects.create(user_id=me.id, opted_in=True, wording_version="2026-11-28", scope="email",
                                    source="signup")
    assert call(me, "patch", {"marketing": False}).json()["user"]["marketing"] is False
    assert rows(me) == [(True, "signup"), (False, "profile")]


def test_the_same_choice_again_writes_nothing(db):
    me = make_user()
    call(me, "patch", {"marketing": True})
    call(me, "patch", {"marketing": True})
    assert rows(me) == [(True, "profile")]


def test_anything_but_true_or_false_is_refused(db):
    me = make_user()
    assert call(me, "patch", {"marketing": "yes"}).status_code == 400
    assert rows(me) == []


def test_the_name_still_saves_and_leaves_marketing_alone(db):
    me = make_user()
    answer = call(me, "patch", {"first_name": "Ivy"})
    assert answer.status_code == 200 and answer.json()["user"]["first_name"] == "Ivy"
    assert rows(me) == []
