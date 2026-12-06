# 0107 — The installer asks where to install; install on the server itself

Date: 2026-12-06. Status: accepted. Touches ARCH §13.1, §13.3, §13.4; package `installer`
(`cli`, new `where`, new `provision/here`, `provision/phase_set`, `contracts`,
`wizard/phases`, `daemon`, `summary`). Reads ADR 0064, 0086, 0103.

## Context
The install target came only from flags (`start --host/--user`, `start --local`). A
person running `selfmcp-install` by hand had to know them. The owner also wants to run
the installer on the VPS itself (logged in there over SSH, no laptop in the loop).

## Decisions
1. **A terminal step "Where should SelfMCP run?"** `selfmcp-install` (no command) or
   `start` without `--host`/`--here`/`--local`, in an interactive terminal (stdin and
   stdout are TTYs), asks: (1) a server over SSH (recommended), (2) this machine as the
   server, (3) only this computer. Then what that place needs (host, user `root`, port
   22, SSH password **or** a key from `~/.ssh` / a path; or this server's facts), an
   optional domain (empty = free `sslip.io` name), a summary, and "Start the install?".
   No at the summary offers to change the answers; Ctrl+C stops with nothing changed.
   Numbered choices and plain prompts through rich (a typer dependency; no new package):
   the same in macOS Terminal, Linux over SSH and Windows PowerShell; the password is
   read hidden (`getpass`), kept in memory and handed to the daemon exactly like
   `--password-stdin`. The answers become the same `Target` the flags give, so both paths
   run one install.
2. **Flags skip the questions; no terminal, no questions.** With a target flag nothing is
   asked (README "For AI agents" is unchanged). Without a TTY and without a target,
   `start` prints `FAILED: preflight: say where to install: --host ..., --here ... or
   --local ...` and exits 1; bare `selfmcp-install` prints the help (exit 2, as before).
   The browser wizard does not ask for the target: it starts only after the daemon has
   one, so adding the choice there would mean a target-less daemon; not worth it.
3. **`start --here`: install on the server itself.** `Target(mode="cloud",
   host="127.0.0.1", on_server=True, public_ip=...)`. Provisioning stays the SSH code
   path of §13.4, against this machine's own sshd on 127.0.0.1: the hardening proofs (a
   fresh key login after the sshd restart and after ufw, the running sshd asked which
   methods it offers) mean exactly what they mean from a laptop, and the server copy of
   the state and the setup token work unchanged. Rejected: a second, SSH-less executor
   for all steps (two code paths for the riskiest steps, and no live proof that password
   SSH is off). Only the first login differs: phase 3 checks the host key on 127.0.0.1
   against `/etc/ssh/ssh_host_*_key.pub` (no fingerprint question), then
   `provision.here.bootstrap` runs the server preflight and creates the admin user with
   the installer key through a local shell (`sh -c`, `sudo -n` when not root; the same
   `ShellOps` file helpers as `SSHSession`), then a key login over SSH must work.
4. **Checks before anything changes (CLI, both paths).** Linux; root or passwordless
   sudo; Docker present or not (the provisioning installs it); the public IP (the
   route's source address; a private one such as 10.x or CGNAT asks for
   `--public-ip`); the sshd port (`sshd -T`, default 22). **Lockout guard:** password
   SSH and root's password are switched off by the install, so the person logging in
   (`SUDO_USER` or the current user) must already have a key in `authorized_keys`, or
   give one (`--owner-key "ssh-ed25519 ..."` / a `.pub` file, or pasted in the terminal
   flow); it is appended (never replacing a line) only after the summary is confirmed.
5. **The window from the owner's computer.** The server has no browser, and the wizard
   stays on 127.0.0.1 (§13.2). The daemon writes the one-time link to the owner-only
   `~/.selfmcp/wizard-link.txt` instead of opening a browser; `start` and `resume` print
   `ssh -N -L <p>:127.0.0.1:<p> <user>@<ip>` and the link (the same port on both ends,
   so the wizard's `Host` check holds). The link never reaches the status line or the
   log. On the server `resume` gets a fresh link at any time (the daemon serves the
   reopen request while a phase runs), and phase 2 waits the link's 15 minutes before
   `NEEDS_USER: open the installer window from your own computer ...`.
6. **What does not apply on the server.** Phases scan, filter, upload, verify, clients,
   cleanup and connectors are skipped (`ON_SERVER_SKIPS`): the notes, skills and AI apps
   are on the owner's computer. The terminal says so before the summary, and the summary
   page says how to move them later: run the installer on the computer with
   `--host <ip> --ssh-key <the key you log in with>` (the key-first login of ADR 0086).
7. **Known limit.** From inside the server the port probe cannot see the provider's
   firewall (it reaches the server's own ports). If 80/443 are closed there, the
   certificate step fails; the fix is the same (open them, `resume`).

## Why
One command for a person, no flags to learn, the same install behind it; the agent path
stays byte-for-byte the same. Reusing SSH over loopback keeps one provisioning path and
its safety proofs; the lockout guard covers the one new way to lose access.

## Consequences
- `Target` gains `on_server` and `public_ip` (state schema unchanged in version: both
  default off/empty).
- `make e2e-install-here`: the installer runs inside a fresh fake VPS (uv from
  astral.sh, this checkout): `start --here` through the real CLI up to the local
  bootstrap, then phases 1/3/4 from the signed release over 127.0.0.1; from outside,
  password SSH is refused, the owner's key logs in, HTTPS answers.
- Moving a laptop's data to a server installed this way is the existing cloud path run
  later from the laptop; it is not covered by an end-to-end test yet.
