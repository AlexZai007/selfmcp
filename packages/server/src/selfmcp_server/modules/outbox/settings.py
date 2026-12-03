"""Outbox settings (env prefix ``SELFMCP_OUTBOX_``)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class OutboxSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SELFMCP_OUTBOX_", extra="ignore", frozen=True)

    # auto: postgres, or defer to the fakes when SELFMCP_USE_FAKES=1.
    store: Literal["auto", "memory", "postgres"] = "auto"
    ttl_s: int = 24 * 3600
    # Key for args/preview encryption at rest; default <data_dir>/secrets/outbox.key.
    key: SecretStr | None = None
    key_file: Path | None = None
    # The preview holds the arguments in full up to this size (sealed at rest). A longer
    # draft is marked truncated and cannot be approved unless ``approve_truncated``.
    preview_chars: int = 20_000
    approve_truncated: bool = False
    # Hard limit of one approved send; the sweep waits longer than this before it calls a
    # send interrupted.
    send_timeout_s: float = 900.0
    # Where new drafts are sealed: auto = vaultd when a vault client is provided, else the
    # key file. Old rows are always opened with the source that sealed them.
    seal: Literal["auto", "file", "vaultd"] = "auto"
    # ``selfmcp outbox approve`` without a human factor: only in the dev and test profiles
    # (False turns it off there too). In every other profile this switch is ignored: the
    # environment of a process is not the owner, and the CLI asks for an authenticator code.
    allow_cli: bool | None = None
    # Approve links in tool results: auto = when an approvals service is provided.
    approve_links: Literal["auto", "on", "off"] = "auto"
    # Expiry job: period, and how long before expiry the owner is reminded.
    sweep_s: float = 60.0
    expiring_notice_s: int = 3600
    # Same call repeated while its draft is pending returns that draft.
    dedupe: bool = True
    # Send ledger (survives a database restore); default <data_dir>/outbox/sent.
    ledger_dir: Path | None = None
