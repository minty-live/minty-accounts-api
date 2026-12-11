"""The hub's matching page (Settings > Integration > Match your accounts to Xero; Settings Phase 2,
2026-11-11) - the routes over ``xero/services/matching.py``.

Each is the hub's door plus ``?entity=`` and a permission, as the Integration tab's
(``hub/company.py`` ``_open``): reading needs ``XERO_SETTINGS_VIEW``, everything else
``XERO_SETTINGS_UPDATE``. Refusals are ``{"error": <sentence>}`` with the service's status.

- ``GET  /api/me/company/xero/matching``: the page, plus ``can_edit`` (``XERO_SETTINGS_UPDATE``).
- ``PATCH /api/me/company/xero/matching`` ``{account_id, xero_account_id | null}``: one pick (saved at
  once, so the page can be finished later). PATCH, not PUT: the hub's CORS answer
  (``hub/transport.py`` ``METHODS``) allows no PUT, so a browser never sent one.
- ``POST /api/me/company/xero/matching/refresh``: Xero's accounts read again; ``{"throttle": true}``
  (the page opening) skips Xero when they were read under 2 minutes ago.
- ``POST /api/me/company/xero/matching/finish``: the replace, then connected; answers ``{connected,
  failed_contacts, pettycash_contacts_missing}`` with the page. No contacts are asked: the contacts
  step (``.../matching/contacts``, PATCH an answer, POST Try again) was removed by the user, 2026-12-11 -
  contacts keep syncing and publishing finds or makes each one in Xero.
- ``POST /api/me/company/xero/matching/change``: change the matches (Phase 3, 2026-11-12) - a connected
  company's page again, prefilled; ``POST .../cancel`` leaves a change, nothing changed.
"""

from __future__ import annotations

import logging

from django.http import HttpRequest, HttpResponse
from minty_db.models import Entity

from hub.company import _body, _open, _uuid
from hub.policy import Permission, has_permission
from hub.transport import refuse, respond
from xero.services import matching
from xero.services.connect import MirrorFailed
from xero.services.tokens import resolve_entity_access_token

logger = logging.getLogger("minty-accounts-api")

NO_VIEW = "You don't have permission to see this entity's settings."
NO_EDIT = "You don't have permission to connect this entity to Xero."


def _token(entity_id):
    token = resolve_entity_access_token(entity_id)
    if token is None:
        raise matching.Refused(matching.NO_TOKEN, 409, matching.RECONNECT)
    return token


def company_xero_matching(request: HttpRequest) -> HttpResponse:
    if request.method == "PATCH":
        early, user, entity_id = _open(request, Permission.XERO_SETTINGS_UPDATE, NO_EDIT)
        if early is not None:
            return early
        data = _body(request)
        account_id = _uuid(data.get("account_id"))
        xero_account_id = data.get("xero_account_id")
        if account_id is None or (xero_account_id is not None and _uuid(xero_account_id) is None):
            return refuse(request, matching.NOT_OWN, 400)
        try:
            return respond(request, matching.pick(entity_id, account_id, xero_account_id and _uuid(xero_account_id),
                                                  user.id))
        except matching.Refused as refusal:
            return refuse(request, refusal.message, refusal.status, refusal.code)
    if request.method not in ("GET", "OPTIONS"):
        return refuse(request, "Method not allowed", 405)
    early, user, entity_id = _open(request, Permission.XERO_SETTINGS_VIEW, NO_VIEW)
    if early is not None:
        return early
    # can_edit: whether the page may refresh from Xero on opening (XERO_SETTINGS_UPDATE)
    return respond(request, {**matching.read(Entity.objects.get(id=entity_id)),
                             "can_edit": has_permission(user, Permission.XERO_SETTINGS_UPDATE, entity_id)})


def company_xero_matching_refresh(request: HttpRequest) -> HttpResponse:
    if request.method not in ("POST", "OPTIONS"):
        return refuse(request, "Method not allowed", 405)
    early, user, entity_id = _open(request, Permission.XERO_SETTINGS_UPDATE, NO_EDIT)
    if early is not None:
        return early
    try:
        access_token, _org = _token(entity_id)
        return respond(request, matching.refresh(entity_id, access_token, throttle=_body(request).get("throttle") is True))
    except matching.Refused as refusal:
        return refuse(request, refusal.message, refusal.status, refusal.code)
    except MirrorFailed:
        return refuse(request, "Xero didn't send your accounts just now. Try Refresh again in a moment.", 502)


