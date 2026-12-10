"""Matching a company's own accounts to Xero when a company that kept its books in Minty connects
Xero (Settings Phase 2, 2026-11-11; Minty ``docs/modernisation/xero_optional_database.md`` §4 -
decisions 5/5a/6/9/12/13/18; Figma 353:999 frames SET-1b, 3, 3b, 4, 5).

Before this, the connect's mirror deleted every account with no Xero id - all of a Minty company's
own accounts - and every supplier with no organisation, leaving its expenses, daily-closing
accounts and sales methods pointing at nothing.

**Begin** (``begin``, in the connect's transaction): the organisation is recorded, the company stays
``disconnected`` and ``setup_mode`` ``minty``; only the Xero copies (``xero_account`` /
``xero_contact``) are filled, and each own account whose code AND type equal a Xero account's is
picked automatically (``account_match_draft``, ``picked_by`` NULL); every other account starts on
Minty's closest Xero account by name (``auto_fill``, the user, 2026-11-25), for the person to check.
Pending while setup_mode is
``minty``, an organisation is set and own accounts remain (``accounts_pending``).

**Picks** (``pick``) save at once, so matching can be finished later. **Every account needs a
Xero account** (the user, 2026-11-24): used or not - nothing is archived any more. Accounts are never
merged, but several may share one Xero account (the owner, 2026-12-09: many Minty accounts to one Xero
account, each keeping its row, Minty code and records); a Xero BANK account takes one only
(``BANK_TAKEN``). An account with no counterpart in Xero is added there, then Refresh. **Finish** (``finish``) is the replace, one transaction: refused while any account has no
pick; each picked account takes Xero's link, Xero code, name and type IN PLACE, so every expense,
daily-closing account and sales method keeps pointing at it - its Minty code (``code``) stays beside
the Xero code (``xero_code``; minty-db v0.18); the bill codes and bill lines follow the Xero code;
every change is logged (``account_change_log``, one batch); ``setup_mode`` becomes ``xero`` and
``xero_publish_from`` today (the day Finish ran; no longer a publish cut-off - owner, 2026-11-18).

**Contacts** (the user, 2026-11-24: a step before Finish, not a warning after it). Each supplier not
yet in the organisation takes a Xero contact (the one of its name is picked for it -
``minty_shared.names``) or stays new: Minty puts it in Xero at its first publish (C1; connecting
creates nothing in Xero, C2). Each daily-closing contact still empty takes a Xero contact (Xero's
books need all three; ``pettycash_contacts_missing``). Picks save at once (``contact_match_draft``),
Finish is refused while one has no answer, and Finish applies them in its transaction: linked
(``contact_change_log``) and the daily-closing slots set. Matching never merges (the user,
2026-11-25): a Xero contact another Minty contact already has is shown held and refused
(``merge.CONTACT_TAKEN``) - the person merges the two contacts first.

**Phase 3 (owner, 2026-11-12).** ``entities.xero_matching`` (minty-db v0.6) marks an open matching
and why: ``first`` (the above), ``new_accounts`` (a reconnect to the same organisation found accounts
made in Minty meanwhile), ``new_org`` (a reconnect to another organisation: every account matched
again from scratch, nothing mirrored, archived or deleted before Finish), ``change`` (the matches
changed on the same page, prefilled; the company stays connected) or ``chart_replaced`` (the owner,
2026-12-09: a reconnect to the same organisation whose chart no longer has a Xero account the
company's accounts are on - its chart deleted and made again while disconnected; matched as
``new_org``, the old chart's copies kept ``DELETED`` and each old link logged ``unlinked``). The scope is every active account
(for ``first``, Phase 2's own accounts); the ones already linked to the current organisation come
prefilled, and the page lists the ones still to match first (the user, 2026-11-24). Finish relinks
only what changed, may swap two accounts' Xero accounts, clears the marker,
and resets ``xero_publish_from`` to today for ``first``/``new_org`` but keeps it for
``new_accounts``/``change``.
While a matching is open the sync refreshes only the Xero copies (``sync.sync_company``).
"""

from __future__ import annotations

import difflib
import logging
import re
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from django.db import connection, transaction
from django.db.models import Max, Q
from django.utils import timezone
from minty_db.models import (
    AccountChangeLog,
    AccountInfo,
    AccountMatchDraft,
    AccountModule,
    BillLine,
    ContactChangeLog,
    ContactMatchDraft,
    Entity,
    EntityAccountXero,
    EntityBillAccountXero,
    EntityPettycashSettings,
    XeroAccount,
    XeroContact,
    XeroContactSync,
)
from minty_shared import names

from xero.services import bill_text, sync, usage
from xero.services.connect import MirrorFailed

logger = logging.getLogger("minty-accounts-api")

HK = ZoneInfo("Asia/Hong_Kong")

#: Xero's account type -> Minty's (the schema's ``account_type_from_xero``, for the same rows).
TYPE_FROM_XERO = {
    "BANK": "bank", "CURRENT": "current", "FIXED": "fixed", "INVENTORY": "inventory",
    "NONCURRENT": "noncurrent", "PREPAYMENT": "prepayment", "CURRLIAB": "current_liability",
    "LIABILITY": "liability", "TERMLIAB": "term_liability", "EQUITY": "equity", "SALES": "sales",
    "REVENUE": "revenue", "OTHERINCOME": "other_income", "DIRECTCOSTS": "direct_costs",
    "EXPENSE": "expense", "OVERHEADS": "overheads", "DEPRECIATN": "depreciation",
    "WAGESEXPENSE": "expense", "SUPERANNUATIONEXPENSE": "expense", "PAYGLIABILITY": "current_liability",
    "SUPERANNUATIONLIABILITY": "current_liability",
}
CLASS_OF = {
    **dict.fromkeys(("bank", "current", "fixed", "inventory", "noncurrent", "prepayment"), "asset"),
    **dict.fromkeys(("current_liability", "liability", "term_liability"), "liability"),
    "equity": "equity",
    **dict.fromkeys(("sales", "revenue", "other_income"), "revenue"),
    **dict.fromkeys(("direct_costs", "expense", "overheads", "depreciation"), "expense"),
}
#: The matching page's groups (frame 3), in order.
GROUPS = (
    ("cash_bank", "Bank"),  # as the Chart of accounts card says (the user, 2026-12-10)
    ("sales", "Sales"),
    ("cost_of_sales", "Cost of what you sell"),
    ("running", "Running the business"),
    ("owed", "Owed to the director"),
    ("other", "Other"),
)

UNMATCHED = (
    "Accounts still to match: {n}. Choose a Xero account for each one, or add the missing ones in Xero and "
    "refresh."
)
#: A Xero BANK account is matched to one account only (the owner, 2026-12-09); any other may be shared.
BANK_TAKEN = "{other} already has that Xero bank account, and a bank account is matched to one account only. " \
    "Choose a different one."
BANK_SHARED = "A Xero bank account is matched to one account only. Choose a different one for each."
CONTACTS_UNMATCHED = "Contacts still to choose: {n}. Choose a Xero contact for each one to finish."
CONTACT_NOT_OWN = "That contact isn't one to choose here. Reload the page and try again."
NOT_A_CONTACT = "Choose one of your Xero contacts."
SLOT_NEEDS_XERO = "Daily closing needs a contact that's in Xero. Choose one from the list."
CONTACT_GONE = "Some of the Xero contacts you picked are no longer in Xero. Refresh from Xero and pick again."
PICK_GONE = "Some of the Xero accounts you picked are no longer in Xero. Refresh from Xero and pick again."
NOT_PENDING = "This entity has nothing to match with Xero."
NOT_OWN = "That account isn't one to match. Reload the page and try again."
WRONG_KIND = "That Xero account can't be used for this one. Choose one from the list."
NO_TOKEN = "Xero needs to be connected again. Sign in to Xero once more to carry on."
NOT_CONNECTED = "Connect this entity to Xero before changing its matches."
ALREADY_OPEN = "Finish the matching that's already open before changing the matches."
NOT_CHANGING = "There's no change of matches to cancel."
#: Why a matching is open (``entities.xero_matching``).
REASONS = ("first", "new_accounts", "new_org", "change", "chart_replaced")
CONTACTS_UNANSWERED = "Xero didn't send your contacts just now. Mind trying again in a moment?"
#: Xero answered 403 (production, 2026-12-03): connecting again is the way on, not waiting.
ACCESS_LOST = "Xero no longer lets Minty read this organisation. Connect to Xero again to carry on."
#: The refusal's ``code`` when connecting to Xero again is the way on (minty-web shows Connect to Xero).
RECONNECT = "xero_reconnect"
#: Daily closing moves cash from the float to the bank: they are two accounts (onboarding's
#: accounting.SAME_BANK), so they never share a Xero account - combining would make them one.
SAME_BANK = (
    "Petty cash and the bank you deposit into can't be the same Xero account. "
    "Choose a different one for each."
)


class Refused(Exception):
    """A refusal with its sentence and status (the hub answers ``{"error": ...}``, plus ``code``
    when it has one)."""

    def __init__(self, message: str, status: int = 409, code: str | None = None):
        super().__init__(message)
        self.message, self.status, self.code = message, status, code


# ---- reading -----------------------------------------------------------------------------------


