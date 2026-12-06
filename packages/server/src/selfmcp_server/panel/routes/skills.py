"""Skills (ADR 0099, ADR 0111): the owner's skills (``<data>/skills/<name>/SKILL.md``,
ARCH §9) as a manager a non-technical owner understands at once: a searchable list,
a skill page with a file tree and an editor (SKILL.md as fields + Markdown with preview),
history with restore, on/off, duplicate, delete to a restorable trash, export and import.
Also the redirects of the Settings and Sharing areas."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import quote

from fastapi.responses import Response

from selfmcp_core.contracts.skills import SKILL_NAME_RE
from selfmcp_server.modules.skills.manage import (
    IMPORT_MAX_BYTES,
    SkillAdmin,
    SkillAdminError,
    SkillEntry,
    admin_for,
    group_upload,
    normalize_name,
    read_zip,
)
from selfmcp_server.panel.core import Panel, Rq

log = logging.getLogger("selfmcp.panel")
SHOWS = ("all", "on", "off", "fix")
NEW_BODY = ("# What to do\n\n1. First step.\n2. Second step.\n\n"
            "# Good to know\n\n- Anything the AI should keep in mind.\n")


def _size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.0f} KB" if n >= 10 * 1024 else f"{n / 1024:.1f} KB"
    return f"{n / 1024 / 1024:.1f} MB"


def _tree(entry: SkillEntry) -> list[dict[str, Any]]:
    """Rows of the file tree: folders once, files indented under them, SKILL.md first."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for f in entry.files:
        parts = f.path.split("/")
        for depth in range(1, len(parts)):
            folder = "/".join(parts[:depth])
            if folder not in seen:
                seen.add(folder)
                rows.append({"kind": "folder", "name": parts[depth - 1], "depth": depth - 1,
                             "path": folder})
        rows.append({"kind": "file", "name": parts[-1], "depth": len(parts) - 1,
                     "path": f.path, "size": _size(f.size), "text": f.text})
    return rows