def company_xero_matching_finish(request: HttpRequest) -> HttpResponse:
    if request.method not in ("POST", "OPTIONS"):
        return refuse(request, "Method not allowed", 405)
    early, user, entity_id = _open(request, Permission.XERO_SETTINGS_UPDATE, NO_EDIT)
    if early is not None:
        return early
    changing = Entity.objects.filter(id=entity_id, xero_matching="change").exists()
    try:
        matching.finish(entity_id, user.id)
    except matching.Refused as refusal:
        return refuse(request, refusal.message, refusal.status, refusal.code)
    from hub.xero_oauth import start_background_sync

    if not changing:
        # Connected now: no contacts are asked (the user, 2026-12-11). A change of the matches is about
        # the accounts, and the company stayed connected.
        matching.complete(entity_id)
    # Either way Xero is read at once (the user, 2026-11-24: after a change too, so Xero's accounts
    # don't wait for the next Settings visit).
    try:
        access_token, org = _token(entity_id)
    except matching.Refused:
        logger.warning("xero matching: company %s finished with no Xero token; the sync waits", entity_id)
    else:
        start_background_sync(entity_id, access_token, org, "Xero matching")
    entity = Entity.objects.get(id=entity_id)
    return respond(request, {**matching.read(entity), "connected": True, "failed_contacts": [],
                             "pettycash_contacts_missing": matching.pettycash_contacts_missing(entity_id)})


def _change_route(request: HttpRequest, act) -> HttpResponse:
    if request.method not in ("POST", "OPTIONS"):
        return refuse(request, "Method not allowed", 405)
    early, user, entity_id = _open(request, Permission.XERO_SETTINGS_UPDATE, NO_EDIT)
    if early is not None:
        return early
    try:
        return respond(request, act(entity_id))
    except matching.Refused as refusal:
        return refuse(request, refusal.message, refusal.status, refusal.code)


def company_xero_matching_change(request: HttpRequest) -> HttpResponse:
    return _change_route(request, matching.start_change)


def company_xero_matching_cancel(request: HttpRequest) -> HttpResponse:
    return _change_route(request, matching.cancel_change)


def company_xero_matching_account(request: HttpRequest) -> HttpResponse:
    """One account mapped again (the owner's decisions doc A3, 2026-11-19): ``GET ?account=<id>`` -
    the account as a matching row and the Xero accounts to pick from; ``POST {account_id,
    xero_account_id}`` - linked to it (``matching.map_one``). Another active account may hold the same
    Xero account (the owner, 2026-12-09), except a Xero BANK account: 409 ``matching.BANK_TAKEN``."""
    if request.method == "POST":
        early, user, entity_id = _open(request, Permission.XERO_SETTINGS_UPDATE, NO_EDIT)
        if early is not None:
            return early
        data = _body(request)
        account_id, copy_id = _uuid(data.get("account_id")), _uuid(data.get("xero_account_id"))
        if account_id is None or copy_id is None:
            return refuse(request, matching.NOT_A_XERO_ACCOUNT, 400)
        try:
            return respond(request, matching.map_one(Entity.objects.get(id=entity_id), account_id, copy_id, user.id))
        except matching.Refused as refusal:
            return refuse(request, refusal.message, refusal.status, refusal.code)
    if request.method not in ("GET", "OPTIONS"):
        return refuse(request, "Method not allowed", 405)
    early, user, entity_id = _open(request, Permission.XERO_SETTINGS_VIEW, NO_VIEW)
    if early is not None:
        return early
    account_id = _uuid(request.GET.get("account"))
    if account_id is None:
        return refuse(request, matching.NOT_OWN, 404)
    try:
        return respond(request, matching.read_one(Entity.objects.get(id=entity_id), account_id))
    except matching.Refused as refusal:
        return refuse(request, refusal.message, refusal.status, refusal.code)
