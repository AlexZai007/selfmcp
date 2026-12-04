"""Text filter: the precision/recall gate on both synthetic homes (ARCH §13.6: precision
>= 0.9, recall >= 0.95) plus a corpus of positives and look-alikes. Secret-shaped values
are generated at runtime (gitleaks runs over history)."""

import itertools
import random
import string
from pathlib import Path

import pytest

from selfmcp_installer.contracts import precision_recall
from selfmcp_installer.filter import detect, run_filter, text_files
from selfmcp_installer.testing import planted as P

pytestmark = [pytest.mark.m5, pytest.mark.fixtures]

PRECISION, RECALL = 0.9, 0.95


def _raw(p):
    """File text without newline translation (offsets are raw characters)."""
    with open(p, encoding="utf-8", newline="") as fh:
        return fh.read()


@pytest.fixture(scope="module")
def plan(home):
    fx, reader, res = home
    return fx, res, run_filter(res, reader)


def _found(fx, plan, *, report_only=False):
    out = []
    for f in plan.files:
        text = _raw(Path(f.path))
        for h in f.hits:
            if h.detection.report_only == report_only:
                d = h.detection
                out.append((fx.rel(Path(f.path)), text[d.offset:d.end], d.kind))
    return out


@pytest.mark.parametrize("ds", [True, False], ids=["detect-secrets", "own-only"])
def test_gate_on_fixture(home, ds):
    fx, reader, res = home
    plan = run_filter(res, reader, use_detect_secrets=ds)
    found = [(p, v) for p, v, _ in _found(fx, plan)]
    precision, recall = precision_recall(found, fx.truth())
    assert precision >= PRECISION and recall >= RECALL, (precision, recall)
    assert (precision, recall) == (1.0, 1.0)  # today's level; the gate above is the floor


def test_kinds_match_planted_generators(plan):
    fx, _, p = plan
    ids = {v: k for k, v in fx.values.items()}
    kinds = {row["id"]: row["kind"] for row in fx.planted()}
    for _, value, kind in _found(fx, p):
        assert kind == P.SECRET_KIND[kinds[ids[value]]], ids[value]


def test_entropy_only_is_report_only(plan):
    fx, _, p = plan
    ro = {v for _, v, _ in _found(fx, p, report_only=True)}
    for row in fx.planted("report_only"):
        assert fx.values[row["id"]] in ro
        assert fx.values[row["id"]] not in {v for _, v, _ in _found(fx, p)}
    assert p.summary().report_only == len(ro)


def test_bait_is_never_hit(plan):
    fx, _, p = plan
    for b in fx.expected["bait"]:
        value = fx.bait[b["id"]]
        text = _raw(fx.path(b["file"]))
        start = text.index(value)
        for f in p.files:
            if f.path == str(fx.path(b["file"])):
                for h in f.hits:
                    d = h.detection
                    assert not (d.offset < start + len(value) and start < d.end), b["id"]


def test_plan_holds_no_value_and_no_excluded_file(plan):
    fx, _, p = plan
    raw = p.to_json()
    for v in fx.values.values():
        assert v not in raw
    excluded = {str(fx.path(e["file"])) for e in fx.expected["excluded"]}
    assert not excluded & {f.path for f in p.files}
    assert not [r for r, _ in text_files(plan[1]) if r.endswith(".jsonl")]


# --------------------------------------------------------------- corpus

def _r(seed):
    return random.Random(seed)


