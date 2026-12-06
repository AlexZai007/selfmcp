"""The terminal step "Where should SelfMCP run?" (ADR 0107).

``selfmcp-install`` (or ``start``) with no target flags, in an interactive terminal, asks
where to install, collects what that place needs and shows a summary before anything
connects. The answer is a ``Plan``; ``cli.start`` turns it into exactly the target the
flags would give (``--host``/``--here``/``--local``), so both paths run the same install.

Plain numbered choices and prompts (rich, already a typer dependency): they work the same
in macOS Terminal, Linux over SSH and Windows PowerShell. The SSH password is read hidden
(``getpass``), kept only in memory and handed to the daemon like ``--password-stdin``.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from pydantic import SecretStr

from selfmcp_installer.provision.here import HereFacts, check_public_key

Mode = Literal["remote", "here", "local"]


class Cancelled(Exception):
    """The person said no, or pressed Ctrl+C / Ctrl+D."""


class Terminal(Protocol):
    def say(self, text: str = "") -> None: ...
    def ask(self, prompt: str, default: str | None = None) -> str: ...
    def secret(self, prompt: str) -> str: ...
    def confirm(self, prompt: str, default: bool = True) -> bool: ...


class RichTerminal:
    """The real terminal (rich prompts; hidden input via ``getpass``)."""

    def __init__(self) -> None:
        from rich.console import Console

        self.console = Console(highlight=False)

    def say(self, text: str = "") -> None:
        self.console.print(text)

    def ask(self, prompt: str, default: str | None = None) -> str:
        from rich.prompt import Prompt

        try:
            got = Prompt.ask(prompt, console=self.console, default=default,
                             show_default=default not in (None, ""))
        except (KeyboardInterrupt, EOFError):
            raise Cancelled from None
        return str(got or "").strip()

    def secret(self, prompt: str) -> str:
        from rich.prompt import Prompt

        try:
            return str(Prompt.ask(prompt, console=self.console, password=True))
        except (KeyboardInterrupt, EOFError):
            raise Cancelled from None

    def confirm(self, prompt: str, default: bool = True) -> bool:
        from rich.prompt import Confirm

        try:
            return bool(Confirm.ask(prompt, console=self.console, default=default))
        except (KeyboardInterrupt, EOFError):
            raise Cancelled from None


@dataclass
class Plan:
    """Where to install and what that needs; the same fields the flags carry."""

    mode: Mode
    host: str | None = None
    user: str = "root"
    port: int = 22
    password: SecretStr | None = None  # memory only
    ssh_key: Path | None = None
    domain: str | None = None
    public_ip: str | None = None  # here
    owner_key: str | None = None  # here: a public key to add before password SSH goes off


@dataclass
class Env:
    """What the flow may look at: this computer's ``~/.ssh`` and, for "here", the facts
    of this machine (``provision.here.gather``), both seams for tests."""

    home: Path
    here_facts: Callable[[], HereFacts]
    valid_host: Callable[[str], bool]
    valid_domain: Callable[[str], bool]


TITLE = "[bold]SelfMCP installer[/bold]"
WHERE = (
    ("remote", "On a server I connect to over SSH",
     "recommended: works on every device, phone included"),
    ("here", "On THIS machine as the server",
     "you are on your VPS now; installs right here, no SSH needed"),
    ("local", "Only on this computer",
     "Docker Desktop; your phone cannot reach it"),
)


def choose(term: Terminal, title: str, options: Sequence[tuple[str, str]],
           default: int = 1) -> str:
    """A numbered choice; returns the picked option's key."""
    if title:
        term.say(title)
    for i, (_, label) in enumerate(options, 1):
        term.say(f"  {i}) {label}")
    keys = [str(i) for i in range(1, len(options) + 1)]
    while True:
        got = term.ask(f"Choose {', '.join(keys[:-1])} or {keys[-1]}", str(default))
        if got in keys:
            return options[int(got) - 1][0]
        term.say(f"[red]Type a number from 1 to {len(options)}.[/red]")


def _step(term: Terminal, n: int, total: int, text: str) -> None:
    term.say()
    term.say(f"[bold cyan]Step {n} of {total}[/bold cyan] - [bold]{text}[/bold]")


