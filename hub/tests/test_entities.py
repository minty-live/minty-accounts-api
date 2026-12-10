"""``GET /api/me/entities`` (``hub/entities.py``) - Flask's ``tests/test_hub_entity_list.py``
expectations for the list itself, restated (its stamping and redirect tests are Flask's session
routes, Phase 6). minty-subscription-api's answer is faked at ``core.subscription_client``."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.test import Client
from itsdangerous import URLSafeTimedSerializer
from minty_db.models import (
    Entity,
    EntityFunction,
    EntityFunctionMap,
    EntityModuleSubscription,
    EntityView,
    User,
    UserEntity,
)

from core import subscription_client
from hub.tests.test_public_and_transport import make_user, token

URL = "/api/me/entities"
WEB = "http://localhost:3000"


@pytest.fixture
def catalogue(db):
    return {code: EntityFunction.objects.create(id=uuid.uuid4(), function_code=code, function_name=name)
            for code, name in (("PETTY_CASH", "Petty Cash"), ("PAYMENT_REQUEST", "Payment Request"))}


def company(name, *, status="connected", opened=None, by=None, zone=None, modules=(), catalogue=None, member=None,
            role="admin"):
    entity = Entity.objects.create(id=uuid.uuid4(), name=name, status=status, last_accessed_at=opened,
                                   last_accessed_by_user_id=by.id if by else None, timezone=zone)
    for code in modules:
        EntityFunctionMap.objects.create(entity_id=entity.id, entity_function_id=catalogue[code].id, is_enabled=True)
    if member is not None:
        UserEntity.objects.create(user_id=member.id, entity_id=entity.id, role=role, approved=True)
    return entity


@pytest.fixture
def subscriptions(monkeypatch):
    answer = {"attention": {}, "asked": []}

    def attention(entity_ids):
        answer["asked"].append(sorted(str(i) for i in entity_ids))
        return answer["attention"]

    monkeypatch.setattr(subscription_client, "attention", attention)
    return answer


def get(person, **query):
    return Client().get(URL, query, HTTP_AUTHORIZATION=f"Bearer {token(person.id)}", HTTP_ORIGIN=WEB)


def names(resp):
    return [e["name"] for e in resp.json()["entities"]]


def test_the_list_is_the_persons_own_setup_first_then_most_recently_opened(db, catalogue, subscriptions):
    me, other = make_user(), make_user("other@test.com")
    now = datetime.now(UTC)
    company("Old", opened=now - timedelta(days=9), member=me, catalogue=catalogue)
    company("Never", member=me, catalogue=catalogue)
    company("Recent", opened=now - timedelta(hours=1), member=me, catalogue=catalogue)
    company("Wizard", status="onboarding", member=me, catalogue=catalogue)
    company("Not mine", opened=now, member=other, catalogue=catalogue)

    resp = get(me)

    assert resp.status_code == 200 and resp["Access-Control-Allow-Origin"] == WEB
    assert names(resp) == ["Wizard", "Recent", "Old", "Never"]
    assert len(subscriptions["asked"]) == 1  # one question for the whole list


def test_an_entry_carries_every_field(db, catalogue, subscriptions):
    me = make_user()
    opener = make_user("cass@test.com")
    opened = datetime(2026, 11, 5, 16, 30, tzinfo=UTC)
    entity = company("Acme", opened=opened, by=opener, modules=("PETTY_CASH",), catalogue=catalogue, member=me,
                     role="cashier")

    Entity.objects.filter(id=entity.id).update(created_at=datetime(2026, 1, 2, 3, 4, tzinfo=UTC))
    EntityView.objects.create(user_id=me.id, entity_id=entity.id, viewed_at=datetime(2026, 12, 1, 9, 0, tzinfo=UTC))

    entry, = get(me).json()["entities"]

    assert entry == {"id": str(entity.id), "name": "Acme", "status": "connected", "modules": ["PETTY_CASH"],
                     "trial_modules": [], "trial_module_names": [], "last_accessed_at": "2026-11-05T16:30:00+00:00",
                     "last_accessed_by": "Olive Owner", "role": "cashier", "trial_ends_on": None,
                     "payment_failed": False, "archived_at": None, "xero_org_name": None,
                     "can_set_up": True, "setup_contact": None,
                     "created_at": "2026-01-02T03:04:00+00:00", "last_viewed_at": "2026-12-01T09:00:00+00:00",
                     "can_manage_subscription": False}


def test_who_may_open_a_companys_subscription_is_manage_subscriptions_own_rule(db, catalogue, subscriptions):
    """The trial countdown's link (owner, 2026-12-08) is offered where Manage subscriptions lists
    the company (subscription-api ``portal.build_payer_subscriptions``): its payer, or an approved
    admin or accountant of it. Not a cashier, not an unapproved member, not a superuser who holds
    no membership, not a subscriber named before billing who is no member."""
    me = make_user()
    company("Admin", member=me, role="admin", catalogue=catalogue)
    company("Accountant", member=me, role="accountant", catalogue=catalogue)
    company("Cashier", member=me, role="cashier", catalogue=catalogue)
    paid = company("Paid", member=me, role="cashier", catalogue=catalogue)
    EntityModuleSubscription.objects.create(entity_id=paid.id, function_code="PETTY_CASH", phase="active",
                                            payer_user_id=me.id)
    pending = company("Pending", catalogue=catalogue)
    UserEntity.objects.create(user_id=me.id, entity_id=pending.id, role="admin", approved=False)

    may = {e["name"]: e["can_manage_subscription"] for e in get(me).json()["entities"]}

    assert may == {"Admin": True, "Accountant": True, "Cashier": False, "Paid": True, "Pending": False}

    boss = make_user("boss@test.com")
    User.objects.filter(id=boss.id).update(system_role="superadmin")
    named = company("Named", catalogue=catalogue)
    Entity.objects.filter(id=named.id).update(subscriber_user_id=boss.id)
    boss_may = {e["name"]: e["can_manage_subscription"]
                for e in get(User.objects.get(id=boss.id)).json()["entities"]}
    assert set(boss_may.values()) == {False}


def test_the_list_costs_the_same_queries_however_many_companies(db, catalogue, subscriptions):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    me = make_user()

    def add(n):
        for _ in range(n):
            entity = company(f"Co {uuid.uuid4().hex[:6]}", member=me, role="accountant", catalogue=catalogue)
            EntityModuleSubscription.objects.create(entity_id=entity.id, function_code="PETTY_CASH",
                                                    phase="active", payer_user_id=me.id)

    add(2)
    get(me)  # the first call's one-off reads
    with CaptureQueriesContext(connection) as few:
        get(me)
    add(12)
    with CaptureQueriesContext(connection) as many:
        get(me)
    assert len(many.captured_queries) == len(few.captured_queries)


def test_last_viewed_is_the_persons_own_visit_never_anyone_elses(db, catalogue, subscriptions):
    """Select Company's "Last viewed" sort (owner, 2026-12-08): the viewer's own visits only -
    another person's visit, or the card's team-wide clock, leaves it null."""
    me, other = make_user(), make_user("other@test.com")
    mine = company("Mine", member=me, catalogue=catalogue)
    theirs = company("Theirs", opened=datetime.now(UTC), by=other, member=me, catalogue=catalogue)
    UserEntity.objects.create(user_id=other.id, entity_id=theirs.id, role="admin", approved=True)
    EntityView.objects.create(user_id=me.id, entity_id=mine.id, viewed_at=datetime(2026, 12, 8, tzinfo=UTC))
    EntityView.objects.create(user_id=other.id, entity_id=theirs.id)

    viewed = {e["name"]: e["last_viewed_at"] for e in get(me).json()["entities"]}

    assert viewed == {"Mine": "2026-12-08T00:00:00+00:00", "Theirs": None}


def test_a_company_still_onboarding_opens_only_for_its_creator(db, catalogue, subscriptions):
    """Owner, 2026-12-08: only the person who started setup (the subscriber) may open it; an invited
    member sees the row but cannot set it up. A superuser can."""
    creator, invitee, boss = make_user(), make_user("invitee@test.com"), make_user("boss@test.com")
    wizard = company("Wizard", status="onboarding", member=creator, catalogue=catalogue)
    Entity.objects.filter(id=wizard.id).update(subscriber_user_id=creator.id)
    UserEntity.objects.create(user_id=invitee.id, entity_id=wizard.id, role="admin", approved=True)
    User.objects.filter(id=boss.id).update(system_role="superadmin")
    seen = {who: get(person).json()["entities"][0]["can_set_up"]
            for who, person in (("creator", creator), ("invitee", invitee), ("boss", User.objects.get(id=boss.id)))}
    assert seen == {"creator": True, "invitee": False, "boss": True}


def test_a_locked_setup_names_whom_to_contact(db, catalogue, subscriptions):
    """The user, 2026-12-08: the row someone else is setting up says whom to contact - the
    subscriber's name and address (2026-12-10: their email, else their username), else the address
    alone; nobody named on a row the person may open."""
    creator, invitee = make_user(), make_user("invitee@test.com")
    wizard = company("Wizard", status="onboarding", member=creator, catalogue=catalogue)
    Entity.objects.filter(id=wizard.id).update(subscriber_user_id=creator.id)
    UserEntity.objects.create(user_id=invitee.id, entity_id=wizard.id, role="cashier", approved=True)
    assert get(invitee).json()["entities"][0]["setup_contact"] == "Olive Owner, owner@test.com"
    assert get(creator).json()["entities"][0]["setup_contact"] is None
    User.objects.filter(id=creator.id).update(email=None, username="olive.login@test.com")
    assert get(invitee).json()["entities"][0]["setup_contact"] == "Olive Owner, olive.login@test.com"
    User.objects.filter(id=creator.id).update(email="owner@test.com", first_name="", last_name="")
    assert get(invitee).json()["entities"][0]["setup_contact"] == "owner@test.com"
    Entity.objects.filter(id=wizard.id).update(subscriber_user_id=None)
    assert get(invitee).json()["entities"][0]["setup_contact"] is None


def test_a_connected_company_names_its_xero_organisation(db, catalogue, subscriptions):
    """minty-web's Xero badge (2026-11-16): the organisation's name on hover, for a connected company only. A
    disconnected company keeps its organisation (2026-11-10) but is not connected, so it gets none."""
    me = make_user()
    live = company("Live", member=me)
    kept = company("Kept", status="disconnected", member=me)
    Entity.objects.filter(id__in=[live.id, kept.id]).update(xero_org_id=str(uuid.uuid4()), xero_tenant_name="Acme Ltd (HK)")
    names = {e["name"]: e["xero_org_name"] for e in get(me).json()["entities"]}
    assert names == {"Live": "Acme Ltd (HK)", "Kept": None}


def test_a_superuser_sees_every_company_and_reads_superadmin_where_not_a_member(db, catalogue, subscriptions):
    boss = make_user("boss@test.com")
    User.objects.filter(id=boss.id).update(system_role="superadmin")
    other = make_user("other@test.com")
    company("Theirs", member=other, catalogue=catalogue)
    company("Mine too", member=boss, role="accountant", catalogue=catalogue)

    roles = {e["name"]: e["role"] for e in get(boss).json()["entities"]}
    assert roles == {"Theirs": "superadmin", "Mine too": "accountant"}


def test_a_trial_badge_never_claims_a_module_that_is_off(db, catalogue, subscriptions):
    me = make_user()
    entity = company("Acme", modules=("PETTY_CASH",), catalogue=catalogue, member=me)
    subscriptions["attention"] = {str(entity.id): {"trials": {"PETTY_CASH": "2026-12-01T00:00:00+00:00",
                                                              "PAYMENT_REQUEST": "2026-11-20T00:00:00+00:00"},
                                                   "payment_failed": False}}
    entry, = get(me).json()["entities"]
    assert (entry["trial_modules"], entry["trial_module_names"]) == (["PETTY_CASH"], ["Petty Cash"])
    assert entry["trial_ends_on"] == "2026-12-01"


def test_a_trial_past_its_end_is_not_offered_before_the_hourly_pass(db, catalogue, subscriptions):
    """Known gap 2026-12-02: the list offers only what the hand-off lets in - a payer-less trial past
    ``trial_end`` is off although its switch waits for subscription-api's hourly pass."""
    me = make_user()
    entity = company("Acme", modules=("PETTY_CASH", "PAYMENT_REQUEST"), catalogue=catalogue, member=me)
    EntityModuleSubscription.objects.create(entity_id=entity.id, function_code="PETTY_CASH", phase="trial",
                                            trial_end=datetime.now(UTC) - timedelta(minutes=47))
    entry, = get(me).json()["entities"]
    assert entry["modules"] == ["PAYMENT_REQUEST"]