def _corpus():
    """(text, values that must be found). Values generated at runtime."""
    gh = P.GENERATORS["github_token"](_r(1))
    xo = P.GENERATORS["slack_bot"](_r(2))
    ak = P.GENERATORS["aws_key_id"](_r(3))
    bot = P.GENERATORS["chat_bot_token"](_r(4))
    seed = P.GENERATORS["totp_seed"](_r(5))
    card = P.card(_r(6)).replace(" ", "")
    iban = P.iban(_r(7))
    snils = P.snils(_r(8))
    inn = P.inn(_r(9))
    pas = P.ru_passport(_r(10))
    ssn = P.us_ssn(_r(11))
    gk = P.GENERATORS["generic_key"](_r(12))
    gk2 = P.GENERATORS["generic_key"](_r(13))
    pw = P.GENERATORS["password"](_r(14))
    pw2 = P.GENERATORS["password"](_r(15))
    hx = P.GENERATORS["hex32"](_r(16))
    body = "".join(_r(17).choice(string.ascii_letters + string.digits) for _ in range(64))
    pem = "-----BEGIN " + "OPENSSH PRIVATE KEY-----\n" + body + "\n-----END " + \
        "OPENSSH PRIVATE KEY-----"
    jwt = "ey" + "J" + gk[:12] + ".ey" + "J" + gk2[:14] + "." + gk[12:30]
    return [
        (f"token for CI: {gh}", [gh]),
        (f"SLACK_BOT_TOKEN={xo}\n", [xo]),
        (f'aws_access_key_id = "{ak}"', [ak]),
        (f"bot {bot} for alerts", [bot]),
        (f"otpauth://totp/Site:me?secret={seed}&issuer=Site", [seed]),
        (f"card number {card}", [card]),
        (f"IBAN {iban} (savings)", [iban]),
        (f"СНИЛС {snils}", [snils]),
        (f"ИНН {inn}", [inn]),
        (f"паспорт серия и номер {pas}", [pas]),
        (f"SSN {ssn}", [ssn]),
        (f"export OPENAI_API_KEY={gk}", [gk]),
        (f"api_token: {gk2}\nname: demo", [gk2]),
        (f'[server]\nsecret_key = "{hx}"', [hx]),
        (f"Password: {pw}", [pw]),
        (f"- wifi password: {pw2}", [pw2]),
        (f"postgres://app:{pw}@db.example.com:5432/app", [pw]),
        (f"curl -H 'Authorization: Bearer {gk}' https://api.example.com", [gk]),
        (f"https://api.example.com/v1?access_token={gk2}&page=2", [gk2]),
        (pem, [pem]),
        (f"session: {jwt}", [jwt]),
        # prose and table forms (review WS-Scan+Filter)
        (f"Пароль от почты: {pw2}", [pw2]),
        (f"Password for the router: {pw}", [pw]),
        (f"Wi-Fi password - {pw2}", [pw2]),
        (f"Wi-Fi password \u2014 {pw}", [pw]),
        (f"mail: sam@example.com / {pw}", [pw]),
        (f"forum: sam / {pw2}", [pw2]),
        (f"| Site | Login | Password |\n|---|---|---|\n| forum | sam | {pw} |\n", [pw]),
        (f"| Bank | Number |\n|------|------|\n| Example | {card} |\n", [card]),
        (f"**Password:** {pw2}", [pw2]),
        (f"__Token:__ {gk}", [gk]),
        (f"**Password: {pw}**", [pw]),
        # MCP argv with the flag and its value as two items
        (f'{{"args": ["-y", "pkg", "--api-key", "{gk2}"]}}', [gk2]),
        (f'{{"args": [\n  "--password",\n  "{pw}"\n]}}', [pw]),
        (f"args = ['--token', '{gk}']", [gk]),
    ]


LOOKALIKES = [
    "commit 3f2a9c4d1e0b7a6f5c4d3e2b1a0f9e8d7c6b5a4f fixed the bug",
    "id: 123e4567-e89b-12d3-a456-426614174000",
    "Build id of the irrigation timer firmware: v2.1.0.",
    "Version 10.4.12 released on 2026-01-05, see CHANGELOG.md",
    "Call me at +1 415 555 0134 or 8 (800) 555-35-35",
    "card number 4111 1111 1111 1112",  # Luhn fails
    "password: ********",
    "token: <your token here>",
    "api_key = os.environ['EXAMPLE_KEY']",
    "Use the key: Enter, then Tab.",
    "session timeout: 30",
    '"API_ID": "123456"',
    "Open https://docs.example.com/guide?page=2&lang=en",
    "ISBN 978-3-16-148410-0",
    "The order number is 2026-0001-17",
    "passwordless login is enabled for the team",
    "CI cache key from the build log, keep for later: " + "".join(
        _r(99).choice(string.ascii_letters + string.digits) for _ in range(40)),
    "```text\n" + "".join(_r(98).choice("0123456789abcdef") for _ in range(64)) + "\n```",
    "![x](data:image/png;base64," + "QUJD" * 40 + ")",
    "secret santa list: Ann, Bob",
    "SSN format is 000-00-0000 in examples",
    "My password - changed yesterday",
    "Wi-Fi password - changed",
    "Wi-Fi: Starbucks Guest",
    "WLAN: OfficeNet",
    "Status: done / pending",
    "Password for the router: see the sticker on the box",
    "Meeting - discussed the password reset",
    '{"args": ["--db-path", "/data/app.db", "-y", "example-pkg"]}',
    "| Site | Password |\n|---|---|\n| forum | in the manager |\n",
]


def test_exact_values_with_markdown_emphasis():
    """The stored value must be the secret itself, never with the ``**`` of a bold label."""
    pw = P.GENERATORS["password"](_r(40))
    for text in (f"**Password:** {pw}", f"**Password: {pw}**", f"__Password__: {pw}",
                 f"Password: **{pw}**", f"- **Пароль:** {pw}"):
        got = [text[d.offset:d.end] for d in detect("vaults/N/a.md", text)
               if not d.report_only]
        assert got == [pw], (text, got)


def test_corpus_positives_found():
    found, truth = [], []
    for i, (text, values) in enumerate(_corpus()):
        rel = f"corpus/{i}." + ("toml" if text.startswith("args =") else
                                "json" if text.startswith("{") else "md")
        truth += [(rel, v) for v in values]
        found += [(rel, text[d.offset:d.end]) for d in detect(rel, text)
                  if not d.report_only]
    precision, recall = precision_recall(found, truth)
    missed = sorted(set(truth) - set(found))
    assert recall >= RECALL and precision >= PRECISION, (precision, recall, missed)
    assert not missed


