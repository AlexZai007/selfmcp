"""Instance settings: CLI arguments (from the manifest's ``{config.x}`` templates), secret
slots and provider presets (``providers.yaml``).

The app password comes from env (it does not change while the instance runs). The OAuth
access token expires after about an hour, so it is a ``file`` slot that core rewrites on
refresh; the connector re-reads it on every IMAP/SMTP connect (ADR 0028 #11)."""

from __future__ import annotations

import argparse
import os
import re
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any, Literal

import yaml

from selfmcp_connector_sdk import log

SmtpSecurity = Literal["ssl", "starttls"]
AuthMethod = Literal["app_password", "oauth"]

PASSWORD_ENV = "MAIL_PASSWORD"  # noqa: S105 - env var name, not a value
OAUTH_TOKEN_ENV = "MAIL_OAUTH_TOKEN"  # noqa: S105 - static token (tests, manual runs)
OAUTH_TOKEN_FILE_ENV = "MAIL_OAUTH_TOKEN_FILE"  # noqa: S105 - overrides the file path
OAUTH_TOKEN_FILE = "/run/secrets/oauth_token"  # noqa: S105 - `inject: file` slot path
TOKEN_MAX_BYTES = 16 * 1024
STATE_DIR_DEFAULT = "/var/lib/connector"
MIN_POLL_S = 15
MAX_POLL_S = 3600

