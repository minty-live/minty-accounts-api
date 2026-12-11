"""Matching a Minty company's accounts to Xero on connect (Settings Phase 2, 2026-11-11;
``xero/services/matching.py``, ``hub/xero_matching.py``).

The owner's rules (Minty ``docs/modernisation/xero_optional_database.md`` §4) with the user's of
2026-11-24: same code AND type is picked automatically; any other pair is the person's; EVERY account
needs its own Xero account before Finish - used or not, nothing is archived and accounts are never
merged, so two can't share one; each picked account takes Xero's link, code and name in place (its
Minty code stays), so every reference stays; the contacts step comes before Finish - each supplier
takes a Xero contact (the same name is picked for it) or stays new in Xero (C1: its first publish puts
it there), each daily-closing contact still empty takes a Xero contact. Xero faked at ``requests``;
Postgres only (the sync's lock and the schema's triggers).
"""

from __future__ import annotations

import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest
import requests
from django.db import transaction
from django.utils import timezone
from minty_db.models import (
    AccountChangeLog,
    AccountInfo,
    AccountMatchDraft,
    AccountModule,
    Bill,
    BillLine,
    ContactChangeLog,
    ContactMatchDraft,
    Entity,
    EntityBillAccountXero,
    EntityPettycashSettings,
    XeroAccount,
    XeroContactSync,
)

from hub import xero_matching
from hub.tests.test_company import call
from xero.services import matching, merge, sync

pytestmark = pytest.mark.skipif(not os.environ.get("MINTY_TEST_PG_URI"), reason="Postgres only")

ORG = "org-match"
BASE = "/api/me/company/xero/matching"


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body, self.text = status, body, str(body)

    def json(self):
        return self._body


class FakeXero:
    def __init__(self):
        self.accounts = [
            {"AccountID": "x-pc", "Code": "090", "Name": "Petty Cash", "Type": "BANK", "Status": "ACTIVE"},
            {"AccountID": "x-bank", "Code": "091", "Name": "HSBC Current", "Type": "BANK", "Status": "ACTIVE",
             "BankAccountNumber": "123-456"},
            {"AccountID": "x-rent", "Code": "469", "Name": "Rent", "Type": "EXPENSE", "Status": "ACTIVE"},
            {"AccountID": "x-wages", "Code": "477", "Name": "Wages and Salaries", "Type": "EXPENSE",
             "Status": "ACTIVE"},
            {"AccountID": "x-sales", "Code": "200", "Name": "Sales", "Type": "REVENUE", "Status": "ACTIVE"},
            {"AccountID": "x-clean", "Code": "420", "Name": "Cleaning", "Type": "OVERHEADS", "Status": "ACTIVE"},
            {"AccountID": "x-dir", "Code": "880", "Name": "Owner A Funds Introduced", "Type": "CURRLIAB",
             "Status": "ACTIVE"},
            {"AccountID": "x-casual", "Code": "478", "Name": "Casual Wages", "Type": "EXPENSE", "Status": "ACTIVE"},
            {"AccountID": "x-lic", "Code": "485", "Name": "Subscriptions", "Type": "EXPENSE", "Status": "ACTIVE"},
            {"AccountID": "x-print", "Code": "461", "Name": "Printing & Stationery", "Type": "EXPENSE",
             "Status": "ACTIVE"},
        ]
        self.contacts = [{"ContactID": "c-abc", "Name": "ABC Supplies", "ContactStatus": "ACTIVE"},
                         {"ContactID": "c-walkin", "Name": "Walk-in Customer", "ContactStatus": "ACTIVE"},
                         {"ContactID": "c-ada", "Name": "Ada Director", "ContactStatus": "ACTIVE"}]
        #: an endpoint ("/Accounts", "/Contacts") Xero answers with this status instead
        self.refuse: dict[str, int] = {}

    def get(self, url, headers=None, params=None, timeout=None, **_):
        for end, status in self.refuse.items():
            if url.endswith(end):
                return _Resp(status, {"Title": "Forbidden" if status == 403 else "Server error"})
        if url.endswith("/Accounts"):
            return _Resp(200, {"Accounts": self.accounts})
        if url.endswith("/Contacts"):
            return _Resp(200, {"Contacts": self.contacts if (params or {}).get("page", 1) == 1 else []})
        raise AssertionError(url)

    def post(self, url, headers=None, json=None, timeout=None, **_):
        raise AssertionError(f"matching wrote to Xero ({url}): connecting creates nothing there (C2)")


@pytest.fixture
def xero(monkeypatch) -> FakeXero:
    fake = FakeXero()
    monkeypatch.setattr(requests, "get", fake.get)
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(xero_matching, "resolve_entity_access_token", lambda entity_id: ("tok", ORG))
    from hub import xero_oauth

    monkeypatch.setattr(xero_oauth, "start_background_sync", lambda *a, **k: None)
    return fake


def own(entity, code, name, xero_type, minty_type, **extra):
    return AccountInfo.objects.create(entity_id=entity.id, code=code, xero_code=code, name=name, type=xero_type,
                                      account_type=minty_type, status="ACTIVE", source="template", **extra)


def _olive(shop):
    """Olive & Vine keeping its books in Minty: its own chart and daily closing set (Cash Sales
    included), connecting Xero - matching begun, every account on Minty's guess."""
    entity = shop["entity"]
    Entity.objects.filter(id=entity.id).update(setup_mode="minty")
    rows = {
        "petty": own(entity, "1000", "Petty Cash", "BANK", "bank"),
        "bank": own(entity, "1001", "Bank Account", "BANK", "bank", bank_account_number="123-456"),
        "rent": own(entity, "469", "Rent", "EXPENSE", "expense"),
        "clean": own(entity, "420", "Cleaning Expense", "EXPENSE", "expense"),   # same code, other type
        "wages_ft": own(entity, "6001", "Salaries - Full Time", "EXPENSE", "expense"),
        "wages_pt": own(entity, "6002", "Salaries - Part Time", "EXPENSE", "expense"),
        "sales": own(entity, "4001", "Online Sales", "REVENUE", "revenue"),
        "unused": own(entity, "6999", "Licences", "EXPENSE", "expense"),
        "director": own(entity, "2100", "Amount Due to Director", "CURRLIAB", "current_liability"),
    }
    EntityPettycashSettings.objects.create(entity_id=entity.id, pettycash_account_id=rows["petty"].id,
                                           discrepancy_bank_account_id=rows["petty"].id,
                                           bank_account_id=rows["bank"].id, director_account_id=rows["director"].id,
                                           discrepancy_account_id=rows["wages_pt"].id,
                                           cash_sale_account_id=rows["sales"].id)
    EntityBillAccountXero.objects.create(entity_id=entity.id, account_code="6001", account_name="Salaries - Full Time",
                                         account_type="EXPENSE", xero_account_id="", is_active=True)
    entity.refresh_from_db()
    matching.begin(entity.id, "tok", ORG)
    # as the connect records it (hub/xero_oauth._record): the organisation and the person connecting
    Entity.objects.filter(id=entity.id).update(xero_org_id=ORG, xero_tenant_name="Olive Ltd", status="disconnected",
                                               connected_by_user_id=shop["admin"].id)
    entity.refresh_from_db()
    return {"entity": entity, "admin": shop["admin"], "cashier": shop["cashier"], **rows}


@pytest.fixture
def guessed(shop, xero):
    return _olive(shop)


@pytest.fixture
def minty(shop, xero):
    """As ``guessed``, with Minty's name guesses emptied (the tests below pick by hand); the
    same-code picks stay."""
    m = _olive(shop)
    rows = matching.read(m["entity"])["groups"]
    AccountMatchDraft.objects.filter(account_id__in=[r["account_id"] for g in rows for r in g["rows"]
                                                     if r["pick"] and r["pick"]["guess"]]).delete()
    return m


@pytest.mark.django_db
def test_a_matched_account_shows_its_xero_code_its_minty_code_kept(minty):
    """The user, 2026-12-10: the matching page shows the most recent code - Xero's once an account
    has one, else Minty's - while Minty's own code is never overwritten (2026-11-24)."""
    rent = minty["rent"]
    AccountInfo.objects.filter(id=rent.id).update(xero_code="4099007")
    row = _rows(matching.read(minty["entity"]))["Rent"]
    assert row["code"] == "4099007"
    assert matching.read_one(minty["entity"], rent.id)["row"]["code"] == "4099007"
    assert AccountInfo.objects.get(id=rent.id).code == "469", "Minty's code stays"
    assert _rows(matching.read(minty["entity"]))["Licences"]["code"] == "6999", "no Xero code: Minty's"


def _copy(guid):
    return XeroAccount.objects.get(xero_guid=guid, xero_org_id=ORG)


def _pick(m, row, guid):
    return call("patch", BASE, m["admin"], m["entity"].id,
                {"account_id": str(m[row].id), "xero_account_id": str(_copy(guid).id) if guid else None})


def _rows(body):
    return {r["name"]: r for g in body["groups"] for r in g["rows"]}


def _contact_copy(guid, org=ORG):
    from minty_db.models import XeroContact

    return XeroContact.objects.get(xero_guid=guid, xero_org_id=org)


def _answer(m, body):
    return call("patch", BASE + "/contacts", m["admin"], m["entity"].id, body)


def _answer_slots(m):
    """Daily closing's three contacts, each a Xero contact (one person may be two of them)."""
    for slot, guid in (("cash_sale", "c-walkin"), ("director", "c-ada"), ("discrepancy", "c-ada")):
        resp = _answer(m, {"slot": slot, "xero_contact_id": str(_contact_copy(guid).id)})
        assert resp.status_code == 200, (slot, resp.content)


# ---- begin and the page ------------------------------------------------------------------------------


def test_a_connect_picks_same_code_and_type_only_and_reads_the_page(minty):
    drafts = {d.account_id: d for d in AccountMatchDraft.objects.filter(entity_id=minty["entity"].id)}
    assert set(drafts) == {minty["rent"].id}, "469 Rent = 469 Rent; 420 Cleaning is another type"
    assert drafts[minty["rent"].id].picked_by is None

    body = call("get", BASE, minty["admin"], minty["entity"].id).json()
    rows = _rows(body)
    assert (body["matched"], body["total"], body["blocking"]) == (1, 9, 8), "every account needs a match"
    assert rows["Rent"]["pick"]["auto"] is True
    assert rows["Cleaning Expense"]["conflict"] == {"code": "420", "name": "Cleaning"}
    assert rows["Bank Account"]["suggestion"] == str(_copy("x-bank").id), "a bank by its number"
    assert rows["Online Sales"]["used"] is True, "daily closing's cash sale account"
    assert rows["Salaries - Part Time"]["used"] is True, "daily closing's discrepancy account"
    assert rows["Licences"]["used"] is False
    assert "will_archive" not in body and "will_combine" not in body
    # the accounts still to match come first (in the groups' order, then by code), then the matched ones
    # in their groups
    assert [g["key"] for g in body["groups"]] == ["unmatched", "running"]
    assert [(r["name"], r["group"]) for r in body["groups"][0]["rows"]] == [
        ("Petty Cash", "Bank"), ("Bank Account", "Bank"), ("Online Sales", "Sales"),
        ("Cleaning Expense", "Running the business"), ("Salaries - Full Time", "Running the business"),
        ("Salaries - Part Time", "Running the business"), ("Licences", "Running the business"),
        ("Amount Due to Director", "Owed to the director")]
    held = {o["name"]: o["held_by"] for o in body["options"]}
    assert held["Rent"] == "Rent" and held["Cleaning"] is None


