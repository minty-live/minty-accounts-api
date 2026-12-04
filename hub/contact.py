"""The apps' "Talk to Minty" chat: ``POST /api/me/contact`` - Flask's
``user_management/routes/contact_api.py`` (Phase 5 of the Flask retirement, 2026-11-06).

``{name, email, company, topic, message, app, entity?}`` is checked as on the screen (the email
with the invitations' rule, since it becomes the Reply-To) and emailed to ``CONTACT_EMAIL`` from
``CONTACT_FROM``, Reply-To the address given. The typed details are the customer's to give; WHICH
ACCOUNT sent it is not: the email always names the token's person ("Signed in as"). ``entity``,
the company the chat was opened from, is checked against membership (as My Profile's).

Files (user, 2026-12-04): since ``@minty/shared`` v0.49 the apps post a multipart form - the same
fields plus a ``files`` part each - and the JSON body stays accepted. Up to ``FILES_MAX`` files,
``FILES_MAX_BYTES`` together, each an allowed kind by its extension AND its content (a ``.pdf``
must start ``%PDF``); the attachment's type is what the content shows, never the browser's word.
The same list is ``@minty/shared``'s ``contact/rules.ts`` - change the two together.

Fails loudly: an unset ``CONTACT_EMAIL`` or ``CONTACT_FROM`` is a 500 and a failed send a 502, so a
customer never reads "Sent!" for a message nobody will get. A per-person throttle
(``HOURLY_LIMIT``, in process memory, so per worker - Flask's) stops one account flooding the inbox.
"""

from __future__ import annotations

import html
import json
import logging
import threading
import time
import unicodedata
from collections import defaultdict, deque

from django.conf import settings
from django.core.files.uploadedfile import UploadedFile
from django.core.mail import EmailMessage
from django.http import HttpRequest, HttpResponse
from minty_shared.images import sniff_heif

from hub.profile import entity_context
from hub.rules import invite_address_error
from hub.transport import guard, refuse, respond

logger = logging.getLogger("minty-accounts-api")

TOPICS = ("Getting started", "Billing & pricing", "Technical issue", "Xero / integrations", "Something else")
APPS = ("minty-web", "minty-payment-request-web", "minty-petty-cash-web", "minty-onboarding-web")
MESSAGE_MAX = 5000
NAME_MAX = 100
COMPANY_MAX = 150
HOURLY_LIMIT = 5
FILES_MAX = 5
FILES_MAX_BYTES = 10 * 1024 * 1024
#: A file name in the mail, extension kept.
FILE_NAME_MAX = 120

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _is_text(data: bytes) -> bool:
    if b"\0" in data:
        return False
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


