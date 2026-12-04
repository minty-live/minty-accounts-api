"""Dark mode for the two mails this service sends (owner, 2026-12-04: Dark from launch).

A mail app on a dark device does one of two things. Apple Mail, Outlook for Mac and Outlook.com
(which marks its dark view with ``[data-ogsc]``) draw the email as sent and apply the email's own
dark rules - once the email says, with the two metas, that it is designed for both schemes.
Gmail and the Outlook phone apps redraw it themselves; nothing reaches those.

The rules re-colour by class (``d-*``), with ``!important`` because the light colours are inline
(the only styling Outlook and Gmail keep). The values are Part 13's Dark roles, as
``@minty/shared``'s colors.css holds them. The teal button and its white label are the same in
both themes (D-02), so no rule names the button.
"""

from __future__ import annotations

DARK_META = (
    '<meta name="color-scheme" content="light dark">\n'
    '<meta name="supported-color-schemes" content="light dark">\n'
)

# role class -> declaration (Dark)
_RULES = {
    "d-page": "background:#111313",  # surface/page
    "d-card": "background:#181b1b",  # surface/card
    "d-sunk": "background:#1e2222",  # surface/sunk
    "d-title": "color:#f8f9f9",  # text/primary
    "d-text": "color:#bfc4c4",  # text/secondary
    "d-mute": "color:#a3aaaa",  # text/muted
    "d-link": "color:#83dde2",  # text/link
    "d-rule": "border-top-color:#242828",  # border/subtle
}


def _block(prefix: str) -> str:
    return "\n".join(f"  {prefix}.{name} {{ {rule} !important; }}" for name, rule in _RULES.items())


DARK_STYLE = (
    ":root { color-scheme: light dark; supported-color-schemes: light dark; }\n"
    "@media (prefers-color-scheme: dark) {\n" + _block("") + "\n}\n" + _block("[data-ogsc] ") + "\n"
)
