"""Modules whose free trial is over at ``trial_end`` - before subscription-api's hourly
``close-trials`` pass switches them off (``minty_shared.trials``, known gap 2026-12-02).

The doors read ``entity_function_map.is_enabled``; between ``trial_end`` and the pass it still says
"on", so a company was let in and then cut off mid-session. ``module_enabled`` and the entity list
ask this as well, so the cut lands at sign-in. One query for any number of companies.
"""

from __future__ import annotations

from datetime import UTC, datetime

from minty_db.models import EntityModuleSubscription
from minty_shared.trials import ModuleRow, trial_ended, trial_lapsed

_COLUMNS = ("entity_id", "function_code", "phase", "trial_end", "first_billed_at", "payer_user_id")


def _rows_by_entity(entity_ids) -> dict[str, list[ModuleRow]]:
    found: dict[str, list[ModuleRow]] = {str(e): [] for e in entity_ids}
    for entity_id, *values in EntityModuleSubscription.objects.filter(entity_id__in=list(entity_ids)).values_list(
            *_COLUMNS):
        found.setdefault(str(entity_id), []).append(ModuleRow(*values))
    return found


def lapsed(entity_ids, codes, now: datetime | None = None) -> dict[str, set[str]]:
    """Each company's modules (of ``codes``) past ``trial_end`` that the next pass will expire."""
    now = now or datetime.now(UTC)
    return {entity_id: {code for code in codes if trial_lapsed(rows, code, now)}
            for entity_id, rows in _rows_by_entity(entity_ids).items()}


def is_lapsed(entity_id, code: str) -> bool:
    return code in lapsed([entity_id], [code]).get(str(entity_id), set())


def ended(entity_id, code: str) -> bool:
    """Off because its free trial ended (expired by the pass, or lapsed) - not cancelled or never on."""
    return trial_ended(_rows_by_entity([entity_id]).get(str(entity_id), []), code, datetime.now(UTC))