#: Each allowed extension: the attachment's type, and what its content must look like.
FILE_KINDS = {
    ".jpg": ("image/jpeg", lambda d: d.startswith(b"\xff\xd8\xff")),
    ".jpeg": ("image/jpeg", lambda d: d.startswith(b"\xff\xd8\xff")),
    ".png": ("image/png", lambda d: d.startswith(b"\x89PNG\r\n\x1a\n")),
    ".webp": ("image/webp", lambda d: d[:4] == b"RIFF" and d[8:12] == b"WEBP"),
    ".heic": ("image/heic", lambda d: sniff_heif(d[:16]) is not None),
    ".heif": ("image/heif", lambda d: sniff_heif(d[:16]) is not None),
    ".pdf": ("application/pdf", lambda d: d.startswith(b"%PDF")),
    ".xlsx": (XLSX, lambda d: d.startswith(b"PK\x03\x04")),
    ".docx": (DOCX, lambda d: d.startswith(b"PK\x03\x04")),
    ".xls": ("application/vnd.ms-excel", lambda d: d.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")),
    ".csv": ("text/csv", _is_text),
}

REFUSED = "A detail needs another look before this can send."
FIELD = {
    "name_empty": "Your name is still empty. Add your name to continue.",
    "name_long": f"Your name is over {NAME_MAX} characters. Shorten it to {NAME_MAX} or fewer.",
    "email_empty": "The email is still empty. Add your email so we can reply.",
    "company_empty": "The company is still empty. Add the company this is about.",
    "company_long": f"The company is over {COMPANY_MAX} characters. Shorten it to {COMPANY_MAX} or fewer.",
    "topic": "No topic is picked yet. Pick the one closest to your question.",
    "message_empty": "The message is still empty. Tell us how we can help.",
    "message_long": f"The message is over {MESSAGE_MAX:,} characters. Shorten it to {MESSAGE_MAX:,} or fewer.",
    "app": "This app can't send messages yet. Email us instead.",
    "files_many": f"That's more than {FILES_MAX} files. Attach {FILES_MAX} or fewer.",
    "files_big": f"These files are over {FILES_MAX_BYTES // 1024 // 1024} MB together. Remove one or attach smaller files.",
}
NOT_ALLOWED = "{name} can't be attached. Attach photos, PDFs, spreadsheets, CSV or Word files."
EMPTY_FILE = "{name} is empty. Attach the file again."
NO_ACCESS = "You don't have access to that company."
HOUSE = "Something went wrong on our side. Please try again in a moment."

_recent: dict[str, deque[float]] = defaultdict(deque)
_recent_lock = threading.Lock()


def reset_throttle() -> None:
    """Forget every count (tests)."""
    with _recent_lock:
        _recent.clear()


def _allow(user_id: str) -> bool:
    now = time.monotonic()
    with _recent_lock:
        sent = _recent[user_id]
        while sent and now - sent[0] > 3600:
            sent.popleft()
        if len(sent) >= HOURLY_LIMIT:
            return False
        sent.append(now)
        return True


def _one_line(value: str) -> str:
    """No line break may reach a header (it could add headers)."""
    return " ".join((value or "").split())


def _text(body: dict, key: str) -> str:
    value = body.get(key)
    return value.strip() if isinstance(value, str) else ""


def _problems(body: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    name = _text(body, "name")
    if not name:
        out["name"] = FIELD["name_empty"]
    elif len(name) > NAME_MAX:
        out["name"] = FIELD["name_long"]
    email = _text(body, "email")
    if not email:
        out["email"] = FIELD["email_empty"]
    elif problem := invite_address_error(email):
        out["email"] = problem
    company = _text(body, "company")
    if not company:
        out["company"] = FIELD["company_empty"]
    elif len(company) > COMPANY_MAX:
        out["company"] = FIELD["company_long"]
    if not isinstance(body.get("topic"), str) or body["topic"] not in TOPICS:
        out["topic"] = FIELD["topic"]
    message = _text(body, "message")
    if not message:
        out["message"] = FIELD["message_empty"]
    elif len(message) > MESSAGE_MAX:
        out["message"] = FIELD["message_long"]
    if body.get("app") not in APPS:
        out["app"] = FIELD["app"]
    return out


def _file_name(raw: str, index: int, extension: str) -> str:
    """The name the mail gives a file: no folders, no control characters (none can reach a MIME
    header), at most ``FILE_NAME_MAX`` with its extension kept."""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(c for c in name if unicodedata.category(c)[0] != "C").strip()
    if not name or name.startswith("."):
        name = f"attachment-{index}{extension}"
    if len(name) > FILE_NAME_MAX:
        name = name[: FILE_NAME_MAX - len(extension)] + extension
    return name


def _files(uploads: list[UploadedFile]) -> tuple[list[tuple[str, bytes, str]], str | None]:
    """``(attachments, problem)``: each file as ``(name, content, type)``, or the one sentence that
    refuses them all."""
    if len(uploads) > FILES_MAX:
        return [], FIELD["files_many"]
    if sum(u.size or 0 for u in uploads) > FILES_MAX_BYTES:
        return [], FIELD["files_big"]
    out: list[tuple[str, bytes, str]] = []
    for index, upload in enumerate(uploads, start=1):
        shown = _one_line(upload.name or "")
        dot = shown.rfind(".")
        extension = shown[dot:].lower() if dot >= 0 else ""
        kind = FILE_KINDS.get(extension)
        data = upload.read()
        if not data:
            return [], EMPTY_FILE.format(name=shown)
        if kind is None or not kind[1](data):
            return [], NOT_ALLOWED.format(name=shown)
        out.append((_file_name(upload.name or "", index, extension), data, kind[0]))
    return out, None


def _body(request: HttpRequest) -> tuple[dict | None, list[UploadedFile]]:
    """The answers and the files: a form (v0.49 - multipart; minty-onboarding-api passes on one
    without files urlencoded) or the JSON body before it."""
    if request.content_type in ("multipart/form-data", "application/x-www-form-urlencoded"):
        return {key: request.POST.get(key) for key in request.POST}, request.FILES.getlist("files")
    try:
        body = json.loads(request.body or b"null")
    except (ValueError, UnicodeDecodeError):
        body = None
    return (body if isinstance(body, dict) else None), []


def _html(**fields) -> str:
    names = ", ".join(name for name, _, _ in fields["files"]) or "None"
    rows = [("Name", fields["name"]), ("Email", fields["email"]), ("Company", fields["company"]),
            ("Signed in as", fields["account"]), ("Opened from", fields["on_record"] or "-"), ("App", fields["app"]),
            ("Topic", fields["topic"]), ("Files", names)]
    cells = "".join(f"<tr><td style='padding:4px 12px 4px 0;color:#666'>{html.escape(k)}</td>"
                    f"<td style='padding:4px 0'>{html.escape(v)}</td></tr>" for k, v in rows)
    text = html.escape(fields["message"]).replace("\n", "<br>")
    return f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#111'><table>{cells}</table><hr><p>{text}</p></div>"


def my_contact(request: HttpRequest) -> HttpResponse:
    early, user = guard(request)
    if early is not None:
        return early
    if request.method != "POST":
        return refuse(request, "Method not allowed", 405)
    inbox, sender = settings.CONTACT_EMAIL, settings.CONTACT_FROM
    body, uploads = _body(request)
    if body is None:
        return respond(request, {"error": REFUSED, "fields": {"message": FIELD["message_empty"]}}, 422)
    problems = _problems(body)
    attachments, files_problem = _files(uploads)
    if files_problem:
        problems["files"] = files_problem
    if problems:
        return respond(request, {"error": REFUSED, "fields": problems}, 422)
    on_record = None
    if body.get("entity"):
        entity = entity_context(user, str(body["entity"]))
        if entity is None:
            return refuse(request, NO_ACCESS, 403)
        on_record = entity["name"]
    if not inbox or not sender:
        missing = " and ".join(n for n, v in (("CONTACT_EMAIL", inbox), ("CONTACT_FROM", sender)) if not v)
        logger.error("%s not set: a contact message was refused", missing)
        return refuse(request, HOUSE, 500)
    if not _allow(str(user.id)):
        return refuse(request, f"That's a lot of messages in one hour. Try again later, or email us at {inbox}.", 429)
    name, email, topic = _one_line(_text(body, "name")), _text(body, "email"), body["topic"]
    message = EmailMessage(
        subject=f"[Minty app] {topic} — {name}", from_email=sender, to=[inbox], reply_to=[email],
        body=_html(name=name, email=email, company=_text(body, "company"), account=user.email or "",
                   on_record=on_record, app=body["app"], topic=topic, message=_text(body, "message"),
                   files=attachments),
    )
    message.content_subtype = "html"
    for name, data, mime in attachments:
        message.attach(name, data, mime)
    try:
        message.send()
    except Exception:
        logger.exception("Contact message from user=%s failed to send", user.id)
        return refuse(request, f"We couldn't send your message just now. Try again, or email us at {inbox}.", 502)
    logger.info("Contact message sent for user=%s topic=%r app=%s files=%d", user.id, topic, body["app"],
                len(attachments))
    return respond(request, {"sent": True, "reply_to": email})
