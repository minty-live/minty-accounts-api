"""The one Xero account/contact sync (``xero/services/sync.py``) and ``POST /api/internal/xero/sync``.

Flask's rules (``entity/services/settings.py``'s account and contact syncs and the two mirrors),
restated against real rows; Xero stubbed at ``requests.get``. Postgres only (the sync's advisory lock).
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
import requests
from django.conf import settings
from django.test import Client
from minty_db.models import (
    AccountInfo,
    Bill,
    BillLine,
    EntityAccountXero,
    EntityBillAccountXero,
    UserToken,
    XeroContactSync,
)

from xero.services import sync
from xero.tests.test_internal_token import TENANT, make_entity, make_user

pytestmark = pytest.mark.skipif(not os.environ.get("MINTY_TEST_PG_URI"), reason="Postgres only (the sync lock)")


def acct(aid, code, name, kind="EXPENSE", **extra):
    return {"AccountID": aid, "Code": code, "Name": name, "Type": kind, "Status": "ACTIVE", **extra}


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)

    def json(self):
        return self._body


class FakeXero:
    def __init__(self):
        self.accounts: list | None = []
        self.contact_pages: list[list] = [[]]
        self.fail_contacts_page: int | None = None
        self.asked: list[tuple[str, dict]] = []
        self.made: list[str] = []
        #: GET /Contacts/{id}: the contacts Xero's list leaves out (archived, merged), by id
        self.by_id: dict[str, dict] = {}

    def post(self, url, headers=None, json=None, timeout=None, **_):
        """A contact made in Xero (matching._create_in_xero): its id is ``made-<name>``."""
        assert url.endswith("/Contacts") and headers["Xero-Tenant-Id"] == TENANT
        name = json["Contacts"][0]["Name"]
        self.made.append(name)
        return _Resp(200, {"Contacts": [{"ContactID": f"made-{name}", "Name": name}]})

    def get(self, url, headers=None, params=None, timeout=None, **_):
        assert headers["Xero-Tenant-Id"] == TENANT and timeout == sync.TIMEOUT
        self.asked.append((url.rsplit("/", 1)[-1], params))
        if url.endswith("/Accounts"):
            assert params == {"where": 'Status=="ACTIVE"'}
            return _Resp(500, {}) if self.accounts is None else _Resp(200, {"Accounts": self.accounts})
        if "/Contacts/" in url:
            guid = url.rsplit("/", 1)[-1]
            return _Resp(200, {"Contacts": [self.by_id[guid]]}) if guid in self.by_id else _Resp(404, {})
        page = params["page"]
        if page == self.fail_contacts_page:
            return _Resp(503, {})
        found = self.contact_pages[page - 1] if page <= len(self.contact_pages) else []
        return _Resp(200, {"Contacts": found})


@pytest.fixture
def xero(monkeypatch) -> FakeXero:
    fake = FakeXero()
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(requests, "post", fake.post)
    return fake


@pytest.fixture
def company(db):
    return make_entity()


def _accounts(entity):
    return {a.xero_account_id: a for a in AccountInfo.objects.filter(entity_id=entity.id)}


def _run(entity):
    return sync.sync_company(entity.id, "tok", TENANT)


# ---- accounts --------------------------------------------------------------------------------


def test_new_accounts_are_added_and_mirrored_into_both_lists(company, xero):
    xero.accounts = [acct("a-exp", "429", "General"), acct("a-fix", "710", "Equipment", "FIXED"),
                     acct("a-bank", "090", "Bank", "BANK", BankAccountNumber="123456789")]

    result = _run(company)

    assert result["accounts"] == {"added": 3, "linked": 0, "activated": 0, "refreshed": 0, "archived": 0, "deleted": 0}
    rows = _accounts(company)
    assert (rows["a-bank"].bank_account_number, rows["a-bank"].status) == ("123456789", "ACTIVE")
    assert set(EntityAccountXero.objects.filter(account__entity_id=company.id)
               .values_list("xero_account_id", flat=True)) == {"a-exp"}  # Petty Cash's types only
    assert set(EntityBillAccountXero.objects.filter(entity_id=company.id)
               .values_list("xero_account_id", flat=True)) == {"a-exp", "a-fix"}


def test_an_account_xero_no_longer_has_active_is_deleted_with_its_rows(company, xero):
    xero.accounts = [acct("a-1", "429", "General"), acct("a-2", "430", "Travel")]
    _run(company)
    xero.accounts = [acct("a-1", "429", "General")]

    result = _run(company)

    assert result["accounts"]["deleted"] == 1
    assert set(_accounts(company)) == {"a-1"}
    assert not EntityAccountXero.objects.filter(xero_account_id="a-2").exists()
    assert not EntityBillAccountXero.objects.filter(entity_id=company.id, xero_account_id="a-2").exists()


def test_a_stale_archived_row_always_goes_and_comes_back_if_xero_has_it_active(company, xero):
    AccountInfo.objects.create(entity_id=company.id, xero_account_id="a-1", xero_code="429", name="Old",
                               type="EXPENSE", status="ARCHIVED")
    xero.accounts = [acct("a-1", "429", "General")]
    _run(company)
    assert _accounts(company)["a-1"].status == "ACTIVE"


def test_renamed_or_recoded_accounts_are_refreshed_but_not_an_excluded_type(company, xero):
    xero.accounts = [acct("a-1", "429", "General"), acct("a-bank", "090", "Bank", "BANK")]
    _run(company)
    xero.accounts = [acct("a-1", "431", "General Costs"), acct("a-bank", "091", "Main Bank", "BANK")]

    result = _run(company)

    rows = _accounts(company)
    assert (rows["a-1"].xero_code, rows["a-1"].name) == ("431", "General Costs")
    assert (rows["a-bank"].xero_code, rows["a-bank"].name) == ("090", "Bank")  # Flask: BANK isn't refreshed
    assert result["accounts"]["refreshed"] == 1
    assert EntityBillAccountXero.objects.get(entity_id=company.id, xero_account_id="a-1").account_code == "431"


def test_a_rename_in_xero_relabels_every_bill_published_ones_too(company, xero):
    """The user's rule (2026-11-24): a bill line on a renamed or recoded account shows it, published or
    not; the header code follows; a renamed supplier's bills show its new name; nothing is sent."""
    xero.accounts = [acct("a-1", "429", "General")]
    XeroContactSync.objects.create(entity_id=company.id, xero_contact_id="c-1", name="Old Name")
    _run(company)
    row = _accounts(company)["a-1"]
    contact = XeroContactSync.objects.get(entity_id=company.id, xero_contact_id="c-1")
    bill = Bill.objects.create(entity_id=company.id, reference="B-1", published="published",
                               xero_account_code="429", contact_id=contact.id, contact_name="Old Name")
    line = BillLine.objects.create(bill=bill, account_id=row.id, account_code="429", account_name="General")
    xero.accounts = [acct("a-1", "431", "General Costs")]
    xero.contact_pages = [[{"ContactID": "c-1", "Name": "New Name"}]]

    _run(company)

    line.refresh_from_db()
    bill.refresh_from_db()
    assert (line.account_code, line.account_name, bill.xero_account_code) == ("431", "General Costs", "431")
    assert bill.contact_name == "New Name"