def test_two_accounts_may_share_one_xero_account_and_finish_keeps_both(minty, xero):
    """The owner, 2026-12-09: several Minty accounts may be matched to one Xero account. They are never
    merged: each keeps its row, its Minty code and its records, and takes Xero's name and code."""
    assert _pick(minty, "wages_ft", "x-wages").status_code == 200
    resp = _pick(minty, "wages_pt", "x-wages")
    assert resp.status_code == 200, resp.content
    option = next(o for o in resp.json()["options"] if o["name"] == "Wages and Salaries")
    assert option["held_by"] == "Salaries - Full Time, Salaries - Part Time" and option["shareable"] is True
    _match_accounts(minty, skip=("wages_pt",))
    assert _pick(minty, "wages_pt", "x-wages").status_code == 200
    _answer_slots(minty)
    done = call("post", BASE + "/finish", minty["admin"], minty["entity"].id)
    assert done.status_code == 200, done.content
    both = AccountInfo.objects.filter(id__in=[minty["wages_ft"].id, minty["wages_pt"].id])
    assert sorted(both.values_list("code", "xero_code", "xero_account_id", "name", "record_status")) == [
        ("6001", "477", "x-wages", "Wages and Salaries", "active"),
        ("6002", "477", "x-wages", "Wages and Salaries", "active")]
    settings = EntityPettycashSettings.objects.get(entity_id=minty["entity"].id)
    assert settings.discrepancy_account_id == minty["wages_pt"].id, "daily closing still points at its own row"


def test_a_xero_bank_account_takes_only_one_account(minty):
    """The owner, 2026-12-09: bank is one to one - a Xero BANK account is never shared."""
    entity = minty["entity"]
    float_ = own(entity, "1002", "Cash Float", "BANK", "bank")
    assert _pick(minty, "bank", "x-bank").status_code == 200
    resp = call("patch", BASE, minty["admin"], entity.id,
                {"account_id": str(float_.id), "xero_account_id": str(_copy("x-bank").id)})
    assert (resp.status_code, resp.json()["error"]) == (409, matching.BANK_TAKEN.format(other="Bank Account"))
    assert not AccountMatchDraft.objects.filter(account_id=float_.id).exists()
    option = next(o for o in call("get", BASE, minty["admin"], entity.id).json()["options"]
                  if o["name"] == "HSBC Current")
    assert (option["held_by"], option["shareable"]) == ("Bank Account", False)
    assert _pick(minty, "bank", "x-bank").status_code == 200, "its own pick again is no clash"


def test_a_cashier_can_read_but_not_pick(minty):
    assert call("get", BASE, minty["cashier"], minty["entity"].id).status_code in (200, 403)
    assert _pick({**minty, "admin": minty["cashier"]}, "bank", "x-bank").status_code == 403


def test_every_matching_method_is_one_a_browser_may_send(minty):
    """The page runs in minty-web: a method the hub's CORS answer leaves out is never sent (the pick
    was a PUT, and the browser refused it before it reached here)."""
    from hub.transport import METHODS

    for method in ("GET", "PATCH", "POST"):
        assert method in METHODS


def test_a_pick_must_fit(minty):
    resp = _pick(minty, "bank", "x-rent")
    assert (resp.status_code, resp.json()["error"]) == (400, matching.WRONG_KIND)
    assert _pick(minty, "bank", "x-bank").status_code == 200
    assert _pick(minty, "bank", None).status_code == 200
    assert not AccountMatchDraft.objects.filter(account_id=minty["bank"].id).exists()


# ---- Minty's guesses (the user, 2026-11-25: every dropdown starts filled, the person may change it) ----


@pytest.mark.parametrize("minty_name, xero_name, at_least", [
    ("Telephone and Internet", "Telephone and internet", 1.0),
    ("Wages and Salaries", "Salaries - full time", 0.5),
    ("Delivery and Transportation Expense", "Delivery expense", 1.0),
    ("Marketing & Advertising", "Marketing Expense", 1.0),
    ("Repairs and Maintenance", "Repair and fixation", 1.0),
    ("Rent", "Rental expense", 1.0),
])
def test_names_are_scored_by_their_words_and_synonyms(minty_name, xero_name, at_least):
    assert matching.name_score(minty_name, xero_name) >= at_least


def test_a_name_never_scores_on_filler_words_alone():
    assert matching.name_score("Other Expense", "Professional expense - Others") < matching.name_score(
        "Professional Expense", "Professional expense - Others")
    assert matching.name_score("Packaging expense", "Training expense") < matching.name_score(
        "Packaging expense", "Packaging materials")


def test_a_connect_fills_every_account_with_its_best_guess(guessed):
    m = guessed
    body = call("get", BASE, m["admin"], m["entity"].id).json()
    rows = _rows(body)
    assert (body["matched"], body["total"], body["blocking"]) == (9, 9, 0), "every dropdown starts filled"
    picks = {name: XeroAccount.objects.get(id=r["pick"]["xero_account_id"]).xero_guid for name, r in rows.items()}
    assert picks["Rent"] == "x-rent" and rows["Rent"]["pick"]["guess"] is False, "same code and type"
    assert picks["Petty Cash"] == "x-pc" and picks["Bank Account"] == "x-bank", "a bank only to a bank"
    assert picks["Cleaning Expense"] == "x-clean"
    assert picks["Online Sales"] == "x-sales" and picks["Amount Due to Director"] == "x-dir"
    assert {picks["Salaries - Full Time"], picks["Salaries - Part Time"]} == {"x-wages", "x-casual"}
    assert picks["Licences"] in ("x-lic", "x-print")
    assert len(set(picks.values())) == 9, "one Xero account each"
    assert all(r["pick"]["guess"] for name, r in rows.items() if name != "Rent")
    assert body["guessed"] == 8
    assert all(d.picked_by is None for d in AccountMatchDraft.objects.filter(entity_id=m["entity"].id))


def test_choosing_a_guess_makes_it_the_persons_match(guessed):
    m = guessed
    rows = _rows(call("get", BASE, m["admin"], m["entity"].id).json())
    same = XeroAccount.objects.get(id=rows["Cleaning Expense"]["pick"]["xero_account_id"]).xero_guid
    body = _pick(m, "clean", same).json()
    assert _rows(body)["Cleaning Expense"]["pick"]["guess"] is False
    assert body["guessed"] == 7
    assert AccountMatchDraft.objects.get(account_id=m["clean"].id).picked_by == m["admin"].id


def test_a_guess_never_takes_a_persons_pick_or_its_xero_account(minty):
    m = minty
    assert _pick(m, "wages_pt", "x-wages").status_code == 200
    assert matching.auto_fill(m["entity"].id, ORG, "first") == 7, "every row still empty"
    draft = AccountMatchDraft.objects.get(account_id=m["wages_pt"].id)
    assert (draft.xero_account_id, draft.picked_by) == (_copy("x-wages").id, m["admin"].id)
    assert AccountMatchDraft.objects.get(account_id=m["wages_ft"].id).xero_account_id == _copy("x-casual").id
    assert matching.auto_fill(m["entity"].id, ORG, "first") == 0, "a filled row is left as it is"


def test_a_row_nothing_in_xero_fits_stays_empty(minty):
    own(minty["entity"], "1500", "Office Equipment", "FIXED", "fixed")
    matching.auto_fill(minty["entity"].id, ORG, "first")
    rows = _rows(call("get", BASE, minty["admin"], minty["entity"].id).json())
    assert rows["Office Equipment"]["pick"] is None, "no asset account in Xero: added there, then Refresh"


def test_changing_the_matches_guesses_for_an_account_added_since(connected):
    entity, admin = connected["entity"], connected["admin"]
    own(entity, "6100", "Printing and Stationery", "EXPENSE", "expense")
    body = call("post", BASE + "/change", admin, entity.id).json()
    rows = _rows(body)
    pick = rows["Printing and Stationery"]["pick"]
    assert XeroAccount.objects.get(id=pick["xero_account_id"]).xero_guid == "x-print"
    assert pick["guess"] is True
    assert rows["Rent"]["pick"]["guess"] is False, "an account's own link is no guess"
    assert body["guessed"] == 1


# ---- finish -----------------------------------------------------------------------------------------


def _match_accounts(m, skip=()):
    for row, guid in (("petty", "x-pc"), ("bank", "x-bank"), ("wages_ft", "x-wages"), ("wages_pt", "x-casual"),
                      ("sales", "x-sales"), ("director", "x-dir"), ("clean", "x-clean"), ("unused", "x-lic")):
        if row not in skip:
            assert _pick(m, row, guid).status_code == 200, row


def _match_everything(m):
    _match_accounts(m)
    _answer_slots(m)


def test_finish_is_refused_while_any_account_has_no_match_used_or_not(minty):
    _match_accounts(minty, skip=("unused",))
    _answer_slots(minty)
    resp = call("post", BASE + "/finish", minty["admin"], minty["entity"].id)
    assert resp.status_code == 409
    assert resp.json()["error"] == matching.UNMATCHED.format(n=1)
    assert Entity.objects.get(id=minty["entity"].id).setup_mode == "minty"
    assert not AccountChangeLog.objects.filter(entity_id=minty["entity"].id).exists()


def test_finish_links_each_account_in_place_keeps_its_minty_code_and_logs(minty, xero):
    _match_everything(minty)
    resp = call("post", BASE + "/finish", minty["admin"], minty["entity"].id)
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert (body["connected"], body["failed_contacts"], body["pettycash_contacts_missing"]) == (True, [], [])

    entity = Entity.objects.get(id=minty["entity"].id)
    assert (entity.setup_mode, entity.status) == ("xero", "connected")
    assert entity.xero_publish_from == datetime.now(ZoneInfo("Asia/Hong_Kong")).date()

    petty = AccountInfo.objects.get(id=minty["petty"].id)
    assert (petty.xero_account_id, petty.xero_code, petty.code, petty.name) == ("x-pc", "090", "1000", "Petty Cash")
    settings = EntityPettycashSettings.objects.get(entity_id=entity.id)
    assert settings.pettycash_account_id == petty.id, "the same row: daily closing still points at it"

    sales = AccountInfo.objects.get(id=minty["sales"].id)
    assert (sales.xero_account_id, sales.xero_code, sales.code) == ("x-sales", "200", "4001")
    assert settings.cash_sale_account_id == sales.id
    assert AccountModule.objects.get(account_id=sales.id, module_code="PETTY_CASH").is_active

    for row, guid in (("wages_ft", "x-wages"), ("wages_pt", "x-casual"), ("unused", "x-lic"), ("clean", "x-clean")):
        account = AccountInfo.objects.get(id=minty[row].id)
        assert (account.xero_account_id, account.record_status, account.merged_into_id) == (guid, "active", None), row
    bill_code = EntityBillAccountXero.objects.get(entity_id=entity.id, xero_account_id="x-wages")
    assert bill_code.account_code == "477", "the bill code follows the Xero code"

    kinds = set(AccountChangeLog.objects.filter(entity_id=entity.id).values_list("kind", flat=True))
    assert kinds <= {"linked", "overwritten"}, "nothing merged, nothing archived"
    assert AccountChangeLog.objects.filter(entity_id=entity.id).count() == 9
    assert not AccountMatchDraft.objects.filter(entity_id=entity.id).exists()


