"""The two mails this service sends draw in the Minty tokens, main's palette (owner, 2026-11-18): #4fc7c7 for the button, link teal #2e9b9b for the
code and the company name, the neutral greys for text - and never Brand #54D3DA as a fill."""

from __future__ import annotations

import re

from hub.email_signin import _code_email_html
from hub.invitations import _build_invitation_html

PALETTE = {
    "#ffffff", "#fff", "#f5f7fa", "#eef1f4", "#16202e", "#6b7380", "#8b93a0",
    "#2e9b9b", "#4fc7c7",
    # Dark (owner, 2026-12-04): Part 13's Dark roles - page, card, sunk, rule; title, text,
    # muted; link teal.
    "#111313", "#181b1b", "#1e2222", "#242828", "#f8f9f9", "#bfc4c4", "#a3aaaa", "#83dde2",
}


def _colours(html: str) -> set[str]:
    return {c.lower() for c in re.findall(r"#[0-9a-fA-F]{3,6}\b", html)}


def test_sign_in_code_mail_uses_the_palette():
    html = _code_email_html("123456")
    assert _colours(html) <= PALETTE, _colours(html) - PALETTE
    assert "color:#2e9b9b;\">123456<" in html.replace("letter-spacing:8px;", "")


def test_invitation_mail_uses_the_palette():
    html = _build_invitation_html("Acme", "manager", "Jo", "https://x.test/accept?t=1")
    assert _colours(html) <= PALETTE, _colours(html) - PALETTE
    assert "background:#4fc7c7;color:#ffffff;" in html
    assert "#54d3da" not in html.lower()


def _says_dark(html: str) -> None:
    """A mail app on a dark device draws the email as sent and applies our dark rules (Apple
    Mail, Outlook for Mac; Outlook.com through [data-ogsc]) once the email says it designs for
    both schemes - instead of inverting it on its own."""
    assert '<meta name="color-scheme" content="light dark">' in html
    assert '<meta name="supported-color-schemes" content="light dark">' in html
    assert "@media (prefers-color-scheme: dark)" in html
    assert "[data-ogsc]" in html
    assert 'class="d-page' in html and "d-card" in html


def test_sign_in_code_mail_reads_in_a_dark_mail_app():
    html = _code_email_html("123456")
    _says_dark(html)
    assert "d-link" in html  # the code itself turns the light link teal


def test_invitation_mail_reads_in_a_dark_mail_app():
    html = _build_invitation_html("Acme", "manager", "Jo", "https://x.test/accept?t=1")
    _says_dark(html)
    # the button and its white label are the same in both themes (D-02): no dark rule names it
    dark = html[html.index("@media (prefers-color-scheme: dark)"):].split("</style>")[0]
    assert "m-btn" not in dark