def test_an_inactive_row_is_re_activated_and_the_petty_cash_tick_is_kept(company, xero):
    xero.accounts = [acct("a-1", "429", "General")]
    _run(company)
    AccountInfo.objects.filter(xero_account_id="a-1").update(status="INACTIVE")
    EntityAccountXero.objects.filter(xero_account_id="a-1").update(is_active=False)

    assert _run(company)["accounts"]["activated"] == 1
    assert _accounts(company)["a-1"].status == "ACTIVE"
    assert EntityAccountXero.objects.get(xero_account_id="a-1").is_active is False  # the person's tick


def test_an_account_archived_in_minty_while_xero_was_off_comes_back_with_its_rows(company, xero):
    """The user, 2026-11-27: a connected company's chart is Xero's, so an account the company archived
    while disconnected (Minty's mark: record_status archived, Xero's status still ACTIVE) comes back
    at the sync while Xero has it - in the pickers again."""
    xero.accounts = [acct("a-1", "429", "General")]
    _run(company)
    AccountInfo.objects.filter(xero_account_id="a-1").update(record_status="archived")
    EntityAccountXero.objects.filter(xero_account_id="a-1").update(is_active=False)
    EntityBillAccountXero.objects.filter(entity_id=company.id, xero_account_id="a-1").update(is_active=False)

    assert _run(company)["accounts"]["activated"] == 1
    assert _accounts(company)["a-1"].record_status == "active"
    assert EntityAccountXero.objects.get(xero_account_id="a-1").is_active is True
    assert EntityBillAccountXero.objects.get(entity_id=company.id, xero_account_id="a-1").is_active is True


def test_a_contact_archived_in_minty_comes_back_while_xero_has_it_a_merged_one_never(company, xero):
    kee = XeroContactSync.objects.create(entity_id=company.id, xero_contact_id="c-kee", xero_org_id=TENANT,
                                         name="Kee Wah", record_status="archived")
    keep = XeroContactSync.objects.create(entity_id=company.id, xero_contact_id="c-sam", xero_org_id=TENANT,
                                          name="Sam's Fish")
    old = XeroContactSync.objects.create(entity_id=company.id, xero_contact_id="c-old", xero_org_id=TENANT,
                                         name="Sams Fish", record_status="archived", merged_into_id=keep.id)
    xero.contact_pages = [[{"ContactID": "c-kee", "Name": "Kee Wah"}, {"ContactID": "c-sam", "Name": "Sam's Fish"},
                           {"ContactID": "c-old", "Name": "Sams Fish"}]]
    _run(company)
    assert XeroContactSync.objects.get(id=kee.id).record_status == "active"
    assert XeroContactSync.objects.get(id=old.id).record_status == "archived", "the record of its merge"


