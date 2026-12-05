"""Advanced: connections, analytics, settings (vault relock, question relay, browser
notifications, panel sessions)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import timedelta
from typing import Any

from fastapi.responses import JSONResponse, Response

from selfmcp_core.contracts.approvals import ApprovalToken
from selfmcp_core.contracts.scopes import PRESETS, ScopeError, expand, preset_of, validate_grant
from selfmcp_core.contracts.vault import (
    DEFAULT_MAX_UNLOCK_S,
    DEFAULT_RELOCK_S,
    MAX_RELOCK_S,
    MIN_RELOCK_S,
    VaultBadCredentials,
    VaultError,
    policy_target,
    policy_widens,
)
from selfmcp_server.modules.permissions.access import client_key
from selfmcp_server.panel.access_ui import MODES, apply_form, mcp_rows
from selfmcp_server.panel.core import Panel, Rq
from selfmcp_server.panel.push import PushError

CONN = "/panel/advanced/connections"
NOTIFY = "/panel/telegram"  # ADR 0101: browser notifications live beside Telegram
SETTINGS = "/panel/advanced/settings"
SPANS = {"24h": timedelta(hours=24), "7d": timedelta(days=7), "30d": timedelta(days=30)}
DAY = 24 * 3600
RELOCK_CHOICES = (3600, 8 * 3600, DAY, 7 * DAY, 30 * DAY, 90 * DAY)  # ARCH §6.3: 1 h-90 d
# Absolute unlock lifetime (ADR 0002 Q2). 0 = off is not offered: vaultd wants the vault
# password for it and no approval stands in for that.
LIFETIME_CHOICES = (DAY, 7 * DAY, 30 * DAY, 90 * DAY)
assert RELOCK_CHOICES[0] == MIN_RELOCK_S and RELOCK_CHOICES[-1] == MAX_RELOCK_S
assert DEFAULT_RELOCK_S in RELOCK_CHOICES and DEFAULT_MAX_UNLOCK_S in LIFETIME_CHOICES


def add(p: Panel) -> None:
    @p.get("/panel/advanced")
    async def index(rq: Rq) -> Response:
        return p.page(rq, "advanced.html", section="advanced", title_key="advanced.title")

    # ---------------------------------------------------------------- connections
    def conn_id(rq: Rq) -> uuid.UUID | None:
        try:
            return uuid.UUID(rq.path("connection_id"))
        except ValueError:
            return None

    @p.get("/panel/advanced/connections")
    async def connections(rq: Rq) -> Response:
        rows: list[dict[str, Any]] = []
        devices: dict[Any, str] = {}
        if p.d.devices is not None:
            devices = {d.id: d.name
                       for d in await p.d.devices.list("owner", include_revoked=True)}
        if p.d.connections is not None:
            for c in await p.d.connections.list():
                if c.revoked_at is not None:
                    continue
                taint = await p.d.taint.tainted(c.id) if p.d.taint is not None else None
                rows.append({"c": c, "preset": preset_of(c.scopes), "taint": taint,
                             "device": devices.get(c.device_id),
                             "modes": p.d.access.of(client_key(c.id))
                             if p.d.access is not None else {}})
        offer_lock = False
        if rq.query("m") in ("connection_revoked", "connections_revoked",
                             "connections_partly_revoked") and p.d.vault is not None:
            try:  # ARCH §6.3: revoking any connection offers to lock the vault
                offer_lock = not (await p.d.vault.status()).locked
            except VaultError:
                offer_lock = False
        return p.page(rq, "connections.html", section="advanced",
                      title_key="connections.title", rows=rows, offer_lock=offer_lock,
                      available=p.d.connections is not None,
                      can_scope=hasattr(p.d.connections, "set_scopes"),
                      mcps=await mcp_rows(p.d.connectors) if p.d.access is not None else [],
                      modes=MODES)

    @p.post("/panel/advanced/connections/{connection_id}/access")
    async def client_access(rq: Rq) -> Response:
        """Which MCPs one AI client may use (ADR 0099); the owner's session is enough."""
        cid = conn_id(rq)
        live = [c.id for c in await p.d.connections.list() if c.revoked_at is None] \
            if p.d.connections is not None else []
        if p.d.access is None or cid is None or cid not in live:
            return p.go(CONN, "connection_gone")
        targets = {iid: f"{client_key(cid)}|{iid}" for iid, _ in await mcp_rows(p.d.connectors)}
        apply_form(p.d.access, rq.form, targets)
        return p.go(CONN, "access_saved")

    @p.post("/panel/advanced/connections/{connection_id}/revoke")
    async def revoke(rq: Rq) -> Response:
        cid = conn_id(rq)
        if p.d.connections is None or cid is None \
                or not await p.d.connections.revoke(cid):
            return p.go(CONN, "connection_gone")
        if p.d.access is not None:
            p.d.access.drop(client_key(cid))
        return p.go(CONN, "connection_revoked")

    @p.post("/panel/advanced/connections/revoke-all")
    async def revoke_all(rq: Rq) -> Response:
        conns = p.d.connections
        if conns is None:
            return p.go(CONN, "connection_gone")

        async def run(_token: ApprovalToken) -> str:
            done = failed = 0
            for c in await conns.list():
                if c.revoked_at is not None:
                    continue
                try:  # one failing row must not leave the rest connected
                    done += 1 if await conns.revoke(c.id) else 0
                except Exception:
                    failed += 1
            if failed:
                return CONN + f"?m=connections_partly_revoked&n={done}"
            return CONN + f"?m=connections_revoked&n={done}"

        # ARCH §5.4: revoke-all takes a fresh passkey assertion, never a typed code
        return await p.confirm(rq, "connections.revoke_all", "owner", back=CONN, run=run,
                               summary=p.t("confirm.revoke_all"), require_passkey=True)

    @p.post("/panel/advanced/connections/{connection_id}/untaint")
    async def untaint(rq: Rq) -> Response:
        # Clearing lets the session send without a draft again, so a click in a signed-in
        # panel is not enough (ARCH 7.1): it needs the human factor.
        taint, cid = p.d.taint, conn_id(rq)
        cur = next((c for c in await p.d.connections.list() if c.id == cid), None) \
            if p.d.connections is not None else None
        if taint is None or cid is None or cur is None:
            return p.go(CONN, "connection_gone")

        async def run(_token: ApprovalToken) -> str:
            await taint.clear(cid)
            return CONN + "?m=taint_cleared"

        return await p.confirm(rq, "connection.widen", f"untaint:{cid}", back=CONN, run=run,
                               summary=p.t("confirm.untaint"), require_passkey=True,
                               details=[(p.t("confirm.d.client"), cur.label)])

    @p.post("/panel/advanced/connections/{connection_id}/preset")
    async def preset(rq: Rq) -> Response:
        conns, cid = p.d.connections, conn_id(rq)
        setter = getattr(conns, "set_scopes", None)
        want = rq.field("preset")
        if conns is None or setter is None or cid is None or want not in PRESETS:
            return p.go(CONN, "connection_gone")
        cur = next((c for c in await conns.list() if c.id == cid and c.revoked_at is None),
                   None)
        if cur is None:
            return p.go(CONN, "connection_gone")
        try:
            scopes = validate_grant(PRESETS[want])
        except ScopeError:
            return p.go(CONN, "connection_gone")

        async def apply(_token: ApprovalToken | None = None) -> str:
            ok = await setter(cid, sorted(scopes))
            return CONN + ("?m=connection_saved" if ok else "?m=connection_gone")

        if expand(scopes) <= expand(cur.scopes):
            return p.go(await apply())  # narrowing needs no extra factor
        return await p.confirm(
            rq, "connection.widen", str(cid), back=CONN, run=apply,
            summary=p.t("confirm.widen"), require_passkey=True,
            details=[(p.t("confirm.d.client"), cur.label),
                     (p.t("confirm.d.access"), p.label("preset", want))])

    # ---------------------------------------------------------------- analytics
    @p.get("/panel/advanced/analytics")
    async def analytics(rq: Rq) -> Response:
        span = rq.query("since", "7d")
        if span not in SPANS:
            span = "7d"
        stats = None
        if p.d.activity is not None:
            stats = await p.d.activity.stats(p.d.clock.now() - SPANS[span])
        peak = max((int(r["calls"]) for r in stats.top_tools), default=0) if stats else 0
        return p.page(rq, "analytics.html", section="advanced", title_key="analytics.title",
                      stats=stats, span=span, spans=tuple(SPANS), peak=peak)

    # ---------------------------------------------------------------- settings
    @p.get("/panel/advanced/settings")
    async def settings(rq: Rq) -> Response:
        vault: Any = None
        if p.d.vault is not None:
            try:
                vault = await p.d.vault.status()
            except VaultError:
                vault = None
        relay: list[dict[str, Any]] = []
        mod = p.d.connectors
        if mod is not None and p.d.questions is not None:
            for i in await mod.registry.instances():
                if i.state != "removed" and i.trust in ("first_party", "curated"):
                    relay.append({"i": i, "on": await p.d.questions.relay_allowed(i)})
        subs = list(await p.d.push.subscriptions()) if p.d.push is not None else []
        return p.page(rq, "settings.html", section="advanced", title_key="settings.title",
                      vault=vault, relock_choices=RELOCK_CHOICES,
                      lifetime_choices=LIFETIME_CHOICES + (
                          (0,) if vault is not None and vault.max_unlock_s == 0 else ()),
                      relay=relay, subs=subs,
                      push=p.d.push is not None)

    @p.post("/panel/advanced/settings/relock")
    async def relock(rq: Rq) -> Response:
        vault = p.d.vault
        try:
            seconds = int(rq.field("relock_after_s"))
            lifetime = int(rq.field("max_unlock_s")) if rq.field("max_unlock_s") else None
        except ValueError:
            return p.go(SETTINGS, "settings_bad")
        if vault is None or seconds not in RELOCK_CHOICES:
            return p.go(SETTINGS, "settings_bad")
        try:
            cur = await vault.status()
        except VaultError:
            return p.go(SETTINGS, "settings_bad")
        if lifetime is None:
            lifetime = cur.max_unlock_s
        if lifetime not in LIFETIME_CHOICES and lifetime != cur.max_unlock_s:
            return p.go(SETTINGS, "settings_bad")

        new_max = lifetime if lifetime != cur.max_unlock_s else None

        async def apply(token: ApprovalToken | None = None, password: str | None = None) -> str:
            try:
                await vault.set_policy(relock_after_s=seconds, max_unlock_s=new_max,
                                       password=password, approval=token)
            except VaultBadCredentials:
                return SETTINGS + "?m=vault_wrong"
            except VaultError:
                return SETTINGS + "?m=settings_bad"
            return SETTINGS + "?m=settings_saved"

        if not policy_widens(seconds, new_max, current_relock_s=cur.relock_after_s,
                             current_max_s=cur.max_unlock_s):
            return p.go(await apply())  # a shorter timer needs no extra factor
        # Keeping secrets unlocked longer is a widening: the session alone is not enough,
        # and vaultd, not the app, checks the proof (``vault.policy``, ADR 0051).
        typed = rq.field("password")
        if typed:
            return p.go(await apply(password=typed))
        return await p.confirm(
            rq, "vault.policy", policy_target(seconds, new_max), back=SETTINGS,
            run=apply, consume=False, summary=p.t("confirm.relock"),
            details=[(p.t("settings.relock"), p.label("relock", seconds)),
                     (p.t("settings.lifetime"), p.label("lifetime", lifetime))])

    @p.post("/panel/advanced/settings/relay/{iid}")
    async def relay_toggle(rq: Rq) -> Response:
        from selfmcp_server.gateway.elicit_relay import OwnerSession, RelayError

        mod, relay = p.d.connectors, p.d.questions
        inst = await mod.registry.instance(rq.path("iid")) if mod is not None else None
        if relay is None or inst is None:
            return p.go(SETTINGS, "settings_bad")
        try:
            await relay.set_relay(inst, rq.field("on") == "1", session=OwnerSession("panel"))
        except RelayError:
            return p.go(SETTINGS, "settings_bad")
        return p.go(SETTINGS, "settings_saved")

    @p.post("/panel/advanced/settings/sessions/revoke-all")
    async def sign_out_everywhere(rq: Rq) -> Response:
        if p.d.sessions is not None:
            await p.d.sessions.revoke_all(rq.owner.owner_id)
        resp = p.go("/panel/login")
        p.clear_cookie(resp)
        return resp

    # ---------------------------------------------------------------- web push
    def _json(body: dict[str, Any], status: int = 200) -> Response:
        return JSONResponse(body, status, headers=p.headers)

    @p.post("/panel/push/subscribe")
    async def push_subscribe(rq: Rq) -> Response:
        """A new notification destination: it would receive every core title and
        ``/i/<draft>`` link, so it is stored only after the human factor (ARCH §7.1)."""
        push = p.d.push
        if push is None:
            return _json({"ok": False, "error": "unavailable"}, 503)
        owner_id = rq.owner.owner_id
        label = rq.request.headers.get("user-agent", "")[:80]
        try:
            data = json.loads(rq.form.get("json", "{}"))
            sub = data.get("subscription") or {}
            endpoint = push.validate(sub)
        except (PushError, ValueError, AttributeError):
            return _json({"ok": False, "error": "refused"}, 400)

        async def run(_token: ApprovalToken) -> str:
            try:
                await push.subscribe(owner_id, sub, label=label)
            except PushError:
                return NOTIFY + "?m=push_refused"
            return NOTIFY + "?m=push_added"

        target = "webpush:" + hashlib.sha256(endpoint.encode()).hexdigest()[:16]
        resp = await p.confirm(
            rq, "notify.enable", target, back=NOTIFY, run=run,
            summary=p.t("confirm.push"),
            details=[(p.t("confirm.d.push_host"), push.host_of(endpoint)),
                     (p.t("confirm.d.browser"), label or "-")])
        if resp.status_code != 303:
            return _json({"ok": False, "error": "unavailable"}, resp.status_code)
        return _json({"ok": True, "confirm": resp.headers["location"]})

    @p.post("/panel/push/{sub_id}/remove")
    async def push_remove(rq: Rq) -> Response:
        try:
            sid = uuid.UUID(rq.path("sub_id"))
        except ValueError:
            return p.go(NOTIFY, "settings_bad")
        if p.d.push is not None:
            await p.d.push.unsubscribe(sid)
        return p.go(NOTIFY, "push_removed")

    @p.post("/panel/push/test")
    async def push_test(rq: Rq) -> Response:
        if p.d.push is None:
            return p.go(NOTIFY, "settings_bad")
        got = await p.d.push.send(p.t("push.test_title"),
                                  p.d.public_url.rstrip("/") + "/panel/")
        return p.go(NOTIFY, "push_test_ok" if got and all(r.ok for r in got)
                    else "push_test_failed")
