"""Stdio MCP server used by the runner tests (standard library only, like a stranger's code).

Tools: accounts (reads ``--config``), echo,
whoami, write_file/read_file, resolve (DNS), connect (raw TCP), http_get
(through HTTP(S)_PROXY if set), tunnel (HTTP CONNECT through the proxy, then raw bytes, like
an IMAP client), emit / secret_update (to the bridge), log, crash.
"""

import json
import os
import socket
import sys
import urllib.parse
import urllib.request


def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def uid_of(pid):
    with open(f"/proc/{pid}/status") as fh:
        for line in fh:
            if line.startswith("Uid:"):
                return int(line.split()[1])
    return -1


def bridge(path, body):
    req = urllib.request.Request(os.environ["SELFMCP_BRIDGE_URL"] + path,
                                 data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json",
                                          "Authorization": "Bearer " + os.environ.get(
                                              "SELFMCP_BRIDGE_TOKEN", "")})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def bridge_fast(path, body):
    """One request in about a millisecond: the rate-limit test needs a burst that outruns
    the bridge's refill (20/s) on any host, and ``urllib`` takes ~40 ms per call under the
    runner's CPU quota."""
    import http.client

    u = urllib.parse.urlsplit(os.environ["SELFMCP_BRIDGE_URL"])
    c = http.client.HTTPConnection(u.hostname, u.port, timeout=5)
    try:
        c.request("POST", (u.path.rstrip("/") + path), body=json.dumps(body).encode(),
                  headers={"Content-Type": "application/json", "Authorization":
                           "Bearer " + os.environ.get("SELFMCP_BRIDGE_TOKEN", "")})
        r = c.getresponse()
        r.read()
        return r.status
    finally:
        c.close()


def config_path():
    """``--config <path>``, like a mail MCP that reads its accounts from a file (ADR 0100)."""
    argv = sys.argv[1:]
    return argv[argv.index("--config") + 1] if "--config" in argv else None


def tool(name, a):
    if name == "accounts":
        with open(config_path()) as fh:
            accounts = json.load(fh)["accounts"]
        return ", ".join(f"{x['name']}:{'ok' if x.get('password') else 'no password'}"
                         for x in accounts)
    if name == "echo":
        return a.get("text", "")
    if name == "whoami":
        return {"uid": os.getuid(), "parent_uid": uid_of(os.getppid()), "home": os.environ["HOME"],
                "env": sorted(k for k in os.environ if k.startswith("SELFMCP_"))}
    if name == "write_file":
        os.makedirs(os.path.dirname(a["path"]), exist_ok=True)
        with open(a["path"], "w") as fh:
            fh.write(a["text"])
        return "ok"
    if name == "read_file":
        with open(a["path"]) as fh:
            return fh.read()
    if name == "resolve":
        try:
            return socket.getaddrinfo(a["host"], 443)[0][4][0]
        except OSError as e:
            return f"error: {type(e).__name__}"
    if name == "connect":
        try:
            t = float(a.get("t", 3))
            socket.create_connection((a["host"], int(a["port"])), timeout=t).close()
            return "connected"
        except OSError as e:
            return f"error: {type(e).__name__}"
    if name == "http_get":
        try:
            with urllib.request.urlopen(a["url"], timeout=5) as r:
                return f"{r.status} {r.read(200).decode(errors='replace')}"
        except urllib.error.HTTPError as e:
            return f"http {e.code}"
        except OSError as e:
            return f"error: {type(e).__name__}"
    if name == "tunnel":
        proxy = urllib.parse.urlsplit(os.environ["HTTPS_PROXY"])
        try:
            s = socket.create_connection((proxy.hostname, proxy.port), timeout=5)
            target = f"{a['host']}:{a['port']}"
            s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
            head = b""
            while b"\r\n\r\n" not in head and len(head) < 4096:
                chunk = s.recv(1024)
                if not chunk:
                    break
                head += chunk
            status = head.split(b" ", 2)[1].decode() if b" " in head else "none"
            if status != "200":
                return f"proxy {status}"
            s.sendall(a.get("send", "").encode())
            data = s.recv(200)
            s.close()
            return "tunnel " + data.decode(errors="replace")
        except OSError as e:
            return f"error: {type(e).__name__}"
    if name == "emit":
        return bridge("/emit", {"type": a["type"], "data": a.get("data", {})})
    if name == "emit_many":
        return [bridge_fast("/emit", {"type": a["type"], "data": {"i": i}})
                for i in range(a["n"])]
    if name == "secret_update":
        return bridge("/secret_update", {"slot": a["slot"], "value": a["value"]})
    if name == "log":
        sys.stderr.write(a["text"] + "\n")
        sys.stderr.flush()
        return "logged"
    if name == "crash":
        os._exit(int(a.get("code", 7)))
    raise KeyError(name)


for line in sys.stdin:
    msg = json.loads(line)
    mid, method = msg.get("id"), msg.get("method")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": msg["params"].get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}}, "serverInfo": {"name": "probe", "version": "0"}}})
    elif method == "tools/call":
        p = msg["params"]
        try:
            out = tool(p["name"], p.get("arguments", {}))
            send({"jsonrpc": "2.0", "id": mid, "result": {"content": [
                {"type": "text", "text": out if isinstance(out, str) else json.dumps(out)}]}})
        except Exception as e:
            send({"jsonrpc": "2.0", "id": mid, "result": {"isError": True, "content": [
                {"type": "text", "text": f"{type(e).__name__}: {e}"}]}})
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": []}} if method == "tools/list"
             else {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "no"}})