@pytest.mark.parametrize("answer", [None, []])
def test_a_failed_or_empty_account_fetch_changes_nothing(company, xero, answer):
    AccountInfo.objects.create(entity_id=company.id, xero_account_id="a-1", xero_code="429", name="General",
                               type="EXPENSE", status="ACTIVE")
    xero.accounts = answer
    assert _run(company)["accounts"] is None
    assert set(_accounts(company)) == {"a-1"}


# ---- contacts --------------------------------------------------------------------------------


def test_contacts_are_added_and_renamed_never_removed(company, xero):
    XeroContactSync.objects.create(entity_id=company.id, xero_contact_id="c-1", name="Old Name")
    XeroContactSync.objects.create(entity_id=company.id, xero_contact_id="c-gone", name="Archived In Xero")
    xero.contact_pages = [[{"ContactID": "c-1", "Name": "New Name"}, {"ContactID": "c-2", "Name": "ABC Supplies"}]]

    assert _run(company)["contacts"] == {"added": 1, "linked": 0, "renamed": 1, "restored": 0,
                                               "followed_merges": 0}
    names = dict(XeroContactSync.objects.filter(entity_id=company.id).values_list("xero_contact_id", "name"))
    assert names == {"c-1": "New Name", "c-2": "ABC Supplies", "c-gone": "Archived In Xero"}
    assert XeroContactSync.objects.get(xero_contact_id="c-2").xero_org_id == TENANT


def test_contacts_come_page_by_page_and_a_failed_page_changes_nothing(company, xero, monkeypatch):
    monkeypatch.setattr(sync, "CONTACTS_PAGE", 2)
    xero.contact_pages = [[{"ContactID": "c-1", "Name": "A"}, {"ContactID": "c-2", "Name": "B"}],
                          [{"ContactID": "c-3", "Name": "C"}]]
    xero.fail_contacts_page = 2
    assert _run(company)["contacts"] is None
    assert not XeroContactSync.objects.filter(entity_id=company.id).exists()

    xero.fail_contacts_page = None
    assert _run(company)["contacts"]["added"] == 3
    assert [p["page"] for name, p in xero.asked if name == "Contacts"][-2:] == [1, 2]


# ---- the route -------------------------------------------------------------------------------


def _assertion(entity_id, scope="xero-sync", minutes=1):
    return jwt.encode({"entity_id": str(entity_id), "scope": scope,
                       "exp": datetime.now(UTC) + timedelta(minutes=minutes)}, settings.SECRET_KEY, algorithm="HS256")


def _post(entity_id, **kw):
    return Client().post("/api/internal/xero/sync", HTTP_AUTHORIZATION="Bearer " + _assertion(entity_id, **kw))


def test_the_route_syncs_the_assertions_company(db, xero):
    owner = make_user()
    entity = make_entity(connected_by=owner)
    UserToken.objects.create(id=uuid.uuid4(), user_id=owner.id, access_token="tok", refresh_token="r",
                             access_token_expires_in=1800, access_token_obtained_at=datetime.now(UTC))
    xero.accounts = [acct("a-1", "429", "General")]

    resp = _post(entity.id)

    assert resp.status_code == 200
    assert resp.json() == {"accounts": {"added": 1, "linked": 0, "activated": 0, "refreshed": 0, "archived": 0, "deleted": 0},
                           "contacts": {"added": 0, "linked": 0, "renamed": 0, "restored": 0,
                                        "followed_merges": 0}}


def test_a_settings_read_runs_at_most_once_every_two_minutes(db, xero):
    """Opening Settings reads Xero at most once every 2 minutes per company (owner's decisions doc
    C2, 2026-11-19): ``{"throttle": true}`` skips a read when the company's contacts were read under
    2 minutes ago. A call without it (onboarding's saves, Payment Requests) always reads."""
    import json

    from django.utils import timezone
    from minty_db.models import XeroContact

    owner = make_user()
    entity = make_entity(connected_by=owner)
    UserToken.objects.create(id=uuid.uuid4(), user_id=owner.id, access_token="tok", refresh_token="r",
                             access_token_expires_in=1800, access_token_obtained_at=datetime.now(UTC))
    xero.contact_pages = [[{"ContactID": "c-1", "Name": "ABC Supplies"}]]

    def settings_read():
        return Client().post("/api/internal/xero/sync", data=json.dumps({"throttle": True}),
                             content_type="application/json", HTTP_AUTHORIZATION="Bearer " + _assertion(entity.id))

    first = settings_read()
    assert first.status_code == 200 and first.json()["contacts"] is not None
    asked = len(xero.asked)
    again = settings_read()
    assert (again.status_code, again.json()) == (200, {"accounts": None, "contacts": None, "skipped": True})
    assert len(xero.asked) == asked, "Xero not asked again within 2 minutes"
    assert _post(entity.id).json()["contacts"] is not None, "an unthrottled call always reads"

    XeroContact.objects.filter(entity_id=entity.id).update(synced_at=timezone.now() - timedelta(minutes=3))
    later = settings_read()
    assert later.json()["contacts"] is not None and len(xero.asked) > asked


