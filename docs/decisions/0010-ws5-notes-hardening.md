# 0010 — WS5 notes: case-insensitive permissions, snapshot rollback, filtered history

Date: 2026-12-03. Status: implemented by WS5 (M1). Amends 0006; touches ARCHITECTURE §8.1–§8.2.

## Context
A review found that on case-insensitive filesystems (macOS, Windows, Docker Desktop bind
mounts in Local mode) `private/x.md` opened `Private/x.md` and bypassed `read: none`; that a
failed commit could delete an untracked note; and that `notes_history` of a visible folder
listed commits (with subjects) that touched only hidden notes.

## Decisions
1. **Permission prefixes match on NFC + `casefold()`** on every OS, so `private/` is governed
   by a `Private/` rule. The notes tree must stay portable to the owner's Mac/Windows clone.
2. **Paths are mapped to their stored spelling** (`PathValidator.canonical`) after the
   permission check and before any file or git operation. A name the OS opens but no
   directory entry spells (Windows 8.3 short names like `PRIVAT~1`) is rejected; two
   siblings that differ only in case make the path ambiguous and are rejected.
3. **Errors echo the caller's spelling**, and permission is checked before the filesystem is
   probed, so hidden and missing paths give identical answers.
4. **Rollback restores a snapshot**, never `git checkout`/unlink: a write keeps the previous
   bytes (or deletes only a file it created), a move renames back. Only paths that exist or
   are tracked are staged, so moving an untracked note works.
5. **History is filtered per commit**: commits whose touched paths are all unreadable are
   dropped; commits that also touch unreadable paths keep only `(hidden)` as subject.
6. **Notes logs carry no DB error text** (type and SQLSTATE only): driver errors embed bound
   parameters, i.e. note bodies and query words.

## Why
Read isolation of `Private/` is an M1 acceptance item and must not depend on the host
filesystem; the server must never be the cause of losing an owner's note.
