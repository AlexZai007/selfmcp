"""Builder for manifest drafts produced by ``serverjson`` and ``infer``.

Keeps config property and secret slot names unique, and is the single place a secret
value could enter a draft: values are never written into the manifest dict; owner-channel
values are returned separately (``owner_values``) for core to vault before storing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from selfmcp_core.connectors import _text as T
from selfmcp_core.connectors.manifest import Manifest, parse_manifest

Confidence = Literal["known", "inferred", "unknown"]


@dataclass
class DraftBuilder:
    id: str
    title: str
    description: str
    version: str = "0.0.0"
    source: dict[str, Any] = field(default_factory=dict)
    transport: str = "stdio"
    entrypoint: dict[str, Any] = field(default_factory=dict)
    properties: dict[str, dict[str, Any]] = field(default_factory=dict)
    required: list[str] = field(default_factory=list)
    secrets: list[dict[str, Any]] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)
    confidence: dict[str, Confidence] = field(default_factory=dict)

    def _unique(self, base: str) -> str:
        taken = set(self.properties) | {s["name"] for s in self.secrets}
        name, n = base, 2
        while name in taken:
            suffix = f"_{n}"
            name, n = base[: 40 - len(suffix)] + suffix, n + 1
        return name

    def add_config(self, raw_name: str, prop: dict[str, Any], *, required: bool = False,
                   confidence: Confidence = "inferred") -> str:
        name = self._unique(T.config_name(raw_name))
        self.properties[name] = prop
        if required:
            self.required.append(name)
        self.confidence[f"config.{name}"] = confidence
        return name

    def add_secret(self, raw_name: str, *, label: str | None = None, inject: str = "env",
                   env: str | None = None, header: str | None = None,
                   prefix: str | None = None, required: bool = True,
                   description: str | None = None, in_process_list: bool = False,
                   confidence: Confidence = "inferred") -> str:
        name = self._unique(T.config_name(raw_name))
        slot: dict[str, Any] = {"name": name, "label": (label or raw_name)[:80] or name,
                                "inject": inject, "required": required}
        if env is not None:
            slot["env"] = env
        if header is not None:
            slot["header"] = header
        if prefix is not None:
            slot["prefix"] = prefix
        if description:
            slot["description"] = description[:1000]
        if in_process_list:
            slot["visible_in_process_list"] = True
        self.secrets.append(slot)
        self.confidence[f"secrets.{name}"] = confidence
        return name

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "schema": "selfmcp.connector/v1", "id": self.id, "title": self.title[:80],
            "description": self.description[:1000] or self.title, "version": self.version,
            "source": self.source, "transport": self.transport,
        }
        if self.entrypoint:
            d["entrypoint"] = self.entrypoint
        if self.properties:
            d["config"] = {"type": "object", "properties": self.properties}
            if self.required:
                d["config"]["required"] = self.required
        if self.secrets:
            d["secrets"] = self.secrets
        d.update(self.extra)
        return d

    def build(self) -> Manifest:
        return parse_manifest(self.to_dict())
