"""Secret detection by name and by value (ARCH §4.14, ADR 0020 #14).

Used by ``infer`` and ``serverjson``: anything detected becomes a secret slot and its value
never reaches config, args, URLs or the stored draft.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

SECRET_NAME = re.compile(r"(?i)(token|secret|key|password|passwd|pass|auth|cookie|session|dsn"
                         r"|credential|bearer|private|api_?hash)")
# Names that match SECRET_NAME but are ordinary settings.
_NOT_SECRET_NAME = re.compile(r"(?i)^(keyword|keywords|key_?id|keyspace|monkey|authors?|"
                              r"auth_?(url|type|mode|method|provider|server|host|domain)|"
                              r"credentials?_?(storage|type|mode|source|provider)|"
                              r"session_?(name|dir|path|timeout|ttl)|token_?(url|type|endpoint))$")

_PREFIXES = re.compile(
    r"^(?:sk-ant-|sk-proj-|sk-|sk_live_|sk_test_|rk_live_|rk_test_|ghp_|gho_|ghu_|ghs_|ghr_|"
    r"github_pat_|glpat-|xox[abprs]-|AKIA|ASIA|AIza|ya29\.|hf_|npm_|pypi-|shpat_|SG\.|"
    r"dop_v1_|smcp_)[A-Za-z0-9_\-.]{8,}$")
_JWT = re.compile(r"^eyJ[A-Za-z0-9_\-]{8,}\.eyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}$")
_BEARER = re.compile(r"(?i)^(bearer|basic|token)\s+(\S{8,})$")
_USERINFO = re.compile(r"^[a-z][a-z0-9+.\-]*://[^/\s@]*:[^/\s@]+@", re.I)
_TOKENISH = re.compile(r"^[A-Za-z0-9_\-+/=.~]{20,}$")
_PEM = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")
# ``Authorization: Bearer x`` passed as one argument (the mcp-remote ``--header`` pattern).
_HEADER_LINE = re.compile(r"^([A-Za-z][\w-]{0,127})\s*:\s+(\S.*)$")
# libpq keyword DSN: ``host=h user=u password=x``.
_KW_PASSWORD = re.compile(r"(?i)(?:^|\s)password\s*=\s*\S+")
_URLISH = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.I)
_TEMPLATE = re.compile(r"^\{(?:secret|config)\.[a-zA-Z_][a-zA-Z0-9_]*\}$")
MIN_ENTROPY_LEN = 20
MIN_ENTROPY_BITS = 3.5


def entropy(s: str) -> float:
    """Shannon entropy in bits per character."""
    if not s:
        return 0.0
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values())


def secret_name(name: str) -> bool:
    return bool(SECRET_NAME.search(name)) and not _NOT_SECRET_NAME.match(name)


def _looks_random(v: str) -> bool:
    if len(v) < MIN_ENTROPY_LEN or not _TOKENISH.match(v):
        return False
    if v.startswith(("http", "/", "./", "~")) or (v.count(".") >= 2 and not v.startswith("ey")):
        return False  # paths, URLs, host names, versions
    classes = sum(bool(re.search(p, v)) for p in (r"[a-z]", r"[A-Z]", r"[0-9]"))
    return classes >= 2 and entropy(v) >= MIN_ENTROPY_BITS


def _trim_sentence_end(url: str) -> str:
    """``http://host:8765.`` at the end of a sentence: drop the punctuation when what is
    left parses, so the port is not read as malformed (ADR 0067 #3)."""
    t = url.rstrip(".,;:!?)")
    if t == url:
        return url
    try:
        _ = urlsplit(t).port
    except ValueError:
        return url
    return t


def secret_value_reason(value: str) -> str | None:
    """Why ``value`` looks like a secret, or ``None``."""
    v = value.strip()
    if not v:
        return None
    if _PEM.search(v):
        return "private key"
    if _USERINFO.match(v):
        return "password in URL"
    if _BEARER.match(v):
        return "authorization value"
    hl = _HEADER_LINE.match(v)
    if hl and (secret_name(hl.group(1)) or _BEARER.match(hl.group(2))
               or secret_value_reason(hl.group(2))):
        return "authorization header"
    if _KW_PASSWORD.search(v):
        return "password in connection string"
    if _URLISH.match(v) and " " not in v:
        _, found, dropped = _split(_trim_sentence_end(v))
        if found or dropped:
            return "credential in URL"
    if _JWT.match(v):
        return "JSON web token"
    if _PREFIXES.match(v):
        return "known token prefix"
    if _looks_random(v):
        return "high-entropy string"
    return None


def is_secret(name: str | None, value: str | None) -> bool:
    return (name is not None and secret_name(name)) or (
        value is not None and secret_value_reason(value) is not None)


def header_line(value: str) -> tuple[str, str, str] | None:
    """``Name: [Scheme ]value`` -> (name, scheme prefix incl. space or "", value)."""
    m = _HEADER_LINE.match(value.strip())
    if not m:
        return None
    rest = m.group(2)
    b = re.match(r"(?i)^(bearer|basic|token)\s+", rest)
    return (m.group(1), rest[: b.end()], rest[b.end():]) if b else (m.group(1), "", rest)


def split_url(url: str) -> tuple[str, dict[str, str]]:
    """Remove credentials from a URL.

    Returns the URL with any userinfo (user name or password: both can be the token),
    secret-looking query values and path segments replaced by ``{secret.<name>}``
    templates, plus ``{name: value}`` of what was removed. A fragment that looks secret is
    dropped (it is never sent to the server, so nothing needs to be kept).
    """
    clean, found, _ = _split(url)
    return clean, found


def _split(url: str) -> tuple[str, dict[str, str], bool]:
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises on a malformed port
    except ValueError:
        return url, {"url": url}, False  # unparseable: the whole value is the secret
    found: dict[str, str] = {}
    netloc = parts.netloc
    if "@" in netloc:
        userinfo, host = netloc.rsplit("@", 1)
        if not _TEMPLATE.match(userinfo):
            found["url_userinfo"] = unquote(userinfo)
            netloc = f"{{secret.url_userinfo}}@{host}"
    query = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        if _TEMPLATE.match(v):
            query.append((k, v))
        elif is_secret(k, v):
            name = re.sub(r"[^a-z0-9]+", "_", k.lower()).strip("_") or "query_secret"
            if not name[0].isalpha():
                name = "q_" + name
            found[name] = v
            query.append((k, f"{{secret.{name}}}"))
        else:
            query.append((k, v))
    q = urlencode(query, safe="{}.")
    segs = parts.path.split("/")
    for i, seg in enumerate(segs):  # keys embedded in the path (".../s/<key>/mcp")
        if seg and not _TEMPLATE.match(seg) and secret_value_reason(seg) is not None:
            name = "url_path_secret" if "url_path_secret" not in found else f"url_path_secret_{i}"
            found[name] = seg
            segs[i] = f"{{secret.{name}}}"
    path = "/".join(segs)
    frag = parts.fragment
    dropped = bool(frag) and (secret_value_reason(frag) is not None or any(
        is_secret(k, v) for k, v in parse_qsl(frag, keep_blank_values=True)))
    if dropped:
        frag = ""
    return urlunsplit((parts.scheme, netloc, path, q, frag)), found, dropped