def test_finish_relabels_every_bill_line_published_ones_too(minty, xero):
    """The user's rule (2026-11-24): after Finish every bill line on a matched account - published ones
    included - shows Xero's code and name, the bill's header code follows, and a line saved before
    ``bill_line.account_id`` existed (code only) gets the id. Nothing is sent to Xero; what was sent
    (``published_*``) stays."""
    entity = minty["entity"]
    published = Bill.objects.create(entity_id=entity.id, reference="B-1", published="published",
                                    xero_account_code="6001")
    on_id = BillLine.objects.create(bill=published, account_id=minty["wages_ft"].id, account_code="6001",
                                    account_name="Salaries - Full Time", published_account_code="6001",
                                    published_account_name="Salaries - Full Time")
    draft = Bill.objects.create(entity_id=entity.id, reference="B-2", xero_account_code="6002")
    by_code = BillLine.objects.create(bill=draft, account_code="6002", account_name="Salaries - Part Time")
    _match_everything(minty)

    resp = call("post", BASE + "/finish", minty["admin"], entity.id)

    assert resp.status_code == 200, resp.content
    for line, row, code, label in ((on_id, "wages_ft", "477", "Wages and Salaries"),
                                   (by_code, "wages_pt", "478", "Casual Wages")):
        line.refresh_from_db()
        assert (line.account_id, line.account_code, line.account_name) == (minty[row].id, code, label)
    assert (on_id.published_account_code, on_id.published_account_name) == ("6001", "Salaries - Full Time")
    published.refresh_from_db()
    draft.refresh_from_db()
    assert (published.xero_account_code, draft.xero_account_code) == ("477", "478")


# ---- suppliers ---------------------------------------------------------------------------------------


def test_the_contacts_step_picks_the_same_name_and_asks_for_the_rest(minty, xero):
    """The contacts step (the user, 2026-11-24): each supplier with a Xero contact of its name (case,
    spaces and punctuation ignored) has it picked; the others are asked - a Xero contact, or new in
    Xero (C1: its first publish puts it there; connecting creates nothing in Xero, C2)."""
    entity = minty["entity"]
    abc = XeroContactSync.objects.create(entity_id=entity.id, name="  abc   supplies ", source="user")
    new = XeroContactSync.objects.create(entity_id=entity.id, name="Wing Lee Trading Co.", source="user")
    bill = Bill.objects.create(entity_id=entity.id, reference="B-ABC", contact_id=abc.id, contact_name=abc.name)
    call("post", BASE + "/refresh", minty["admin"], entity.id)  # contacts made after the connect
    _match_everything(minty)

    contacts = call("get", BASE, minty["admin"], entity.id).json()["contacts"]
    suppliers = {r["name"]: r for r in contacts["suppliers"]}
    assert suppliers["  abc   supplies "]["pick"] == {"xero_contact_id": str(_contact_copy("c-abc").id),
                                                       "auto": True, "new": False}
    assert suppliers["Wing Lee Trading Co."]["pick"] is None
    assert contacts["blocking"] == 1 and contacts["required"] is True

    resp = call("post", BASE + "/finish", minty["admin"], entity.id)
    assert resp.status_code == 409 and resp.json()["error"] == matching.CONTACTS_UNMATCHED.format(n=1)
    assert Entity.objects.get(id=entity.id).setup_mode == "minty", "nothing written"

    assert _answer(minty, {"contact_id": str(new.id), "new": True}).status_code == 200
    body = call("post", BASE + "/finish", minty["admin"], entity.id).json()
    assert (body["connected"], body["failed_contacts"]) == (True, [])
    abc.refresh_from_db()
    # Xero's name at the link, never a silent flip at the next sync (the user, 2026-11-27)
    assert (abc.xero_contact_id, abc.name) == ("c-abc", "ABC Supplies")
    assert Bill.objects.get(id=bill.id).contact_name == "ABC Supplies", "its bills relabelled at once"
    assert XeroContactSync.objects.get(id=new.id).xero_contact_id is None, "new in Xero at its first publish"
    logs = list(ContactChangeLog.objects.filter(entity_id=entity.id).values_list("kind", "before_name", "after_name"))
    assert logs == [("linked", "  abc   supplies ", "ABC Supplies")]
    assert Entity.objects.get(id=entity.id).status == "connected"


def test_a_xero_contact_another_contact_has_is_never_picked_or_merged(minty, xero):
    """Matching and merging are separate (the user, 2026-11-25): a Xero contact another Minty contact
    already has - linked to it, or picked for another supplier - is shown as held, never picked for a
    supplier, and Finish never merges; the person merges the two contacts first."""
    from minty_db.models import MintyMerge

    entity = minty["entity"]
    held = XeroContactSync.objects.create(entity_id=entity.id, name="ABC (old)", xero_contact_id="c-abc",
                                          xero_org_id=ORG)
    same_name = XeroContactSync.objects.create(entity_id=entity.id, name="ABC Supplies", source="user")
    other = XeroContactSync.objects.create(entity_id=entity.id, name="Supplies of ABC", source="user")
    third = XeroContactSync.objects.create(entity_id=entity.id, name="Walk in", source="user")
    call("post", BASE + "/refresh", minty["admin"], entity.id)
    _match_everything(minty)

    contacts = call("get", BASE, minty["admin"], entity.id).json()["contacts"]
    suppliers = {r["name"]: r for r in contacts["suppliers"]}
    assert suppliers["ABC Supplies"]["pick"] is None, "the same name, but ABC (old) has it: not picked for it"
    options = {o["name"]: o["held_by"] for o in contacts["options"]}
    assert options["ABC Supplies"] == "ABC (old)" and options["Ada Director"] is None

    resp = _answer(minty, {"contact_id": str(other.id), "xero_contact_id": str(_contact_copy("c-abc").id)})
    assert resp.status_code == 409
    assert resp.json()["error"] == merge.CONTACT_TAKEN.format(name="ABC (old)")

    walkin = str(_contact_copy("c-walkin").id)
    assert _answer(minty, {"contact_id": str(third.id), "xero_contact_id": walkin}).status_code == 200
    resp = _answer(minty, {"contact_id": str(other.id), "xero_contact_id": walkin})
    assert (resp.status_code, resp.json()["error"]) == (409, merge.CONTACT_TAKEN.format(name="Walk in"))
    assert {o["name"]: o["held_by"] for o in call("get", BASE, minty["admin"], entity.id).json()["contacts"][
        "options"]}["Walk-in Customer"] == "Walk in"

    # a pick that got there anyway (an older page) is refused at Finish, nothing written
    ContactMatchDraft.objects.create(entity_id=entity.id, contact_id=same_name.id,
                                     xero_contact_id=_contact_copy("c-abc").id)
    assert _answer(minty, {"contact_id": str(other.id), "new": True}).status_code == 200
    resp = call("post", BASE + "/finish", minty["admin"], entity.id)
    assert (resp.status_code, resp.json()["error"]) == (409, merge.CONTACT_TAKEN.format(name="ABC (old)"))
    assert Entity.objects.get(id=entity.id).setup_mode == "minty"
    assert not MintyMerge.objects.filter(entity_id=entity.id).exists()
    held.refresh_from_db()
    assert held.merged_into_id is None


def test_the_daily_closing_contacts_are_asked_before_finish_and_set(minty, xero):
    """Production, 2026-11-23: a Minty company's daily closing had no contacts (Minty's rules need
    none); Xero's need three, and Publish then refused. They are the contacts step's now."""
    entity = minty["entity"]
    _match_accounts(minty)
    contacts = call("get", BASE, minty["admin"], entity.id).json()["contacts"]
    assert [r["slot"] for r in contacts["slots"]] == ["cash_sale", "director", "discrepancy"]
    resp = call("post", BASE + "/finish", minty["admin"], entity.id)
    assert resp.status_code == 409 and resp.json()["error"] == matching.CONTACTS_UNMATCHED.format(n=3)

    _answer_slots(minty)
    resp = call("post", BASE + "/finish", minty["admin"], entity.id)
    assert resp.status_code == 200, resp.content
    settings = EntityPettycashSettings.objects.get(entity_id=entity.id)
    walkin = XeroContactSync.objects.get(entity_id=entity.id, xero_contact_id="c-walkin")
    ada = XeroContactSync.objects.get(entity_id=entity.id, xero_contact_id="c-ada")
    assert (settings.cash_sale_contact_id, settings.director_contact_id, settings.discrepancy_contact_id) == (
        walkin.id, ada.id, ada.id)
    assert walkin.xero_org_id == ORG and walkin.name == "Walk-in Customer"
    assert resp.json()["pettycash_contacts_missing"] == []


def test_the_contacts_step_leaves_out_what_daily_closing_doesnt_need(minty, xero):
    entity = minty["entity"]
    Entity.objects.filter(id=entity.id).update(uses_sales_cash=False)
    slots = call("get", BASE, minty["admin"], entity.id).json()["contacts"]["slots"]
    assert [r["slot"] for r in slots] == ["director", "discrepancy"], "every sale banked: no cash-sale contact"

    person = XeroContactSync.objects.create(entity_id=entity.id, name="Ada", xero_contact_id="c-ada", xero_org_id=ORG)
    EntityPettycashSettings.objects.filter(entity_id=entity.id).update(director_contact_id=person.id,
                                                                       discrepancy_contact_id=person.id)
    assert call("get", BASE, minty["admin"], entity.id).json()["contacts"]["slots"] == []

    EntityPettycashSettings.objects.filter(entity_id=entity.id).delete()
    assert call("get", BASE, minty["admin"], entity.id).json()["contacts"]["slots"] == [], "no daily closing"


def test_a_contacts_answer_must_be_one_this_step_asks(minty, xero):
    entity, xero_id = minty["entity"], str(_contact_copy("c-ada").id)
    resp = _answer(minty, {"slot": "director", "new": True})
    assert (resp.status_code, resp.json()["error"]) == (400, matching.SLOT_NEEDS_XERO)
    assert _answer(minty, {"slot": "tips", "xero_contact_id": xero_id}).status_code == 404
    import uuid as _uuid

    assert _answer(minty, {"contact_id": str(_uuid.uuid4()), "xero_contact_id": xero_id}).status_code == 404
    assert _answer(minty, {"slot": "director", "xero_contact_id": str(_uuid.uuid4())}).status_code == 400
    assert _answer({**minty, "admin": minty["cashier"]}, {"slot": "director", "xero_contact_id": xero_id}
                   ).status_code == 403
    assert _answer(minty, {"slot": "director", "xero_contact_id": xero_id}).status_code == 200
    assert _answer(minty, {"slot": "director", "xero_contact_id": None}).status_code == 200, "cleared"
    assert call("get", BASE, minty["admin"], entity.id).json()["contacts"]["slots"][1]["pick"] is None


def test_try_again_never_merges_a_supplier_into_the_contact_that_has_its_xero_contact(minty, xero):
    """The old rules' Try again links by name; a Xero contact another Minty contact already has stays
    with it - the supplier is left unlinked, never merged (the user, 2026-11-25)."""
    from minty_db.models import MintyMerge

    entity = minty["entity"]
    _match_everything(minty)
    call("post", BASE + "/finish", minty["admin"], entity.id)
    held = XeroContactSync.objects.create(entity_id=entity.id, name="ABC (old)", xero_contact_id="c-abc",
                                          xero_org_id=ORG)
    abc = XeroContactSync.objects.create(entity_id=entity.id, name="ABC Supplies", source="user")
    Entity.objects.filter(id=entity.id).update(status="disconnected")  # as the old rule left it

    retry = call("post", BASE + "/contacts", minty["admin"], entity.id)
    assert retry.status_code == 200, retry.content
    abc.refresh_from_db()
    held.refresh_from_db()
    assert (abc.xero_contact_id, abc.merged_into_id, held.merged_into_id) == (None, None, None)
    assert not MintyMerge.objects.filter(entity_id=entity.id).exists()


def test_a_company_the_old_rule_left_disconnected_is_connected_by_try_again(minty, xero):
    """Before 2026-11-19 Finish kept a company disconnected until every supplier was in Xero. Try
    again (the contacts route) links by name and connects it, creating nothing."""
    entity = minty["entity"]
    stuck = XeroContactSync.objects.create(entity_id=entity.id, name="Star Ferry Logistics", source="user")
    call("post", BASE + "/refresh", minty["admin"], entity.id)
    _match_everything(minty)
    assert _answer(minty, {"contact_id": str(stuck.id), "new": True}).status_code == 200
    call("post", BASE + "/finish", minty["admin"], entity.id)
    Entity.objects.filter(id=entity.id).update(status="disconnected")  # as the old rule left it

    retry = call("post", BASE + "/contacts", minty["admin"], entity.id).json()
    assert (retry["connected"], retry["failed_contacts"]) == (True, [])
    assert XeroContactSync.objects.get(id=stuck.id).xero_contact_id is None
    assert Entity.objects.get(id=entity.id).status == "connected"