def own_accounts(entity_id):
    """The company's own accounts still to match: active, no Xero id, not combined away."""
    return AccountInfo.objects.filter(
        entity_id=entity_id, xero_account_id__isnull=True, merged_into__isnull=True
    ).exclude(record_status="archived")


def own_suppliers(entity_id, org=None):
    """The company's suppliers still to link: active, not combined away, with no Xero id - or, given
    the current organisation, one of another organisation (Phase 3: a new organisation), archived ones
    included while a record uses them (the user, 2026-11-25: no record keeps the old organisation's)."""
    unlinked = Q(xero_contact_id__isnull=True) | Q(xero_contact_id="")
    active = XeroContactSync.objects.filter(entity_id=entity_id, merged_into__isnull=True)
    if not org:
        return active.exclude(record_status="archived").filter(unlinked)
    other_org = Q(xero_org_id__isnull=False) & ~Q(xero_org_id=str(org))
    archived_in_use = (Q(record_status="archived") & other_org & ~Q(xero_contact_id="")
                       & Q(xero_contact_id__isnull=False) & Q(id__in=usage.used_contact_ids(entity_id)))
    return active.filter((~Q(record_status="archived") & (unlinked | other_org)) | archived_in_use)


def changed_offline(entity_id):
    """The accounts and contacts changed in Minty while Xero was off (``minty_changed_at``; the user,
    2026-11-27): a disconnected company is Minty-only, so its rows - linked ones too - are added and
    edited there; the reconnect's matching asks about them and Finish clears the mark."""
    accounts = AccountInfo.objects.filter(entity_id=entity_id, minty_changed_at__isnull=False,
                                          merged_into__isnull=True).exclude(record_status="archived")
    contacts = XeroContactSync.objects.filter(entity_id=entity_id, minty_changed_at__isnull=False,
                                              merged_into__isnull=True).exclude(record_status="archived")
    return accounts, contacts


def _active_accounts(entity_id):
    """Every account a matching may touch: active, not combined away, not archived in Xero."""
    return (AccountInfo.objects.filter(entity_id=entity_id, merged_into__isnull=True)
            .exclude(record_status="archived").exclude(status="ARCHIVED"))


def scope_accounts(entity_id, org, reason):
    """The accounts a matching for ``reason`` covers. ``first``: the company's own accounts (Phase 2 -
    in Minty's books, every one); any other: every active account (the user, 2026-11-24: every account
    needs a Xero account, and a reconnect shows them all - those linked to ``org`` prefilled).
    ``new_org`` also covers each archived account a record uses (the user, 2026-11-25: the chart is the
    current organisation's), so none is left on the old organisation's Xero account."""
    if reason == "first" or not reason:
        return own_accounts(entity_id)
    if reason in ("new_org", "chart_replaced"):
        archived_in_use = Q(id__in=usage.used_account_ids(entity_id)) & (
            Q(record_status="archived") | Q(status="ARCHIVED"))
        return AccountInfo.objects.filter(entity_id=entity_id, merged_into__isnull=True).filter(
            Q(id__in=_active_accounts(entity_id).values("id")) | archived_in_use)
    return _active_accounts(entity_id)


def needs_matching(entity: Entity, tenant_id=None, access_token=None) -> str | None:
    """Why a connect to ``tenant_id`` must match first, or None (the mirror, as before): the company
    keeps its books in Minty with its own accounts (``first``); it had another organisation
    (``new_org``); or, the same organisation, accounts were made in Minty meanwhile, or accounts or
    contacts were added or changed while Xero was off (``new_accounts``; the user, 2026-11-27); or,
    given ``access_token``, Xero's chart no longer has an account the company's accounts are on
    (``chart_replaced``; the owner, 2026-12-09 - the Xero copies are refreshed to tell)."""
    if entity.setup_mode == "minty" and own_accounts(entity.id).exists():
        return "first"
    if not tenant_id or not entity.xero_org_id:
        return None
    if str(entity.xero_org_id) != str(tenant_id):
        return "new_org" if scope_accounts(entity.id, tenant_id, "new_org").exists() else None
    if _switch_unfinished(entity.id, tenant_id):
        return "new_org"
    if entity.setup_mode == "xero":
        accounts, contacts = changed_offline(entity.id)
        if own_accounts(entity.id).exists() or accounts.exists() or contacts.exists():
            return "new_accounts"
    if access_token:
        _fill_copies(entity.id, access_token, tenant_id)
        if _chart_replaced(entity.id, tenant_id):
            return "chart_replaced"
    return None


def _chart_replaced(entity_id, org) -> bool:
    """An account a matching would ask (active, or archived with a record on it) is on a Xero account
    ``org``'s chart no longer has (the copies, just refreshed: gone ones are ``DELETED``)."""
    live = XeroAccount.objects.filter(entity_id=entity_id, xero_org_id=str(org), status="ACTIVE").values("xero_guid")
    return (scope_accounts(entity_id, org, "chart_replaced").exclude(xero_account_id__isnull=True)
            .exclude(xero_account_id="").exclude(xero_account_id__in=live).exists())


def _bank(copy: XeroAccount) -> bool:
    """A Xero BANK account: matched to one account only (the owner, 2026-12-09)."""
    return _copy_type(copy) == "bank"


def _switch_unfinished(entity_id, org) -> bool:
    """A switch to ``org`` that never finished: an active account still linked to ANOTHER organisation.
    A Disconnect closes the new organisation's matching but keeps the new organisation (Company of
    Friends, 2026-12-03), so without this the next connect sees "the same organisation" and only syncs,
    deleting what that organisation lacks. Only Finish moves accounts to the new organisation, so none
    is left on another one in a finished company. Contacts are no sign: older switches left some."""
    other = XeroAccount.objects.filter(entity_id=entity_id).exclude(xero_org_id=str(org)).values("id")
    return (_active_accounts(entity_id).exclude(xero_account_id__isnull=True).exclude(xero_account_id="")
            .filter(xero_account_link_id__in=other).exists())


def accounts_pending(entity: Entity) -> bool:
    """A matching is open (``entities.xero_matching``)."""
    return entity.xero_matching in REASONS


def contacts_pending(entity: Entity) -> bool:
    """The accounts are matched (Finish ran: ``xero_publish_from`` set, no matching open) and some
    suppliers aren't in this organisation yet, so the company is still disconnected - while someone's
    Xero connection is in place (``connected_by_user_id``, set by the connect). A Disconnect clears it
    and keeps the organisation: that company is disconnected, not matching (production, 2026-11-23)."""
    return (entity.setup_mode == "xero" and bool(entity.xero_org_id) and entity.status != "connected"
            and entity.connected_by_user_id is not None
            and not entity.xero_matching and entity.xero_publish_from is not None
            and own_suppliers(entity.id, entity.xero_org_id).exists())


def pending(entity: Entity) -> bool:
    return accounts_pending(entity) or contacts_pending(entity)


def _minty_type(account: AccountInfo) -> str | None:
    return account.account_type or TYPE_FROM_XERO.get((account.type or "").strip().upper())


def _class(minty_type: str | None) -> str | None:
    return CLASS_OF.get(minty_type or "")


def _group(minty_type: str | None) -> str:
    if minty_type == "bank":
        return "cash_bank"
    if minty_type in ("sales", "revenue", "other_income"):
        return "sales"
    if minty_type == "direct_costs":
        return "cost_of_sales"
    if minty_type in ("expense", "overheads", "depreciation"):
        return "running"
    if minty_type in ("current_liability", "liability", "term_liability"):
        return "owed"
    return "other"


def _code(account: AccountInfo) -> str:
    return (account.code or account.xero_code or "").strip()


def _copies(entity_id, org) -> list[XeroAccount]:
    return list(XeroAccount.objects.filter(entity_id=entity_id, xero_org_id=str(org), status="ACTIVE")
                .order_by("code", "name"))


def _copy_type(copy: XeroAccount) -> str | None:
    return TYPE_FROM_XERO.get((copy.xero_type or "").strip().upper())


def _fits(account_type: str | None, copy: XeroAccount) -> bool:
    """A Xero account this one may be matched to: a bank only to a bank (daily closing moves money
    through it), anything else to one of the same class."""
    copy_type = _copy_type(copy)
    if account_type == "bank" or copy_type == "bank":
        return account_type == copy_type
    return _class(account_type) is not None and _class(account_type) == _class(copy_type)


def _similar(a: str, b: str) -> float:
    return difflib.SequenceMatcher(None, (a or "").strip().lower(), (b or "").strip().lower()).ratio()


#: Words that say nothing about which account it is.
_FILLER = frozenset({"expense", "and", "the", "of", "fee", "cost", "account", "a", "c"})
#: Words that name the same account (after the plural is cut), each to one word (the user, 2026-11-25).
_SYNONYMS = {
    "wage": "salary", "payroll": "salary",
    "maintenance": "repair", "fixation": "repair",
    "advertising": "marketing", "advertisement": "marketing", "promotion": "marketing",
    "telephone": "phone", "mobile": "phone",
    "transportation": "transport", "delivery": "transport", "courier": "transport",
    "rental": "rent",
    "entertainment": "meal",
    "travelling": "travel", "traveling": "travel",
    "employee": "staff",
    "benefit": "welfare",
}


