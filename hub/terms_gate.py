"""The Terms gate for the browser session - Flask's ``legal/routes/gate.py``
``require_terms_acceptance`` (Phase 6 of the Flask retirement, 2026-11-06).

A person signed in through the cookie who has not agreed to the live Terms is sent to the company
list (``/entity``), which hands over to minty-web, which draws the acceptance panel over itself;
a JSON caller gets 403 ``terms_acceptance_required``. Nobody signed in, the routes that get a
person in or out, and the acceptance flow itself are never gated (``ALLOWED``). The answer is
cached in the session as the version agreed, so a new version re-asks everyone.

**Fail closed** (the T&C rework, 2026-12-02; Flask's "an outage is worse than a skipped backstop"
is reversed): a live version with no manifest entry, or a failure of the check itself, counts as
owed (``hub.terms.owes_terms``), and the service refuses to start when the version it asks for has
no fingerprint (:class:`TermsGateMiddleware` is built as the app loads). The bearer routes carry no
cookie: ``hub/transport.py`` asks the same question for them.
"""

from __future__ import annotations

import logging

from django.core.exceptions import ImproperlyConfigured
from django.http import HttpRequest, HttpResponseRedirect
from minty_shared import tokens

from core.flask_json import flask_json
from hub import registry
from hub.session import USER_KEY
from hub.terms import owes_terms

logger = logging.getLogger("minty-accounts-api")

TERMS_OK_KEY = "terms_ok"
ALLOWED = frozenset({
    "health", "home", "register", "auth_notices", "email_request_code", "email_verify_code", "email_handoff",
    "logout", "invitation_accept", "entity_list", "legal_current", "invite_terms_status", "terms_status",
    "terms_accept", "invitation_logo",
    # Xero's return: its start routes stay gated, so only a flow begun while agreed gets here, and
    # gating it threw away a connect the person had already granted at Xero (Flask did; 2026-11-06).
    "xero_callback",
})


def _wants_json(request: HttpRequest) -> bool:
    return ("/api/" in request.path or request.content_type == "application/json"
            or request.headers.get("X-Requested-With") == "XMLHttpRequest"
            or "application/json" in (request.headers.get("Accept") or "").lower())


class TermsGateMiddleware:
    def __init__(self, get_response):
        problems = registry.manifest_problems()
        if problems:
            raise ImproperlyConfigured("Legal manifest: " + "; ".join(problems))
        self.get_response = get_response

    def __call__(self, request: HttpRequest):
        return self.get_response(request)

    def process_view(self, request: HttpRequest, view_func, view_args, view_kwargs):
        user_id = request.session.get(USER_KEY)
        match = request.resolver_match
        if not user_id or match is None or match.url_name in ALLOWED:
            return None
        live = "|".join(registry.live_versions())  # every asked document (the T&C rework, slice 3)
        if request.session.get(TERMS_OK_KEY) == live:
            return None
        if not owes_terms(user_id):
            request.session[TERMS_OK_KEY] = live
            return None
        if _wants_json(request):
            return flask_json({"status": "error", "message": tokens.TERMS_OWED, **tokens.terms_owed_body()}, 403)
        return HttpResponseRedirect("/entity")