def test_the_route_refuses_a_token_for_another_route_and_a_company_with_no_connection(db, xero):
    entity = make_entity()
    assert _post(entity.id, scope="xero-access-token").status_code == 401
    resp = _post(entity.id)
    assert (resp.status_code, resp.json()) == (409, {"error": "Xero needs to be connected again.", "reconnect": True})
    assert xero.asked == []


def test_a_company_with_no_connection_is_one_info_line_not_a_django_conflict_warning(db, xero, caplog):
    """Production, 2026-12-03: a disconnected company (a designed state) answered 409 plus Django's
    ``WARNING Conflict:`` on every Payment Request contact load."""
    with caplog.at_level("INFO"):
        assert _post(make_entity().id).status_code == 409
    assert [r for r in caplog.records if r.name == "django.request"] == []
    assert any("no usable Xero token" in r.getMessage() and r.levelname == "INFO" for r in caplog.records)


# ---- the Xero copies and the links (Xero optional, EXPAND, 2026-11-10) -------------------------


def _copies(entity):
    from minty_db.models import XeroAccount

    return {m.xero_guid: m for m in XeroAccount.objects.filter(entity_id=entity.id, xero_org_id=TENANT)}


def test_each_account_gets_its_xero_copy_and_is_linked_to_it(company, xero):
    xero.accounts = [acct("a-exp", "429", "General", Class="EXPENSE"),
                     acct("a-bank", "Business Bank Account", "Business Bank Account", "BANK")]

    _run(company)

    copies, rows = _copies(company), _accounts(company)
    assert set(copies) == {"a-exp", "a-bank"}
    exp = copies["a-exp"]
    assert (exp.code, exp.name, exp.xero_type, exp.xero_class, exp.status) == ("429", "General", "EXPENSE", "EXPENSE",
                                                                                  "ACTIVE")
    assert copies["a-bank"].code is None, "a bank account's name in the code field is not a code"
    assert rows["a-exp"].xero_account_link_id == exp.id
    assert rows["a-bank"].xero_account_link_id == copies["a-bank"].id


def test_a_code_longer_than_ten_is_no_code_for_any_account_type(company, xero):
    """18 Nov 2026: a Xero organisation's CURRENT accounts carried their names as codes ("Amount due
    from LEE Min Ho"); account_info.code holds 10, so the row was refused and the connect failed.
    minty-db v0.17 reads any code over 10 as no code; the copy reads it the same way, and xero_code
    keeps Xero's value (what publishing sends)."""
    long = "Amount due from LEE Min Ho"
    xero.accounts = [acct("a-due", long, long, "CURRENT", Class="ASSET"), acct("a-ten", "ABCDEFGHIJ", "Ten")]

    result = _run(company)

    assert result["accounts"]["added"] == 2
    rows, copies = _accounts(company), _copies(company)
    assert (rows["a-due"].code, rows["a-due"].xero_code) == (None, long)
    assert copies["a-due"].code is None, "a name in the code field is not a code, whatever the type"
    assert (rows["a-ten"].code, copies["a-ten"].code) == ("ABCDEFGHIJ", "ABCDEFGHIJ")


def test_a_recode_follows_and_an_account_xero_dropped_is_marked_deleted_in_the_copy(company, xero):
    xero.accounts = [acct("a-1", "429", "General"), acct("a-2", "430", "Travel")]
    _run(company)
    first = _copies(company)
    xero.accounts = [acct("a-1", "469", "Rent")]

    _run(company)

    copies = _copies(company)
    assert copies["a-1"].id == first["a-1"].id, "the same copy, upserted by Xero id"
    assert (copies["a-1"].code, copies["a-1"].name, copies["a-1"].status) == ("469", "Rent", "ACTIVE")
    assert copies["a-2"].status == "DELETED", "kept, as the sync marks what Xero no longer sends"


def test_each_contact_gets_its_copy_and_a_minty_supplier_stays_in_minty(company, xero):
    from minty_db.models import XeroContact

    XeroContactSync.objects.create(entity_id=company.id, name="Kept In Minty", source="user")
    xero.contact_pages = [[{"ContactID": "c-1", "Name": "ABC Supplies"}]]
    _run(company)
    xero.contact_pages = [[{"ContactID": "c-1", "Name": "ABC Supplies Ltd"}]]
    _run(company)

    copy = XeroContact.objects.get(entity_id=company.id, xero_guid="c-1")
    assert (copy.name, copy.xero_org_id) == ("ABC Supplies Ltd", TENANT)
    assert XeroContactSync.objects.get(xero_contact_id="c-1").xero_contact_link_id == copy.id
    # the sync only reads (owner's decisions doc C2, 2026-11-19): made in Minty, it reaches Xero at
    # its first publish, never here
    minty = XeroContactSync.objects.get(entity_id=company.id, name="Kept In Minty")
    assert (minty.xero_contact_id, minty.xero_contact_link_id) == (None, None)
    assert xero.made == []