def ask_where(term: Terminal, env: Env) -> Plan:
    """The whole flow; raises ``Cancelled`` when the person stops."""
    term.say(TITLE)
    while True:
        _step(term, 1, 3, "Where should SelfMCP run?")
        mode = choose(term, "", [(k, f"{label}  [dim]({why})[/dim]")
                                 for k, label, why in WHERE])
        if mode == "remote":
            plan = _remote(term, env)
        elif mode == "here":
            got = _here(term, env)
            if got is None:
                continue  # this machine cannot be the server: back to step 1
            plan = got
        else:
            plan = Plan(mode="local")
        if _confirm(term, plan):
            return plan
        if not term.confirm("Change the answers?", default=True):
            raise Cancelled


# --------------------------------------------------------------------------- remote
def _remote(term: Terminal, env: Env) -> Plan:
    _step(term, 2, 3, "Your server")
    term.say("The address and login from your provider's e-mail or control panel.")
    while True:
        host = term.ask("Server IP address or host name")
        if host and env.valid_host(host):
            break
        term.say("[red]That is not an IP address (like 203.0.113.10) or a host name."
                 "[/red]")
    user = _ask_user(term)
    port = _ask_port(term, 22)
    how = choose(term, "How do you log in to the server?", [
        ("password", "With the SSH password (from the provider's e-mail or panel)"),
        ("key", "With an SSH key (a file on this computer)")])
    plan = Plan(mode="remote", host=host, user=user, port=port)
    if how == "password":
        plan.password = _ask_password(term)
    else:
        plan.ssh_key = _ask_key(term, env.home)
    _step(term, 3, 3, "Your server's web address")
    plan.domain = _ask_domain(term, env, host)
    return plan


def _ask_user(term: Terminal) -> str:
    from selfmcp_installer.provision.config import USER_RE

    while True:
        user = term.ask("SSH user", "root")
        if USER_RE.match(user):
            return user
        term.say("[red]A user name is lower-case letters, digits, '-' or '_'.[/red]")


def _ask_port(term: Terminal, default: int) -> int:
    while True:
        got = term.ask("SSH port", str(default))
        if got.isdigit() and 1 <= int(got) <= 65535:
            return int(got)
        term.say("[red]A port is a number from 1 to 65535.[/red]")


def _ask_password(term: Terminal) -> SecretStr:
    term.say("[dim]Hidden while you type. Used once to install the installer's key; "
             "password login is switched off afterwards. It is never saved.[/dim]")
    while True:
        pw = term.secret("SSH password")
        if pw:
            return SecretStr(pw)
        term.say("[red]The password is empty; type it again.[/red]")


def find_keys(home: Path) -> list[Path]:
    """Private keys in ``~/.ssh`` that have a ``.pub`` next to them."""
    ssh = home / ".ssh"
    try:
        pubs = sorted(ssh.glob("*.pub"))
    except OSError:
        return []
    return [p.with_suffix("") for p in pubs if p.with_suffix("").is_file()]


def _ask_key(term: Terminal, home: Path) -> Path:
    keys = find_keys(home)
    if keys:
        opts = [(str(k), f"{k.name}  [dim]({k})[/dim]") for k in keys]
        opts.append(("other", "Another file"))
        got = choose(term, "Which SSH key?", opts)
        if got != "other":
            return Path(got)
    else:
        term.say(f"No SSH keys found in {home / '.ssh'}.")
    while True:
        raw = term.ask("Path to the private key file")
        path = Path(raw).expanduser()
        if raw and path.is_file():
            return path
        term.say("[red]No such file.[/red]")


def sslip_name(ip: str | None) -> str | None:
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return None
    if addr.version != 4:
        return None
    return str(addr).replace(".", "-") + ".sslip.io"


def _ask_domain(term: Terminal, env: Env, ip: str | None) -> str | None:
    free = sslip_name(ip)
    term.say("Your own domain is optional. Its DNS A record must already point to the "
             "server. Press Enter for a free name"
             + (f" ({free})." if free else "."))
    while True:
        got = term.ask("Your own domain", "").lower().rstrip(".")
        if not got:
            return None
        if env.valid_domain(got) and "." in got:
            return got
        term.say("[red]That is not a domain name (like hub.example.com).[/red]")