def test_the_integration_page_says_matching_is_pending(minty):
    page = call("get", "/api/me/company/integration", minty["admin"], minty["entity"].id).json()
    assert page["setup_mode"] == "minty" and page["own_accounts"] == 9
    assert page["matching"] == {"accounts": True, "contacts": False, "reason": "first"}


def test_opening_the_page_reads_xero_again_at_most_every_two_minutes(minty, xero):
    """Production, 2026-11-23: banks made in Xero after the connect never reached the page - Continue
    matching only showed the copy. Opening the page now refreshes with ``throttle`` (Settings' 2-minute
    rule, C2); the Refresh button always reads."""
    entity, admin = minty["entity"], minty["admin"]
    xero.accounts.append({"AccountID": "x-bank2", "Code": "1012", "Name": "Bank 2", "Type": "BANK",
                          "Status": "ACTIVE"})

    def bank2(body):
        return [o for o in body["options"] if o["name"] == "Bank 2"]

    resp = call("post", BASE + "/refresh", admin, entity.id, {"throttle": True})
    assert resp.status_code == 200, resp.content
    assert bank2(resp.json()) == [], "the copy was read moments ago (the connect): Xero isn't asked again"

    XeroAccount.objects.filter(entity_id=entity.id).update(synced_at=datetime.now(ZoneInfo("UTC")) - sync.SETTINGS_READ_EVERY)
    body = call("post", BASE + "/refresh", admin, entity.id, {"throttle": True}).json()
    assert [o["kind"] for o in bank2(body)] == ["bank"]

    xero.accounts.append({"AccountID": "x-bank3", "Code": "1013", "Name": "Bank 3", "Type": "BANK",
                          "Status": "ACTIVE"})
    body = call("post", BASE + "/refresh", admin, entity.id).json()
    assert "Bank 3" in [o["name"] for o in body["options"]], "the button reads Xero whenever it is pressed"


def test_the_page_says_whether_this_person_may_refresh(minty):
    entity = minty["entity"]
    assert call("get", BASE, minty["admin"], entity.id).json()["can_edit"] is True
    viewer = call("get", BASE, minty["cashier"], entity.id)
    assert viewer.status_code == 200 and viewer.json()["can_edit"] is False
    assert call("post", BASE + "/refresh", minty["cashier"], entity.id, {"throttle": True}).status_code == 403


def test_petty_cash_and_the_bank_cant_become_one_xero_account(minty):
    """Daily closing moves cash from the float to the bank: combined, both would be one account
    (onboarding's rule too - accounting.SAME_BANK)."""
    assert _pick(minty, "petty", "x-pc").status_code == 200
    resp = _pick(minty, "bank", "x-pc")
    assert (resp.status_code, resp.json()["error"]) == (400, matching.SAME_BANK)
    assert not AccountMatchDraft.objects.filter(account_id=minty["bank"].id).exists()


def test_a_sync_while_matching_only_refreshes_the_copies(minty, xero):
    """Petty Cash Settings asks for a sync: it must not import Xero's chart as accounts beside the
    company's own (they would hold the Xero ids Finish links)."""
    from xero.services import sync

    sync.sync_company(minty["entity"].id, "tok", ORG)
    assert not AccountInfo.objects.filter(entity_id=minty["entity"].id, xero_account_id__isnull=False).exists()
    assert not XeroContactSync.objects.filter(entity_id=minty["entity"].id, xero_contact_id__isnull=False).exists()


def test_finish_folds_an_unused_xero_row_that_holds_a_picked_account(minty):
    """A sync from before this guard left Xero's chart as rows: an unused one holding a picked Xero
    account is removed, not a reason to refuse."""
    AccountInfo.objects.create(entity_id=minty["entity"].id, name="Petty Cash", type="BANK", xero_code="090",
                               xero_account_id="x-pc", status="ACTIVE", source="xero")
    _match_everything(minty)
    resp = call("post", BASE + "/finish", minty["admin"], minty["entity"].id)
    assert resp.status_code == 200, resp.content
    rows = AccountInfo.objects.filter(entity_id=minty["entity"].id, xero_account_id="x-pc")
    assert list(rows.values_list("id", flat=True)) == [minty["petty"].id], "the company's own row carries it"


def test_a_disconnect_after_matching_keeps_both_codes(minty, xero):
    """Owner, 2026-11-12: disconnected, the company's accounts keep their Xero codes and names; the
    user, 2026-11-24: each keeps its Minty code beside its Xero code all along."""
    from xero.services.disconnect import disconnect_entity_from_xero

    _match_everything(minty)
    assert call("post", BASE + "/finish", minty["admin"], minty["entity"].id).status_code == 200
    rent_before = AccountInfo.objects.get(id=minty["rent"].id)

    disconnect_entity_from_xero(minty["entity"].id)

    entity = Entity.objects.get(id=minty["entity"].id)
    assert (entity.status, entity.setup_mode, entity.xero_org_id) == ("disconnected", "xero", ORG)
    for row, minty_code, xero_code, name in (("petty", "1000", "090", "Petty Cash"), ("sales", "4001", "200", "Sales"),
                                             ("rent", "469", "469", "Rent")):
        account = AccountInfo.objects.get(id=minty[row].id)
        assert (account.code, account.xero_code, account.name, account.record_status) == (
            minty_code, xero_code, name, "active"), row
    assert AccountInfo.objects.get(id=minty["rent"].id).xero_account_id == rent_before.xero_account_id

# ---- Phase 3 (owner, 2026-11-12): a new organisation is matched from scratch, older records stay with
# the old one (xero_publish_from reset); changing the matches reuses the page, prefilled, and affects
# only what is published from then on; while any matching is open the sync only refreshes the copies.

TODAY = datetime.now(ZoneInfo("Asia/Hong_Kong")).date()
ORG2 = "org-two"


def _copy_in(guid, org=ORG):
    return XeroAccount.objects.get(xero_guid=guid, xero_org_id=org)


@pytest.fixture
def connected(minty, xero):
    """Phase 2 done: matched, connected, publishing from an earlier day."""
    _match_everything(minty)
    assert call("post", BASE + "/finish", minty["admin"], minty["entity"].id).status_code == 200
    Entity.objects.filter(id=minty["entity"].id).update(xero_publish_from=date(2026, 1, 1))
    minty["entity"].refresh_from_db()
    return minty


def _pick_in(m, row, guid, org=ORG):
    return call("patch", BASE, m["admin"], m["entity"].id,
                {"account_id": str(m[row].id), "xero_account_id": str(_copy_in(guid, org).id) if guid else None})


# ---- changing the matches ------------------------------------------------------------------------------


def test_changing_starts_prefilled_and_cancel_leaves_everything(connected):
    entity, admin = connected["entity"], connected["admin"]
    resp = call("post", BASE + "/change", admin, entity.id)
    assert resp.status_code == 200, resp.content
    body = resp.json()
    assert body["reason"] == "change" and body["matched"] == body["total"] == 9
    assert body["contacts"]["required"] is False, "a change is about the accounts"
    assert _rows(body)["Rent"]["pick"]["xero_account_id"] == str(_copy_in("x-rent").id)
    assert Entity.objects.get(id=entity.id).status == "connected", "publishing goes on"

    page = call("get", "/api/me/company/integration", admin, entity.id).json()
    assert page["matching"]["reason"] == "change" and page["matching"]["accounts"] is True

    cancel = call("post", BASE + "/cancel", admin, entity.id)
    assert cancel.status_code == 200, cancel.content
    assert Entity.objects.get(id=entity.id).xero_matching is None
    assert not AccountMatchDraft.objects.filter(entity_id=entity.id).exists()


def test_cancel_is_only_for_changing(minty):
    resp = call("post", BASE + "/cancel", minty["admin"], minty["entity"].id)
    assert resp.status_code == 409


def test_a_change_can_swap_two_accounts_and_keeps_the_publish_date(connected):
    entity, admin = connected["entity"], connected["admin"]
    wages = AccountInfo.objects.get(entity_id=entity.id, xero_account_id="x-wages")
    connected["wages"] = wages
    assert call("post", BASE + "/change", admin, entity.id).status_code == 200
    assert _pick_in(connected, "rent", "x-wages").status_code == 200, "shared (the owner, 2026-12-09)"
    assert _pick_in(connected, "wages", None).status_code == 200
    assert _pick_in(connected, "rent", "x-wages").status_code == 200
    assert _pick_in(connected, "wages", "x-rent").status_code == 200

    # the log lines Finish writes are told apart by their batch, never by `changed_at`: inside the
    # test's transaction Postgres freezes now(), so the setup's lines share Finish's timestamp and
    # "the latest by changed_at" picked either batch (flaky on main's CI, 2026-12-04)
    batches_before = set(AccountChangeLog.objects.filter(entity_id=entity.id).values_list("batch_id", flat=True))
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content
    assert AccountInfo.objects.get(id=connected["rent"].id).xero_account_id == "x-wages"
    assert AccountInfo.objects.get(id=wages.id).xero_account_id == "x-rent"
    company = Entity.objects.get(id=entity.id)
    assert (company.xero_matching, company.status) == (None, "connected")
    assert company.xero_publish_from == date(2026, 1, 1), "only what is published from now on"
    changed = AccountChangeLog.objects.filter(entity_id=entity.id).exclude(batch_id__in=batches_before)
    assert len(set(changed.values_list("batch_id", flat=True))) == 1, "Finish writes one batch"
    assert set(changed.values_list("account_id", flat=True)) == {connected["rent"].id, wages.id}, (
        "the unchanged matches write no log line")
    assert sorted(changed.filter(kind="unlinked").values_list("xero_guid", flat=True)) == ["x-rent", "x-wages"], (
        "each old link logged")


def test_finishing_a_change_leaves_the_suppliers_alone(connected, xero):
    """A change is about the accounts: its Finish creates nothing in Xero, whatever suppliers of an
    older organisation the company still holds."""
    entity = connected["entity"]
    XeroContactSync.objects.create(entity_id=entity.id, name="Old Supplier", xero_contact_id="c-old",
                                   xero_org_id="org-old")
    assert call("post", BASE + "/change", connected["admin"], entity.id).status_code == 200
    resp = call("post", BASE + "/finish", connected["admin"], entity.id)
    assert resp.status_code == 200, resp.content
    assert resp.json()["connected"] is True  # the fake fails the test on any write to Xero
    assert Entity.objects.get(id=entity.id).status == "connected"


def test_only_a_connected_company_can_change_its_matches(minty):
    resp = call("post", BASE + "/change", minty["admin"], minty["entity"].id)
    assert resp.status_code == 409


def test_a_cashier_cannot_change_the_matches(connected):
    resp = call("post", BASE + "/change", connected["cashier"], connected["entity"].id)
    assert resp.status_code == 403


# ---- a new organisation ------------------------------------------------------------------------------


