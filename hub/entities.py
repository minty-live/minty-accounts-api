"""``GET /api/me/entities`` - the companies a person may pick (minty-web's entity list). Flask's
``entity/routes/me_api.py`` and ``entity/services/entity_list.py`` ``build_entity_list`` (Phase 5
of the Flask retirement, 2026-11-06).

"Setup in progress" first, then most recently opened (never opened last). A superuser sees every
company, entering those they hold no membership on read-only. Each entry: ``id``, ``name``,
``status``, ``modules`` (switched on - fail closed: on only where the company's map row says so),
``trial_modules`` / ``trial_module_names`` (on a free trial, among ``modules``),
``last_accessed_at`` (ISO, UTC), ``last_accessed_by``, ``role`` (the caller's own, or
``superadmin``), ``trial_ends_on`` (the earliest trial end, on the company's calendar) and
``payment_failed``, ``archived_at`` (ISO, UTC; ``None`` = active), ``created_at`` (ISO, UTC) and
``last_viewed_at`` - the caller's OWN last visit (``entity_view``, ISO UTC; ``None`` = never), for
minty-web's "Last viewed" sort (owner, 2026-12-08), unlike ``last_accessed_at``, anyone's - and
``can_manage_subscription``: whether Manage subscriptions lists the company for the caller (its
payer, or an approved admin or accountant of it - subscription-api's ``build_payer_subscriptions``
rule), so minty-web's trial countdown links there (owner, 2026-12-08).

Archived companies (``entities.archived_at``, owner 2026-11-10) are left out for everyone but a
superuser, who sees them all and can narrow the list with ``?archived=all|active|archived``
(default ``all``); the answer says ``is_superuser`` so minty-web knows to offer that filter.

The trials and payment-failed flags are minty-subscription-api's answer
(``core/subscription_client.attention``); when it can't answer quickly the list comes without
them (logged), never without the list. ``?flash=`` comes back as ``notices``.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db.models import Case, IntegerField, Value, When
from django.db.models import F as Field
from django.http import HttpRequest, HttpResponse
from minty_db.enums import SystemRole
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
from hub import module_trials
from hub.notices import read_notices
from hub.policy import is_superuser, may_set_up, role_at_least
from hub.transport import guard, refuse, respond

logger = logging.getLogger("minty-accounts-api")

#: The modules a company can hold (``entity_function.function_code``).
MODULE_CODES = ("PETTY_CASH", "PAYMENT_REQUEST")
#: A company's calendar when it names no zone: Hong Kong, as the subscription emails date it.
DEFAULT_ZONE = "Asia/Hong_Kong"
#: A superuser's ``?archived=`` choices; everyone else only ever sees active companies.
ARCHIVED_FILTERS = ("all", "active", "archived")


def _modules(entity_ids: list) -> dict[str, set[str]]:
    """Each company's switched-on modules: a map row with ``is_enabled``; no row is off. A free
    trial past ``trial_end`` that the hourly pass will expire is already off
    (``hub.module_trials``) - the list offers what the hand-off lets in."""
    codes = dict(EntityFunction.objects.filter(function_code__in=MODULE_CODES).values_list("id", "function_code"))
    found: dict[str, set[str]] = {str(e): set() for e in entity_ids}
    for entity_id, function_id in EntityFunctionMap.objects.filter(
            entity_id__in=entity_ids, entity_function_id__in=list(codes), is_enabled=True,
    ).values_list("entity_id", "entity_function_id"):
        found[str(entity_id)].add(str(codes[function_id]))
    for entity_id, gone in module_trials.lapsed(entity_ids, MODULE_CODES).items():
        found.get(entity_id, set()).difference_update(gone)
    return found


def _display_names(codes: set[str]) -> dict[str, str]:
    if not codes:
        return {}
    return {str(code): name or str(code) for code, name in
            EntityFunction.objects.filter(function_code__in=codes).values_list("function_code", "function_name")}


def _company_day(iso: str, zone_name: str | None) -> str:
    """An instant as the day on the company's calendar (``entities.timezone``, else Hong Kong)."""
    instant = datetime.fromisoformat(iso)
    zone = ZoneInfo(DEFAULT_ZONE)
    if zone_name and zone_name.strip():
        try:
            zone = ZoneInfo(zone_name.strip())
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning("Entity list: unknown time zone %r; dated in %s", zone_name, DEFAULT_ZONE)
    return instant.astimezone(zone).date().isoformat()