# --------------------------------------------------------------------------- here
def _here(term: Terminal, env: Env) -> Plan | None:
    _step(term, 2, 3, "Check this server")
    facts = env.here_facts()
    problem = facts.problem()
    if problem is not None:
        term.say(f"[red]Cannot install here: {problem}.[/red]")
        return None
    who = "root" if facts.root else "passwordless sudo"
    term.say(f"  This machine: {facts.os_name or 'Linux'}, running as {who} - ok")
    term.say("  Docker: " + ("installed" if facts.docker else
                             "not installed yet (the installer installs it)"))
    plan = Plan(mode="here", port=facts.ssh_port)
    plan.public_ip = _ask_public_ip(term, facts)
    if facts.owner_keys:
        term.say(f"  Your SSH login ({facts.login_user}): {facts.owner_keys} SSH key(s) "
                 "found - ok")
    else:
        plan.owner_key = _ask_owner_key(term, facts)
    term.say()
    term.say("[bold]Good to know:[/bold] moving notes, CLAUDE.md, skills and MCP servers "
             "from your computer is not part of an install made on the server: they are "
             "on your computer, not here. When this install is done, run the installer "
             "on your computer with --host and your SSH key to move them and connect your "
             "AI apps (or add them in the panel).")
    _step(term, 3, 3, "Your server's web address")
    plan.domain = _ask_domain(term, env, plan.public_ip)
    return plan


def _ask_public_ip(term: Terminal, facts: HereFacts) -> str:
    if facts.public_ip and not facts.private_ip:
        term.say(f"  Public IP address: {facts.public_ip}")
        default: str | None = facts.public_ip
    else:
        term.say("  This server's own address is private"
                 + (f" ({facts.public_ip})" if facts.public_ip else "")
                 + "; type the public IP from your provider's panel.")
        default = None
    while True:
        got = term.ask("Public IP address of this server", default)
        try:
            ipaddress.ip_address(got)
            return got
        except ValueError:
            term.say("[red]That is not an IP address.[/red]")


def _ask_owner_key(term: Terminal, facts: HereFacts) -> str:
    term.say(f"[yellow]  Your SSH login ({facts.login_user}) has no SSH key.[/yellow] The "
             "install switches password login off for safety, so you would be locked out.")
    term.say("  Add your computer's public key now. On your computer run "
             "[bold]cat ~/.ssh/id_ed25519.pub[/bold] (no such file? run "
             "[bold]ssh-keygen -t ed25519[/bold] first) and paste the one line it prints.")
    while True:
        raw = term.ask("Public key (ssh-ed25519 AAAA...)")
        try:
            return check_public_key(raw)
        except ValueError as e:
            term.say(f"[red]{e}.[/red]")


# --------------------------------------------------------------------------- summary
def summary(plan: Plan) -> list[str]:
    if plan.mode == "local":
        return ["Where:    only on this computer (Docker Desktop)",
                "Address:  http://127.0.0.1 (this computer only; the phone cannot reach it)"]
    if plan.mode == "here":
        lines = [f"Where:    this server ({plan.public_ip}), no SSH from another computer"]
        if plan.owner_key:
            lines.append(f"SSH key:  {plan.owner_key.split()[0]} key added for your login")
    else:
        lines = [f"Where:    server {plan.host}, user {plan.user}, port {plan.port}",
                 "Login:    " + ("SSH password (typed, not shown, never saved)"
                                 if plan.password is not None else f"SSH key {plan.ssh_key}")]
    ip = plan.public_ip if plan.mode == "here" else plan.host
    free = sslip_name(ip)
    lines.append("Address:  " + (f"https://{plan.domain}" if plan.domain else
                                 f"free name https://{free}" if free else
                                 "a free name for the server's IP"))
    return lines


NEXT = {
    "remote": "Next: the installer window opens in your browser. It shows the server's "
              "fingerprint to compare, then sets up the server (5-10 min) and asks for your "
              "owner password.",
    "here": "Next: this server is set up (5-10 min). The installer window runs here; you "
            "open it from your computer's browser through an SSH tunnel (the command is "
            "printed below).",
    "local": "Next: the installer window opens in your browser and starts SelfMCP in "
             "Docker Desktop.",
}


def _confirm(term: Terminal, plan: Plan) -> bool:
    term.say()
    term.say("[bold]Summary[/bold]")
    for line in summary(plan):
        term.say(f"  {line}")
    term.say(NEXT[plan.mode])
    return term.confirm("Start the install?", default=True)