def test_a_new_organisation_is_matched_from_scratch_and_older_records_stay_behind(connected, xero, monkeypatch):
    entity, admin = connected["entity"], connected["admin"]
    before = set(AccountInfo.objects.filter(entity_id=entity.id).values_list("id", "record_status"))
    xero.accounts = [{**a, "AccountID": a["AccountID"].replace("x-", "y-")} for a in xero.accounts]
    monkeypatch.setattr(xero_matching, "resolve_entity_access_token", lambda entity_id: ("tok", ORG2))
    with transaction.atomic():
        matching.begin(entity.id, "tok", ORG2, reason="new_org")
        Entity.objects.filter(id=entity.id).update(xero_org_id=ORG2, status="disconnected")

    assert set(AccountInfo.objects.filter(entity_id=entity.id).values_list("id", "record_status")) == before, (
        "nothing archived or deleted before Finish")
    body = call("get", BASE, admin, entity.id).json()
    assert body["reason"] == "new_org"
    assert _rows(body)["Rent"]["pick"]["xero_account_id"] == str(_copy_in("y-rent", ORG2).id), "same code and type"

    assert body["blocking"] == 0, "every account's Xero code and type is in the new organisation"
    assert body["contacts"]["blocking"] == 0, "each contact of the old organisation by its name"
    assert _pick_in(connected, "petty", "y-pc", ORG2).status_code == 200
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content

    company = Entity.objects.get(id=entity.id)
    assert (company.xero_matching, company.xero_publish_from) == (None, TODAY), "older records stay behind"
    assert AccountInfo.objects.get(id=connected["petty"].id).xero_account_id == "y-pc"
    assert AccountInfo.objects.get(id=connected["rent"].id).xero_account_id == "y-rent"


def _to_new_org(m, xero, monkeypatch):
    """A connect to another organisation (its accounts the same as the first's, other ids)."""
    xero.accounts = [{**a, "AccountID": a["AccountID"].replace("x-", "y-")} for a in xero.accounts]
    monkeypatch.setattr(xero_matching, "resolve_entity_access_token", lambda entity_id: ("tok", ORG2))
    with transaction.atomic():
        matching.begin(m["entity"].id, "tok", ORG2, reason="new_org")
        Entity.objects.filter(id=m["entity"].id).update(xero_org_id=ORG2, status="disconnected")
    return call("get", BASE, m["admin"], m["entity"].id).json()


def test_a_new_organisation_also_matches_an_archived_account_a_record_uses(connected, xero, monkeypatch):
    """The user, 2026-11-25: the chart is the current organisation's. An account archived (in Xero or in
    Minty) that a report, a bill or daily closing still uses is matched too, so no record keeps an account
    of the old organisation; Finish makes it the new organisation's account, active again (as A3's map)."""
    entity, admin = connected["entity"], connected["admin"]
    rent = _gone(connected, "rent")
    body = _to_new_org(connected, xero, monkeypatch)
    row = _rows(body).get("Rent")
    assert row is not None and row["used"] is True, "the archived account a record uses is asked"
    assert row["pick"]["xero_account_id"] == str(_copy_in("y-rent", ORG2).id), "same code and type"
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content
    rent.refresh_from_db()
    assert (rent.xero_account_id, rent.xero_code, rent.status, rent.record_status) == (
        "y-rent", "469", "ACTIVE", "active")


def test_a_new_organisation_waits_for_an_archived_account_a_record_uses(connected, xero, monkeypatch):
    entity, admin = connected["entity"], connected["admin"]
    rent = _gone(connected, "rent")
    _to_new_org(connected, xero, monkeypatch)
    assert call("patch", BASE, admin, entity.id, {"account_id": str(rent.id), "xero_account_id": None}).status_code == 200
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 409
    assert resp.json()["error"] == matching.UNMATCHED.format(n=1)
    assert AccountInfo.objects.get(id=rent.id).xero_account_id == "x-rent", "nothing changed"


def test_a_new_organisation_leaves_out_an_archived_account_nothing_uses(connected, xero, monkeypatch):
    AccountInfo.objects.filter(id=connected["unused"].id).update(status="ARCHIVED", record_status="archived")
    body = _to_new_org(connected, xero, monkeypatch)
    assert "Licences" not in _rows(body) and "Subscriptions" not in _rows(body)


def test_a_new_organisation_lets_go_of_an_unused_archived_accounts_old_link(connected, xero, monkeypatch):
    """The user, 2026-11-25: none of the old organisation's links is left. An archived account Minty made
    that nothing uses isn't asked, but Finish lets go of its old Xero account and code (logged
    ``unlinked``), so bringing it back later makes it an account of Minty's to match - never one still
    on the old organisation."""
    entity, admin = connected["entity"], connected["admin"]
    unused = AccountInfo.objects.get(id=connected["unused"].id)
    assert (unused.xero_account_id, unused.xero_code, unused.code) == ("x-lic", "485", "6999")
    AccountInfo.objects.filter(id=unused.id).update(status="ARCHIVED", record_status="archived")
    _to_new_org(connected, xero, monkeypatch)
    assert _pick_in(connected, "petty", "y-pc", ORG2).status_code == 200
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content
    unused.refresh_from_db()
    assert (unused.xero_account_id, unused.xero_account_link_id, unused.xero_code, unused.code,
            unused.record_status) == (None, None, None, "6999", "archived")
    log = AccountChangeLog.objects.get(account_id=unused.id, kind="unlinked")
    assert (log.xero_guid, log.before_code, log.after_code) == ("x-lic", "485", "6999")
    assert not AccountInfo.objects.filter(entity_id=entity.id, xero_account_id__startswith="x-").exists(), (
        "no account left on the old organisation")


def _old_org_contact(m, name, guid, *, archived=False, used=False):
    """A supplier linked to the first organisation's Xero contact ``guid``."""
    from minty_db.models import Report, ReportExpense

    contact = XeroContactSync.objects.create(entity_id=m["entity"].id, name=name, source="user", xero_contact_id=guid,
                                             xero_org_id=ORG, record_status="archived" if archived else "active")
    if used:
        report = Report.objects.create(entity_id=m["entity"].id, transaction_date="2026-11-18")
        ReportExpense.objects.create(report_id=report.id, contact_id=contact.id, amount=1)
    return contact


def _contacts_to_new_org(xero):
    xero.contacts = [{**c, "ContactID": c["ContactID"].replace("c-", "d-")} for c in xero.contacts]


def test_a_new_organisation_also_asks_for_an_archived_contact_a_record_uses(connected, xero, monkeypatch):
    """The user, 2026-11-25: a supplier archived in Minty that a record still uses is in the contacts
    step too, so no record keeps a contact of the old organisation."""
    entity, admin = connected["entity"], connected["admin"]
    abc = _old_org_contact(connected, "ABC Supplies", "c-abc", archived=True, used=True)
    _contacts_to_new_org(xero)
    body = _to_new_org(connected, xero, monkeypatch)
    suppliers = {r["name"]: r for r in body["contacts"]["suppliers"]}
    assert suppliers["ABC Supplies"]["pick"]["xero_contact_id"] == str(_contact_copy("d-abc", ORG2).id)
    assert _pick_in(connected, "petty", "y-pc", ORG2).status_code == 200
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content
    abc.refresh_from_db()
    assert (abc.xero_contact_id, abc.xero_org_id, abc.record_status) == ("d-abc", ORG2, "archived"), (
        "linked to the new organisation; still archived in Minty")


def test_a_new_organisation_leaves_out_an_archived_contact_nothing_uses(connected, xero, monkeypatch):
    _old_org_contact(connected, "ABC Supplies", "c-abc", archived=True)
    _contacts_to_new_org(xero)
    body = _to_new_org(connected, xero, monkeypatch)
    assert "ABC Supplies" not in {r["name"] for r in body["contacts"]["suppliers"]}


def test_a_contact_of_the_old_organisation_answered_new_lets_go_of_its_old_link(connected, xero, monkeypatch):
    """"New in Xero" for a supplier of the old organisation: its old Xero contact is let go at Finish (logged
    ``unlinked``), so its first publish finds or makes it in the new organisation (C1) - never the old id."""
    entity, admin = connected["entity"], connected["admin"]
    wing = _old_org_contact(connected, "Wing Lee Trading", "c-wing", used=True)
    _contacts_to_new_org(xero)
    _to_new_org(connected, xero, monkeypatch)
    assert _answer(connected, {"contact_id": str(wing.id), "new": True}).status_code == 200
    assert _pick_in(connected, "petty", "y-pc", ORG2).status_code == 200
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content
    wing.refresh_from_db()
    assert (wing.xero_contact_id, wing.xero_org_id) == (None, None)
    log = ContactChangeLog.objects.get(contact_id=wing.id)
    assert (log.kind, log.xero_guid, log.xero_org_id) == ("unlinked", "c-wing", ORG)


def test_a_new_organisation_with_the_old_ones_contact_ids_lets_the_matches_be_swapped(connected, xero, monkeypatch):
    """A new organisation can carry the old one's contact ids (Xero demo companies are copies of one
    template - Company of Friends, 2026-12-03). A link to the OLD organisation holds nothing in the new
    one: the suppliers are being matched again here, so two of them may swap Xero contacts."""
    entity, admin = connected["entity"], connected["admin"]
    xero.contacts = [*xero.contacts, {"ContactID": "c-wing", "Name": "Wing Lee Trading", "ContactStatus": "ACTIVE"}]
    abc = _old_org_contact(connected, "ABC Supplies", "c-abc", used=True)
    wing = _old_org_contact(connected, "Wing Lee Trading", "c-wing")
    body = _to_new_org(connected, xero, monkeypatch)  # same contact ids in the new organisation
    options = {o["name"]: o for o in body["contacts"]["options"]}
    assert options["ABC Supplies"]["held_by"] in (None, "ABC Supplies")

    assert _answer(connected, {"contact_id": str(wing.id), "xero_contact_id": None}).status_code == 200
    resp = _answer(connected, {"contact_id": str(abc.id), "xero_contact_id": str(_contact_copy("c-wing", ORG2).id)})
    assert resp.status_code == 200, resp.content
    resp = _answer(connected, {"contact_id": str(wing.id), "xero_contact_id": str(_contact_copy("c-abc", ORG2).id)})
    assert resp.status_code == 200, resp.content
    assert _pick_in(connected, "petty", "y-pc", ORG2).status_code == 200
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content
    abc.refresh_from_db()
    wing.refresh_from_db()
    assert (abc.xero_contact_id, abc.xero_org_id) == ("c-wing", ORG2)
    assert (wing.xero_contact_id, wing.xero_org_id) == ("c-abc", ORG2)


def test_a_disconnect_during_a_new_organisations_matching_asks_again_at_the_next_connect(connected, xero,
                                                                                          monkeypatch):
    """Company of Friends, 2026-12-03: a Disconnect closed the new organisation's matching but kept the new
    organisation, so the next connect saw "the same organisation" and only synced - deleting the accounts
    that organisation lacks. Accounts still linked to another organisation mean the switch never finished:
    the next connect asks for the matching again (the user's pick)."""
    from xero.services.disconnect import disconnect_entity_from_xero

    _to_new_org(connected, xero, monkeypatch)
    disconnect_entity_from_xero(connected["entity"].id)
    company = Entity.objects.get(id=connected["entity"].id)
    assert (company.xero_matching, company.xero_org_id) == (None, ORG2)
    assert matching.needs_matching(company, ORG2) == "new_org"


def test_a_finished_new_organisation_asks_nothing_at_the_next_connect(connected, xero, monkeypatch):
    _to_new_org(connected, xero, monkeypatch)
    assert _pick_in(connected, "petty", "y-pc", ORG2).status_code == 200
    resp = call("post", BASE + "/finish", connected["admin"], connected["entity"].id)
    assert resp.status_code == 200, resp.content
    assert matching.needs_matching(Entity.objects.get(id=connected["entity"].id), ORG2) is None


def test_changing_the_matches_leaves_an_archived_account_to_its_own_map(connected):
    """Same organisation: an account Xero archived is mapped one at a time (A3), not in a change."""
    _gone(connected, "rent")
    body = call("post", BASE + "/change", connected["admin"], connected["entity"].id).json()
    assert "Rent" not in _rows(body)


