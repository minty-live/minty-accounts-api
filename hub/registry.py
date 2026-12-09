"""The published legal documents' manifest - Flask's ``legal/registry.py`` copied unchanged (Phase 5 of the
Flask retirement, 2026-11-06): it is plain Python, and Flask and this service read the same
``terms_consent`` rows and versions while both run. Its own notes follow.


A MANIFEST, NOT THE DOCUMENTS
-----------------------------
The documents themselves left this app on 2026-10-12 (for minty-web), and since
2026-12-09 the `.md` files, the Markdown renderer and the registry live in
**@minty/shared** (minty-shared-ts `src/legal/`, v0.57), which minty-web and
minty-www both read; the Legal centre on www.dailyminty.com/legal is where
anyone reads them. What stays here is the table below: which versions exist,
when each took effect, and what each one's SHA-256 is.

The split: **this app names the version; @minty/shared supplies the text.** This
side owns the record (`terms_consent`) and therefore has to own the version a
consent row may name, and the fingerprint stamped into it. If both apps decided
which version was live, a deploy skew would refuse sign-ups.

WHY A FINGERPRINT
-----------------
Recording "this person accepted beta-1" proves they clicked a button with a
label on it. It does not prove what the document said. So every consent row
also stores the SHA-256 of the exact wording shown, and this table is where
that number comes from — never the client, which sends one only so it can be
COMPARED (`blueprints/legal/routes/hub.py`).

The hash is taken over the `.md`, never a PDF: PDF writers embed a creation
timestamp, so building the same PDF twice yields two different fingerprints.
It is computed over text normalised to `\\n` endings with trailing whitespace
stripped and one trailing newline — part of the definition of the fingerprint,
not an implementation detail, and minty-shared-ts's
`src/legal/registry.ts::normalise` is the same function. It must not
change once anything is published.

KEEPING THE TWO IN STEP
-----------------------
`MANIFEST` and minty-shared-ts's `PINNED_HASHES` are the same table, and a version
added or repinned in one must be changed in the other in the same breath.
`verify_manifest()` can no longer check a hash against a file — there is no
file here any more. What catches a divergence:

  1. minty-shared-ts's `src/legal/__tests__/registry.test.ts` — re-hashes every
     `.md` and holds the pins as frozen literals.
  2. `tests/test_legal_manifest.py` — this table's invariants.
  3. `manifest_problems()` at startup — the Terms gate refuses to start on a
     live version with no manifest entry, or a Terms version with no fingerprint.
  4. The stack e2e job — the two RUNNING services compared.
  5. `POST /api/me/terms/accept`'s 409 `document_mismatch` — the last line.

A version whose `pinned` is False is still a DRAFT: its wording is not final
and it shows a draft notice. Pin it (and only then) when the wording is final.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from minty_shared.config import is_development

logger = logging.getLogger("minty-accounts-api")

TERMS = "terms"
PRIVACY = "privacy"
#: The Beta Transition Terms (the T&C rework, 2026-12-03): owed only by a beta account - one the
#: cutover load brought from the live backup (``user.beta_account``). Spelled as minty-web's kind and
#: the Legal centre's address (``/legal/beta-transition``); the consent row says ``beta_transition``.
BETA_TRANSITION = "beta-transition"
DOCUMENT_KINDS = (TERMS, PRIVACY, BETA_TRANSITION)
#: ``terms_consent.document`` for each kind (minty-db v0.23's check: terms / privacy / beta_transition).
DB_DOCUMENT = {TERMS: "terms", PRIVACY: "privacy", BETA_TRANSITION: "beta_transition"}

# The single setting that drives who gets asked to agree. Changing it moves
# every user from AGREED_CURRENT to OUT_OF_DATE at once — that is the whole
# mechanism for a Terms revamp, so change it only for meaningful revisions.
# A typo fix gets a new file and leaves this alone.
#
# @minty/shared has the same two settings, for which version the Legal centre
# shows (its `current`). Change them together — this one
# decides which version a consent row may name, and a skew means nobody can
# agree (`/api/me/terms/accept` answers 409 `document_mismatch` rather than
# record an agreement to wording nobody read).
#
# 2026-11-28 since 2026-12-01 (the owner's T&C rework): the General T&C and
# Privacy Policy of 28 Nov 2026, operated by Daily Minty Limited. Whoever agreed
# to beta-1 is asked again (accepted: the data is reloaded from live at cutover).
CURRENT_TERMS_VERSION = os.environ.get("CURRENT_TERMS_VERSION", "2026-11-28")
CURRENT_PRIVACY_VERSION = os.environ.get("CURRENT_PRIVACY_VERSION", "2026-11-28")
CURRENT_BETA_TRANSITION_VERSION = os.environ.get("CURRENT_BETA_TRANSITION_VERSION", "2026-11-28")


def _optional_setting(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


#: The Beta Transition Terms' effective date and the date a beta account must accept by, as shown
#: (e.g. "31 January 2027"). Settings, never written into the text (the plan's g.5, decided
#: 2026-12-03): blank means none, and the acceptance page hides its deadline line.
BETA_TRANSITION_EFFECTIVE_DATE = _optional_setting("BETA_TRANSITION_EFFECTIVE_DATE")
BETA_TRANSITION_DEADLINE = _optional_setting("BETA_TRANSITION_DEADLINE")

#: The marketing sentence's version and what it covers, stored on every ``marketing_consent`` row
#: (decided 2026-12-03): the 28 Nov 2026 wording, marketing emails.
MARKETING_WORDING_VERSION = "2026-11-28"
MARKETING_SCOPE = "email"

# Whether an unpinned (draft) document shows its "this wording is not final"
# banner on the acceptance panel: in development only. APP_ENV=development is
# the one switch for every development-only feature (owner, 2026-11-20; it
# replaced LEGAL_SHOW_DRAFT_BANNER), so production never shows it. The live
# 2026-11-28 pair is pinned and shows no banner anywhere; privacy/beta-1 (no
# longer live) is a placeholder draft. @minty/shared's registry follows the same
# rule (minty-shared-ts src/legal/registry.ts).
SHOW_DRAFT_BANNER = is_development()

# Whether sign-up REFUSES to create an account without agreement.
#
# ON as of Phase 6. A sign-up that does not carry an explicit agreement to the
# live version is rejected with 400 — no account, no consent row.
#
# *** DEPLOY ORDER STILL MATTERS ***
#
# Minty and the apps that sign people up release separately. If this is on in
# Flask while minty-web is still running a bundle that does not send
# `terms_accepted`, EVERY sign-up through it fails. The order is: ship Flask
# accepting the fields, ship the frontend sending them, confirm both are live,
# and only then deploy with this on.
#
# Set REQUIRE_TERMS_AT_SIGNUP=false to fall back to the rollout behaviour
# without a code change — sign-up succeeds and the person meets the acceptance
# gate at their next request instead. That is the lever to pull if sign-ups
# start failing after a deploy.
REQUIRE_TERMS_AT_SIGNUP = (
    os.environ.get("REQUIRE_TERMS_AT_SIGNUP", "true").strip().lower() == "true"
)


@dataclass(frozen=True)
class ManifestEntry:
    """One published version, as this app knows it — everything but the words.

    Deliberately keeps the attribute names the old `LegalDocument` had, minus
    `text` and `html`, so the gate and the hub API read the same as before.
    """

    kind: str
    version: str
    #: SHA-256 of the normalised `.md`. MANDATORY for `terms` — it is what goes
    #: into `terms_consent.document_hash`.
    sha256: str | None
    effective_date: str | None
    is_pinned: bool

    @property
    def show_draft_notice(self) -> bool:
        """Whether the acceptance panel should warn that this is a draft.

        Kept as a property rather than a second condition at the call site, so
        every reader asks one question and they cannot disagree about it.
        """
        return not self.is_pinned and SHOW_DRAFT_BANNER


# Every published version. Per version:
#
#   sha256         the fingerprint of the normalised `.md` held by @minty/shared.
#                  Mandatory for `terms`: it is the number recorded against a
#                  consent, and a version with none could not be agreed to.
#                  `privacy` may be None — no consent is ever recorded for the
#                  Privacy Policy, and @minty/shared's registry supplies the
#                  fingerprint the Legal centre prints.
#   effective_date exactly as printed in the document header (every surface
#                  renders the string verbatim). None where a version has no
#                  recorded date, and `GET /legal/current` reports null rather
#                  than inventing one.
#   pinned         whether the wording is final. False == draft.
#
# terms/beta-1 was pinned on 2026-09-18, in the commit that filled the header
# date and the §23 contact email and address. From here on its wording is
# final: a change of any kind — even a typo — is a new file (`beta-2.md` in
# minty-shared-ts), never an edit of the existing one, or every consent row pointing
# at it looks tampered with.
#
# privacy/beta-1 is UNPINNED on purpose: it was a placeholder awaiting the
# actual policy text (runbook open decision #1), which is privacy/2026-11-28.
#
# terms/2026-11-28 and privacy/2026-11-28 (the owner's documents of 28 Nov 2026)
# were pinned on 2026-12-01 with minty-web's fingerprints (the files are
# @minty/shared's since v0.57).
# terms/2026-11-28 was re-pinned in place on 2026-12-08 (owner, dev period: the
# Subscriber added); earlier test acceptances keep the old fingerprint.
MANIFEST: dict[tuple[str, str], ManifestEntry] = {
    (TERMS, "beta-1"): ManifestEntry(
        kind=TERMS,
        version="beta-1",
        sha256="c90a335ed1b5b8cf5d8f5dc6702117418878594053ef3c0720b7816182c7c438",
        effective_date="18 September 2026",
        is_pinned=True,
    ),
    (PRIVACY, "beta-1"): ManifestEntry(
        kind=PRIVACY,
        version="beta-1",
        sha256=None,
        effective_date=None,
        is_pinned=False,
    ),
    (TERMS, "2026-11-28"): ManifestEntry(
        kind=TERMS,
        version="2026-11-28",
        sha256="e2d5e2606a42e3aba2e7f9c2aac9c8da2ac342e712039ec70cf305dec9de0cf7",
        effective_date="28 November 2026",
        is_pinned=True,
    ),
    (PRIVACY, "2026-11-28"): ManifestEntry(
        kind=PRIVACY,
        version="2026-11-28",
        sha256="7cbb14ef7bc71e70aad7fd45af40cde50298939a1b0be8b5835cdf5c3fbad034",
        effective_date="28 November 2026",
        is_pinned=True,
    ),
    # minty-shared-ts src/legal/documents/beta-transition/2026-11-28.md, pinned 2026-12-02. No date in
    # the text: the effective date is BETA_TRANSITION_EFFECTIVE_DATE.
    (BETA_TRANSITION, "2026-11-28"): ManifestEntry(
        kind=BETA_TRANSITION,
        version="2026-11-28",
        sha256="29c84922fc9a87d1c2b0427d550e27c02483ec25399b8a486984fa2705e648fe",
        effective_date=None,
        is_pinned=True,
    ),
}


def get_version(kind: str, version: str) -> ManifestEntry | None:
    return MANIFEST.get((kind, version))


def current_version(kind: str) -> str:
    if kind == TERMS:
        return CURRENT_TERMS_VERSION
    if kind == PRIVACY:
        return CURRENT_PRIVACY_VERSION
    if kind == BETA_TRANSITION:
        return CURRENT_BETA_TRANSITION_VERSION
    raise ValueError(f"no such legal document: {kind!r}")


def live_versions() -> tuple[str, ...]:
    """Every asked-for version, in DOCUMENT_KINDS order: what a remembered "nothing owed" is keyed on."""
    return tuple(current_version(kind) for kind in DOCUMENT_KINDS)


def get_current(kind: str) -> ManifestEntry | None:
    return get_version(kind, current_version(kind))


def all_versions(kind: str) -> list[str]:
    return sorted(v for (k, v) in MANIFEST if k == kind)


def previous_version(kind: str, version: str) -> str | None:
    """The version published before `version`, or None if it is the first."""
    versions = all_versions(kind)
    if version not in versions:
        return None
    index = versions.index(version)
    return versions[index - 1] if index > 0 else None


def manifest_problems() -> list[str]:
    """What would make a document unagreeable - a ``terms`` version with no fingerprint, or a live
    version of any kind with no entry or no fingerprint - without logging anything. The Terms gate
    refuses to start on any of them (``hub/terms_gate.py``, the T&C rework 2026-12-02; every asked
    document since slice 3, 2026-12-03)."""
    problems = [f"{kind}/{version}: no fingerprint — a consent for it could not be recorded"
                for (kind, version), entry in MANIFEST.items() if kind == TERMS and not entry.sha256]
    for kind in DOCUMENT_KINDS:
        entry = get_current(kind)
        if entry is None:
            problems.append(f"{kind}: CURRENT version {current_version(kind)!r} is not in the manifest")
        elif not entry.sha256 and kind != TERMS:
            problems.append(f"{kind}/{entry.version}: the CURRENT version has no fingerprint")
    return problems


def verify_manifest() -> list[str]:
    """:func:`manifest_problems`, logged at ERROR, plus a warning per unpinned (draft) version.

    It CANNOT verify the wording — the files are @minty/shared's (see the module
    docstring), and a document edited in place is caught by its tests and by
    the stack e2e job, not here.
    """
    for (kind, version), entry in MANIFEST.items():
        if not entry.is_pinned:
            logger.warning(
                f"Legal: {kind}/{version} is UNPINNED (draft). "
                "Pin it here and in minty-shared-ts's src/legal/registry.ts "
                "before this version is published."
            )
    problems = manifest_problems()
    for problem in problems:
        logger.error(f"Legal: {problem}")
    return problems
