"""Trust-on-first-use host key store in OpenSSH ``known_hosts`` format (ARCH §13.3, S20).

The first connection records the server key; later connections must present the
same key or fail with ``HostKeyChanged``. ``forget()`` backs ``--reset-host-key``.
"""

from __future__ import annotations

import os
from pathlib import Path

import asyncssh


def host_pattern(host: str, port: int) -> str:
    return host if port == 22 else f"[{host}]:{port}"


class KnownHosts:
    def __init__(self, path: Path) -> None:
        self.path = path

    def _lines(self) -> list[str]:
        if not self.path.exists():
            return []
        return [ln for ln in self.path.read_text("utf-8").splitlines() if ln.strip()]

    def lookup(self, host: str, port: int) -> str | None:
        """The stored ``<pattern> <alg> <base64>`` line for this host, if any."""
        pattern = host_pattern(host, port)
        for line in self._lines():
            if line.split(maxsplit=1)[0] == pattern:
                return line
        return None

    def asyncssh_known_hosts(self, host: str, port: int) -> asyncssh.SSHKnownHosts | None:
        """Strict verifier for asyncssh, or None when the host was never seen (TOFU)."""
        line = self.lookup(host, port)
        return asyncssh.import_known_hosts(line + "\n") if line else None

    def record(self, host: str, port: int, key: asyncssh.SSHKey) -> str:
        """Store the key (replacing nothing: call ``forget`` first). Returns the fingerprint."""
        pattern = host_pattern(host, port)
        pub = key.export_public_key("openssh").decode("ascii").split()
        line = f"{pattern} {pub[0]} {pub[1]}"
        if self.lookup(host, port) is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
            if os.name != "nt":
                self.path.chmod(0o600)
        return str(key.get_fingerprint("sha256"))

    def forget(self, host: str, port: int) -> bool:
        pattern = host_pattern(host, port)
        lines = self._lines()
        kept = [ln for ln in lines if ln.split(maxsplit=1)[0] != pattern]
        if len(kept) == len(lines):
            return False
        self.path.write_text("".join(ln + "\n" for ln in kept), "utf-8")
        return True