def add(p: Panel) -> None:
    def admin() -> SkillAdmin | None:
        return admin_for(p.d.skills)

    def ago(when: datetime | None) -> str:
        if when is None:
            return p.t("skills.never")
        secs = max(0, int((p.d.clock.now() - when).total_seconds()))
        if secs < 90:
            return p.t("skills.just_now")
        for unit, size in (("days", 86400), ("hours", 3600), ("minutes", 60)):
            if secs >= size:
                return p.tn(f"skills.ago_{unit}", secs // size)
        return p.t("skills.just_now")

    def helpers() -> dict[str, Any]:
        return {"ago": ago, "size": _size, "q": lambda s: quote(s, safe="")}

    def unavailable(rq: Rq) -> Response:
        return p.page(rq, "skills.html", section="skills", title_key="skills.title",
                      available=False, rows=[], shown=[], trash=[], counts={}, show="all",
                      query="", **helpers())

    def back_to(name: str, **params: str) -> str:
        url = f"/panel/skills/{quote(name, safe='')}"
        extra = "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items() if v)
        return url + ("?" + extra if extra else "")

    # ---------------------------------------------------------------- list
    @p.get("/panel/skills")
    async def skills(rq: Rq) -> Response:
        a = admin()
        if a is None:
            return unavailable(rq)
        try:
            rows = await a.entries()
            trash = await a.trash()
        except Exception:
            log.warning("skills folder unavailable for the panel")
            return unavailable(rq)
        show = rq.query("show", "all")
        show = show if show in SHOWS else "all"
        counts = {"all": len(rows), "on": sum(r.enabled and r.valid for r in rows),
                  "off": sum(not r.enabled for r in rows),
                  "fix": sum(not r.valid for r in rows)}
        shown = [r for r in rows if show == "all" or (show == "on" and r.enabled and r.valid)
                 or (show == "off" and not r.enabled) or (show == "fix" and not r.valid)]
        return p.page(rq, "skills.html", section="skills", title_key="skills.title",
                      available=True, rows=rows, shown=shown, trash=trash, counts=counts,
                      show=show, query=rq.query("q")[:100], **helpers())

    # ---------------------------------------------------------------- new
    def new_page(rq: Rq, *, error: str = "", status: int = 200, name: str = "",
                 description: str = "", body: str = NEW_BODY) -> Response:
        return p.page(rq, "skill_new.html", status=status, section="skills",
                      title_key="skills.new_title", error=error, name=name,
                      description=description, body=body)

    @p.get("/panel/skills/+new")
    async def new_form(rq: Rq) -> Response:
        if admin() is None:
            return unavailable(rq)
        return new_page(rq)

    @p.post("/panel/skills/+new")
    async def new_save(rq: Rq) -> Response:
        a = admin()
        if a is None:
            return unavailable(rq)
        name, desc = rq.field("name").lower(), rq.field("description")
        body = str(rq.form.get("body", ""))
        try:
            created = await a.create(name, desc, body)
        except SkillAdminError as exc:
            return new_page(rq, error=str(exc), status=400, name=name, description=desc,
                            body=body)
        return p.go(back_to(created), "skill_created")

    # ---------------------------------------------------------------- import
    def import_page(rq: Rq, *, error: str = "", status: int = 200,
                    result: Any = None, text: str = "", name: str = "") -> Response:
        return p.page(rq, "skill_import.html", status=status, section="skills",
                      title_key="skills.import_title", error=error, result=result,
                      text=text, name=name, max_mb=IMPORT_MAX_BYTES // 1024 // 1024)

    @p.get("/panel/skills/+import")
    async def import_form(rq: Rq) -> Response:
        if admin() is None:
            return unavailable(rq)
        return import_page(rq)

    @p.post("/panel/skills/+import", max_bytes=IMPORT_MAX_BYTES + 512 * 1024)
    async def import_save(rq: Rq) -> Response:
        a = admin()
        if a is None:
            return unavailable(rq)
        how = rq.field("how")
        name = rq.field("name")
        text = str(rq.form.get("text", ""))
        form = await rq.request.form()  # cached by Starlette: the files of this request
        uploads = [u for u in form.getlist("files") if hasattr(u, "read")]
        try:
            if how == "text":
                if not text.strip():
                    raise SkillAdminError(p.t("skills.import_need_text"))
                items = [("", {"SKILL.md": text.encode()})]
                kind, source = "import_text", ""
            elif how == "zip":
                if not uploads:
                    raise SkillAdminError(p.t("skills.import_need_file"))
                up = uploads[0]
                data = await up.read(IMPORT_MAX_BYTES + 1)
                if len(data) > IMPORT_MAX_BYTES:
                    raise SkillAdminError(p.t("skills.import_too_big"))
                items = group_upload(read_zip(data))
                kind, source = "import_zip", str(getattr(up, "filename", "") or "")[:120]
            elif how == "folder":
                if not uploads:
                    raise SkillAdminError(p.t("skills.import_need_file"))
                files, total = [], 0
                for up in uploads[:1000]:
                    data = await up.read(IMPORT_MAX_BYTES + 1)
                    total += len(data)
                    if total > IMPORT_MAX_BYTES:
                        raise SkillAdminError(p.t("skills.import_too_big"))
                    files.append((str(getattr(up, "filename", "") or ""), data))
                items = group_upload(files)
                if not items and files:  # a browser that sends bare file names
                    items = group_upload([(f"upload/{n.rsplit('/', 1)[-1]}", d)
                                          for n, d in files])
                kind, source = "import_folder", ""
            else:
                raise SkillAdminError(p.t("skills.import_need_file"))
            result = await a.import_skills(items, kind=kind, source=source, rename=name)
        except SkillAdminError as exc:
            return import_page(rq, error=str(exc), status=400, text=text, name=name)
        if result.imported and not result.skipped:
            target = back_to(result.imported[0]) if len(result.imported) == 1 \
                else "/panel/skills"
            return p.go(target + ("&" if "?" in target else "?") + f"n={len(result.imported)}",
                        "skills_imported")
        return import_page(rq, result=result, status=200 if result.imported else 400)

    # ---------------------------------------------------------------- preview
    @p.post("/panel/skills/+preview")
    async def preview(rq: Rq) -> Response:
        from selfmcp_server.modules.notes_web.render import render

        text = str(rq.form.get("text", ""))[:300_000]
        return p.html(render(text) if text.strip() else "")

    @p.post("/panel/skills/+trash/{tid}/restore")
    async def restore_trash(rq: Rq) -> Response:
        a = admin()
        if a is None:
            return unavailable(rq)
        try:
            name = await a.restore_trash(rq.path("tid"))
        except SkillAdminError as exc:
            p.problem(rq.owner.id_hash, "/panel/skills", exc)
            return p.go("/panel/skills", "skill_failed")
        return p.go(back_to(name), "skill_restored")

    # ---------------------------------------------------------------- one skill
    async def skill_page(rq: Rq, name: str, *, error: str = "", status: int = 200,
                         override: dict[str, str] | None = None,
                         file_override: tuple[str, str] | None = None) -> Response:
        a = admin()
        if a is None:
            return unavailable(rq)
        try:
            entry = await a.entry(name)
        except SkillAdminError:
            return p.message(rq, "skills.not_found", 404, back="/panel/skills")
        tab = rq.query("tab", "edit")
        tab = tab if tab in ("edit", "history") else "edit"
        rel = rq.query("file", "SKILL.md")
        if file_override is not None:
            rel = file_override[0]
        if rel not in {f.path for f in entry.files}:
            rel = "SKILL.md"
        ctx: dict[str, Any] = {"entry": entry, "tab": tab, "rel": rel, "error": error,
                               "tree": _tree(entry), "changes": [], "diff": None,
                               "sha": "", "git": False, "form": None, "text": None,
                               "raw_mode": False, "binary": False}
        if tab == "history":
            ctx["git"] = await a.history_available()
            ctx["changes"] = await a.history(name) if ctx["git"] else []
            sha = rq.query("sha")
            if sha:
                from selfmcp_server.modules.notes_web.render import diff_lines

                try:
                    ctx["diff"] = diff_lines(await a.change_diff(name, sha))
                    ctx["sha"] = sha
                except SkillAdminError:
                    ctx["diff"] = None
        elif rel == "SKILL.md":
            form = await a.form(name)
            ctx["raw_mode"] = rq.query("raw") == "1" or not form.parsed
            shown = form.name if form.parsed else name
            if not SKILL_NAME_RE.fullmatch(shown):  # a migrated "My_Skill": offer a valid one
                shown = normalize_name(shown) or shown
            values = {"name": shown,
                      "description": form.description, "extra": form.extra,
                      "body": form.body, "raw": form.raw}
            values.update(override or {})
            ctx["form"] = values
        else:
            try:
                text = await a.read_text(name, rel)
            except SkillAdminError:
                text = None
            if file_override is not None:
                text = file_override[1]
            ctx["text"] = text
            ctx["binary"] = text is None
        return p.page(rq, "skill.html", status=status, section="skills",
                      title_key="skills.title", **ctx, **helpers())

    @p.get("/panel/skills/{name}")
    async def skill(rq: Rq) -> Response:
        return await skill_page(rq, rq.path("name"))

    async def act(rq: Rq, run: Callable[[SkillAdmin], Any], *, ok: str, back: str,
                  on_error: str | None = None) -> Response:
        a = admin()
        if a is None:
            return unavailable(rq)
        try:
            got = await run(a)
        except SkillAdminError as exc:
            p.problem(rq.owner.id_hash, on_error or back, exc)
            return p.go(on_error or back, "skill_failed")
        return p.go(got if isinstance(got, str) and got.startswith("/") else back, ok)

    @p.post("/panel/skills/{name}/save")
    async def save(rq: Rq) -> Response:
        name = rq.path("name")
        a = admin()
        if a is None:
            return unavailable(rq)
        raw = rq.form.get("raw") if rq.field("mode") == "raw" else None
        values = {"name": rq.field("name").lower(), "description": rq.field("description"),
                  "extra": str(rq.form.get("extra", "")), "body": str(rq.form.get("body", "")),
                  "raw": str(raw or "")}
        try:
            new = await a.save_skill_md(name, new_name=values["name"] or name,
                                        description=values["description"],
                                        extra=values["extra"], body=values["body"],
                                        raw=str(raw) if raw is not None else None)
        except SkillAdminError as exc:
            return await skill_page(rq, name, error=str(exc), status=400, override=values)
        return p.go(back_to(new) + ("?raw=1" if raw is not None else ""), "skill_saved")

    @p.post("/panel/skills/{name}/file/save")
    async def file_save(rq: Rq) -> Response:
        name, rel = rq.path("name"), rq.field("path")
        a = admin()
        if a is None:
            return unavailable(rq)
        text = str(rq.form.get("text", ""))
        try:
            await a.save_file(name, rel, text)
        except SkillAdminError as exc:
            return await skill_page(rq, name, error=str(exc), status=400,
                                    file_override=(rel, text))
        return p.go(back_to(name, file=rel), "skill_file_saved")

    @p.post("/panel/skills/{name}/file/add")
    async def file_add(rq: Rq) -> Response:
        name, rel = rq.path("name"), rq.field("path").strip("/")
        return await act(rq, lambda a: _then(a.add_file(name, rel), back_to(name, file=rel)),
                         ok="skill_file_added", back=back_to(name))

    @p.post("/panel/skills/{name}/file/rename")
    async def file_rename(rq: Rq) -> Response:
        name, rel, new = rq.path("name"), rq.field("path"), rq.field("new").strip("/")
        return await act(rq, lambda a: _then(a.rename_file(name, rel, new),
                                             back_to(name, file=new)),
                         ok="skill_file_renamed", back=back_to(name, file=rel))

    @p.post("/panel/skills/{name}/file/delete")
    async def file_delete(rq: Rq) -> Response:
        name, rel = rq.path("name"), rq.field("path")
        return await act(rq, lambda a: a.delete_file(name, rel), ok="skill_file_deleted",
                         back=back_to(name), on_error=back_to(name, file=rel))

    @p.post("/panel/skills/{name}/enabled")
    async def enabled(rq: Rq) -> Response:
        name = rq.path("name")
        on = rq.field("on") == "1"
        back = rq.field("back")
        back = back if back.startswith("/panel/skills") else back_to(name)
        return await act(rq, lambda a: a.set_enabled(name, on),
                         ok="skill_on" if on else "skill_off", back=back)

    @p.post("/panel/skills/{name}/duplicate")
    async def duplicate(rq: Rq) -> Response:
        name = rq.path("name")
        return await act(rq, lambda a: _map(a.duplicate(name), back_to),
                         ok="skill_duplicated", back=back_to(name))

    @p.get("/panel/skills/{name}/delete")
    async def delete_ask(rq: Rq) -> Response:
        a = admin()
        if a is None:
            return unavailable(rq)
        try:
            entry = await a.entry(rq.path("name"))
        except SkillAdminError:
            return p.message(rq, "skills.not_found", 404, back="/panel/skills")
        return p.page(rq, "skill_delete.html", section="skills",
                      title_key="skills.delete_title", entry=entry, **helpers())

    @p.post("/panel/skills/{name}/delete")
    async def delete(rq: Rq) -> Response:
        name = rq.path("name")
        return await act(rq, lambda a: _then(a.delete(name), "/panel/skills"),
                         ok="skill_deleted", back=back_to(name))

    @p.post("/panel/skills/{name}/restore")
    async def restore(rq: Rq) -> Response:
        name, sha = rq.path("name"), rq.field("sha")
        return await act(rq, lambda a: _then(a.restore_version(name, sha), back_to(name)),
                         ok="skill_version_restored", back=back_to(name, tab="history"))

    @p.get("/panel/skills/{name}/export.zip")
    async def export(rq: Rq) -> Response:
        a = admin()
        if a is None:
            return unavailable(rq)
        name = rq.path("name")
        try:
            data = await a.export_zip(name)
        except SkillAdminError:
            return p.message(rq, "skills.not_found", 404, back="/panel/skills")
        return Response(data, media_type="application/zip", headers={
            **p.headers, "Content-Disposition": f'attachment; filename="{name}.zip"'})

    @p.get("/panel/settings")
    async def settings_home(rq: Rq) -> Response:
        return p.go("/panel/devices")

    @p.get("/panel/sharing")
    async def sharing_home(rq: Rq) -> Response:
        return p.go("/panel/share")


async def _then(aw: Any, value: str) -> str:
    await aw
    return value


async def _map(aw: Any, fn: Callable[[str], str]) -> str:
    return fn(await aw)