def _contact(person: User | None) -> str | None:
    """The subscriber as "Name, address" (the user, 2026-12-10), or the address alone without a
    name. The address is their email, else their username (a v2-loaded person has no email; their
    username is their address)."""
    if person is None:
        return None
    name = f"{person.first_name or ''} {person.last_name or ''}".strip()
    address = (person.email or "").strip() or (person.username or "").strip()
    return ", ".join(part for part in (name, address) if part) or None


def build_entity_list(user: User, archived: str = "all") -> list[dict]:
    query = Entity.objects.all()
    if not is_superuser(user):
        query = query.filter(id__in=UserEntity.objects.filter(user_id=user.id).values("entity_id"),
                             archived_at__isnull=True)
    elif archived != "all":
        query = query.filter(archived_at__isnull=archived == "active")
    rows = list(query.annotate(
        setup_first=Case(When(status="onboarding", then=Value(0)), default=Value(1), output_field=IntegerField()),
    ).order_by("setup_first", Field("last_accessed_at").desc(nulls_last=True)))
    if not rows:
        return []
    ids = [r.id for r in rows]
    roles = dict(UserEntity.objects.filter(user_id=user.id, entity_id__in=ids).values_list("entity_id", "role"))
    viewed = dict(EntityView.objects.filter(user_id=user.id, entity_id__in=ids).values_list("entity_id", "viewed_at"))
    # Where Manage subscriptions lists the company for this person (subscription-api's rule): they
    # pay for it, or they are an approved admin or accountant of it. A superuser's own list is no
    # wider, so a company they only reach as superuser is not offered.
    sees_subscription = {entity_id for entity_id, role in UserEntity.objects.filter(
        user_id=user.id, entity_id__in=ids, approved=True).values_list("entity_id", "role")
        if role_at_least(role, "accountant")}
    sees_subscription |= set(EntityModuleSubscription.objects.filter(
        payer_user_id=user.id, entity_id__in=ids).values_list("entity_id", flat=True))
    accessors = {u.id: u for u in User.objects.filter(id__in={r.last_accessed_by_user_id for r in rows
                                                              if r.last_accessed_by_user_id})}
    # Whom to contact about a setup the person may not open (the user, 2026-12-08): its subscriber.
    locked = [r for r in rows if not may_set_up(user, r)]
    subscribers = {u.id: u for u in User.objects.filter(id__in={r.subscriber_user_id for r in locked
                                                                if r.subscriber_user_id})}
    locked_ids = {r.id for r in locked}
    modules = _modules(ids)
    attention = subscription_client.attention(ids)
    labels = _display_names({code for flags in attention.values() for code in (flags.get("trials") or {})})

    entries = []
    for row in rows:
        on = modules.get(str(row.id), set())
        flags = attention.get(str(row.id)) or {}
        trials = {code: end for code, end in (flags.get("trials") or {}).items() if code in on}
        accessor = accessors.get(row.last_accessed_by_user_id)
        role = roles.get(row.id)
        last = row.last_accessed_at.astimezone(UTC) if row.last_accessed_at else None
        gone = row.archived_at.astimezone(UTC) if row.archived_at else None
        seen = viewed.get(row.id)
        entries.append({
            "id": str(row.id),
            "name": row.name,
            "status": str(row.status) if row.status is not None else None,
            "modules": sorted(on),
            "trial_modules": sorted(trials),
            "trial_module_names": sorted(labels.get(code, code) for code in trials),
            "last_accessed_at": last.isoformat() if last else None,
            "last_accessed_by": f"{accessor.first_name or ''} {accessor.last_name or ''}".strip() or None
            if accessor else None,
            "role": str(role) if role else SystemRole.SUPERADMIN.value,
            "trial_ends_on": _company_day(min(trials.values(), key=datetime.fromisoformat), row.timezone)
            if trials else None,
            "payment_failed": bool(flags.get("payment_failed")),
            "archived_at": gone.isoformat() if gone else None,
            # minty-web's Xero badge (2026-11-16): connected companies only - a disconnected one keeps its
            # organisation (2026-11-10) without being connected to it.
            "xero_org_name": (row.xero_tenant_name or None) if row.status == "connected" else None,
            # Owner, 2026-12-08: a company still onboarding opens only for the person who started it
            # (its subscriber) or a superuser; minty-web draws everyone else's row unclickable.
            "can_set_up": row.id not in locked_ids,
            # The subscriber's "name, address" (address alone without a name) on a row the person may
            # not open; else null.
            "setup_contact": _contact(subscribers.get(row.subscriber_user_id)) if row.id in locked_ids else None,
            "created_at": row.created_at.astimezone(UTC).isoformat(),
            "last_viewed_at": seen.astimezone(UTC).isoformat() if seen else None,
            "can_manage_subscription": row.id in sees_subscription,
        })
    return entries


