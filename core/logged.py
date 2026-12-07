"""An expected refusal that is already on record (the access line, and our own INFO line where it
says why): Django adds no ``WARNING Forbidden/Unauthorized/Conflict: <path>`` of its own.

Production, 2026-12-02: a WARNING per designed refusal (the Terms owed, a sign-in that ended, a
company disconnected on purpose) tripped the log watching.
"""

from __future__ import annotations

from django.http import HttpResponse


def logged(response: HttpResponse) -> HttpResponse:
    response._has_been_logged = True
    return response