def test_a_disconnect_keeps_every_account_and_the_copies(company, xero):
    """Xero's accounts and the company's own stay (a disconnect keeps the organisation, 2026-11-10)."""
    from xero.services.disconnect import disconnect_entity_from_xero

    xero.accounts = [acct("a-1", "429", "General")]
    _run(company)
    own = AccountInfo.objects.create(entity_id=company.id, name="Petty Cash", type="BANK", code="090",
                                     xero_code="090", account_type="bank", status="ACTIVE", source="user")

    disconnect_entity_from_xero(company.id)

    kept = set(AccountInfo.objects.filter(entity_id=company.id).values_list("xero_account_id", "id"))
    assert {x for x, _ in kept} == {"a-1", None} and own.id in {i for _, i in kept}
    assert set(_copies(company)) == {"a-1"}, "the Xero copies stay, keyed by the organisation"


# ---- nothing used, and nothing Minty made, is deleted (2026-11-11, Settings Phase 2) ----------------


def test_a_used_account_xero_dropped_is_archived_not_deleted(company, xero):
    from minty_db.models import EntityPettycashSettings

    xero.accounts = [acct("a-1", "429", "General"), acct("a-2", "430", "Travel")]
    _run(company)
    travel = _accounts(company)["a-2"]
    EntityPettycashSettings.objects.create(entity_id=company.id, discrepancy_account_id=travel.id)
    xero.accounts = [acct("a-1", "429", "General")]

    result = _run(company)

    assert (result["accounts"]["archived"], result["accounts"]["deleted"]) == (1, 0)
    travel.refresh_from_db()
    assert travel.status == "ARCHIVED"
    assert EntityPettycashSettings.objects.get(entity_id=company.id).discrepancy_account_id == travel.id

    xero.accounts = [acct("a-1", "429", "General"), acct("a-2", "430", "Travel")]
    _run(company)
    travel.refresh_from_db()
    assert travel.status == "ACTIVE", "Xero has it again: the same row comes back"


# ---- a replaced account takes its settings with it (2026-11-13) ------------------------------------


def _petty_settings(company, row):
    from minty_db.models import EntityPettycashSettings

    return EntityPettycashSettings.objects.create(entity_id=company.id, pettycash_account_id=row.id,
                                                  discrepancy_bank_account_id=row.id)


def test_an_account_xero_replaced_under_the_same_code_takes_over_its_settings(company, xero):
    """A Bank 1 archived in Xero and made again (a new AccountID, the same code) left Petty Cash
    on the archived row, and every publish into it failed (2026-11-12, "Testing on 12 Nov 2026")."""
    xero.accounts = [acct("old-bank", "1011", "Bank 1", "BANK"), acct("bank-2", "1012", "Bank 2", "BANK")]
    _run(company)
    old = _accounts(company)["old-bank"]
    _petty_settings(company, old)
    xero.accounts = [acct("new-bank", "1011", "Bank 1", "BANK"), acct("bank-2", "1012", "Bank 2", "BANK")]

    _run(company)

    old.refresh_from_db()
    new = _accounts(company)["new-bank"]
    assert old.status == "ARCHIVED" and old.merged_into_id is None
    from minty_db.models import EntityPettycashSettings

    saved = EntityPettycashSettings.objects.get(entity_id=company.id)
    assert (saved.pettycash_account_id, saved.discrepancy_bank_account_id) == (new.id, new.id)


def test_a_setting_left_on_an_earlier_replaced_account_is_moved_by_the_next_sync(company, xero):
    """The company already caught: archived by a sync before this rule, its replacement already stored."""
    xero.accounts = [acct("new-bank", "1011", "Bank 1", "BANK")]
    _run(company)
    old = AccountInfo.objects.create(entity_id=company.id, xero_account_id="old-bank", xero_code="1011",
                                     name="Bank 1", type="BANK", status="ARCHIVED")
    _petty_settings(company, old)

    _run(company)

    from minty_db.models import EntityPettycashSettings

    assert EntityPettycashSettings.objects.get(entity_id=company.id).pettycash_account_id == \
        _accounts(company)["new-bank"].id


@pytest.mark.parametrize("arrivals", [
    [acct("new-a", "1011", "Bank 1", "BANK"), acct("new-b", "1011", "Bank 1b", "BANK")],  # two to choose from
    [acct("new-exp", "1011", "Bank 1", "EXPENSE")],  # the same code, another type
    [acct("new-blank", "", "Bank 1", "BANK")],  # no code to know it by
], ids=["two-candidates", "another-type", "no-code"])
def test_a_setting_stays_on_the_archived_account_when_its_replacement_is_not_certain(company, xero, arrivals):
    xero.accounts = [acct("old-bank", "1011" if arrivals[0]["Code"] else "", "Bank 1", "BANK")]
    _run(company)
    old = _accounts(company)["old-bank"]
    _petty_settings(company, old)
    xero.accounts = arrivals

    _run(company)

    from minty_db.models import EntityPettycashSettings

    assert EntityPettycashSettings.objects.get(entity_id=company.id).pettycash_account_id == old.id


