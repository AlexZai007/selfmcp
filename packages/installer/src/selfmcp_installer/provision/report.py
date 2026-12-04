"""Step results and the provisioning report."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, field
from typing import Literal

StepStatus = Literal["ok", "changed", "skipped", "unavailable"]

# The only steps a fake VPS may skip (ARCHITECTURE §17.1). A production run skips nothing.
FAKEVPS_SKIPS = frozenset({"swapfile", "ntp", "reboot", "provider_probe"})

log = logging.getLogger("selfmcp_installer.provision")


class ProvisionError(RuntimeError):
    pass


class NeedsUser(ProvisionError):
    """Something only the human can fix; the message is a plain instruction."""


@dataclass
class StepResult:
    name: str
    status: StepStatus
    detail: str = ""
    seconds: float = 0.0


@dataclass
class ProvisionReport:
    env: str
    host_fingerprint: str = ""
    host_key_first_seen: bool = False  # TOFU: recorded on this run; compare it with the console
    login: str = ""
    url: str = ""            # canonical public URL (after the hostname/TLS chain)
    hostname_kind: str = ""  # domain | sslip | ip (chain mode)
    notes: list[str] = field(default_factory=list)
    steps: list[StepResult] = field(default_factory=list)
    seconds: float = 0.0

    def add(self, step: StepResult) -> None:
        self.steps.append(step)
        level = logging.WARNING if step.status in ("skipped", "unavailable") else logging.INFO
        word = {"ok": "OK", "changed": "CHANGED", "skipped": "SKIP",
                "unavailable": "UNAVAILABLE"}[step.status]
        log.log(level, "%-8s %-16s %s", word, step.name, step.detail)

    @property
    def changed(self) -> list[str]:
        return [s.name for s in self.steps if s.status == "changed"]

    @property
    def skipped(self) -> list[str]:
        return [s.name for s in self.steps if s.status == "skipped"]

    @property
    def unavailable(self) -> list[str]:
        return [s.name for s in self.steps if s.status == "unavailable"]

    def summary(self) -> str:
        """One human line; shows the host key so the owner can compare it (ARCH §13.3)."""
        seen = "first seen, recorded" if self.host_key_first_seen else "matches the record"
        return (f"DONE in {self.seconds:.0f}s; changed: {', '.join(self.changed) or '-'}; "
                f"skipped: {', '.join(self.skipped) or '-'}; "
                f"unavailable: {', '.join(self.unavailable) or '-'}\n"
                f"url: {self.url or '-'}\n"
                f"host key: {self.host_fingerprint} ({seen})")

    def to_json(self) -> str:
        data = asdict(self)
        data.update(changed=self.changed, skipped=self.skipped, unavailable=self.unavailable)
        return json.dumps(data, indent=2)
