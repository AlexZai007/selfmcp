# 0109: The installer finishes no matter what

Date: 2026-12-06. Status: accepted.

## Context

The first real install from zero stopped on one note the server refused (HTTP 500) with
only "I did it, retry", crashed on one bad client backup (a dead process and a dead
browser window), froze the window during uploads and while `opencode mcp auth self`
waited for a browser sign-in, and showed a raw numbered log instead of where it was.

## Decision

- **One item never stops the install.** A file, vault value, MCP or AI app that fails is
  a recorded problem (`progress.report_problem` -> `~/.selfmcp/problems.jsonl`, masked),
  counted on its phase (`detail.problems`), and the install goes on. The last screen lists
  every problem with what to do.
- **Only a server that is gone pauses** (`HubUnavailable`: no answer, no API, sign-in
  lost; or 10 refusals in a row). A paused step offers Retry and Skip. Steps every later
  one needs (preflight, wizard, ssh, provision, owner) offer Retry only.
- **An unexpected error in a phase is never a dead process.** The daemon records it; a
  needed step pauses, any other is skipped and listed.
- `selfmcp-install resume --retry-problems` reopens every phase with problems or that was
  skipped, and runs it even if its `check` says it holds (`detail.retry`).
- **The window never freezes.** The wizard's web server runs in its own thread and event
  loop; client CLIs that wait for a browser run in a worker thread with a time limit and
  become "sign in later" with the exact command.
- **Progress is named.** Nine stages over the 13 phases (`wizard/stages.py`), a live meter
  for uploads and vault saves (files and MB done, current file, failures, time left),
  plain sentences under "Details". Pages refresh themselves; still no script (CSP).

## Why

The owner's rule after that install: finishing with a clear list of what to redo beats
stopping halfway. Pausing per item made a 900-file upload depend on the worst file.