def test_a_minty_account_and_a_hand_added_bill_code_are_never_touched(company, xero):
    own = AccountInfo.objects.create(entity_id=company.id, name="Rent", code="420", xero_code="420",
                                     account_type="expense", type="EXPENSE", status="ACTIVE", source="user")
    EntityBillAccountXero.objects.create(entity_id=company.id, account_code="420", account_name="Rent",
                                         account_type="EXPENSE", xero_account_id="", is_active=True)
    xero.accounts = [acct("a-1", "429", "General")]

    _run(company)

    own.refresh_from_db()
    assert (own.status, own.xero_account_id) == ("ACTIVE", None)
    assert EntityBillAccountXero.objects.filter(entity_id=company.id, account_code="420").exists()


def test_the_connect_sync_keeps_a_minty_supplier_and_sends_nothing_to_xero(company, xero):
    from xero.services.connect import background_sync

    XeroContactSync.objects.create(entity_id=company.id, name="Kept In Minty", source="user")
    XeroContactSync.objects.create(entity_id=company.id, xero_contact_id="c-old", name="Gone From Xero")
    xero.contact_pages = [[{"ContactID": "c-1", "Name": "ABC Supplies"}]]
    xero.accounts = [acct("a-1", "429", "General")]

    background_sync(company.id, "tok", TENANT)

    names = set(XeroContactSync.objects.filter(entity_id=company.id).values_list("name", flat=True))
    assert names == {"Kept In Minty", "ABC Supplies"}, "an unused Xero contact Xero dropped still goes"
    assert XeroContactSync.objects.get(entity_id=company.id, name="Kept In Minty").xero_contact_id is None
    assert xero.made == []  # connecting creates nothing in Xero (C2)


def test_the_connect_sync_never_deletes_a_merged_away_contact(company, xero):
    """A merged-away row is the record of its merge (minty_merge, contact_change_log), never deleted
    (2026-11-27: the connect sync deleted it - nothing uses it, and Xero no longer lists it)."""
    from minty_db.models import ContactChangeLog

    from xero.services.connect import background_sync

    kept = XeroContactSync.objects.create(entity_id=company.id, xero_contact_id="c-1", name="ABC Supplies")
    merged = XeroContactSync.objects.create(entity_id=company.id, xero_contact_id="c-old", name="ABC Supplies Ltd",
                                            record_status="archived", merged_into_id=kept.id)
    ContactChangeLog.objects.create(entity_id=company.id, contact_id=merged.id, batch_id=uuid.uuid4(), kind="merged",
                                    before_name=merged.name, after_name=kept.name, merged_into_id=kept.id)
    XeroContactSync.objects.create(entity_id=company.id, xero_contact_id="c-gone", name="Gone From Xero")
    xero.contact_pages = [[{"ContactID": "c-1", "Name": "ABC Supplies"}]]
    xero.accounts = [acct("a-1", "429", "General")]

    background_sync(company.id, "tok", TENANT)

    assert XeroContactSync.objects.filter(id=merged.id).exists()
    assert ContactChangeLog.objects.filter(contact_id=merged.id).exists(), "its merge history stays"
    assert not XeroContactSync.objects.filter(entity_id=company.id, name="Gone From Xero").exists()


def test_a_xero_contact_of_a_minty_contacts_name_links_to_it_never_a_second_row(company, xero):
    """No duplicates (owner, 2026-11-12): case and inner spaces don't count."""
    own = XeroContactSync.objects.create(entity_id=company.id, name="Kee  Wah", source="user")
    xero.contact_pages = [[{"ContactID": "c-kee", "Name": "KEE WAH"}]]

    _run(company)

    assert XeroContactSync.objects.filter(entity_id=company.id).count() == 1
    own.refresh_from_db()
    assert (own.xero_contact_id, own.xero_org_id) == ("c-kee", TENANT)
    assert own.name == "KEE WAH", "Xero's name at the link (the user, 2026-11-27)"


def test_a_contact_linked_by_name_relabels_its_bills_at_once(company, xero):
    from minty_db.models import Bill

    own = XeroContactSync.objects.create(entity_id=company.id, name="7 Eleven", source="user")
    bill = Bill.objects.create(entity_id=company.id, reference="B-7", contact_id=own.id, contact_name="7 Eleven")
    xero.contact_pages = [[{"ContactID": "c-7", "Name": "7-Eleven"}]]

    _run(company)

    assert XeroContactSync.objects.get(id=own.id).name == "7-Eleven"
    assert Bill.objects.get(id=bill.id).contact_name == "7-Eleven"
    assert xero.made == []