def test_the_trial_end_is_the_earliest_on_the_companys_own_calendar(db, catalogue, subscriptions):
    me = make_user()
    hk = company("HK", modules=("PETTY_CASH", "PAYMENT_REQUEST"), catalogue=catalogue, member=me)
    ny = company("NY", modules=("PETTY_CASH",), zone="America/New_York", catalogue=catalogue, member=me)
    late_utc = "2026-11-30T20:00:00+00:00"  # already 1 December in Hong Kong, still 30 November in New York
    subscriptions["attention"] = {
        str(hk.id): {"trials": {"PETTY_CASH": "2026-12-05T00:00:00+00:00", "PAYMENT_REQUEST": late_utc},
                     "payment_failed": False},
        str(ny.id): {"trials": {"PETTY_CASH": late_utc}, "payment_failed": False},
    }
    ends = {e["name"]: e["trial_ends_on"] for e in get(me).json()["entities"]}
    assert ends == {"HK": "2026-12-01", "NY": "2026-11-30"}


def test_a_failed_payment_flags_the_company(db, catalogue, subscriptions):
    me = make_user()
    entity = company("Acme", modules=("PETTY_CASH",), catalogue=catalogue, member=me)
    subscriptions["attention"] = {str(entity.id): {"trials": {}, "payment_failed": True}}
    assert get(me).json()["entities"][0]["payment_failed"] is True


def test_subscription_api_not_answering_leaves_the_list_without_badges(db, catalogue):
    me = make_user()  # the conftest blocks every real call to minty-subscription-api
    company("Acme", modules=("PETTY_CASH",), catalogue=catalogue, member=me)
    resp = get(me)
    assert resp.status_code == 200
    assert resp.json()["entities"][0]["payment_failed"] is False


def test_a_person_with_no_company_gets_an_empty_list(db, subscriptions):
    assert get(make_user()).json() == {"entities": [], "is_superuser": False, "notices": []}
    assert subscriptions["asked"] == []


def test_a_signed_hand_over_comes_back_as_notices(db, subscriptions):
    from django.conf import settings

    flash = URLSafeTimedSerializer(settings.SECRET_KEY, salt="hub-flash").dumps(
        [{"category": "success", "message": "You've left Acme."}])
    assert get(make_user(), flash=flash).json()["notices"] == [{"category": "success", "message": "You've left Acme."}]


def test_no_token_is_the_readable_401(db):
    resp = Client().get(URL, HTTP_ORIGIN=WEB)
    assert (resp.status_code, resp.content, resp["Access-Control-Allow-Origin"]) == (
        401, b'{"error":"unauthorized"}\n', WEB)
