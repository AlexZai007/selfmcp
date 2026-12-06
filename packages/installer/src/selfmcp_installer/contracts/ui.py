"""The wizard bridge a phase talks to (ARCH §13.2, PLAN M5 "Interfaces").

``ask(form) -> answers`` shows one form in the local wizard and waits for the owner;
``progress(line)`` appends one line to the wizard and to ``~/.selfmcp/install.log``;
``needs_user(msg)`` puts the install into ``NEEDS_USER`` with a plain instruction that the
installing agent relays verbatim (``status --wait``).

Forms are data, so the same phase runs under the real wizard (WS-Wizard), the e2e driver
and ``FakeWizard`` in unit tests. Values typed into ``secret`` fields come back as
``SecretStr`` and never pass through the agent or the state file.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from selfmcp_installer.contracts.types import PhaseId

FieldKind = Literal[
    "text",          # one line
    "secret",        # password-style input; answer is a SecretStr
    "choice",        # one of ``choices``
    "multi_choice",  # any subset of ``choices``
    "confirm",       # a checkbox the owner must tick ("I saved the recovery kit")
    "retype_words",  # re-type the recovery-phrase words named in ``positions``
    "info",          # read-only text or a copyable value (URL on the clipboard)
]
AnswerValue = str | bool | tuple[str, ...]
_NAME = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
MAX_LINE = 400
MAX_CONDITIONS = 4  # distinct show_when per form (the wizard CSS has that many slots)


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    value: str = Field(pattern=r"^[a-z0-9][a-z0-9_.:-]{0,63}$")
    label: str = Field(min_length=1, max_length=200)
    hint: str | None = Field(None, max_length=400)
    disabled: bool = False  # e.g. cleanup "Trash" while its gates do not hold
    # view "tree": the value of the folder choice this one sits in (None = top level)
    parent: str | None = Field(None, pattern=r"^[a-z0-9][a-z0-9_.:-]{0,63}$")
    weight: int | None = Field(None, ge=0)  # bytes (tree sizes and bars)


ItemState = Literal["ok", "now", "next", "later", "issue"]


class Item(BaseModel):
    """One read-only line of a ``view`` (an app's status, a number card, a bar, a prompt
    to try). Presentation only; never a value the owner must keep secret."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str = Field(min_length=1, max_length=200)
    detail: str | None = Field(None, max_length=400)
    state: ItemState | None = None
    weight: int | None = Field(None, ge=0)