@pytest.mark.parametrize("text", LOOKALIKES)
def test_lookalikes_not_confirmed(text):
    hits = [d for d in detect("corpus/neg.md", text) if not d.report_only]
    assert hits == [], [(d.kind, text[d.offset:d.end]) for d in hits]


def test_canvas_and_excalidraw_skip_entropy_but_keep_validators():
    key = P.GENERATORS["github_token"](_r(20))
    noise = "".join(_r(21).choice(string.ascii_letters + string.digits) for _ in range(30))
    canvas = f'{{"nodes":[{{"id":"{noise}","text":"{key}"}}]}}'
    got = detect("vaults/N/Board.canvas", canvas)
    assert [(canvas[d.offset:d.end], d.report_only) for d in got] == [(key, False)]
    draw = f"---\nexcalidraw-plugin: parsed\n---\n```json\n{{\"id\": \"{noise}\"}}\n```"
    assert detect("vaults/N/Sketch.excalidraw.md", draw) == []


def test_offsets_are_characters_and_crlf_safe():
    pw = P.GENERATORS["password"](_r(30))
    text = f"# Заметка\r\nпароль: {pw}\r\nконец\r\n"
    (d,) = [d for d in detect("vaults/N/a.md", text) if not d.report_only]
    assert text[d.offset:d.end] == pw and d.kind == "password"


def test_detections_never_overlap():
    for text, _ in _corpus():
        ds = detect("c.md", text)
        for a, b in itertools.pairwise(ds):
            assert a.end <= b.offset


# --------------------------------------------------------------- labels, short tokens

def _confirmed(text):
    return [(text[d.offset:d.end], d.kind) for d in detect("vaults/N/a.md", text)
            if not d.report_only]


def _pin(seed):
    r = _r(seed)
    while True:
        v = "".join(r.choice(string.digits) for _ in range(4))
        if len(set(v)) >= 2:
            return v


@pytest.mark.parametrize("label", ["Wi-Fi password", "wifi pass", "WLAN password",
                                   "Пароль от вайфая"])
def test_wifi_password_labels(label):
    pw = P.GENERATORS["password"](_r(50))
    assert _confirmed(f"{label}: {pw}") == [(pw, "password")]


@pytest.mark.parametrize("label", ["WiFi", "Wi-Fi", "Home wifi", "WLAN", "Вайфай"])
def test_bare_wifi_labels_are_highlighted_only(label):
    """A bare network label usually holds the network name: shown, never moved unasked."""
    pw = P.GENERATORS["password"](_r(50))
    text = f"{label}: {pw}"
    ds = detect("vaults/N/a.md", text)
    assert [(text[d.offset:d.end], d.report_only) for d in ds] == [(pw, True)]


@pytest.mark.parametrize("text", [
    "Wi-Fi: Starbucks Guest", "WiFi: HomeNetwork5G", "Wi-Fi: HomeNet", "WLAN: OfficeNet",
    "Вайфай: ДомашняяСеть", "wifi: guest", '"wifi": "HomeNet"',
    "| Room | Wi-Fi |\n|---|---|\n| lobby | HotelGuest5 |\n",
])
def test_network_names_are_never_moved(text):
    assert _confirmed(text) == [], text


@pytest.mark.parametrize("label", ["PIN", "SIM PIN", "PIN code", "Card PIN", "Passcode",
                                   "Пин-код", "ПИН"])
def test_pin_and_passcode_labels_take_short_digits(label):
    pin = _pin(51)
    assert _confirmed(f"{label}: {pin}") == [(pin, "password")]


def test_pin_in_config_and_long_passcode():
    pin = _pin(52)
    assert _confirmed(f'"pin_code": "{pin}"') == [(pin, "password")]
    pw = P.GENERATORS["password"](_r(53))
    assert _confirmed(f"iPhone passcode: {pw}") == [(pw, "password")]


@pytest.mark.parametrize("text", [
    "WiFi network: HomeNet", "wifi_ssid: CafeGuest5", "wifi_enabled: true",
    "Pinterest: garden-ideas", "spin: 123456", "PIN: 0000", "PIN: 12",
    "Status - pinned",
])
def test_label_lookalikes(text):
    assert _confirmed(text) == [], text


def test_short_mixed_token_after_a_plain_label_is_highlighted_only():
    r = _r(54)
    tok = (r.choice(string.ascii_uppercase) + "".join(r.choice(string.ascii_lowercase)
           for _ in range(4)) + r.choice(string.digits) + "!" + r.choice(string.digits))
    text = f"gmail: {tok}\n"
    ds = detect("vaults/N/a.md", text)
    assert [(text[d.offset:d.end], d.kind, d.report_only) for d in ds] == \
        [(tok, "high_entropy", True)]


@pytest.mark.parametrize("text", [
    "Status: InProgress", "Flight: SU1234", "Version: v1.2.3-rc1", "Date: 2024-01-05",
    "Meeting: 10:30am", "Room: B12", "Owner: someone@example.test", "Phone: +1-555-0100",
    "Tag: #Q3goal", "Next: call Bob 2x",
])
def test_short_lookalikes_are_not_highlighted(text):
    assert detect("vaults/N/a.md", text) == [], text