def test_a_sync_while_changing_adds_xeros_new_accounts_matched_to_themselves(connected, xero):
    """The user, 2026-11-24 (production: a change left open from 19 Nov kept 58 Xero accounts out of
    Minty for days): an open change no longer holds back Xero's new accounts. Each comes in as on any
    sync, already matched to itself on the page, so it never blocks Finish."""
    entity, admin = connected["entity"], connected["admin"]
    assert call("post", BASE + "/change", admin, entity.id).status_code == 200
    xero.accounts = [*xero.accounts, {"AccountID": "x-new", "Code": "499", "Name": "Sundries", "Type": "EXPENSE",
                                      "Status": "ACTIVE"}]

    sync.sync_company(entity.id, "tok", ORG)

    new = AccountInfo.objects.get(entity_id=entity.id, xero_account_id="x-new")
    assert (new.code, new.name, new.status) == ("499", "Sundries", "ACTIVE")
    assert Entity.objects.get(id=entity.id).xero_matching == "change", "the change stays open"
    body = call("get", BASE, admin, entity.id).json()
    assert body["blocking"] == 0 and body["matched"] == body["total"]
    assert _rows(body)["Sundries"]["pick"]["xero_account_id"] == str(_copy_in("x-new").id)
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content
    assert AccountInfo.objects.get(id=new.id).xero_account_id == "x-new"


def test_a_xero_account_picked_while_changing_is_not_added_beside_its_pick(connected, xero):
    """A Xero account the change already gives to one of the company's accounts stays that account's:
    the sync doesn't add it as a second account, and Finish links it as picked."""
    entity, admin = connected["entity"], connected["admin"]
    assert call("post", BASE + "/change", admin, entity.id).status_code == 200
    assert not AccountInfo.objects.filter(entity_id=entity.id, xero_account_id="x-print").exists()
    assert _pick_in(connected, "unused", "x-print").status_code == 200
    xero.accounts = [*xero.accounts, {"AccountID": "x-new", "Code": "499", "Name": "Sundries", "Type": "EXPENSE",
                                      "Status": "ACTIVE"}]

    sync.sync_company(entity.id, "tok", ORG)

    assert not AccountInfo.objects.filter(entity_id=entity.id, xero_account_id="x-print").exists()
    assert AccountInfo.objects.filter(entity_id=entity.id, xero_account_id="x-new").exists(), (
        "the Xero accounts nobody picked come in")
    body = call("get", BASE, admin, entity.id).json()
    assert body["blocking"] == 0, body
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content
    assert AccountInfo.objects.get(id=connected["unused"].id).xero_account_id == "x-print"


def test_a_sync_during_a_new_organisations_matching_still_only_refreshes_the_copies(connected, xero, monkeypatch):
    """Only a change of matches takes Xero's new accounts in: a new organisation's chart is matched
    from scratch, and importing it would put rows beside the company's own."""
    entity = connected["entity"]
    xero.accounts = [{**a, "AccountID": a["AccountID"].replace("x-", "y-")} for a in xero.accounts]
    with transaction.atomic():
        matching.begin(entity.id, "tok", ORG2, reason="new_org")
        Entity.objects.filter(id=entity.id).update(xero_org_id=ORG2, status="disconnected")

    sync.sync_company(entity.id, "tok", ORG2)

    assert not AccountInfo.objects.filter(entity_id=entity.id, xero_account_id__startswith="y-").exists()
    assert XeroAccount.objects.filter(entity_id=entity.id, xero_org_id=ORG2, xero_guid="y-rent").exists()


def test_a_xero_account_a_change_moved_off_is_not_added_back_by_the_sync(connected, xero):
    """The user, 2026-12-11 (Sales_Openrice moved onto Sales_Octopus, the same chart): the move saved,
    but the sync right after Finish added the Xero account it left as a NEW account, so the page showed
    Sales_Openrice -> Sales_Openrice again and new records could still go there. A Xero account a
    matching moved every account off stays out of Minty's chart; it is still offered on the matching
    page, and matching an account to it again brings it back."""
    entity, admin = connected["entity"], connected["admin"]
    sync.sync_company(entity.id, "tok", ORG)  # Finish's background sync: Xero's other accounts come in
    clean = connected["clean"]
    assert AccountInfo.objects.get(id=clean.id).xero_account_id == "x-clean"
    assert call("post", BASE + "/change", admin, entity.id).status_code == 200
    assert _pick_in(connected, "clean", "x-print").status_code == 200
    assert call("post", BASE + "/finish", admin, entity.id).status_code == 200

    sync.sync_company(entity.id, "tok", ORG)

    assert AccountInfo.objects.get(id=clean.id).xero_account_id == "x-print", "the change stays"
    assert not AccountInfo.objects.filter(entity_id=entity.id, xero_account_id="x-clean").exists(), (
        "the Xero account it left is not added back")
    body = call("post", BASE + "/change", admin, entity.id).json()
    assert not any(r["name"] == "Cleaning" for r in _rows(body).values())
    assert any(o["name"] == "Cleaning" for o in body["options"]), "still offered to match"

    # matched to it again: it is the company's again, and the sync refreshes it as any other
    rent = connected["rent"]
    assert _pick_in(connected, "rent", "x-clean").status_code == 200
    assert call("post", BASE + "/finish", admin, entity.id).status_code == 200
    sync.sync_company(entity.id, "tok", ORG)
    assert list(AccountInfo.objects.filter(entity_id=entity.id, xero_account_id="x-clean")
                .values_list("id", flat=True)) == [rent.id]


def test_finishing_a_change_syncs_at_once(connected, monkeypatch):
    """The user, 2026-11-24: Finish of a change reads Xero straight away, as a first Finish does, so
    Xero's accounts don't wait for the next Settings visit."""
    from hub import xero_oauth

    started = []
    monkeypatch.setattr(xero_oauth, "start_background_sync", lambda *a, **k: started.append(a))
    entity, admin = connected["entity"], connected["admin"]
    assert call("post", BASE + "/change", admin, entity.id).status_code == 200

    resp = call("post", BASE + "/finish", admin, entity.id)

    assert resp.status_code == 200, resp.content
    assert [(str(a[0]), *a[1:3]) for a in started] == [(str(entity.id), "tok", ORG)]
    assert Entity.objects.get(id=entity.id).status == "connected"



def test_each_sales_accounts_code_counts_as_used(minty):
    """Owner, 2026-11-17: Electronic Payment's and Delivery's own codes (minty-db v0.12) are used like
    the Cash Sales account - matching asks for them before Finish."""
    from xero.services.usage import used_account_ids

    entity = minty["entity"]
    assert minty["unused"].id not in used_account_ids(entity.id)
    EntityPettycashSettings.objects.filter(entity_id=entity.id).update(electronic_sale_account_id=minty["unused"].id)
    assert minty["unused"].id in used_account_ids(entity.id)


# ---- one account mapped again (owner's decisions doc A3, 2026-11-19) --------------------------------


def _gone(m, row):
    """As the sync and the trigger leave an account Xero archived or removed, records still on it."""
    from minty_db.models import MintyMerge, Report, ReportExpense  # noqa: F401

    account = AccountInfo.objects.get(id=m[row].id)
    report = Report.objects.create(entity_id=m["entity"].id, transaction_date="2026-11-19")
    ReportExpense.objects.create(report_id=report.id, account_id=account.id, amount=1)
    AccountInfo.objects.filter(id=account.id).update(status="ARCHIVED", record_status="archived")
    return account


def test_an_account_gone_from_xero_is_mapped_again_and_nothing_moves(connected):
    from minty_db.models import MintyMerge, ReportExpense

    entity, admin = connected["entity"], connected["admin"]
    rent = _gone(connected, "rent")
    page = call("get", BASE + f"/account?account={rent.id}&entity={entity.id}", admin)
    assert page.status_code == 200, page.content
    body = page.json()
    assert body["gone_from_xero"] is True and body["message"] == matching.GONE_FROM_XERO
    assert body["row"]["name"] == "Rent" and any(o["name"] == "Printing & Stationery" for o in body["options"])

    resp = call("post", BASE + "/account", admin, entity.id,
                {"account_id": str(rent.id), "xero_account_id": str(_copy_in("x-print").id)})
    assert resp.status_code == 200, resp.content
    rent.refresh_from_db()
    assert (rent.xero_account_id, rent.status, rent.record_status, rent.xero_code, rent.code) == (
        "x-print", "ACTIVE", "active", "461", "469"), "Xero's code beside the Minty code"
    assert ReportExpense.objects.filter(account_id=rent.id).count() == 1, "no records move (A3)"
    assert not MintyMerge.objects.filter(merged_id=rent.id).exists(), "nothing in the merging table"
    assert not MintyMerge.objects.filter(kept_id=rent.id).exists()


def test_mapping_to_a_xero_account_another_account_holds_shares_it(connected):
    """The owner, 2026-12-09: several accounts may share one Xero account - never merged."""
    entity, admin = connected["entity"], connected["admin"]
    rent = _gone(connected, "rent")
    resp = call("post", BASE + "/account", admin, entity.id,
                {"account_id": str(rent.id), "xero_account_id": str(_copy_in("x-wages").id)})
    assert resp.status_code == 200, resp.content
    assert sorted(AccountInfo.objects.filter(entity_id=entity.id, xero_account_id="x-wages",
                                             record_status="active").values_list("code", flat=True)) == [
        "469", "6001"]


def test_mapping_to_a_xero_bank_account_another_account_holds_is_refused(connected):
    """Bank is one to one (the owner, 2026-12-09)."""
    entity, admin = connected["entity"], connected["admin"]
    bank = _gone(connected, "bank")
    resp = call("post", BASE + "/account", admin, entity.id,
                {"account_id": str(bank.id), "xero_account_id": str(_copy_in("x-pc").id)})
    assert (resp.status_code, resp.json()) == (409, {"error": matching.BANK_TAKEN.format(other="Petty Cash")})
    bank.refresh_from_db()
    assert bank.xero_account_id == "x-bank", "nothing changed"


def test_mapping_needs_the_right_and_one_of_the_companys_xero_accounts(connected):
    entity = connected["entity"]
    rent = _gone(connected, "rent")
    body = {"account_id": str(rent.id), "xero_account_id": str(_copy_in("x-print").id)}
    assert call("post", BASE + "/account", connected["cashier"], entity.id, body).status_code == 403
    import uuid as _uuid

    assert call("post", BASE + "/account", connected["admin"], entity.id,
                {"account_id": str(rent.id), "xero_account_id": str(_uuid.uuid4())}).status_code == 422


# ---- Disconnect while a matching is open (the user, 2026-11-19) -------------------------------------


def test_disconnecting_during_the_first_matching_goes_back_to_minty_on_its_own(minty):
    """A company that never finished its first matching was never connected: Disconnect closes the
    matching, drops its picks and the organisation - it keeps its books in Minty, as before."""
    entity, admin = minty["entity"], minty["admin"]
    assert AccountMatchDraft.objects.filter(entity_id=entity.id).exists()
    resp = call("post", "/api/me/company/xero/disconnect", admin, entity.id)
    assert resp.status_code == 200, resp.content
    entity.refresh_from_db()
    assert (entity.xero_matching, entity.xero_org_id, entity.setup_mode, entity.status) == (
        None, None, "minty", "disconnected")
    assert not AccountMatchDraft.objects.filter(entity_id=entity.id).exists()
    page = call("get", "/api/me/company/integration", admin, entity.id).json()
    assert page["matching"] == {"accounts": False, "contacts": False, "reason": None}