_HOST = re.compile(r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
                   r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_EMAIL = re.compile(r"^[^@\s\"<>]{1,64}@[^@\s\"<>]{1,253}$")
_MAILBOX = re.compile(r"^[^\x00-\x1f\x7f\"\\]{1,200}$")


class SettingsError(ValueError):
    """Config the connector cannot run with; the message is safe to show the owner."""


@dataclass(frozen=True)
class Preset:
    name: str
    title: str
    imap_host: str
    imap_port: int
    smtp_host: str
    smtp_port: int
    smtp_security: SmtpSecurity
    host_suffixes: tuple[str, ...]
    oauth: bool
    app_password: bool

    def owns(self, host: str) -> bool:
        return any(host.endswith(s) for s in self.host_suffixes)


def _presets_text() -> str:
    packaged = resources.files("selfmcp_mail").joinpath("providers.yaml")
    if packaged.is_file():
        return packaged.read_text(encoding="utf-8")
    # source checkout: connectors/mail/providers.yaml
    return (Path(__file__).resolve().parents[2] / "providers.yaml").read_text(encoding="utf-8")


def load_presets(text: str | None = None) -> dict[str, Preset]:
    data = yaml.safe_load(text if text is not None else _presets_text())
    if not isinstance(data, dict) or data.get("schema") != "selfmcp.mail-providers/v1":
        raise SettingsError("providers.yaml: unknown schema")
    out: dict[str, Preset] = {}
    for name, p in (data.get("providers") or {}).items():
        sec = p["smtp"].get("security", "ssl")
        if sec not in ("ssl", "starttls"):
            raise SettingsError(f"providers.yaml: {name}: bad smtp security {sec!r}")
        out[name] = Preset(
            name=name, title=str(p["title"]),
            imap_host=str(p["imap"]["host"]), imap_port=int(p["imap"]["port"]),
            smtp_host=str(p["smtp"]["host"]), smtp_port=int(p["smtp"]["port"]),
            smtp_security=sec, host_suffixes=tuple(p.get("host_suffixes") or ()),
            oauth=bool(p.get("oauth")), app_password=bool(p.get("app_password")))
    return out


@dataclass(frozen=True)
class Settings:
    email: str
    imap_host: str
    smtp_host: str
    provider: str = "custom"
    username: str = ""
    imap_port: int = 993
    smtp_port: int = 465
    smtp_security: SmtpSecurity = "ssl"
    auth_method: AuthMethod = "app_password"
    mailbox: str = "INBOX"
    poll_interval_s: int = 60
    from_name: str = ""
    state_dir: Path = Path(STATE_DIR_DEFAULT)
    password: str = field(default="", repr=False)
    oauth_token: str = field(default="", repr=False)
    oauth_token_file: str = ""
    timeout_s: float = 20.0

    @property
    def login(self) -> str:
        return self.username or self.email

    def current_oauth_token(self) -> str:
        """The OAuth access token as of now: the slot file (re-read on every call, so a
        refresh by core reaches a running instance), else the static env value."""
        if self.oauth_token_file:
            try:
                with open(self.oauth_token_file, "rb") as f:
                    token = f.read(TOKEN_MAX_BYTES).decode("utf-8", "replace").strip()
            except OSError:
                token = ""
            if token:
                log.register_secret(token)
                return token
        return self.oauth_token

    def credentials_present(self) -> bool:
        if self.auth_method == "oauth":
            return bool(self.current_oauth_token())
        return bool(self.password)


def _port(value: int, default: int) -> int:
    if value == 0:
        return default
    if not 1 <= value <= 65535:
        raise SettingsError(f"port {value} is out of range")
    return value


def resolve(raw: dict[str, Any], *, env: dict[str, str] | None = None,
            presets: dict[str, Preset] | None = None) -> Settings:
    """Validate config values and apply the provider preset. Raises ``SettingsError``."""
    env = dict(os.environ) if env is None else env
    presets = load_presets() if presets is None else presets
    provider = str(raw.get("provider") or "custom")
    preset = presets.get(provider)
    if provider != "custom" and preset is None:
        raise SettingsError(f"unknown provider {provider!r}")
    email = str(raw.get("email") or "").strip()
    if not _EMAIL.match(email):
        raise SettingsError("email must look like name@domain")
    hosts = {}
    for key in ("imap_host", "smtp_host"):
        host = str(raw.get(key) or "").strip().lower().rstrip(".")
        if not _HOST.match(host):
            raise SettingsError(f"{key} must be a host name")
        if preset is not None and not preset.owns(host):
            raise SettingsError(
                f"{key} {host!r} does not belong to the {preset.title} preset "
                f"(expected {getattr(preset, key)})")
        hosts[key] = host
    imap_port = _port(int(raw.get("imap_port") or 0), preset.imap_port if preset else 993)
    smtp_port = _port(int(raw.get("smtp_port") or 0), preset.smtp_port if preset else 465)
    sec = str(raw.get("smtp_security") or "auto")
    if sec == "auto":
        if preset is not None and not raw.get("smtp_port"):
            sec = preset.smtp_security
        else:
            sec = "ssl" if smtp_port == 465 else "starttls"
    if sec not in ("ssl", "starttls"):
        raise SettingsError("smtp_security must be auto, ssl or starttls (no plain text)")
    auth = str(raw.get("auth_method") or "app_password")
    if auth not in ("app_password", "oauth"):
        raise SettingsError("auth_method must be app_password or oauth")
    if auth == "oauth" and (preset is None or not preset.oauth):
        raise SettingsError("OAuth is offered only for providers whose preset supports it")
    mailbox = str(raw.get("mailbox") or "INBOX")
    if not _MAILBOX.match(mailbox):
        raise SettingsError("mailbox name has characters IMAP cannot take")
    poll = int(raw.get("poll_interval_s") or 60)
    poll = max(MIN_POLL_S, min(poll, MAX_POLL_S))
    from_name = str(raw.get("from_name") or "").strip()
    if any(c in from_name for c in "\r\n"):
        raise SettingsError("from_name must be one line")
    return Settings(
        email=email, provider=provider, username=str(raw.get("username") or "").strip(),
        imap_host=hosts["imap_host"], imap_port=imap_port,
        smtp_host=hosts["smtp_host"], smtp_port=smtp_port, smtp_security=sec,  # type: ignore[arg-type]
        auth_method=auth,  # type: ignore[arg-type]
        mailbox=mailbox, poll_interval_s=poll, from_name=from_name[:100],
        state_dir=Path(str(raw.get("state_dir") or STATE_DIR_DEFAULT)),
        password=env.get(PASSWORD_ENV, ""), oauth_token=env.get(OAUTH_TOKEN_ENV, ""),
        oauth_token_file=(env.get(OAUTH_TOKEN_FILE_ENV) or OAUTH_TOKEN_FILE
                          if auth == "oauth" else ""))


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="selfmcp_mail")
    for name in ("provider", "email", "username", "imap_host", "smtp_host", "smtp_security",
                 "auth_method", "mailbox", "from_name"):
        p.add_argument("--" + name.replace("_", "-"), dest=name, default="")
    for name in ("imap_port", "smtp_port", "poll_interval_s"):
        p.add_argument("--" + name.replace("_", "-"), dest=name, default="0")
    p.add_argument("--state-dir", dest="state_dir", default=STATE_DIR_DEFAULT)
    p.add_argument("--no-watch", dest="no_watch", action="store_true",
                   help="do not poll for new mail (tests, on-demand use)")
    return p


def from_argv(argv: list[str] | None = None) -> tuple[dict[str, Any], bool]:
    a = parser().parse_args(argv)
    raw = {k: v for k, v in vars(a).items() if k != "no_watch"}
    for k in ("imap_port", "smtp_port", "poll_interval_s"):
        try:
            raw[k] = int(raw[k] or 0)
        except ValueError:
            raw[k] = 0
    return raw, bool(a.no_watch)
