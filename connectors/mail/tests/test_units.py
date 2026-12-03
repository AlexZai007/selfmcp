"""Mail connector logic without a mail server: settings, presets, IMAP quoting and
parsing, message building."""

from __future__ import annotations

from email.message import EmailMessage

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from selfmcp_mail import imap, message, net, settings
from selfmcp_mail.server import search_criteria

BASE = {"email": "alice@example.test", "imap_host": "imap.example.test",
        "smtp_host": "smtp.example.test"}


def test_presets_load_and_apply() -> None:
    presets = settings.load_presets()
    assert {"gmail", "outlook", "icloud", "fastmail"} <= set(presets)
    s = settings.resolve({**BASE, "provider": "outlook",
                          "imap_host": "outlook.office365.com",
                          "smtp_host": "smtp.office365.com"}, env={})
    assert (s.imap_port, s.smtp_port, s.smtp_security) == (993, 587, "starttls")


def test_custom_defaults_and_port_rule() -> None:
    s = settings.resolve(BASE, env={})
    assert (s.imap_port, s.smtp_port, s.smtp_security) == (993, 465, "ssl")
    s = settings.resolve({**BASE, "smtp_port": 587}, env={})
    assert s.smtp_security == "starttls"


@pytest.mark.parametrize("bad", [
    {"provider": "gmail"},  # hosts do not belong to the preset
    {"provider": "nope"},
    {"email": "not-an-address"},
    {"imap_host": "imap.example.test:993"},
    {"imap_host": "Bad Host"},
    {"smtp_security": "plain"},
    {"auth_method": "oauth"},  # custom provider: no OAuth
    {"imap_port": 70000},
    {"from_name": "Alice\r\nBcc: x@example.test"},
    {"mailbox": 'IN"BOX'},
])
def test_bad_config_refused(bad: dict[str, object]) -> None:
    with pytest.raises(settings.SettingsError):
        settings.resolve({**BASE, **bad}, env={})


def test_secrets_from_env_only_and_hidden() -> None:
    s = settings.resolve(BASE, env={"MAIL_PASSWORD": "pw-123456"})
    assert s.password == "pw-123456" and s.credentials_present()
    assert "pw-123456" not in repr(s)
    assert not settings.resolve(BASE, env={}).credentials_present()


def test_poll_interval_clamped_and_argv() -> None:
    raw, no_watch = settings.from_argv([
        "--email", "alice@example.test", "--imap-host", "imap.example.test",
        "--smtp-host", "smtp.example.test", "--poll-interval-s", "1", "--imap-port", "x",
        "--username", "", "--no-watch"])
    assert no_watch and raw["imap_port"] == 0
    assert settings.resolve(raw, env={}).poll_interval_s == settings.MIN_POLL_S


def test_manifest_config_matches_argv() -> None:
    from pathlib import Path

    import yaml

    m = yaml.safe_load((Path(__file__).parents[1] / "selfmcp.connector.yaml").read_text())
    dests = {a.dest for a in settings.parser()._actions} - {"help"}
    assert set(m["config"]["properties"]) <= dests
    args = " ".join(m["entrypoint"]["args"])
    for name in m["config"]["properties"]:
        assert "{config." + name + "}" in args


def test_quote_refuses_line_breaks() -> None:
    assert imap.quote('a"b\\c') == '"a\\"b\\\\c"'
    for bad in ("x\r\nA1 DELETE INBOX", "x\n", "x\0"):
        with pytest.raises(ValueError):
            imap.quote(bad)
    with pytest.raises(ToolError):
        search_criteria(query="x\r\n. LOGOUT")


def test_search_criteria() -> None:
    assert search_criteria() == ["ALL"]
    assert search_criteria(sender="bob", since="2026-01-05", unseen=True) == [
        "FROM", '"bob"', "SINCE", "05-Jan-2026", "UNSEEN"]
    with pytest.raises(ToolError):
        search_criteria(before="yesterday")


def test_mailbox_utf7_roundtrip() -> None:
    enc = imap.encode_mailbox("Отправленные & Co")
    assert enc.isascii()
    assert imap._decode_mailbox(enc.strip('"')) == "Отправленные & Co"


def test_parse_fetch_shapes() -> None:
    lines = [b'1 FETCH (FLAGS (\\Seen) INTERNALDATE "03-Dec-2026 00:56:26 +0000" '
             b'RFC822.SIZE 373 UID 7 BODY[HEADER.FIELDS (FROM)] {24}',
             bytearray(b"From: bob@example.test\r\n"), b")",
             b"2 FETCH (BODY[] {3}", bytearray(b"abc"), b" UID 9)", b"FETCH completed."]
    a, b = imap.parse_fetch(lines)
    assert (a.uid, a.size, a.flags, a.literal) == (7, 373, ["\\Seen"],
                                                  b"From: bob@example.test\r\n")
    assert (b.uid, b.literal) == (9, b"abc")


def _mail_with_attachment() -> bytes:
    m = EmailMessage()
    m["From"], m["To"], m["Subject"] = "bob@example.test", "alice@example.test", "Hi"
    m.set_content("plain body")
    m.add_alternative("<p>html <b>body</b></p><script>x()</script>", subtype="html")
    m.add_attachment(b"%PDF-1.4 fixture", maintype="application", subtype="pdf",
                     filename="report.pdf")
    return m.as_bytes()


def test_parse_message_and_attachment() -> None:
    raw = _mail_with_attachment()
    p = message.parse_message(raw)
    assert p["subject"] == "Hi" and p["body"].strip() == "plain body"
    assert p["attachments"] == [{"index": 0, "filename": "report.pdf",
                                 "mime": "application/pdf", "size": 16}]
    meta, data = message.attachment(raw, 0)
    assert data == b"%PDF-1.4 fixture" and meta.filename == "report.pdf"
    with pytest.raises(LookupError):
        message.attachment(raw, 1)
    assert message.html_to_text("<p>a<br>b</p><script>evil()</script>") == "a\nb"


@pytest.mark.parametrize("kw", [
    {"to": ["bob@example.test\r\nBcc: eve@example.test"]},
    {"to": ["not an address"]},
    {"to": []},
    {"subject": "Hi\r\nBcc: eve@example.test"},
    {"to": [f"u{i}@example.test" for i in range(51)]},
])
def test_outgoing_refuses_header_injection(kw: dict[str, object]) -> None:
    args = {"sender": "alice@example.test", "from_name": "", "to": ["bob@example.test"],
            "subject": "s", "body": "b", **kw}
    with pytest.raises(ValueError):
        message.build_outgoing(**args)  # type: ignore[arg-type]


def test_outgoing_shape() -> None:
    m = message.build_outgoing(sender="alice@example.test", from_name="Alice A",
                               to=["Bob <bob@example.test>"], subject="Привет",
                               body="text", bcc=["eve@example.test"],
                               in_reply_to="<x@example.test>")
    assert m["From"] == "Alice A <alice@example.test>"
    assert m["In-Reply-To"] == "<x@example.test>" and m["Message-ID"] and m["Date"]


def test_proxy_selection() -> None:
    assert net.proxy_for("imap.example.test", {}) is None
    env = {"HTTPS_PROXY": "http://198.51.100.7:3128", "NO_PROXY": "example.org"}
    assert net.proxy_for("imap.example.test", env) == ("198.51.100.7", 3128)
    assert net.proxy_for("mail.example.org", env) is None
    with pytest.raises(net.TunnelError):
        net.proxy_for("imap.example.test", {"HTTPS_PROXY": "socks5://198.51.100.7:1080"})


def test_tls_context_is_verified() -> None:
    import ssl

    ctx = net.tls_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