class FormField(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    kind: FieldKind
    label: str = Field(min_length=1, max_length=200)
    help: str | None = Field(None, max_length=1000)
    required: bool = True
    choices: tuple[Choice, ...] = ()
    default: AnswerValue | None = None
    positions: tuple[int, ...] = ()  # retype_words: 1-based word numbers
    # "<choice field>=<value>": shown only while that choice is picked (presentation
    # only; validate_answers does not look at it)
    show_when: str | None = Field(
        None, pattern=r"^[a-z][a-z0-9_]{0,47}=[a-z0-9][a-z0-9_.:-]{0,63}$")
    # presentation only (``wizard/views.py``): "tree" = a multi_choice whose choices nest
    # by ``Choice.parent``; "status" / "bars" = ``items`` as a list; "preview" = the
    # info text as a block of text; "pick" = a choice row (name, what, why, toggle);
    # "file" = the label as a small file heading in a list
    view: Literal["tree", "status", "bars", "preview", "pick", "file"] | None = None
    items: tuple[Item, ...] = ()
    # fields with the same ``group`` are shown together, folded under this title
    group: str | None = Field(None, max_length=200)

    @model_validator(mode="after")
    def _shape(self) -> FormField:
        if not _NAME.match(self.name):
            raise ValueError(f"bad field name {self.name!r}")
        if self.kind in ("choice", "multi_choice") and not self.choices:
            raise ValueError(f"{self.name}: {self.kind} needs choices")
        if self.kind not in ("choice", "multi_choice") and self.choices:
            raise ValueError(f"{self.name}: only choice fields have choices")
        if self.kind == "retype_words" and not self.positions:
            raise ValueError(f"{self.name}: retype_words needs positions")
        if self.kind == "secret" and self.default is not None:
            raise ValueError(f"{self.name}: a secret field has no default")
        return self


class Form(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_.-]{0,63}$")
    phase: PhaseId
    title: str = Field(min_length=1, max_length=200)
    intro: str | None = Field(None, max_length=4000)
    fields: tuple[FormField, ...] = ()
    submit: str = Field("Continue", min_length=1, max_length=60)
    # "rows": choice fields as one compact row each (name, segmented control, one line)
    layout: Literal["stack", "rows"] = "stack"

    @model_validator(mode="after")
    def _unique(self) -> Form:
        names = [f.name for f in self.fields]
        if len(names) != len(set(names)):
            raise ValueError("duplicate field names")
        known = {f.name: f for f in self.fields}
        for f in self.fields:
            if f.show_when is None:
                continue
            name, value = f.show_when.split("=", 1)
            ctl = known.get(name)
            if ctl is None or ctl.kind != "choice" or value not in {c.value for c in
                                                                     ctl.choices}:
                raise ValueError(f"{f.name}: show_when names no choice of this form")
        if len({f.show_when for f in self.fields if f.show_when}) > MAX_CONDITIONS:
            raise ValueError("too many show_when conditions")
        return self

    def field(self, name: str) -> FormField:
        for f in self.fields:
            if f.name == name:
                return f
        raise KeyError(name)


class AnswersInvalid(ValueError):
    pass


@dataclass(frozen=True)
class Answers:
    """What the owner submitted. ``secrets`` never appear in ``repr`` or logs."""

    form_id: str
    values: Mapping[str, AnswerValue] = field(default_factory=dict)
    secrets: Mapping[str, SecretStr] = field(default_factory=dict, repr=False)

    def text(self, name: str) -> str:
        v = self.values[name]
        if not isinstance(v, str):
            raise TypeError(f"{name} is not text")
        return v

    def flag(self, name: str) -> bool:
        v = self.values.get(name, False)
        if not isinstance(v, bool):
            raise TypeError(f"{name} is not a flag")
        return v

    def picked(self, name: str) -> tuple[str, ...]:
        v = self.values.get(name, ())
        if isinstance(v, str):
            return (v,)
        if isinstance(v, bool):
            raise TypeError(f"{name} is not a choice")
        return v

    def secret(self, name: str) -> str:
        return self.secrets[name].get_secret_value()


def validate_answers(form: Form, answers: Answers) -> Answers:
    """The wizard's server-side check (never trust the browser): every answer belongs to a
    field of the right kind, choices are offered and enabled, required fields are present,
    secrets come only in ``secrets``."""
    if answers.form_id != form.id:
        raise AnswersInvalid("answers are for another form")
    known = {f.name: f for f in form.fields}
    for name in (*answers.values, *answers.secrets):
        if name not in known:
            raise AnswersInvalid(f"unknown field {name!r}")
    for f in form.fields:
        if f.kind == "info":
            if f.name in answers.values or f.name in answers.secrets:
                raise AnswersInvalid(f"{f.name} is read-only")
            continue
        if f.kind == "secret":
            if f.name in answers.values:
                raise AnswersInvalid(f"{f.name}: secret sent as a plain value")
            if f.required and not (f.name in answers.secrets
                                   and answers.secrets[f.name].get_secret_value()):
                raise AnswersInvalid(f"{f.name} is required")
            continue
        if f.name in answers.secrets:
            raise AnswersInvalid(f"{f.name} is not a secret field")
        v = answers.values.get(f.name)
        if v is None:
            if f.required and f.kind != "multi_choice":
                raise AnswersInvalid(f"{f.name} is required")
            continue
        _check_value(f, v)
    return answers


def _check_value(f: FormField, v: AnswerValue) -> None:
    offered = {c.value for c in f.choices if not c.disabled}
    if f.kind == "confirm":
        if not isinstance(v, bool) or (f.required and not v):
            raise AnswersInvalid(f"{f.name} must be ticked")
    elif f.kind == "choice":
        if not isinstance(v, str) or v not in offered:
            raise AnswersInvalid(f"{f.name}: not an offered choice")
    elif f.kind == "multi_choice":
        if not isinstance(v, tuple) or not set(v) <= offered or len(set(v)) != len(v):
            raise AnswersInvalid(f"{f.name}: not offered choices")
    elif f.kind == "retype_words":
        if not isinstance(v, tuple) or len(v) != len(f.positions):
            raise AnswersInvalid(f"{f.name}: expected {len(f.positions)} words")
    elif not isinstance(v, str) or len(v) > MAX_LINE or "\n" in v:
        raise AnswersInvalid(f"{f.name}: one line of at most {MAX_LINE} characters")


class WizardBridge(Protocol):
    """What every phase gets as ``ui``."""

    async def ask(self, form: Form) -> Answers:
        """Show ``form``; return validated answers (``validate_answers`` already ran)."""
        ...

    def progress(self, line: str) -> None:
        """One plain line for the wizard and the install log (no secrets)."""
        ...

    async def needs_user(self, msg: str) -> None:
        """Enter ``NEEDS_USER: <msg>``; returns when the owner says it is done (Rescan /
        Retry in the wizard, or ``resume``)."""
        ...
