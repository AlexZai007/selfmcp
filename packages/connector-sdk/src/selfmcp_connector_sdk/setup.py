"""Builders for the reserved ``__setup`` tool (ARCH §4.6).

Return values are the tool's ``structuredContent``. Core re-validates every result: the
schema must stay in the elicitation form subset plus ``format: password``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

_STEP_ID = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


def text_field(title: str, *, description: str | None = None,
               pattern: str | None = None) -> dict[str, Any]:
    f: dict[str, Any] = {"type": "string", "title": title}
    if description:
        f["description"] = description
    if pattern:
        f["pattern"] = pattern
    return f


def password_field(title: str, *, description: str | None = None) -> dict[str, Any]:
    f = text_field(title, description=description)
    f["format"] = "password"
    return f


def choice_field(title: str, options: Sequence[str]) -> dict[str, Any]:
    return {"type": "string", "title": title, "enum": list(options)}


def need_input(step_id: str, title: str, fields: Mapping[str, Mapping[str, Any]], *,
               message: str = "", required: Sequence[str] | None = None,
               sensitive: bool = False, retry_after_s: int | None = None) -> dict[str, Any]:
    """Ask the owner for the next answers. A password field makes the step sensitive:
    it is then rendered only on the SelfMCP setup page, never as form elicitation."""
    if not _STEP_ID.match(step_id):
        raise ValueError("step_id must match ^[a-z][a-z0-9_]{0,39}$")
    schema = {"type": "object", "properties": {k: dict(v) for k, v in fields.items()},
              "required": list(required if required is not None else fields)}
    sensitive = sensitive or any(v.get("format") == "password" for v in fields.values())
    return {"status": "need_input",
            "step": {"id": step_id, "title": title, "message": message,
                     "sensitive": sensitive, "schema": schema},
            "retry_after_s": retry_after_s}


def done(*, account_label: str | None = None,
         secret_outputs: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Setup finished. ``secret_outputs`` keys must be output slots declared in the
    manifest; core stores the values in the vault, never in a volume."""
    out: dict[str, Any] = {"status": "done", "secret_outputs": dict(secret_outputs or {})}
    if account_label is not None:
        out["account_label"] = account_label
    return out


def error(message: str, *, restart: bool = False) -> dict[str, Any]:
    return {"status": "error", "message": message, "restart": restart}


@dataclass(frozen=True)
class SetupRequest:
    session: str
    step: str | None
    answers: Mapping[str, Any] = field(default_factory=dict, repr=False)


def parse_request(arguments: Mapping[str, Any]) -> SetupRequest:
    """Arguments of a ``__setup`` call: ``{"session", "step"?, "answers"?}``."""
    session = arguments.get("session")
    if not isinstance(session, str) or not session:
        raise ValueError("__setup: session is required")
    step = arguments.get("step")
    answers = arguments.get("answers") or {}
    if step is not None and not isinstance(step, str):
        raise ValueError("__setup: step must be a string")
    if not isinstance(answers, Mapping):
        raise ValueError("__setup: answers must be an object")
    return SetupRequest(session=session, step=step, answers=dict(answers))