def test_a_xero_contact_of_a_minty_contacts_name_typed_another_way_links_to_it(company, xero):
    """The user, 2026-11-23: punctuation doesn't count either ("7 Eleven" is "7-Eleven"); a name with
    no letters or digits matches nothing."""
    own = XeroContactSync.objects.create(entity_id=company.id, name="7 Eleven", source="user")
    dash = XeroContactSync.objects.create(entity_id=company.id, name="-", source="user")
    xero.contact_pages = [[{"ContactID": "c-7", "Name": "7-ELEVEN"}, {"ContactID": "c-dot", "Name": "."}]]

    _run(company)

    own.refresh_from_db()
    dash.refresh_from_db()
    assert (own.xero_contact_id, dash.xero_contact_id) == ("c-7", None)
    assert XeroContactSync.objects.filter(entity_id=company.id).count() == 3


def test_a_xero_account_of_a_minty_accounts_code_and_type_links_to_it(company, xero):
    own = AccountInfo.objects.create(entity_id=company.id, name="Rent", code="469", xero_code="469",
                                     account_type="expense", type="EXPENSE", status="ACTIVE", source="user")
    xero.accounts = [acct("a-469", "469", "Rent HK"), acct("a-469s", "469", "Rent income", kind="SALES")]

    _run(company)

    own.refresh_from_db()
    assert own.xero_account_id == "a-469"
    assert AccountInfo.objects.filter(entity_id=company.id, xero_code="469").count() == 2  # the sales one is new


# ---- Minty Code + Xero Code, and every overwrite logged (the user, 2026-11-24) -------------------------


def test_a_rename_or_recode_in_xero_is_logged_and_minty_keeps_its_own_code(company, xero):
    """Xero's code and name overwrite the account's Xero code and name, logged in account_change_log
    (``overwritten``, by the sync); its Minty code (``code``) stays as it was."""
    from minty_db.models import AccountChangeLog

    xero.accounts = [acct("a-1", "429", "General")]
    _run(company)
    AccountInfo.objects.filter(entity_id=company.id, xero_account_id="a-1").update(code="6100")
    xero.accounts = [acct("a-1", "431", "General Costs")]

    _run(company)

    row = _accounts(company)["a-1"]
    assert (row.code, row.xero_code, row.name) == ("6100", "431", "General Costs")
    log = AccountChangeLog.objects.get(account_id=row.id)
    assert (log.kind, log.before_code, log.before_name, log.after_code, log.after_name) == (
        "overwritten", "429", "General", "431", "General Costs")
    assert (log.changed_by, log.xero_org_id, log.xero_guid) == (None, TENANT, "a-1")

    _run(company)
    assert AccountChangeLog.objects.filter(account_id=row.id).count() == 1, "nothing changed, nothing logged"


def test_a_long_name_from_xero_is_cut_to_what_minty_holds(company, xero):
    xero.accounts = [acct("a-1", "429", "General")]
    _run(company)
    xero.accounts = [acct("a-1", "429", "Office " * 20)]

    _run(company)

    assert _accounts(company)["a-1"].name == ("Office " * 20)[:80]


def test_a_minty_account_xero_takes_over_by_code_and_type_is_logged_linked(company, xero):
    from minty_db.models import AccountChangeLog

    own = AccountInfo.objects.create(entity_id=company.id, name="Rent", code="6200", xero_code="469",
                                     account_type="expense", type="EXPENSE", status="ACTIVE", source="user")
    xero.accounts = [acct("a-469", "469", "Rent HK")]

    _run(company)

    own.refresh_from_db()
    assert (own.xero_account_id, own.code, own.xero_code) == ("a-469", "6200", "469")
    assert list(AccountChangeLog.objects.filter(account_id=own.id).values_list("kind", flat=True)) == ["linked"]


# ---- Minty follows a merge done in Xero at the next sync (the user, 2026-11-25) -----------------------