def my_entities(request: HttpRequest) -> HttpResponse:
    early, user = guard(request)
    if early is not None:
        return early
    superuser = is_superuser(user)
    archived = (request.GET.get("archived") or "all").strip().lower() if superuser else "all"
    if archived not in ARCHIVED_FILTERS:
        return refuse(request, "That list filter isn't one I know. Choose All, Active or Archived.", 422)
    try:
        entities = build_entity_list(user, archived)
    except Exception:
        logger.exception("Entity list API failed for user=%s", user.id)
        return refuse(request, "Your entities didn't load. Mind trying again?", 500)
    return respond(request, {"entities": entities, "is_superuser": superuser,
                             "notices": read_notices(request.GET.get("flash"))})


STILL_PAID = "This entity still has a paid subscription. Cancel its subscription first, then archive it."
NO_SUBSCRIPTION_ANSWER = ("I couldn't check this entity's subscription just now, so nothing was changed. "
                          "Mind trying again in a moment?")


def _superuser_and_company(request: HttpRequest, entity_id: str, verb: str):
    """``(early, user, org)``: POST, the door, a superuser (owner, 2026-11-10: only a superuser
    archives or restores a company), and the company - archived or not - by id."""
    if request.method not in ("POST", "OPTIONS"):
        return refuse(request, "Method not allowed", 405), None, None
    early, user = guard(request)
    if early is not None:
        return early, None, None
    if not is_superuser(user):
        return refuse(request, f"Only Minty support can {verb} an entity.", 403), None, None
    try:
        org = Entity.objects.filter(id=uuid.UUID(str(entity_id))).first()
    except ValueError:
        org = None
    if org is None:
        return refuse(request, "I couldn't find that entity.", 404), None, None
    return None, user, org


def archive_entity(request: HttpRequest, entity_id: str) -> HttpResponse:
    """``POST /api/me/entities/<id>/archive``: a superuser archives a company (owner, 2026-11-10:
    superusers only - it leaves every list but a superuser's and every door refuses it).

    Refused while minty-subscription-api says a module is paid for (``paid_modules``: active or past
    due); a trial, or a cancellation running out its paid time, does not block. No answer, or an
    answer without ``paid_modules``, archives nothing. Archiving an archived company keeps its first
    stamp."""
    early, user, org = _superuser_and_company(request, entity_id, "archive")
    if early is not None:
        return early
    try:
        paid = subscription_client.entity_facts(str(org.id)).get("paid_modules")
    except subscription_client.SubscriptionUnavailable:
        return refuse(request, NO_SUBSCRIPTION_ANSWER, 503)
    if paid is None:
        logger.error("Archive: minty-subscription-api's facts for entity=%s carry no paid_modules", org.id)
        return refuse(request, NO_SUBSCRIPTION_ANSWER, 503)
    if paid:
        return refuse(request, STILL_PAID, 409)
    updated = Entity.objects.filter(id=org.id, archived_at__isnull=True).update(
        archived_at=datetime.now(UTC), archived_by_user_id=user.id)
    logger.info("Company archived entity=%s actor=%s updated=%s", org.id, user.id, updated)
    return respond(request, {"message": f"\"{org.name}\" is archived."})


def restore_entity(request: HttpRequest, entity_id: str) -> HttpResponse:
    """``POST /api/me/entities/<id>/restore``: a superuser brings an archived company back (owner,
    2026-11-10: superusers only, as archiving is). Clears ``archived_at`` and
    ``archived_by_user_id``; restoring an active company changes nothing."""
    early, user, org = _superuser_and_company(request, entity_id, "restore")
    if early is not None:
        return early
    Entity.objects.filter(id=org.id).update(archived_at=None, archived_by_user_id=None)
    logger.info("Company restored entity=%s actor=%s was_archived=%s", org.id, user.id, org.archived_at is not None)
    return respond(request, {"message": f"\"{org.name}\" is back for everyone who belongs to it."})