def _stem(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _key_words(name: str) -> list[str]:
    """The words that tell an account apart, in order: filler left out, plurals cut, synonyms as one."""
    words = (_stem(w) for w in re.findall(r"[a-z0-9]+", (name or "").lower()))
    return list(dict.fromkeys(_SYNONYMS.get(w, w) for w in words if w not in _FILLER))


def name_score(a: str, b: str) -> float:
    """How alike two account names are, 0..1: the better of their words and their letters, both
    without the filler ("Wages and Salaries" ~ "Salaries - full time"; "Packaging expense" is nearer
    "Packaging materials" than "Training expense"). A name of filler only is compared as it is."""
    words_a, words_b = _key_words(a), _key_words(b)
    if not words_a or not words_b:
        return _similar(a, b)
    shared = len(set(words_a) & set(words_b))
    return max(_similar(" ".join(words_a), " ".join(words_b)), 2 * shared / (len(words_a) + len(words_b)))


def _same_number(account: AccountInfo, copy: XeroAccount) -> bool:
    number = (account.bank_account_number or "").strip()
    return bool(number) and number == (copy.bank_account_number or "").strip()


def _rank(account: AccountInfo, account_type, copy: XeroAccount) -> tuple:
    """How well ``copy`` fits ``account``, larger first: a bank's own number, then the name, then the
    same type over the same class, then the letters alone."""
    return (_same_number(account, copy), name_score(account.name, copy.name), _copy_type(copy) == account_type,
            _similar(account.name, copy.name))


def _suggestion(account: AccountInfo, copies: list[XeroAccount]) -> XeroAccount | None:
    """A pair Minty suggests for a row still empty: a bank by its account number, else a fitting
    account with a similar name."""
    account_type = _minty_type(account)
    best = max((c for c in copies if _fits(account_type, c)), key=lambda c: _rank(account, account_type, c),
               default=None)
    if best is None:
        return None
    number, score, _same, _letters = _rank(account, account_type, best)
    return best if number or score >= 0.6 else None


def _is_guess(account: AccountInfo, copy: XeroAccount, draft: AccountMatchDraft) -> bool:
    """A pick Minty made by name (``auto_fill``), for the person to check - not the account's own
    link, not the same code and type (``auto_pick``), not the person's own pick."""
    if draft.picked_by is not None or (account.xero_account_id or "") == copy.xero_guid:
        return False
    codes = {c for c in ((account.xero_code or "").strip(), (account.code or "").strip()) if c}
    return not (copy.code in codes and _copy_type(copy) == _minty_type(account))


def _prefill_links(entity_id, org, accounts) -> int:
    """Each account already linked to one of ``org``'s Xero accounts starts on it (a reconnect or a
    change shows it matched; the user, 2026-11-24). Existing picks are kept."""
    copies = {c.xero_guid: c for c in XeroAccount.objects.filter(entity_id=entity_id, xero_org_id=str(org),
                                                                   status="ACTIVE")}
    drafts = AccountMatchDraft.objects.filter(entity_id=entity_id)
    picked = set(drafts.values_list("account_id", flat=True))
    held = set(drafts.values_list("xero_account_id", flat=True))
    made = 0
    for account in accounts:
        copy = copies.get(account.xero_account_id or "")
        if copy is not None and account.id not in picked and not (_bank(copy) and copy.id in held):
            AccountMatchDraft.objects.create(account_id=account.id, entity_id=entity_id, xero_account_id=copy.id,
                                             picked_by=None)
            held.add(copy.id)
            made += 1
    return made


def auto_pick(entity_id, org, reason="first") -> int:
    """Pick each account in the matching's scope whose code and type equal one Xero account's
    (decision: same code, same type = no question) - by its Xero code, else its Minty code - when no
    other account has that Xero account. Existing picks are kept."""
    drafts = AccountMatchDraft.objects.filter(entity_id=entity_id)
    picked = set(drafts.values_list("account_id", flat=True))
    held = set(drafts.values_list("xero_account_id", flat=True))
    by_key: dict = {}
    for copy in _copies(entity_id, org):
        if copy.code:
            by_key.setdefault((copy.code, _copy_type(copy)), copy)
    made = 0
    for account in scope_accounts(entity_id, org, reason):
        if account.id in picked:
            continue
        for code in dict.fromkeys(c for c in ((account.xero_code or "").strip(), (account.code or "").strip()) if c):
            copy = by_key.get((code, _minty_type(account)))
            if copy is not None and copy.id not in held:
                AccountMatchDraft.objects.create(account_id=account.id, entity_id=entity_id,
                                                 xero_account_id=copy.id, picked_by=None)
                held.add(copy.id)
                made += 1
                break
    return made


def auto_fill(entity_id, org, reason="first") -> int:
    """Every account still empty starts on Minty's best guess (the user, 2026-11-25: matching each by
    hand took too long; the person checks each and may change it). Best pairs first over the whole
    chart, so each Xero account goes to the account it fits best and only once (accounts are never
    merged, and petty cash and the bank stay apart); a Xero account the matching already gives away is
    never taken. An account nothing in Xero fits stays empty. Runs when a matching opens (``begin``,
    ``start_change``), never on Refresh, so a row the person emptied stays empty."""
    drafts = AccountMatchDraft.objects.filter(entity_id=entity_id)
    picked = set(drafts.values_list("account_id", flat=True))
    held = set(drafts.values_list("xero_account_id", flat=True))
    free = [c for c in _copies(entity_id, org) if c.id not in held]
    pairs = []
    for account in scope_accounts(entity_id, org, reason):
        if account.id in picked:
            continue
        account_type = _minty_type(account)
        pairs += [(_rank(account, account_type, c), c.code or "", c.name or "", account, c)
                  for c in free if _fits(account_type, c)]
    pairs.sort(key=lambda p: (tuple(-x for x in p[0]), p[1], p[2]))
    made = 0
    for _rank_of, _code_of, _name_of, account, copy in pairs:
        if account.id in picked or copy.id in held:
            continue
        AccountMatchDraft.objects.create(account_id=account.id, entity_id=entity_id, xero_account_id=copy.id,
                                         picked_by=None)
        picked.add(account.id)
        held.add(copy.id)
        made += 1
    return made


# ---- the contacts step ----------------------------------------------------------------------------------


def contact_scope(entity_id, org, reason) -> tuple[list, list[str]]:
    """What the contacts step asks (the user, 2026-11-24): the suppliers not yet in ``org`` and daily
    closing's contacts still empty. A change of the matches is about the accounts: it asks nothing."""
    if reason == "change" or not org:
        return [], []
    _accounts, marked = changed_offline(entity_id)
    suppliers = own_suppliers(entity_id, org) | marked.filter(xero_org_id=str(org))
    return list(suppliers.distinct().order_by("name", "id")), pettycash_contacts_missing(entity_id)


def _contact_copies(entity_id, org) -> list[XeroContact]:
    return list(XeroContact.objects.filter(entity_id=entity_id, xero_org_id=str(org), status="ACTIVE")
                .order_by("name", "xero_guid"))


def _contact_drafts(entity_id, suppliers, slots) -> tuple[dict, dict]:
    """The contacts step's picks still in its scope: by supplier, and by daily-closing slot."""
    ids = {s.id for s in suppliers}
    by_contact, by_slot = {}, {}
    for draft in ContactMatchDraft.objects.filter(entity_id=entity_id):
        if draft.contact_id in ids:
            by_contact[draft.contact_id] = draft
        elif draft.slot in slots:
            by_slot[draft.slot] = draft
    return by_contact, by_slot


def _drop_stale_contact_drafts(entity_id, org, reason) -> None:
    suppliers, slots = contact_scope(entity_id, org, reason)
    by_contact, by_slot = _contact_drafts(entity_id, suppliers, slots)
    keep = [d.id for d in (*by_contact.values(), *by_slot.values())]
    ContactMatchDraft.objects.filter(entity_id=entity_id).exclude(id__in=keep).delete()


def _holders(entity_id, org):
    """The Minty contacts that hold a Xero contact of ``org``: linked to that organisation (or to none
    recorded, the older links). A link to ANOTHER organisation holds nothing here - its contact is being
    matched again in this step, and a new organisation can carry the old one's contact ids (Xero demo
    companies are copies of one template: Company of Friends, 2026-12-03)."""
    return XeroContactSync.objects.filter(entity_id=entity_id).filter(
        Q(xero_org_id=str(org)) | Q(xero_org_id__isnull=True))


def _held_contacts(entity_id, org, suppliers, by_contact) -> tuple[dict, dict]:
    """Who already has each Xero contact (matching and merging are separate - the user, 2026-11-25):
    by Xero id, the Minty contact linked to it (outside the step); by copy id, the supplier whose pick
    it is. Such a contact is never picked for another supplier - the person merges the two first."""
    in_scope = {s.id for s in suppliers}
    linked = {r.xero_contact_id: r for r in _holders(entity_id, org).exclude(
        xero_contact_id__isnull=True).exclude(xero_contact_id="").exclude(id__in=in_scope)}
    names_of = {s.id: s.name for s in suppliers}
    picked = {d.xero_contact_id: names_of[cid] for cid, d in by_contact.items() if d.xero_contact_id}
    return linked, picked


def _prefill_contact_links(entity_id, org, reason) -> int:
    """Each contact the step asks that is already linked to one of ``org``'s Xero contacts (changed
    while Xero was off; the user, 2026-11-27) starts on it, as ``_prefill_links`` does for accounts.
    Existing picks are kept."""
    suppliers, slots = contact_scope(entity_id, org, reason)
    by_contact, _ = _contact_drafts(entity_id, suppliers, slots)
    copies = {c.xero_guid: c for c in _contact_copies(entity_id, org)}
    taken = {d.xero_contact_id for d in by_contact.values() if d.xero_contact_id}
    made = 0
    for supplier in suppliers:
        copy = copies.get(supplier.xero_contact_id or "")
        if supplier.id not in by_contact and copy is not None and copy.id not in taken:
            ContactMatchDraft.objects.create(entity_id=entity_id, contact_id=supplier.id, xero_contact_id=copy.id,
                                             picked_by=None)
            taken.add(copy.id)
            made += 1
    return made


def auto_pick_contacts(entity_id, org, reason="first") -> int:
    """Each supplier without a pick takes the Xero contact of its name (case, spaces and punctuation
    ignored), when there is one and no other contact has it."""
    suppliers, slots = contact_scope(entity_id, org, reason)
    by_contact, _ = _contact_drafts(entity_id, suppliers, slots)
    linked, picked = _held_contacts(entity_id, org, suppliers, by_contact)
    by_name: dict = {}
    for copy in _contact_copies(entity_id, org):
        key = names.name_key(copy.name)
        if key:
            by_name.setdefault(key, copy)
    made = 0
    for supplier in suppliers:
        copy = by_name.get(names.name_key(supplier.name) or None)
        if (supplier.id not in by_contact and copy is not None and copy.xero_guid not in linked
                and copy.id not in picked):
            ContactMatchDraft.objects.create(entity_id=entity_id, contact_id=supplier.id, xero_contact_id=copy.id,
                                             picked_by=None)
            picked[copy.id] = supplier.name
            made += 1
    return made


def _contacts_blocking(entity_id, org, reason) -> int:
    suppliers, slots = contact_scope(entity_id, org, reason)
    by_contact, by_slot = _contact_drafts(entity_id, suppliers, slots)
    return (len(suppliers) - len(by_contact)) + (len(slots) - len(by_slot))


def read_contacts(entity: Entity) -> dict:
    """The contacts step: each supplier and daily-closing contact to answer, its pick, the Xero
    contacts to pick from - each with ``held_by``, the contact that already has it (a supplier can't
    pick one another contact has; a daily-closing slot can)."""
    org, reason = entity.xero_org_id, entity.xero_matching
    suppliers, slots = contact_scope(entity.id, org, reason)
    by_contact, by_slot = _contact_drafts(entity.id, suppliers, slots)
    linked, picked = _held_contacts(entity.id, org, suppliers, by_contact)

    def held_by(copy):
        holder = linked.get(copy.xero_guid)
        return holder.name if holder is not None else picked.get(copy.id)

    def answer(draft):
        if draft is None:
            return None
        return {"xero_contact_id": str(draft.xero_contact_id) if draft.xero_contact_id else None,
                "auto": draft.picked_by is None, "new": bool(draft.add_to_xero)}

    return {
        "required": reason != "change",
        "suppliers": [{"contact_id": str(s.id), "name": s.name, "pick": answer(by_contact.get(s.id)),
                       "changed_offline": s.minty_changed_at is not None} for s in suppliers],
        "slots": [{"slot": slot, "pick": answer(by_slot.get(slot))} for slot in slots],
        "options": [{"id": str(c.id), "name": c.name, "held_by": held_by(c)}
                    for c in (_contact_copies(entity.id, org) if suppliers or slots else [])],
        "blocking": (len(suppliers) - len(by_contact)) + (len(slots) - len(by_slot)),
    }


def _main_key(account: AccountInfo):
    """The group's main comes first: the oldest account (Petty Cash's and Payment Request's rule)."""
    return (account.created_at is None, account.created_at or 0, str(account.id))


def _groups(accounts) -> list[list[AccountInfo]]:
    """The matching's rows (the owner, 2026-12-10): accounts sharing a stored Xero link - Xero still
    has it or not - are one group for good, never split; an account with no link is a group of its
    own. Groups keep the first member's place in ``accounts``; each group's main is first."""
    by_link: dict = {}
    out: list[list[AccountInfo]] = []
    for account in accounts:
        link = account.xero_account_id or ""
        if link and link in by_link:
            by_link[link].append(account)
            continue
        group = [account]
        out.append(group)
        if link:
            by_link[link] = group
    for group in out:
        group.sort(key=_main_key)
    return out


def _group_of(scope, account: AccountInfo) -> list[AccountInfo]:
    """``account``'s group within a matching's ``scope`` (a queryset), main first."""
    if not account.xero_account_id:
        return [account]
    return sorted(scope.filter(xero_account_id=account.xero_account_id), key=_main_key) or [account]


def _align_groups(entity_id, org, reason) -> int:
    """Give every account of a group its main's pick (else the earliest pick any member has; none:
    none), so a group never finishes split (the owner, 2026-12-10). Runs after the automatic picks,
    which go account by account."""
    drafts = {d.account_id: d for d in AccountMatchDraft.objects.filter(entity_id=entity_id)}
    changed = 0
    for group in _groups(scope_accounts(entity_id, org, reason)):
        if len(group) < 2:
            continue
        lead = drafts.get(group[0].id) or min(
            (drafts[a.id] for a in group if a.id in drafts), key=lambda d: (d.picked_at, str(d.account_id)),
            default=None)
        for account in group:
            mine = drafts.get(account.id)
            if lead is None or (mine is not None and mine.xero_account_id == lead.xero_account_id):
                continue
            AccountMatchDraft.objects.update_or_create(
                account_id=account.id,
                defaults={"entity_id": entity_id, "xero_account_id": lead.xero_account_id,
                          "picked_by": lead.picked_by})
            changed += 1
    return changed


def read(entity: Entity) -> dict:
    """The matching page (frame 3): the accounts still to match first, then the matched ones in their
    groups, each with its pick or suggestion, whether a record uses it, conflicts; the Xero accounts to
    pick from and which account has each; the contacts step."""
    org = entity.xero_org_id
    copies = _copies(entity.id, org) if org else []
    by_id = {c.id: c for c in copies}
    accounts = sorted(scope_accounts(entity.id, org, entity.xero_matching),
                      key=lambda a: ([k for k, _t in GROUPS].index(_group(_minty_type(a))), _shown_code(a), a.name or ""))
    in_scope = {a.id for a in accounts}
    drafts = {d.account_id: d for d in AccountMatchDraft.objects.filter(entity_id=entity.id)
              if d.account_id in in_scope}
    holder: dict = {}  # each Xero account's picks: several may share one, a bank one only
    for d in sorted(drafts.values(), key=lambda d: (d.picked_at, str(d.account_id))):
        holder.setdefault(d.xero_account_id, []).append(d.account_id)
    rows_of = _groups(accounts)
    main_of = {a.id: group[0] for group in rows_of for a in group}
    used = usage.used_account_ids(entity.id)
    titles = dict(GROUPS)
    unmatched: list = []
    groups = {key: [] for key, _title in GROUPS}
    matched = guessed = 0
    for members in rows_of:
        account = members[0]  # the group's main: its pick, name and code stand for the row
        account_type = _minty_type(account)
        draft = drafts.get(account.id) or next((drafts[a.id] for a in members if a.id in drafts), None)
        copy = by_id.get(draft.xero_account_id) if draft else None
        same_code = [c for c in copies if c.code and c.code == _code(account)]
        # Same code, another type: listed, never picked; the person decides (design doc §4 rule 2).
        conflict = next((c for c in same_code if _copy_type(c) != account_type), None) if copy is None else None
        suggestion = _suggestion(account, copies) if copy is None else None
        if suggestion is not None and _bank(suggestion) and suggestion.id in holder:
            suggestion = None  # another account has the bank: no suggesting what can't be picked
        row = {
            "account_id": str(account.id),
            # the accounts this row moves - one Xero account, one row (the owner, 2026-12-10)
            "account_ids": [str(a.id) for a in members],
            "code": _shown_code(account),  # the most recent code: Xero's, else Minty's (2026-12-10)
            "name": account.name,
            "type": account_type,
            "kind": "bank" if account_type == "bank" else _class(account_type),
            "group": titles[_group(account_type)],
            "used": any(a.id in used for a in members),
            "system": bool(account.is_system),
            # changed in Minty while Xero was off: Xero's details win at Finish (the user, 2026-11-27)
            "changed_offline": any(a.minty_changed_at is not None for a in members),
            "pick": {"xero_account_id": str(copy.id), "auto": draft.picked_by is None,
                     "guess": _is_guess(account, copy, draft)} if copy else None,
            "suggestion": str(suggestion.id) if suggestion else None,
            "conflict": {"code": conflict.code, "name": conflict.name} if conflict else None,
        }
        if copy is None:
            unmatched.append(row)
        else:
            matched += 1
            guessed += row["pick"]["guess"]
            groups[_group(account_type)].append(row)
    shown = [{"key": "unmatched", "title": "Not matched yet", "rows": unmatched}] if unmatched else []
    shown += [{"key": key, "title": title, "rows": groups[key]} for key, title in GROUPS if groups[key]]
    return {
        "organisation": entity.xero_tenant_name,
        # why this matching is open (Phase 3): first | new_accounts | new_org | change
        "reason": entity.xero_matching,
        "groups": shown,
        "options": [{"id": str(c.id), "code": c.code or "", "name": c.name,
                     "kind": "bank" if _copy_type(c) == "bank" else _class(_copy_type(c)),
                     # the accounts that picked it (the owner, 2026-12-09: several may; a bank one only)
                     "held_by": ", ".join(sorted({main_of[a].name for a in holder.get(c.id, ()) if a in main_of}))
                     or None,
                     "shareable": not _bank(c)} for c in copies],
        "matched": matched,
        # picks Minty made by name, for the person to check (``auto_fill``)
        "guessed": guessed,
        "total": len(rows_of),
        "blocking": len(unmatched),
        "contacts": read_contacts(entity),
        "pending": {"accounts": accounts_pending(entity), "contacts": contacts_pending(entity),
                    "reason": entity.xero_matching},
        "failed_contacts": [],
    }


# ---- begin, pick, refresh ------------------------------------------------------------------------


def _fill_copies(entity_id, access_token, org, *, raise_lost=False) -> None:
    """``raise_lost`` (Refresh): a 403 is ``Refused(ACCESS_LOST)``; a connect's ``begin`` keeps
    ``MirrorFailed`` for every failure."""
    try:
        accounts = sync.fetch_active_accounts(access_token, org, raise_lost=raise_lost)
        contacts = sync.fetch_contacts(access_token, org, raise_lost=raise_lost) if accounts else None
    except sync.AccessLost:
        raise Refused(ACCESS_LOST, 409, RECONNECT) from None
    if not accounts:
        logger.error("xero matching: no chart of accounts from Xero for company %s (org %s)", entity_id, org)
        raise MirrorFailed("no chart of accounts")
    sync.lock(entity_id)
    sync._copy_accounts(entity_id, {a["AccountID"]: a for a in accounts if a.get("AccountID")}, org)
    if contacts:
        sync._copy_contacts(entity_id, contacts, org)


def begin(entity_id, access_token, org, reason="first") -> None:
    """A connect that matches first (``needs_matching``): the Xero copies of ``org``, the marker, and
    the automatic picks - nothing mirrored, archived or deleted (inside the connect's transaction;
    ``MirrorFailed`` when Xero sends no chart, which rolls it back). The company is disconnected until
    Finish and its suppliers."""
    _fill_copies(entity_id, access_token, org)
    scope = scope_accounts(entity_id, org, reason)
    AccountMatchDraft.objects.filter(entity_id=entity_id).exclude(account_id__in=scope.values("id")).delete()
    Entity.objects.filter(id=entity_id).update(xero_matching=reason, status="disconnected")
    made = _prefill_links(entity_id, org, scope) + auto_pick(entity_id, org, reason)
    made += auto_fill(entity_id, org, reason)
    _align_groups(entity_id, org, reason)
    _drop_stale_contact_drafts(entity_id, org, reason)
    _prefill_contact_links(entity_id, org, reason)
    auto_pick_contacts(entity_id, org, reason)
    logger.info("xero matching: company %s began matching org %s (%s); %s picked automatically", entity_id, org,
                reason, made)


def start_change(entity_id) -> dict:
    """Change the matches (Phase 3): a connected company's matching page again, each account on its
    current Xero account. The company stays connected; publishing goes on."""
    with transaction.atomic():
        sync.lock(entity_id)  # before the company row: the lock order (``sync.lock``)
        entity = Entity.objects.select_for_update().get(id=entity_id)
        if entity.xero_matching:
            raise Refused(ALREADY_OPEN)
        if entity.setup_mode != "xero" or not entity.xero_org_id or entity.status != "connected":
            raise Refused(NOT_CONNECTED)
        AccountMatchDraft.objects.filter(entity_id=entity_id).delete()
        _prefill_links(entity_id, entity.xero_org_id, _active_accounts(entity_id))
        auto_fill(entity_id, entity.xero_org_id, "change")
        _align_groups(entity_id, entity.xero_org_id, "change")
        Entity.objects.filter(id=entity_id).update(xero_matching="change")
        entity.xero_matching = "change"
    logger.info("xero matching: company %s is changing its matches", entity_id)
    return read(entity)


def cancel_change(entity_id) -> dict:
    """Leave a change of matches: nothing changed, the picks dropped."""
    with transaction.atomic():
        sync.lock(entity_id)  # before the company row: the lock order (``sync.lock``)
        entity = Entity.objects.select_for_update().get(id=entity_id)
        if entity.xero_matching != "change":
            raise Refused(NOT_CHANGING)
        AccountMatchDraft.objects.filter(entity_id=entity_id).delete()
        Entity.objects.filter(id=entity_id).update(xero_matching=None)
        entity.xero_matching = None
    return read(entity)


def sync_during_change(entity_id, accounts: list[dict], org) -> dict:
    """A sync while the matches are being changed (the user, 2026-11-24): Xero's accounts come in as
    on any sync, except one the change already gives to an account (Finish links it there), and each
    new one starts matched to itself, so it never blocks Finish. Holds the company row, as Finish
    does, so the two never interleave; a change Finish or Cancel closed meanwhile is an ordinary sync.
    The sync lock comes first (``sync.lock``): taken after the company row, it deadlocked with another
    sync of the company (production, 2026-11-26)."""
    with transaction.atomic():
        sync.lock(entity_id)
        entity = Entity.objects.select_for_update().get(id=entity_id)
        if entity.xero_matching != "change":
            if entity.xero_matching is None and entity.setup_mode == "xero":
                return sync.apply_accounts(entity_id, accounts, org)
            sync._copy_accounts(entity_id, {a["AccountID"]: a for a in accounts if a.get("AccountID")}, org)
            return {"copied": len(accounts)}
        picked = AccountMatchDraft.objects.filter(entity_id=entity_id).values_list("xero_account_id", flat=True)
        held = frozenset(XeroAccount.objects.filter(id__in=list(picked)).values_list("xero_guid", flat=True))
        counts = sync.apply_accounts(entity_id, accounts, org, skip=held)
        counts["prefilled"] = _prefill_links(entity_id, org, _active_accounts(entity_id))
        _align_groups(entity_id, org, "change")
    logger.info("xero sync: company %s is changing its matches; accounts %s", entity_id, counts)
    return counts


def _pending_entity(entity_id) -> Entity:
    entity = Entity.objects.get(id=entity_id)
    if not accounts_pending(entity):
        raise Refused(NOT_PENDING)
    return entity


def _cash_and_bank(entity_id) -> set:
    """Daily closing's petty cash and bank accounts (the pair that must stay two accounts)."""
    row = EntityPettycashSettings.objects.filter(entity_id=entity_id).values(
        "pettycash_account_id", "bank_account_id").first()
    return {v for v in (row or {}).values() if v}


#: Daily closing's contacts, in the Settings card's order, by the key the web names each one with.
PETTYCASH_CONTACTS = (
    ("cash_sale", "cash_sale_contact_id"),
    ("director", "director_contact_id"),
    ("discrepancy", "discrepancy_contact_id"),
)


def pettycash_contacts_missing(entity_id) -> list[str]:
    """The daily-closing contacts not chosen yet. Minty's own books need none, Xero's need all three
    (petty-cash-api ``xero_settings.PETTYCASH_SLOTS``), so after Finish Publish would refuse without
    them (production, 2026-11-23). A company banking every sale needs no cash-sale contact; one that
    never set daily closing up has its own Setup Required gate."""
    row = EntityPettycashSettings.objects.filter(entity_id=entity_id).values(
        *(column for _, column in PETTYCASH_CONTACTS)).first()
    if row is None:
        return []
    banks_all = Entity.objects.filter(id=entity_id, uses_sales_cash=False).exists()
    return [key for key, column in PETTYCASH_CONTACTS
            if not row[column] and not (key == "cash_sale" and banks_all)]


def _shares_cash_and_bank(entity_id, drafts: dict) -> bool:
    pair = _cash_and_bank(entity_id)
    picked = [drafts[a].xero_account_id for a in pair if a in drafts]
    return len(pair) == 2 and len(picked) == 2 and picked[0] == picked[1]


def pick(entity_id, account_id, xero_account_id, user_id) -> dict:
    """Save (or, with no Xero account, clear) one row's pick: the account's and every account sharing
    its Xero account (one row, never split - the owner, 2026-12-10)."""
    entity = _pending_entity(entity_id)
    scope = scope_accounts(entity_id, entity.xero_org_id, entity.xero_matching)
    account = scope.filter(id=account_id).first()
    if account is None:
        raise Refused(NOT_OWN, 404)
    members = _group_of(scope, account)
    ids = {a.id for a in members}
    with transaction.atomic():
        AccountMatchDraft.objects.filter(account_id__in=ids).delete()
        if xero_account_id:
            copy = XeroAccount.objects.filter(id=xero_account_id, entity_id=entity_id,
                                              xero_org_id=str(entity.xero_org_id), status="ACTIVE").first()
            if copy is None or not _fits(_minty_type(account), copy):
                raise Refused(WRONG_KIND, 400)
            pair = _cash_and_bank(entity_id)
            if pair & ids and AccountMatchDraft.objects.filter(
                    account_id__in=pair - ids, xero_account_id=copy.id).exists():
                raise Refused(SAME_BANK, 400)
            other = (AccountMatchDraft.objects.filter(entity_id=entity_id, xero_account_id=copy.id)
                     .exclude(account_id__in=ids).first() if _bank(copy) else None)
            if other is not None:
                # several accounts may share a Xero account, a bank one only (the owner, 2026-12-09)
                name = AccountInfo.objects.filter(id=other.account_id).values_list("name", flat=True).first()
                raise Refused(BANK_TAKEN.format(other=name or "Another account"), 409)
            AccountMatchDraft.objects.bulk_create(
                [AccountMatchDraft(account_id=a.id, entity_id=entity_id, xero_account_id=copy.id, picked_by=user_id)
                 for a in members])
    return read(entity)


def pick_contact(entity_id, user_id, *, contact_id=None, slot=None, xero_contact_id=None, new=False) -> dict:
    """Save (or, with no answer, clear) one answer of the contacts step: a supplier's Xero contact or
    "new in Xero", or a daily-closing contact's Xero contact."""
    from xero.services.merge import CONTACT_TAKEN, taken_by_archived

    entity = _pending_entity(entity_id)
    suppliers, slots = contact_scope(entity_id, entity.xero_org_id, entity.xero_matching)
    contact_id = uuid.UUID(str(contact_id)) if contact_id is not None else None
    if contact_id is not None:
        supplier = next((s for s in suppliers if s.id == contact_id), None)
        if supplier is None:
            raise Refused(CONTACT_NOT_OWN, 404)
        mine = ContactMatchDraft.objects.filter(contact_id=contact_id)
    elif slot in slots:
        supplier = None
        mine = ContactMatchDraft.objects.filter(entity_id=entity_id, slot=slot)
    else:
        raise Refused(CONTACT_NOT_OWN, 404)
    if new and (supplier is None or xero_contact_id is not None):
        raise Refused(SLOT_NEEDS_XERO if supplier is None else NOT_A_CONTACT, 400)
    copy = None
    if xero_contact_id is not None:
        copy = XeroContact.objects.filter(id=xero_contact_id, entity_id=entity_id, xero_org_id=str(entity.xero_org_id),
                                          status="ACTIVE").first()
        if copy is None:
            raise Refused(NOT_A_CONTACT, 400)
        holder = (_holders(entity_id, entity.xero_org_id).filter(xero_contact_id=copy.xero_guid)
                  .exclude(id=contact_id).first())
        if holder is not None and (holder.record_status != "active" or holder.merged_into_id is not None):
            raise Refused(taken_by_archived(holder))
        if supplier is not None:
            # matching never merges (the user, 2026-11-25): another contact has it - merge the two first
            if holder is not None:
                raise Refused(CONTACT_TAKEN.format(name=holder.name))
            other = (ContactMatchDraft.objects.filter(entity_id=entity_id, xero_contact_id=copy.id,
                                                      contact_id__isnull=False).exclude(contact_id=contact_id).first())
            if other is not None:
                name = next((s.name for s in suppliers if s.id == other.contact_id), None)
                raise Refused(CONTACT_TAKEN.format(name=name or "Another contact"))
    with transaction.atomic():
        mine.delete()
        if copy is not None or new:
            ContactMatchDraft.objects.create(entity_id=entity_id, contact_id=contact_id, slot=None if contact_id
                                             else slot, xero_contact_id=copy.id if copy else None, add_to_xero=new,
                                             picked_by=user_id)
    return read(entity)


def read_recently(entity_id, org) -> bool:
    """The organisation's chart was copied under ``sync.SETTINGS_READ_EVERY`` ago (every fill stamps
    each copy's ``synced_at``)."""
    newest = XeroAccount.objects.filter(entity_id=entity_id, xero_org_id=str(org)).aggregate(
        newest=Max("synced_at"))["newest"]
    return newest is not None and timezone.now() - newest < sync.SETTINGS_READ_EVERY


def refresh(entity_id, access_token, *, throttle=False) -> dict:
    """Refresh from Xero: the copies again (an account created in Xero meanwhile appears) and any new
    automatic picks. ``throttle`` - opening the page (production, 2026-11-23: banks made in Xero after
    the connect never showed) - skips Xero when the chart was read under 2 minutes ago (C2)."""
    entity = _pending_entity(entity_id)
    if throttle and read_recently(entity_id, entity.xero_org_id):
        logger.info("xero matching: company %s's chart read under 2 minutes ago; not read again", entity_id)
        return read(entity)
    with transaction.atomic():
        _fill_copies(entity_id, access_token, entity.xero_org_id, raise_lost=True)
        auto_pick(entity_id, entity.xero_org_id, entity.xero_matching)
        _align_groups(entity_id, entity.xero_org_id, entity.xero_matching)
        _drop_stale_contact_drafts(entity_id, entity.xero_org_id, entity.xero_matching)
        auto_pick_contacts(entity_id, entity.xero_org_id, entity.xero_matching)
    return read(entity)


# ---- finish: the replace -------------------------------------------------------------------------


def _shown_code(account: AccountInfo) -> str:
    """The code records show and publishing sends: Xero's, else Minty's (the user, 2026-11-24)."""
    return (account.xero_code or account.code or "").strip()


def _log_code(code) -> str | None:
    return code if code and len(code) <= 10 else None  # account_change_log holds 10; longer is a name


def _log(batch, entity_id, account, kind, before, user_id, *, merged_into=None, copy=None, org=None) -> None:
    AccountChangeLog.objects.create(
        entity_id=entity_id, account_id=account.id, batch_id=batch, kind=kind,
        before_code=_log_code(before[0]) if before else None, before_name=before[1] if before else None,
        before_type=before[2] if before else None,
        after_code=_log_code(_shown_code(account)), after_name=account.name, after_type=_minty_type(account),
        merged_into_id=merged_into.id if merged_into else None, xero_org_id=str(org) if org else None,
        xero_guid=copy.xero_guid if copy else None, changed_by=user_id,
    )


def _link(entity_id, account: AccountInfo, copy: XeroAccount, batch, user_id) -> None:
    """The account takes Xero's link, Xero code, name and type in place - its Minty code stays (the
    user, 2026-11-24: Minty Code + Xero Code); its bill codes and every bill line on it follow,
    published ones included (the user's rule, 2026-11-24: records show the matched account; no
    Xero call - ``bill_text``)."""
    before = (_shown_code(account), account.name, _minty_type(account))
    if account.xero_account_id and account.xero_account_id != copy.xero_guid:
        # the Xero account it leaves - another organisation's, or one Xero no longer has (chart A, the
        # owner 2026-12-09) - is the record of where it was
        old_org = (XeroAccount.objects.filter(entity_id=entity_id, xero_guid=account.xero_account_id)
                   .order_by("-synced_at").values_list("xero_org_id", flat=True).first())
        AccountChangeLog.objects.create(
            entity_id=entity_id, account_id=account.id, batch_id=batch, kind="unlinked",
            before_code=_log_code(before[0]), before_name=before[1], before_type=before[2],
            after_code=_log_code(before[0]), after_name=before[1], after_type=before[2],
            xero_org_id=old_org, xero_guid=account.xero_account_id, changed_by=user_id)
    old_codes = {c for c in ((account.xero_code or "").strip(), (account.code or "").strip()) if c}
    new_type = _copy_type(copy) or _minty_type(account)
    AccountInfo.objects.filter(id=account.id).update(
        xero_account_id=copy.xero_guid, xero_code=copy.code, type=copy.xero_type,
        account_type=new_type, name=(copy.name or account.name)[:80], status="ACTIVE", record_status="active",
        xero_account_link_id=copy.id,
    )
    account.refresh_from_db()
    if old_codes:
        # One bill code per Xero account (uq_ebax_entity_xero_account): the account's own (else the
        # first) takes the Xero account, any other of its codes goes.
        blank = EntityBillAccountXero.objects.filter(entity_id=entity_id, account_code__in=old_codes).filter(
            Q(xero_account_id__isnull=True) | Q(xero_account_id=""))
        rows = list(blank.order_by("sort_order", "account_code"))
        holder = EntityBillAccountXero.objects.filter(entity_id=entity_id, xero_account_id=copy.xero_guid).first()
        if holder is None and rows:
            holder = next((r for r in rows if r.account_code == before[0]), rows[0])
            EntityBillAccountXero.objects.filter(id=holder.id).update(
                account_code=copy.code or "", account_name=account.name, account_type=copy.xero_type,
                xero_account_id=copy.xero_guid)
        blank.exclude(id=holder.id if holder else None).delete()
        # lines saved before bill_line.account_id existed name the account by code only
        BillLine.objects.filter(bill__entity_id=entity_id, account_id__isnull=True,
                                account_code__in=old_codes).update(account_id=account.id)
    bill_text.refresh_accounts(entity_id, [account.id])
    EntityAccountXero.objects.filter(account_id=account.id).update(
        xero_account_id=copy.xero_guid, xero_org_id=copy.xero_org_id, name=account.name, type=copy.xero_type)
    # Minty used it, so it is one of the Xero accounts Minty uses (X2/X3's tick), and the sales
    # categories and Payment Settings keep listing it.
    if not account.is_system:
        AccountModule.objects.get_or_create(account_id=account.id, module_code="PETTY_CASH",
                                            defaults={"entity_id": entity_id, "is_active": True})
    changed = before != (_shown_code(account), account.name, _minty_type(account))
    _log(batch, entity_id, account, "overwritten" if changed else "linked", before, user_id, copy=copy,
         org=copy.xero_org_id)


def finish(entity_id, user_id) -> dict:
    """The replace (decision 5a's confirm), with the contacts step's answers. Refused, with nothing
    written, while an account has no pick, two share a Xero BANK account, a pick names a Xero account
    or contact that is gone, or a contact the step asks has no answer. Several accounts may share any
    other Xero account (the owner, 2026-12-09)."""
    with transaction.atomic():
        sync.lock(entity_id)  # before the company row: the lock order (``sync.lock``)
        entity = Entity.objects.select_for_update().get(id=entity_id)
        if not accounts_pending(entity):
            raise Refused(NOT_PENDING)
        reason = entity.xero_matching
        # Two accounts may swap Xero accounts (Phase 3's change): the one-active-link rule and the
        # active code/name rules are deferrable, checked at COMMIT.
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET CONSTRAINTS ALL DEFERRED")
        accounts = list(scope_accounts(entity_id, entity.xero_org_id, reason).select_for_update())
        in_scope = {a.id for a in accounts}
        drafts = {d.account_id: d for d in AccountMatchDraft.objects.filter(entity_id=entity_id)
                  if d.account_id in in_scope}
        unmatched = [a for a in accounts if a.id not in drafts]
        if unmatched:
            raise Refused(UNMATCHED.format(n=len(unmatched)))
        if _shares_cash_and_bank(entity_id, drafts):
            raise Refused(SAME_BANK)
        copies = {c.id: c for c in XeroAccount.objects.filter(
            entity_id=entity_id, xero_org_id=str(entity.xero_org_id), status="ACTIVE",
            id__in=[d.xero_account_id for d in drafts.values()])}
        if any(d.xero_account_id not in copies for d in drafts.values()):
            raise Refused(PICK_GONE)
        banks = [d.xero_account_id for d in drafts.values() if _bank(copies[d.xero_account_id])]
        if len(set(banks)) < len(banks):
            raise Refused(BANK_SHARED)
        contacts_left = _contacts_blocking(entity_id, entity.xero_org_id, reason)
        if contacts_left:
            raise Refused(CONTACTS_UNMATCHED.format(n=contacts_left))
        used = usage.used_account_ids(entity_id)
        held = list(AccountInfo.objects.filter(entity_id=entity_id, xero_account_id__in=[
            c.xero_guid for c in copies.values()]).exclude(id__in=in_scope))
        bank_guids = {c.xero_guid for c in copies.values() if _bank(c)}
        if any(row.xero_account_id in bank_guids and (row.id in used or row.source in sync.MINTY_MADE)
               for row in held):
            raise Refused("A Xero bank account you picked is already linked to another account here. Refresh "
                          "from Xero and pick again.")
        # Xero-made rows nothing uses (a sync imported the chart before matching finished): the company's
        # own account takes the Xero account, so these go, with their old-reader rows. Any other account
        # outside the matching keeps its link and shares it (the owner, 2026-12-09).
        held = [row for row in held if row.id not in used and row.source not in sync.MINTY_MADE]
        if held:
            guids = [row.xero_account_id for row in held]
            EntityBillAccountXero.objects.filter(entity_id=entity_id, xero_account_id__in=guids).delete()
            AccountInfo.objects.filter(id__in=[row.id for row in held]).delete()
            logger.info("xero matching: company %s - %s unused Xero-made row(s) removed for its own accounts",
                        entity_id, len(held))
        batch = uuid.uuid4()
        changing = [a for a in accounts if a.xero_account_id != copies[drafts[a.id].xero_account_id].xero_guid]
        for account in changing:  # an unchanged match writes and logs nothing
            _link(entity_id, account, copies[drafts[account.id].xero_account_id], batch, user_id)
        if reason in ("new_org", "chart_replaced"):
            _let_go_of_old_links(entity_id, entity.xero_org_id, in_scope, batch, user_id)
        contacts = _apply_contacts(entity, batch, user_id)
        AccountMatchDraft.objects.filter(entity_id=entity_id).delete()
        # everything changed while Xero was off has now been asked about (the user, 2026-11-27)
        AccountInfo.objects.filter(entity_id=entity_id, minty_changed_at__isnull=False).update(minty_changed_at=None)
        XeroContactSync.objects.filter(entity_id=entity_id, minty_changed_at__isnull=False).update(
            minty_changed_at=None)
        done = {"setup_mode": "xero", "xero_matching": None}
        if reason in ("first", "new_org", None):
            # the day Finish ran (no longer a publish cut-off - owner, 2026-11-18)
            done["xero_publish_from"] = datetime.now(HK).date()
        Entity.objects.filter(id=entity_id).update(**done)
    logger.info("xero matching: company %s finished: %s linked, contacts %s (batch %s)", entity_id, len(changing),
                contacts, batch)
    return {"linked": len(changing), "contacts": contacts}


def _let_go_of_old_links(entity_id, org, in_scope, batch, user_id) -> None:
    """A new organisation's Finish (the user, 2026-11-25: no old organisation's link is left): each
    account Minty made that the matching didn't ask (archived, nothing uses it) lets go of its old Xero
    account and Xero code - its Minty code stays, so one brought back is Minty's own, to be matched.
    Xero-made rows are the sync's (it deletes the unused ones)."""
    current = set(XeroAccount.objects.filter(entity_id=entity_id, xero_org_id=str(org), status="ACTIVE")
                  .values_list("xero_guid", flat=True))
    rows = (AccountInfo.objects.filter(entity_id=entity_id, merged_into__isnull=True, source__in=sync.MINTY_MADE,
                                       xero_account_id__isnull=False)
            .exclude(xero_account_id="").exclude(id__in=in_scope).exclude(xero_account_id__in=current))
    for account in list(rows):
        before = (_shown_code(account), account.name, _minty_type(account))
        old_guid = account.xero_account_id
        old_org = (EntityAccountXero.objects.filter(account_id=account.id).values_list("xero_org_id", flat=True)
                   .first())
        AccountInfo.objects.filter(id=account.id).update(xero_account_id=None, xero_account_link_id=None,
                                                         xero_code=None)
        EntityAccountXero.objects.filter(account_id=account.id).update(xero_account_id=None, xero_org_id=None)
        account.refresh_from_db()
        AccountChangeLog.objects.create(
            entity_id=entity_id, account_id=account.id, batch_id=batch, kind="unlinked",
            before_code=_log_code(before[0]), before_name=before[1], before_type=before[2],
            after_code=_log_code(_shown_code(account)), after_name=account.name, after_type=_minty_type(account),
            xero_org_id=old_org, xero_guid=old_guid, changed_by=user_id)
        logger.info("xero matching: company %s account %s let go of the old organisation's Xero account %s",
                    entity_id, account.id, old_guid)


def _apply_contacts(entity: Entity, batch, user_id) -> dict:
    """The contacts step's answers, in Finish's transaction: each supplier linked to its Xero contact,
    a new one left for its first publish; each daily-closing contact set to its Xero contact's row (made
    from the copy when there is none). A Xero contact another Minty contact already has refuses Finish -
    matching never merges (the user, 2026-11-25)."""
    from xero.services.merge import CONTACT_TAKEN, taken_by_archived

    org = str(entity.xero_org_id)
    suppliers, slots = contact_scope(entity.id, entity.xero_org_id, entity.xero_matching)
    by_contact, by_slot = _contact_drafts(entity.id, suppliers, slots)
    picked = [d.xero_contact_id for d in (*by_contact.values(), *by_slot.values()) if d.xero_contact_id]
    copies = {c.id: c for c in XeroContact.objects.filter(id__in=picked, entity_id=entity.id, xero_org_id=org,
                                                          status="ACTIVE")}
    if any(i not in copies for i in picked):
        raise Refused(CONTACT_GONE)
    counts = {"linked": 0, "new": 0, "slots": 0}
    # A supplier still on the old organisation's Xero contact lets go of it first: (company, Xero id) is
    # unique, and a new organisation can carry the old one's ids, so two suppliers may swap them.
    moving = [s.id for s in suppliers if s.xero_contact_id and s.xero_org_id != org
              and not by_contact[s.id].add_to_xero]
    if moving:
        XeroContactSync.objects.filter(id__in=moving).update(xero_contact_id=None, xero_org_id=None,
                                                             xero_contact_link_id=None)
    for supplier in suppliers:
        draft = by_contact[supplier.id]
        if draft.add_to_xero:
            counts["new"] += 1  # Minty puts it in Xero at its first publish (C1)
            if supplier.xero_contact_id:
                # its Xero contact is let go - the old organisation's, or this one's for a contact changed
                # while Xero was off (the user, 2026-11-27) - so that publish never names its id
                XeroContactSync.objects.filter(id=supplier.id).update(xero_contact_id=None, xero_org_id=None,
                                                                      xero_contact_link_id=None)
                ContactChangeLog.objects.create(entity_id=entity.id, contact_id=supplier.id, batch_id=batch,
                                                kind="unlinked", before_name=supplier.name,
                                                after_name=supplier.name, xero_org_id=supplier.xero_org_id,
                                                xero_guid=supplier.xero_contact_id, changed_by=user_id)
            continue
        copy = copies[draft.xero_contact_id]
        stored = (_holders(entity.id, org).filter(xero_contact_id=copy.xero_guid)
                  .exclude(id=supplier.id).first())
        if stored is not None:
            if stored.record_status != "active" or stored.merged_into_id is not None:
                raise Refused(taken_by_archived(stored))
            raise Refused(CONTACT_TAKEN.format(name=stored.name))
        if supplier.xero_contact_id == copy.xero_guid and supplier.xero_org_id == org:
            continue  # changed while Xero was off and kept on its own Xero contact: nothing to write
        _link_supplier(entity.id, supplier, copy.xero_guid, copy.name, org, batch, user_id, "linked")
        counts["linked"] += 1
    columns = dict(PETTYCASH_CONTACTS)
    for slot in slots:
        copy = copies[by_slot[slot].xero_contact_id]
        holder = _holders(entity.id, org).filter(xero_contact_id=copy.xero_guid).first()
        if holder is None:
            holder = XeroContactSync.objects.create(entity_id=entity.id, xero_contact_id=copy.xero_guid, xero_org_id=org,
                                                    name=copy.name[:150], xero_contact_link_id=copy.id)
        elif holder.record_status != "active" or holder.merged_into_id is not None:
            raise Refused(taken_by_archived(holder))
        EntityPettycashSettings.objects.filter(entity_id=entity.id).update(**{columns[slot]: holder.id})
        counts["slots"] += 1
    ContactMatchDraft.objects.filter(entity_id=entity.id).delete()
    return counts


# ---- suppliers (frames 4, 5) ------------------------------------------------------------------------


def _link_supplier(entity_id, supplier, guid, name, org, batch, user_id, kind) -> None:
    copy = XeroContact.objects.filter(entity_id=entity_id, xero_org_id=str(org), xero_guid=guid).first()
    if copy is None:
        copy = XeroContact.objects.create(entity_id=entity_id, xero_org_id=str(org), xero_guid=guid,
                                          name=(name or supplier.name)[:255], status="ACTIVE")
    XeroContactSync.objects.filter(id=supplier.id).update(xero_contact_id=guid, xero_org_id=str(org),
                                                          xero_contact_link_id=copy.id)
    now = sync.take_xero_name(entity_id, supplier.id, supplier.name, name or copy.name)
    ContactChangeLog.objects.create(entity_id=entity_id, contact_id=supplier.id, batch_id=batch, kind=kind,
                                    before_name=supplier.name, after_name=now, xero_org_id=str(org),
                                    xero_guid=guid, changed_by=user_id)


def link_suppliers(entity_id, access_token, org, user_id) -> list[str]:
    """Try again for a company the old rules left disconnected (before the contacts step, 2026-11-24):
    every own supplier linked to the Xero contact of its name (case, spaces and punctuation ignored -
    ``minty_shared.names``, the user 2026-11-23); one with no such contact stays in Minty and goes to
    Xero at its first publish - connecting creates nothing in Xero (owner's decisions doc C2,
    2026-11-19). One whose Xero contact another Minty contact already has stays unlinked - matching never
    merges (the user, 2026-11-25). Each in its own transaction. Returns no names: nothing can be refused
    (the list stays for the routes' answer)."""
    try:
        contacts = sync.fetch_contacts(access_token, org, raise_lost=True)
    except sync.AccessLost:
        raise Refused(ACCESS_LOST, 409, RECONNECT) from None
    if contacts is None:
        raise Refused(CONTACTS_UNANSWERED, 502)
    with transaction.atomic():
        sync.lock(entity_id)
        sync._copy_contacts(entity_id, contacts, org)
    by_name: dict = {}
    for contact in sorted(contacts, key=lambda c: (str(c.get("ContactStatus") or "ACTIVE").upper() != "ACTIVE",
                                                   str(c.get("ContactID") or ""))):
        key = names.name_key(contact.get("Name"))
        if key and contact.get("ContactID"):
            by_name.setdefault(key, contact)
    batch = uuid.uuid4()
    left = 0
    for supplier in list(own_suppliers(entity_id, org).order_by("name")):
        match = by_name.get(names.name_key(supplier.name))
        if match is None:
            left += 1  # not in Xero: it goes there at its first publish
            continue
        guid = match["ContactID"]
        if XeroContactSync.objects.filter(entity_id=entity_id, xero_contact_id=guid).exists():
            left += 1  # another contact has it: the person merges the two (never matching)
            logger.info("xero matching: company %s supplier %s left unlinked - Xero contact %s is another "
                        "contact's", entity_id, supplier.id, guid)
            continue
        with transaction.atomic():
            _link_supplier(entity_id, supplier, guid, match.get("Name"), org, batch, user_id, "linked")
    logger.info("xero matching: company %s suppliers linked by name; %s stay in Minty until a publish", entity_id,
                left)
    return []


def complete(entity_id) -> None:
    """Matching done and every supplier in Xero: the company is connected."""
    Entity.objects.filter(id=entity_id).update(status="connected", last_connected_at=timezone.now())


# ---- one account, mapped again (the owner's decisions doc A3, 2026-11-19) ----------------------------

#: A3's sentence: shown at Settings and at Publish for an account Xero archived or removed.
GONE_FROM_XERO = ("This account is archived in Xero. Please check it in Xero, then map this account to the one "
                  "you want to use.")
NOT_A_XERO_ACCOUNT = "Choose one of your Xero accounts."


class Taken(Refused):
    """The Xero BANK account picked is another active account's: a bank is matched to one account
    only (the owner, 2026-12-09); any other Xero account may be shared."""

    def __init__(self, account: AccountInfo, holder: AccountInfo):
        super().__init__(BANK_TAKEN.format(other=holder.name), 409)
        self.holder = holder


def _mapped_group(entity_id, account: AccountInfo) -> list[AccountInfo]:
    """``account`` and every account sharing its stored Xero link (the owner, 2026-12-10: one row,
    never split), the oldest first."""
    if not account.xero_account_id:
        return [account]
    return sorted(AccountInfo.objects.filter(entity_id=entity_id, xero_account_id=account.xero_account_id,
                                             merged_into__isnull=True), key=_main_key)


def _mappable(entity_id, account_id) -> AccountInfo:
    account = AccountInfo.objects.filter(entity_id=entity_id, id=account_id, merged_into__isnull=True).first()
    if account is None:
        raise Refused(NOT_OWN, 404)
    return account


def read_one(entity: Entity, account_id) -> dict:
    """The one-account matching page (A3): the account, as the matching page draws a row, and the Xero
    accounts it can be mapped to."""
    members = _mapped_group(entity.id, _mappable(entity.id, account_id))
    account = members[0]  # the group's main stands for the row; the save moves them all
    copies = _copies(entity.id, entity.xero_org_id) if entity.xero_org_id else []
    account_type = _minty_type(account)
    used = usage.used_account_ids(entity.id)
    suggestion = _suggestion(account, copies)
    gone = bool(account.xero_account_id) and (account.status or "").upper() != "ACTIVE"
    return {
        "organisation": entity.xero_tenant_name,
        "gone_from_xero": gone,
        "message": GONE_FROM_XERO if gone else None,
        "row": {"account_id": str(account.id), "account_ids": [str(a.id) for a in members],
                "code": _shown_code(account), "name": account.name, "type": account_type,
                "kind": "bank" if account_type == "bank" else _class(account_type),
                "used": any(a.id in used for a in members), "system": bool(account.is_system),
                "group": dict(GROUPS)[_group(account_type)], "pick": None,
                "suggestion": str(suggestion.id) if suggestion else None, "conflict": None},
        "options": [{"id": str(c.id), "code": c.code or "", "name": c.name,
                     "kind": "bank" if _copy_type(c) == "bank" else _class(_copy_type(c))} for c in copies],
    }


def map_one(entity: Entity, account_id, copy_id, user_id) -> dict:
    """The account linked to the Xero account picked - Xero's code, name and type, as at matching's
    Finish (``_link``). Only that account's link changes: no records move and nothing goes in the
    merging table (A3). Raises ``Taken`` when another active account holds that Xero BANK account."""
    with transaction.atomic():
        sync.lock(entity.id)
        members = _mapped_group(entity.id, _mappable(entity.id, account_id))
        account = members[0]
        copy = XeroAccount.objects.filter(entity_id=entity.id, xero_org_id=str(entity.xero_org_id or ""), id=copy_id,
                                          status="ACTIVE").first()
        if copy is None:
            raise Refused(NOT_A_XERO_ACCOUNT, 422)
        holder = (AccountInfo.objects.filter(entity_id=entity.id, xero_account_id=copy.xero_guid,
                                             record_status="active").exclude(id__in=[a.id for a in members]).first()
                  if _bank(copy) else None)
        if holder is not None:
            raise Taken(account, holder)
        batch = uuid.uuid4()
        for member in members:  # one Xero account, one row: the group moves together (2026-12-10)
            _link(entity.id, member, copy, batch, user_id)
    logger.info("xero matching: company %s account %s mapped to Xero account %s", entity.id, account.id,
                copy.xero_guid)
    return {"message": f"{account.name} now uses {copy.name} in Xero.", "account_id": str(account.id)}
