"""Turn raw RFC 5322 bytes into tool results, and tool arguments into outgoing mail.

Everything a message contains is untrusted content: it is returned as data, capped in
size, and never interpreted. HTML is reduced to text; links stay plain text.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import format_datetime, getaddresses, make_msgid, parsedate_to_datetime
from typing import Any

BODY_MAX_CHARS = 100_000
SNIPPET_CHARS = 280
HEADER_MAX = 500
ATTACHMENT_MAX_BYTES = 25 * 1024 * 1024
RECIPIENTS_MAX = 50
SUBJECT_MAX = 500
OUT_BODY_MAX = 200_000
HTML_IN_MAX = BODY_MAX_CHARS * 4  # HTML is cut before it is parsed

_WS = re.compile(r"[ \t\r\f\v]+")
_NL = re.compile(r"\n{3,}")
_ADDR = re.compile(r"^[^@\s\"<>(),;:\\\[\]]{1,64}@[A-Za-z0-9.-]{1,253}$")

_parser = BytesParser(policy=policy.default)


def _h(msg: Message, name: str) -> str:
    v = msg.get(name)
    return str(v)[:HEADER_MAX] if v is not None else ""


_BREAKS = frozenset({"br", "p", "div", "li", "tr"})
_TAG_NAME = re.compile(r"(/?)\s*([A-Za-z][A-Za-z0-9]{0,15})")
_HIDDEN_END = {"script": re.compile(r"</script\s*>", re.I),
               "style": re.compile(r"</style\s*>", re.I)}


def html_to_text(text: str) -> str:
    """Untrusted HTML to plain text in one forward pass (linear time: every ``find``
    starts where the last one ended, and an unterminated tag ends the scan). The input
    is cut to ``HTML_IN_MAX`` first. ``html.parser`` is not used: it rescans incomplete
    markup and is quadratic on hostile input."""
    t = text[:HTML_IN_MAX]
    out: list[str] = []
    i, n = 0, len(t)
    while i < n:
        j = t.find("<", i)
        if j < 0:
            out.append(t[i:])
            break
        out.append(t[i:j])
        if t.startswith("<!--", j):
            k = t.find("-->", j + 4)
            if k < 0:
                break
            i = k + 3
            continue
        k = t.find(">", j + 1)
        if k < 0:
            break  # unterminated tag: drop the rest
        m = _TAG_NAME.match(t, j + 1, min(k, j + 40))
        name = m.group(2).lower() if m else ""
        closing = bool(m and m.group(1))
        i = k + 1
        if name in _HIDDEN_END and not closing:
            end = _HIDDEN_END[name].search(t, i)
            if end is None:
                break
            i = end.end()
        elif name in _BREAKS and (closing or name == "br"):
            out.append("\n")
    plain = html.unescape("".join(out))
    return _NL.sub("\n\n", "\n".join(_WS.sub(" ", ln).strip() for ln in plain.splitlines()))


def headers_summary(raw: bytes) -> dict[str, str]:
    msg = _parser.parsebytes(raw, headersonly=True)
    return {"from": _h(msg, "From"), "to": _h(msg, "To"), "cc": _h(msg, "Cc"),
            "subject": _h(msg, "Subject"), "date": _date(_h(msg, "Date")),
            "message_id": _h(msg, "Message-ID")}


def _date(value: str) -> str:
    if not value:
        return ""
    try:
        return parsedate_to_datetime(value).isoformat()
    except (TypeError, ValueError, IndexError):
        return value[:100]


def _text_of(part: Message) -> str:
    try:
        content = part.get_content()  # type: ignore[attr-defined]
    except (LookupError, ValueError, AssertionError):
        payload = part.get_payload(decode=True)
        content = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else ""
    return content if isinstance(content, str) else ""


@dataclass(frozen=True)
class Attachment:
    index: int
    filename: str
    mime: str
    size: int


def _walk_attachments(msg: EmailMessage) -> list[tuple[Attachment, Message]]:
    out: list[tuple[Attachment, Message]] = []
    for part in msg.iter_attachments():
        payload = part.get_payload(decode=True)
        size = len(payload) if isinstance(payload, bytes) else 0
        name = part.get_filename() or f"attachment-{len(out) + 1}"
        out.append((Attachment(len(out), name[:200], part.get_content_type(), size), part))
    return out


def parse_message(raw: bytes) -> dict[str, Any]:
    msg = _parser.parsebytes(raw)
    assert isinstance(msg, EmailMessage)
    body_part = msg.get_body(preferencelist=("plain", "html"))
    body, fmt = "", "text"
    if body_part is not None:
        body = _text_of(body_part)
        if body_part.get_content_type() == "text/html":
            body, fmt = html_to_text(body), "html→text"
    truncated = len(body) > BODY_MAX_CHARS
    return {
        **headers_summary(raw),
        "body": body[:BODY_MAX_CHARS], "body_format": fmt, "body_truncated": truncated,
        "attachments": [a.__dict__ for a, _ in _walk_attachments(msg)],
    }


def snippet(raw: bytes) -> str:
    msg = _parser.parsebytes(raw)
    assert isinstance(msg, EmailMessage)
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    text = _text_of(part)
    if part.get_content_type() == "text/html":
        text = html_to_text(text)
    return " ".join(text.split())[:SNIPPET_CHARS]


def attachment(raw: bytes, index: int) -> tuple[Attachment, bytes]:
    msg = _parser.parsebytes(raw)
    assert isinstance(msg, EmailMessage)
    found = _walk_attachments(msg)
    if not 0 <= index < len(found):
        raise LookupError(f"message has {len(found)} attachment(s); index {index} not found")
    meta, part = found[index]
    data = part.get_payload(decode=True)
    if not isinstance(data, bytes):
        data = b""
    if len(data) > ATTACHMENT_MAX_BYTES:
        raise ValueError("attachment is larger than 25 MB")
    return meta, data


# ------------------------------------------------------------------ outgoing

def check_addresses(values: list[str], what: str) -> list[str]:
    out: list[str] = []
    for v in values:
        if any(c in v for c in "\r\n\0"):
            raise ValueError(f"{what}: line breaks are not allowed")
        for name, addr in getaddresses([v]):
            if not _ADDR.match(addr):
                raise ValueError(f"{what}: {addr or v!r} is not an e-mail address")
            out.append(str(Address(display_name=name, addr_spec=addr)) if name else addr)
    if len(out) > RECIPIENTS_MAX:
        raise ValueError(f"at most {RECIPIENTS_MAX} recipients")
    return out


def build_outgoing(*, sender: str, from_name: str, to: list[str], subject: str, body: str,
                   cc: list[str] | None = None, bcc: list[str] | None = None,
                   in_reply_to: str | None = None, references: str | None = None,
                   now: Any = None) -> EmailMessage:
    to_ = check_addresses(to, "to")
    if not to_:
        raise ValueError("to: at least one recipient")
    cc_ = check_addresses(cc or [], "cc")
    bcc_ = check_addresses(bcc or [], "bcc")
    if any(c in subject for c in "\r\n\0"):
        raise ValueError("subject: line breaks are not allowed")
    if len(subject) > SUBJECT_MAX or len(body) > OUT_BODY_MAX:
        raise ValueError("subject or body too long")
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = str(Address(display_name=from_name, addr_spec=sender)) if from_name else sender
    msg["To"] = ", ".join(to_)
    if cc_:
        msg["Cc"] = ", ".join(cc_)
    if bcc_:
        msg["Bcc"] = ", ".join(bcc_)  # removed by send_message before transmission
    msg["Subject"] = subject
    msg["Message-ID"] = make_msgid(domain=sender.rsplit("@", 1)[-1])
    msg["Date"] = format_datetime(now or datetime.now(UTC))
    for name, val in (("In-Reply-To", in_reply_to), ("References", references)):
        if val:
            if any(c in val for c in "\r\n\0") or len(val) > 2000:
                raise ValueError(f"{name}: bad value")
            msg[name] = val
    msg.set_content(body)
    return msg
