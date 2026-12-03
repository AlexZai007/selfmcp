"""Dockerfile builds and third-party OCI registries, app side (ARCH §4.4, §4.8; ADR 0050
#12, ADR 0057).

``OrchestratorImageBuilder`` (``contracts.scaffold.ImageBuilder``): ``preview`` asks the
orchestrator to fetch the source and return its Dockerfile (nothing is built); the owner
approves ``connector.build`` on target ``<connector>:<context sha>:<dockerfile sha>``;
``build`` consumes that token and runs the rootless BuildKit build, which the orchestrator
refuses if the Dockerfile changed. Never for ``ai`` sources (also refused by the
orchestrator). ``RegistryAllow``: ``registry.allow`` approvals -> ``oci_registry_allow``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from selfmcp_core.clock import Clock, system_clock
from selfmcp_core.contracts.approvals import ApprovalError
from selfmcp_core.contracts.scaffold import (
    OCI_DEFAULT_REGISTRIES,
    BuildRequest,
    BuildResult,
    ScaffoldRefused,
    oci_registry,
    registry_allowed,
)
from selfmcp_server.connectors.scaffold.store import ScaffoldStore

# connector id -> (InstallSpec fields of its git/local source, derived trust)
SourceOf = Callable[[str], Awaitable[tuple[dict[str, Any], str]]]


@dataclass(frozen=True)
class BuildPreview:
    connector_id: str
    context_sha256: str
    dockerfile: str
    dockerfile_sha256: str
    pin: str
    options: str = ""  # options_sha of a non-default Dockerfile path / target / build args

    @property
    def approval_target(self) -> str:
        return build_target(self.connector_id, self.context_sha256, self.dockerfile_sha256,
                            self.options)


def build_target(connector_id: str, context_sha256: str, dockerfile_sha256: str,
                 options: str = "") -> str:
    base = f"{connector_id}:{context_sha256[:64]}:{dockerfile_sha256[:64]}"
    return f"{base}:{options[:16]}" if options else base


def options_sha(dockerfile: str = "Dockerfile", target: str | None = None,
                build_args: Mapping[str, str] | None = None) -> str:
    """The build options the approval also binds ("" for the defaults)."""
    if dockerfile == "Dockerfile" and not target and not build_args:
        return ""
    raw = json.dumps({"dockerfile": dockerfile, "target": target,
                      "build_args": dict(build_args or {})}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


class OrchestratorImageBuilder:
    def __init__(self, api: Any, *, source_of: SourceOf, approvals: Any,
                 build_hosts: tuple[str, ...] = (), registries: RegistryAllow | None = None,
                 wait_s: float = 1200.0, allow_unverified: bool = False,
                 index: Any = None) -> None:
        self.api = api
        self.source_of = source_of
        self.approvals = approvals
        self.build_hosts = build_hosts
        self.registries = registries
        self.wait_s = wait_s
        self.allow_unverified = allow_unverified  # dev/test CLI profiles only
        self.index = index  # runner.ArtifactIndex: where the install finds the built image
        self._previews: dict[tuple[str, str, str], BuildPreview] = {}

    async def _spec(self, connector_id: str, **extra: Any) -> Any:
        from selfmcp_orchestrator.models import InstallSpec

        base, trust = await self.source_of(connector_id)
        if trust == "ai":
            raise ScaffoldRefused("no_builds_for_ai", connector_id)
        approved = tuple(await self.registries.approved()) if self.registries else ()
        hosts = tuple(h for h in self.build_hosts)
        return InstallSpec.model_validate({**base, "build": "dockerfile", "trust": trust,
                                           "approved_registries": approved,
                                           "build_hosts": hosts, **extra})

    async def _run(self, spec: Any) -> Any:
        res = await self.api.install(spec)
        while res.state in ("queued", "running"):
            res = await self.api.install_status(res.id, wait_s=30)
        if res.state != "done":
            raise ScaffoldRefused("build_failed", str(res.error or "failed")[:300])
        return res

    async def preview(self, connector_id: str, *, dockerfile: str = "Dockerfile",
                      target: str | None = None,
                      build_args: Mapping[str, str] | None = None) -> BuildPreview:
        spec = await self._spec(connector_id, dockerfile=dockerfile)
        res = await self._run(spec)
        ctx = _context_sha(spec)
        opts = options_sha(dockerfile, target, build_args)
        p = BuildPreview(connector_id, ctx, res.lock_text or "", res.lock_sha256 or "",
                         res.pin or "", opts)
        self._previews[(connector_id, ctx, opts)] = p
        if res.artifact:  # the fetched source is not needed until the approved build
            await self.api.drop_artifact(res.artifact)
        return p

    async def build(self, request: BuildRequest, *, approval: Any) -> BuildResult:
        if approval is None and not self.allow_unverified:
            raise ScaffoldRefused("approval_required", "connector.build")
        opts = options_sha(request.dockerfile, request.target, request.build_args)
        p = self._previews.get((request.connector_id, request.context_sha256, opts))
        if p is None:
            raise ScaffoldRefused("preview_required", "show the Dockerfile (with these build "
                                  "options) to the owner first")
        spec = await self._spec(request.connector_id, dockerfile=request.dockerfile,
                                build_target=request.target,
                                build_args=dict(request.build_args or {}),
                                build_approval=getattr(approval, "challenge_id", None)
                                or "dev-unverified",
                                dockerfile_sha256=p.dockerfile_sha256)
        if _context_sha(spec) != p.context_sha256:
            # the source changed since the owner read the Dockerfile: preview again
            raise ScaffoldRefused("context_changed", request.connector_id)
        if approval is not None:
            if self.approvals is None:
                raise ScaffoldRefused("approval_required", "approvals are not available")
            try:
                await self.approvals.consume(approval, "connector.build", p.approval_target)
            except ApprovalError as e:
                raise ScaffoldRefused("approval_invalid",
                                      getattr(e, "code", "invalid")) from None
        res = await self._run(spec)
        if not res.image or not res.pin:
            raise ScaffoldRefused("build_failed", "no image")
        if self.index is not None:  # the install of this source now finds the image
            self.index.put_build(request.connector_id, p.context_sha256, pin=str(res.pin),
                                 image=str(res.image))
        return BuildResult(image_digest=res.image, log=res.log[-8000:], duration_s=0)


def _context_sha(spec: Any) -> str:
    from selfmcp_server.connectors.runner import build_context_sha

    return build_context_sha({"source_sha256": spec.source_sha256, "url": spec.url,
                              "commit": spec.commit})


class RegistryAllow:
    """Owner-approved third-party OCI registries (``registry.allow`` on target = host)."""

    def __init__(self, store: ScaffoldStore, *, approvals: Any, clock: Clock = system_clock,
                 allow_unverified: bool = False) -> None:
        self.store = store
        self.approvals = approvals
        self.clock = clock
        self.allow_unverified = allow_unverified

    async def approved(self) -> list[str]:
        return await self.store.registries()

    async def allowed(self, image: str) -> bool:
        return registry_allowed(image, await self.approved())

    async def allow(self, host: str, token: Any = None) -> None:
        host = host.strip().lower()
        if not host or "/" in host or host in OCI_DEFAULT_REGISTRIES:
            raise ScaffoldRefused("bad_host", host[:100])
        if oci_registry(f"{host}/x/y") != host:
            raise ScaffoldRefused("bad_host", "a registry host has a dot, a port or is "
                                  "localhost")
        if token is None:
            if not self.allow_unverified:
                raise ScaffoldRefused("approval_required", "registry.allow")
            approval_id = None
        else:
            if self.approvals is None:
                raise ScaffoldRefused("approval_required", "approvals are not available")
            try:
                await self.approvals.consume(token, "registry.allow", host)
            except ApprovalError as e:
                raise ScaffoldRefused("approval_invalid",
                                      getattr(e, "code", "invalid")) from None
            approval_id = getattr(token, "challenge_id", None)
        await self.store.allow_registry(host, approval_id, self.clock.now())

    async def revoke(self, host: str) -> bool:
        return await self.store.revoke_registry(host.strip().lower())


async def oci_install_extras(registries: RegistryAllow | None,
                             source: Mapping[str, Any]) -> dict[str, Any]:
    """Extra ``InstallSpec``/``RunSpec`` fields for an ``oci`` source: the owner-approved
    host of its image, if it is one (shared change in ``runner.install_spec``/``run_spec``)."""
    if registries is None or source.get("kind") != "oci":
        return {}
    host = oci_registry(str(source.get("image") or ""))
    return {"approved_registries": [host]} if host in await registries.approved() else {}