def test_a_contact_xero_merged_is_followed_at_the_next_sync(company, xero):
    """Xero's list leaves out archived contacts; a linked one missing from it is asked for by id, and
    one Xero merged follows Xero's kept contact - relinked, or merged into the Minty contact that has
    it. One archived with no merge is left for publish to ask about (C4)."""
    from minty_db.models import MintyMerge, Report, ReportExpense

    kept = XeroContactSync.objects.create(entity_id=company.id, name="Kee Wah", xero_contact_id="c-kept",
                                          xero_org_id=TENANT)
    merged = XeroContactSync.objects.create(entity_id=company.id, name="Kee Wah Bakery", xero_contact_id="c-gone",
                                            xero_org_id=TENANT)
    moved = XeroContactSync.objects.create(entity_id=company.id, name="ABC", xero_contact_id="c-abc-old",
                                           xero_org_id=TENANT)
    archived = XeroContactSync.objects.create(entity_id=company.id, name="Old Co", xero_contact_id="c-old",
                                              xero_org_id=TENANT)
    report = Report.objects.create(entity_id=company.id, transaction_date="2026-11-25")
    ReportExpense.objects.create(report_id=report.id, contact_id=merged.id, amount=1)
    xero.accounts = [acct("a-1", "429", "General")]
    xero.contact_pages = [[{"ContactID": "c-kept", "Name": "Kee Wah"}, {"ContactID": "c-abc", "Name": "ABC"}]]
    xero.by_id = {
        "c-gone": {"ContactID": "c-gone", "ContactStatus": "ARCHIVED", "MergedToContactID": "c-kept"},
        "c-abc-old": {"ContactID": "c-abc-old", "ContactStatus": "ARCHIVED", "MergedToContactID": "c-abc"},
        "c-old": {"ContactID": "c-old", "ContactStatus": "ARCHIVED"},
    }

    result = _run(company)

    assert result["contacts"]["followed_merges"] == 2
    merged.refresh_from_db()
    assert (merged.record_status, merged.merged_into_id) == ("archived", kept.id)
    assert ReportExpense.objects.get(report_id=report.id).contact_id == kept.id
    assert MintyMerge.objects.get(merged_id=merged.id).reason == "merged_in_xero"
    moved.refresh_from_db()
    assert (moved.xero_contact_id, moved.merged_into_id) == ("c-abc", None), "relinked, nothing to merge"
    archived.refresh_from_db()
    assert (archived.xero_contact_id, archived.record_status) == ("c-old", "active")
    assert sorted(a for a, _ in xero.asked if a.startswith("c-")) == ["c-abc-old", "c-gone", "c-old"]


def test_following_xero_merges_asks_at_most_so_many_contacts_a_run(company, xero, monkeypatch):
    monkeypatch.setattr(sync, "FOLLOW_MERGES_PER_RUN", 2)
    for i in range(4):
        XeroContactSync.objects.create(entity_id=company.id, name=f"Gone {i}", xero_contact_id=f"c-{i}",
                                       xero_org_id=TENANT)
    xero.accounts = [acct("a-1", "429", "General")]
    xero.contact_pages = [[]]

    _run(company)

    assert len([a for a, _ in xero.asked if a.startswith("c-")]) == 2


def test_every_account_on_one_xero_account_follows_it(company, xero):
    """The owner, 2026-12-09: several Minty accounts may share one Xero account. The sync refreshes
    each of them (Xero's name and code), adds no row beside them, and when Xero drops the account each
    goes as one would alone - the company's own archived, an unused Xero-made one deleted."""
    xero.accounts = [acct("a-1", "429", "General")]
    _run(company)
    own = AccountInfo.objects.create(entity_id=company.id, code="6100", xero_code="429", name="General",
                                     type="EXPENSE", xero_account_id="a-1", status="ACTIVE", source="user")
    xero.accounts = [acct("a-1", "431", "General Costs")]

    result = _run(company)

    rows = AccountInfo.objects.filter(entity_id=company.id, xero_account_id="a-1")
    assert rows.count() == 2, "no row added beside them"
    assert set(rows.values_list("name", "xero_code")) == {("General Costs", "431")}
    assert AccountInfo.objects.get(id=own.id).code == "6100", "its Minty code stays"
    assert result["accounts"]["refreshed"] == 2

    xero.accounts = [acct("a-2", "500", "Other")]
    _run(company)
    own.refresh_from_db()
    assert own.status == "ARCHIVED"
    assert not AccountInfo.objects.filter(entity_id=company.id, xero_account_id="a-1").exclude(id=own.id).exists()


def test_a_replaced_account_two_rows_share_hands_its_settings_to_the_oldest(company, xero):
    """The owner, 2026-12-09: two rows may share the replacing Xero account - the oldest takes over."""
    from minty_db.models import EntityPettycashSettings

    xero.accounts = [acct("old-exp", "429", "General")]
    _run(company)
    old = _accounts(company)["old-exp"]
    EntityPettycashSettings.objects.create(entity_id=company.id, discrepancy_account_id=old.id)
    first = AccountInfo.objects.create(entity_id=company.id, code="6100", xero_code="429", name="General",
                                       type="EXPENSE", xero_account_id="new-exp", status="ACTIVE", source="user",
                                       created_at=datetime.now(UTC) - timedelta(days=2))
    AccountInfo.objects.create(entity_id=company.id, code="6110", xero_code="429", name="General", type="EXPENSE",
                               xero_account_id="new-exp", status="ACTIVE", source="user")
    from minty_db.models import Report, ReportExpense

    report = Report.objects.create(entity_id=company.id, transaction_date="2026-12-01")
    ReportExpense.objects.create(report_id=report.id, account_id=old.id, amount=1)  # used: archived, not deleted
    xero.accounts = [acct("new-exp", "429", "General")]

    _run(company)

    assert EntityPettycashSettings.objects.get(entity_id=company.id).discrepancy_account_id == first.id