def test_a_disconnected_company_with_a_minty_only_supplier_is_not_matching(connected):
    """Production, 2026-11-23: a connected company disconnected and its Integration card still said
    "Matching isn't finished". A supplier added in Minty stays out of Xero until a publish (C1), so
    the contacts step must only count while someone's Xero connection is in place - a Disconnect,
    which keeps the organisation, ends it."""
    entity, admin = connected["entity"], connected["admin"]
    XeroContactSync.objects.create(entity_id=entity.id, name="Star Ferry Logistics", source="user")
    page = call("get", "/api/me/company/integration", admin, entity.id).json()
    assert page["matching"] == {"accounts": False, "contacts": False, "reason": None}, "connected: nothing pending"

    resp = call("post", "/api/me/company/xero/disconnect", admin, entity.id)
    assert resp.status_code == 200, resp.content
    entity.refresh_from_db()
    assert (str(entity.xero_org_id), entity.status, entity.setup_mode) == (ORG, "disconnected", "xero")
    page = call("get", "/api/me/company/integration", admin, entity.id).json()
    assert page["matching"] == {"accounts": False, "contacts": False, "reason": None}
    assert call("post", BASE + "/contacts", admin, entity.id).status_code == 409


def test_disconnecting_while_changing_the_matches_keeps_the_organisation(connected):
    entity, admin = connected["entity"], connected["admin"]
    assert call("post", BASE + "/change", admin, entity.id).status_code == 200
    resp = call("post", "/api/me/company/xero/disconnect", admin, entity.id)
    assert resp.status_code == 200, resp.content
    entity.refresh_from_db()
    assert (entity.xero_matching, str(entity.xero_org_id), entity.status) == (None, ORG, "disconnected")
    assert not AccountMatchDraft.objects.filter(entity_id=entity.id).exists()


# ---- a reconnect that matches again: every account shown, the matched ones prefilled (the user, 2026-11-24)


def test_a_reconnect_with_a_new_minty_account_shows_every_account_matched_ones_prefilled(connected, xero):
    entity, admin = connected["entity"], connected["admin"]
    extra = own(entity, "6300", "Staff Meals", "EXPENSE", "expense")
    Entity.objects.filter(id=entity.id).update(status="disconnected")
    entity.refresh_from_db()
    reason = matching.needs_matching(entity, ORG)
    assert reason == "new_accounts"
    xero.accounts.append({"AccountID": "x-meals", "Code": "425", "Name": "Staff Meals", "Type": "EXPENSE",
                          "Status": "ACTIVE"})
    with transaction.atomic():
        matching.begin(entity.id, "tok", ORG, reason=reason)

    body = call("get", BASE, admin, entity.id).json()
    assert body["total"] == 10 and body["matched"] == 10 and body["blocking"] == 0
    assert "unmatched" not in [g["key"] for g in body["groups"]], "the new account starts on Minty's guess"
    meals = _rows(body)["Staff Meals"]["pick"]
    assert (meals["xero_account_id"], meals["guess"]) == (str(_copy("x-meals").id), True)
    assert body["guessed"] == 1
    assert _rows(body)["Rent"]["pick"]["xero_account_id"] == str(_copy("x-rent").id), "prefilled"
    assert _rows(body)["Rent"]["pick"]["guess"] is False
    assert body["contacts"]["blocking"] == 0

    connected["extra"] = extra
    assert _pick(connected, "extra", "x-meals").status_code == 200
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content
    extra.refresh_from_db()
    assert (extra.xero_account_id, extra.code, extra.xero_code) == ("x-meals", "6300", "425")
    # the reconnect's batch by its one new link: changed_at is the test transaction's frozen now(),
    # the same for every batch, so "latest" can't tell them apart
    latest = AccountChangeLog.objects.get(entity_id=entity.id, account_id=extra.id)
    assert list(AccountChangeLog.objects.filter(batch_id=latest.batch_id).values_list("account_id", flat=True)) == [
        extra.id], "the prefilled matches write nothing"


# ---- changed while Xero was off: the reconnect matches them again (the user, 2026-11-27) -----------------


def _reconnect(connected, xero):
    """Disconnect (the organisation kept), then the connect's ``needs_matching`` + ``begin``."""
    entity = connected["entity"]
    Entity.objects.filter(id=entity.id).update(status="disconnected")
    entity.refresh_from_db()
    reason = matching.needs_matching(entity, ORG)
    if reason:
        with transaction.atomic():
            matching.begin(entity.id, "tok", ORG, reason=reason)
    return reason


def test_a_reconnect_with_nothing_changed_offline_needs_no_matching(connected, xero):
    assert _reconnect(connected, xero) is None


def test_a_linked_account_changed_offline_opens_the_matching_on_its_own_xero_account(connected, xero):
    """A disconnected company is Minty-only (the user, 2026-11-27): an account linked to Xero edited
    with Xero off is marked (``minty_changed_at``), so the reconnect asks about it - on its own Xero
    account, said so on its row - and Finish clears the mark; the sync then brings Xero's details."""
    entity, admin = connected["entity"], connected["admin"]
    rent = AccountInfo.objects.get(entity_id=entity.id, xero_account_id="x-rent")
    AccountInfo.objects.filter(id=rent.id).update(name="Rent HK", minty_changed_at=timezone.now())
    assert _reconnect(connected, xero) == "new_accounts"

    body = call("get", BASE, admin, entity.id).json()
    rows = _rows(body)
    assert rows["Rent HK"]["pick"]["xero_account_id"] == str(_copy("x-rent").id), "starts on its own"
    assert rows["Rent HK"]["changed_offline"] is True
    assert rows["Petty Cash"]["changed_offline"] is False
    assert body["blocking"] == 0

    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content
    rent.refresh_from_db()
    assert (rent.xero_account_id, rent.minty_changed_at) == ("x-rent", None)
    assert not AccountInfo.objects.filter(entity_id=entity.id, minty_changed_at__isnull=False).exists()


def test_a_linked_contact_changed_offline_is_asked_on_its_own_xero_contact(connected, xero):
    entity, admin = connected["entity"], connected["admin"]
    abc = XeroContactSync.objects.create(entity_id=entity.id, name="ABC Supplies Ltd", source="xero",
                                         xero_contact_id="c-abc", xero_org_id=ORG,
                                         xero_contact_link_id=_contact_copy("c-abc").id,
                                         minty_changed_at=timezone.now())
    assert _reconnect(connected, xero) == "new_accounts", "a contact alone opens the matching"

    contacts = call("get", BASE, admin, entity.id).json()["contacts"]
    suppliers = {r["name"]: r for r in contacts["suppliers"]}
    assert suppliers["ABC Supplies Ltd"]["pick"] == {"xero_contact_id": str(_contact_copy("c-abc").id),
                                                     "auto": True, "new": False}
    assert suppliers["ABC Supplies Ltd"]["changed_offline"] is True
    held = {o["name"]: o["held_by"] for o in contacts["options"]}
    assert held["ABC Supplies"] == "ABC Supplies Ltd", "its own pick, not a contact outside the step"
    assert contacts["blocking"] == 0

    before = ContactChangeLog.objects.filter(entity_id=entity.id).count()
    resp = call("post", BASE + "/finish", admin, entity.id)
    assert resp.status_code == 200, resp.content
    abc.refresh_from_db()
    assert (abc.xero_contact_id, abc.minty_changed_at) == ("c-abc", None)
    assert ContactChangeLog.objects.filter(entity_id=entity.id).count() == before, "a kept link writes nothing"


def test_a_linked_contact_changed_offline_may_go_to_xero_as_a_new_one(connected, xero):
    entity, admin = connected["entity"], connected["admin"]
    abc = XeroContactSync.objects.create(entity_id=entity.id, name="ABC Trading", source="xero",
                                         xero_contact_id="c-abc", xero_org_id=ORG, minty_changed_at=timezone.now())
    _reconnect(connected, xero)
    assert _answer(connected, {"contact_id": str(abc.id), "new": True}).status_code == 200
    assert call("post", BASE + "/finish", admin, entity.id).status_code == 200
    abc.refresh_from_db()
    assert (abc.xero_contact_id, abc.xero_org_id) == (None, None), "Minty puts it in Xero at its first publish"
    assert ContactChangeLog.objects.filter(contact_id=abc.id).values_list("kind", flat=True).get() == "unlinked"


def test_an_unlinked_contact_added_offline_opens_the_matching(connected, xero):
    entity = connected["entity"]
    XeroContactSync.objects.create(entity_id=entity.id, name="Wing Lee Trading", source="user",
                                   minty_changed_at=timezone.now())
    assert _reconnect(connected, xero) == "new_accounts"


# ---- Xero refuses the organisation (production, 2026-12-03) -------------------------------------
# A 403 means the token no longer covers the organisation (a revoked connection, a scope gone): the
# person connects again. Any other failure is Xero being away: try again later.


def _left_disconnected(m):
    """Finished, then left disconnected as the old rule did - the contacts route's Try again."""
    _match_everything(m)
    call("post", BASE + "/finish", m["admin"], m["entity"].id)
    XeroContactSync.objects.create(entity_id=m["entity"].id, name="ABC Supplies", source="user")
    Entity.objects.filter(id=m["entity"].id).update(status="disconnected")


@pytest.mark.parametrize("endpoint", ["/Accounts", "/Contacts"])
def test_refresh_when_xero_is_away_is_a_502(minty, xero, endpoint):
    xero.refuse[endpoint] = 500
    resp = call("post", BASE + "/refresh", minty["admin"], minty["entity"].id)
    if endpoint == "/Accounts":
        assert resp.status_code == 502 and "code" not in resp.json()
    else:  # the contacts are a bonus on Refresh: the chart still comes in
        assert resp.status_code == 200, resp.content


@pytest.mark.parametrize("endpoint", ["/Accounts", "/Contacts"])
def test_refresh_when_xero_refuses_the_organisation_asks_to_connect_again(minty, xero, endpoint):
    xero.refuse[endpoint] = 403
    resp = call("post", BASE + "/refresh", minty["admin"], minty["entity"].id)
    assert resp.status_code == 409
    assert resp.json() == {"error": matching.ACCESS_LOST, "code": matching.RECONNECT}


def test_try_again_when_xero_is_away_is_a_502(minty, xero):
    _left_disconnected(minty)
    xero.refuse["/Contacts"] = 500
    resp = call("post", BASE + "/contacts", minty["admin"], minty["entity"].id)
    assert resp.status_code == 502 and resp.json() == {"error": matching.CONTACTS_UNANSWERED}


def test_try_again_when_xero_refuses_the_organisation_asks_to_connect_again(minty, xero):
    """Production, 2026-12-03 (Company of Friends): Xero answered 403 on /Contacts and the person
    was told Xero was unreachable - twice."""
    _left_disconnected(minty)
    xero.refuse["/Contacts"] = 403
    resp = call("post", BASE + "/contacts", minty["admin"], minty["entity"].id)
    assert resp.status_code == 409
    assert resp.json() == {"error": matching.ACCESS_LOST, "code": matching.RECONNECT}
    assert Entity.objects.get(id=minty["entity"].id).status == "disconnected", "nothing changed"


def test_no_xero_token_asks_to_connect_again_too(minty, xero, monkeypatch):
    monkeypatch.setattr(xero_matching, "resolve_entity_access_token", lambda entity_id: None)
    resp = call("post", BASE + "/refresh", minty["admin"], minty["entity"].id)
    assert resp.status_code == 409
    assert resp.json() == {"error": matching.NO_TOKEN, "code": matching.RECONNECT}


def test_the_connect_and_sync_reads_still_answer_none_on_a_403(xero):
    """Only matching asks for the refusal: the connect's mirror and the syncs keep treating any
    failed read as nothing read."""
    xero.refuse["/Accounts"] = xero.refuse["/Contacts"] = 403
    assert sync.fetch_active_accounts("tok", ORG) is None
    assert sync.fetch_contacts("tok", ORG) is None


# ---- Xero's chart replaced while disconnected (the owner, 2026-12-09) ---------------------------------

#: The same organisation, its chart deleted and made again: other ids, other codes.
CHART_X = [
    {"AccountID": "z-pc", "Code": "100", "Name": "Cash on Hand", "Type": "BANK", "Status": "ACTIVE"},
    {"AccountID": "z-bank", "Code": "101", "Name": "HSBC Operating", "Type": "BANK", "Status": "ACTIVE",
     "BankAccountNumber": "123-456"},
    {"AccountID": "z-office", "Code": "600", "Name": "Office Expenses", "Type": "EXPENSE", "Status": "ACTIVE"},
    {"AccountID": "z-clean", "Code": "620", "Name": "Cleaning & Hygiene", "Type": "OVERHEADS", "Status": "ACTIVE"},
    {"AccountID": "z-sales", "Code": "300", "Name": "Revenue", "Type": "REVENUE", "Status": "ACTIVE"},
    {"AccountID": "z-dir", "Code": "800", "Name": "Director Loan", "Type": "CURRLIAB", "Status": "ACTIVE"},
]


def _replace_chart(m, xero):
    """Disconnected, then the organisation's whole chart A deleted and a chart X made in Xero; the
    company reconnects to the SAME organisation."""
    from minty_db.models import Report, ReportExpense

    from xero.services.disconnect import disconnect_entity_from_xero

    report = Report.objects.create(entity_id=m["entity"].id, transaction_date="2026-12-01")
    ReportExpense.objects.create(report_id=report.id, account_id=m["rent"].id, amount=5)
    disconnect_entity_from_xero(m["entity"].id)
    xero.accounts = [dict(a) for a in CHART_X]
    return report


def test_a_reconnect_to_a_replaced_chart_opens_the_matching_and_keeps_every_chart(connected, xero):
    from minty_db.models import ReportExpense

    entity, admin = connected["entity"], connected["admin"]
    report = _replace_chart(connected, xero)
    before = set(AccountInfo.objects.filter(entity_id=entity.id).values_list("id", "record_status", "status"))
    company = Entity.objects.get(id=entity.id)
    assert matching.needs_matching(company, ORG) is None, "without Xero's chart it can't tell"
    reason = matching.needs_matching(company, ORG, access_token="tok")
    assert reason == "chart_replaced"
    with transaction.atomic():
        matching.begin(entity.id, "tok", ORG, reason=reason)
    assert set(AccountInfo.objects.filter(entity_id=entity.id).values_list("id", "record_status", "status")) == (
        before), "nothing archived or deleted before Finish"
    body = call("get", BASE, admin, entity.id).json()
    assert body["reason"] == "chart_replaced" and body["total"] == 9

    for row, guid in (("petty", "z-pc"), ("bank", "z-bank"), ("rent", "z-office"), ("wages_ft", "z-office"),
                      ("wages_pt", "z-office"), ("unused", "z-office"), ("clean", "z-clean"), ("sales", "z-sales"),
                      ("director", "z-dir")):
        assert _pick_in(connected, row, guid).status_code == 200, row
    done = call("post", BASE + "/finish", admin, entity.id)
    assert done.status_code == 200, done.content

    office = AccountInfo.objects.filter(entity_id=entity.id, xero_account_id="z-office")
    assert sorted(office.values_list("code", flat=True)) == ["469", "6001", "6002", "6999"], "four on one"
    assert set(office.values_list("name", "xero_code", "record_status")) == {("Office Expenses", "600", "active")}
    assert ReportExpense.objects.get(report_id=report.id).account_id == connected["rent"].id, "records stay put"
    chart_a = XeroAccount.objects.filter(entity_id=entity.id, xero_org_id=ORG, xero_guid__startswith="x-")
    assert chart_a.count() == 10 and set(chart_a.values_list("status", flat=True)) == {"DELETED"}, "A is kept"
    assert XeroAccount.objects.filter(entity_id=entity.id, xero_guid__startswith="z-", status="ACTIVE").count() == 6
    old = AccountChangeLog.objects.filter(account_id=connected["rent"].id, kind="unlinked").get()
    assert (old.xero_org_id, old.xero_guid, old.before_code) == (ORG, "x-rent", "469"), "the link to A, logged"
    company = Entity.objects.get(id=entity.id)
    assert (company.xero_matching, company.xero_publish_from) == (None, date(2026, 1, 1)), "publish date kept"
    assert matching.needs_matching(company, ORG, access_token="tok") is None, "finished: nothing to ask"


def test_a_reconnect_to_an_unchanged_chart_asks_nothing(connected, xero):
    from xero.services.disconnect import disconnect_entity_from_xero

    disconnect_entity_from_xero(connected["entity"].id)
    assert matching.needs_matching(Entity.objects.get(id=connected["entity"].id), ORG, access_token="tok") is None


def test_finish_may_share_a_xero_account_an_account_outside_the_matching_uses(connected):
    """An archived account a record uses stays on its Xero account; a matched one may share it."""
    entity, admin = connected["entity"], connected["admin"]
    rent = _gone(connected, "rent")
    AccountInfo.objects.filter(id=rent.id).update(status="ACTIVE")  # archived in Minty only: outside a change
    assert call("post", BASE + "/change", admin, entity.id).status_code == 200
    assert _pick_in(connected, "unused", "x-rent").status_code == 200
    done = call("post", BASE + "/finish", admin, entity.id)
    assert done.status_code == 200, done.content
    assert AccountInfo.objects.get(id=connected["unused"].id).xero_account_id == "x-rent"
    assert AccountInfo.objects.get(id=rent.id).xero_account_id == "x-rent", "the used one keeps its link"


# ---- one row per Xero account, never split (the owner, 2026-12-10) ------------------------------------
# The owner's example: part time + full time on "salary", mpf, bonus; then bonus moves onto salary.
# Here: wages_pt + wages_ft on x-wages (salary), rent on x-rent (mpf), unused on x-lic (bonus).


def _shared_first_match(m):
    for row, guid in (("petty", "x-pc"), ("bank", "x-bank"), ("wages_ft", "x-wages"), ("wages_pt", "x-wages"),
                      ("rent", "x-rent"), ("sales", "x-sales"), ("director", "x-dir"), ("clean", "x-clean"),
                      ("unused", "x-lic")):
        assert _pick(m, row, guid).status_code == 200, row
    _answer_slots(m)
    assert call("post", BASE + "/finish", m["admin"], m["entity"].id).status_code == 200


def _row_of(body, account_id):
    return next(r for g in body["groups"] for r in g["rows"] if str(account_id) in r["account_ids"])


def test_the_first_matching_shows_every_account_and_later_ones_one_row_per_xero_account(minty, xero):
    entity, admin = minty["entity"], minty["admin"]
    first = matching.read(Entity.objects.get(id=entity.id))
    assert first["total"] == 9 and all(len(r["account_ids"]) == 1 for g in first["groups"] for r in g["rows"])

    _shared_first_match(minty)
    body = call("post", BASE + "/change", admin, entity.id).json()
    assert body["total"] == 8 and body["matched"] == 8, "salary's two accounts are one row"
    salary = _row_of(body, minty["wages_ft"].id)
    assert sorted(salary["account_ids"]) == sorted([str(minty["wages_ft"].id), str(minty["wages_pt"].id)])
    assert salary["account_id"] == str(min((minty["wages_ft"], minty["wages_pt"]),
                                           key=lambda a: (a.created_at, str(a.id))).id), "the oldest is the main"
    assert (salary["code"], salary["name"]) == ("477", "Wages and Salaries"), "only Xero's account shows"
    held = {o["name"]: o["held_by"] for o in body["options"]}
    assert held["Wages and Salaries"] == "Wages and Salaries", "the group is named once"

    # bonus moves onto salary: one pick on bonus's row
    lic = _row_of(body, minty["unused"].id)
    moved = call("patch", BASE, admin, entity.id,
                 {"account_id": lic["account_id"], "xero_account_id": str(_copy_in("x-wages").id)})
    assert moved.status_code == 200, moved.content
    batches_before = set(AccountChangeLog.objects.filter(entity_id=entity.id).values_list("batch_id", flat=True))
    assert call("post", BASE + "/finish", admin, entity.id).status_code == 200
    assert AccountInfo.objects.get(id=minty["unused"].id).xero_account_id == "x-wages"
    log = AccountChangeLog.objects.filter(account_id=minty["unused"].id).exclude(batch_id__in=batches_before)
    assert set(log.values_list("kind", "xero_guid")) >= {("unlinked", "x-lic")}, "the history keeps bonus"

    body = call("post", BASE + "/change", admin, entity.id).json()
    assert body["total"] == 7, "salary (3 accounts) and the rest"
    assert len(_row_of(body, minty["unused"].id)["account_ids"]) == 3
    assert "Subscriptions" in {o["name"] for o in body["options"]}, "Xero still has bonus: still pickable"


def test_a_pick_moves_the_whole_group_and_finish_links_every_account(minty, xero):
    entity, admin = minty["entity"], minty["admin"]
    _shared_first_match(minty)
    assert call("post", BASE + "/change", admin, entity.id).status_code == 200
    assert _pick_in(minty, "wages_pt", "x-casual").status_code == 200, "any member's id picks for the group"
    drafts = AccountMatchDraft.objects.filter(account_id__in=[minty["wages_ft"].id, minty["wages_pt"].id])
    assert set(drafts.values_list("xero_account_id", flat=True)) == {_copy_in("x-casual").id} and drafts.count() == 2
    assert call("post", BASE + "/finish", admin, entity.id).status_code == 200
    assert set(AccountInfo.objects.filter(id__in=[minty["wages_ft"].id, minty["wages_pt"].id])
               .values_list("xero_account_id", flat=True)) == {"x-casual"}


def test_a_group_never_finishes_split_old_drafts_are_aligned_to_the_main(minty, xero):
    entity, admin = minty["entity"], minty["admin"]
    _shared_first_match(minty)
    assert call("post", BASE + "/change", admin, entity.id).status_code == 200
    main, other = sorted((minty["wages_ft"], minty["wages_pt"]), key=lambda a: (a.created_at, str(a.id)))
    AccountMatchDraft.objects.filter(account_id=other.id).update(xero_account_id=_copy_in("x-casual").id)
    matching._align_groups(entity.id, ORG, "change")
    assert AccountMatchDraft.objects.get(account_id=other.id).xero_account_id == (
        AccountMatchDraft.objects.get(account_id=main.id).xero_account_id) == _copy_in("x-wages").id


def test_a_replaced_chart_shows_accounts_that_shared_a_gone_xero_account_as_one_row(minty, xero):
    entity = minty["entity"]
    _shared_first_match(minty)
    Entity.objects.filter(id=entity.id).update(xero_publish_from=date(2026, 1, 1))
    _replace_chart(minty, xero)
    company = Entity.objects.get(id=entity.id)
    reason = matching.needs_matching(company, ORG, access_token="tok")
    assert reason == "chart_replaced"
    with transaction.atomic():
        matching.begin(entity.id, "tok", ORG, reason=reason)
    body = matching.read(Entity.objects.get(id=entity.id))
    assert body["total"] == 8
    assert len(_row_of(body, minty["wages_pt"].id)["account_ids"]) == 2


def test_mapping_one_account_again_moves_its_group(minty, xero):
    entity = minty["entity"]
    _shared_first_match(minty)
    page = matching.read_one(Entity.objects.get(id=entity.id), minty["wages_pt"].id)
    assert sorted(page["row"]["account_ids"]) == sorted([str(minty["wages_ft"].id), str(minty["wages_pt"].id)])
    matching.map_one(Entity.objects.get(id=entity.id), minty["wages_pt"].id, _copy_in("x-casual").id,
                     minty["admin"].id)
    assert set(AccountInfo.objects.filter(id__in=[minty["wages_ft"].id, minty["wages_pt"].id])
               .values_list("xero_account_id", flat=True)) == {"x-casual"}
