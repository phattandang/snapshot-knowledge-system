"""Security and behaviour tests for the local console server (app/server.py).

Starts the server on a free port with the harness's small self-test snapshots, then checks the API and the
defences: Host allow-list (DNS rebinding), same-origin POST, content type, body size, method and path
handling, security headers, and that a rejected POST can never smuggle a second request on the same
connection.

    python tests/app_test.py
"""
import http.client
import json
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
import server as console_server  # noqa: E402

failures = []


def check(name, ok, detail=""):
    print(f"  [{'ok' if ok else 'FAIL'}] {name}{'' if ok else '  -> ' + str(detail)}")
    if not ok:
        failures.append(name)


def request(port, method, path, body=None, headers=None, host=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    hdrs = {"Host": host or f"127.0.0.1:{port}", **(headers or {})}
    conn.request(method, path, body=body, headers=hdrs)
    res = conn.getresponse()
    data = res.read()
    out = (res.status, dict(res.getheaders()), data)
    conn.close()
    return out


def post_json(port, payload, headers=None):
    return request(port, "POST", "/api/answer", json.dumps(payload).encode(),
                   {"Content-Type": "application/json", **(headers or {})})


def main() -> None:
    console = console_server.Console(ROOT / "solution", ROOT / "harness" / "selftest" / "snapshots")
    console.load()
    assert console.state == "ready", console.error
    srv = console_server.make_server(console, "127.0.0.1", 0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.2)
    print(f"console on 127.0.0.1:{port}")

    # ---------------------------------------------------------------- behaviour
    st, h, b = request(port, "GET", "/api/status")
    check("status is ready", st == 200 and json.loads(b)["state"] == "ready", b[:200])
    st, h, b = post_json(port, {"question": "What is the 6-month certificate APY?", "as_of": None})
    data = json.loads(b) if st == 200 else {}
    check("answer returns the current value", st == 200 and "3.50%" in data.get("answer", {}).get("text", ""), b[:300])
    check("answer reports the snapshot used", (data.get("snapshot") or {}).get("id") == "02_2026-03-01_update", data.get("snapshot"))
    st, h, b = post_json(port, {"question": "What is the 6-month certificate APY?", "as_of": "2026-01-31"})
    check("as_of selects the older snapshot", st == 200 and "2.95%" in json.loads(b)["answer"]["text"], b[:300])
    st, h, b = request(port, "GET", "/api/conflicts")
    check("conflicts listed", st == 200 and len(json.loads(b)["conflicts"]) >= 1, b[:200])
    st, h, b = request(port, "GET", "/")
    check("index served", st == 200 and b"Snapshot KB" in b and h.get("Content-Type", "").startswith("text/html"))

    # ---------------------------------------------------------------- headers
    csp = h.get("Content-Security-Policy", "")
    check("CSP forbids inline script and third parties", "script-src 'self'" in csp and "default-src 'none'" in csp, csp)
    check("nosniff", h.get("X-Content-Type-Options") == "nosniff")
    check("framing denied", h.get("X-Frame-Options") == "DENY" and "frame-ancestors 'none'" in csp)
    check("no referrer", h.get("Referrer-Policy") == "no-referrer")
    check("server banner hides Python version", "Python" not in h.get("Server", ""), h.get("Server"))
    st, h, _ = request(port, "GET", "/api/status")
    check("API responses not cached", h.get("Cache-Control") == "no-store")

    # ---------------------------------------------------------------- defences
    st, _, _ = request(port, "GET", "/api/status", host="evil.example:80")
    check("foreign Host refused (DNS rebinding)", st == 421, st)
    st, _, _ = post_json(port, {"question": "x"}, {"Origin": "https://evil.example"})
    check("cross-origin POST refused", st == 403, st)
    st, _, _ = post_json(port, {"question": "x"}, {"Sec-Fetch-Site": "cross-site"})
    check("cross-site fetch metadata refused", st == 403, st)
    st, _, _ = request(port, "POST", "/api/answer", b'{"question":"x"}', {"Content-Type": "text/plain"})
    check("non-JSON content type refused", st == 415, st)
    st, _, _ = request(port, "POST", "/api/answer", b"a" * 20000, {"Content-Type": "application/json"})
    check("oversized body refused", st == 413, st)
    st, _, _ = request(port, "POST", "/api/answer", b"{not json", {"Content-Type": "application/json"})
    check("malformed JSON refused", st == 400, st)
    st, _, _ = post_json(port, {"question": "x", "as_of": "2026-01-01'; DROP"})
    check("bad as_of refused", st == 400, st)
    st, _, _ = post_json(port, {"question": "a" * 2001})
    check("overlong question refused", st == 400, st)
    st, _, _ = post_json(port, {"question": ["not", "a", "string"]})
    check("non-string question refused", st == 400, st)
    for path in ("/../solution/solution.py", "/%2e%2e/NOTES.md", "/server.py", "/static/app.js", "/.git/config"):
        st, _, _ = request(port, "GET", path)
        check(f"no file outside the asset list: {path}", st == 404, st)
    for method in ("PUT", "DELETE", "PATCH", "OPTIONS", "TRACE"):
        st, _, _ = request(port, method, "/api/answer")
        check(f"{method} refused", st == 405, st)

    # ---------------------------------------------------------------- request desync
    # A POST refused before its body is read must close the connection, so a second request hidden in that
    # body is never parsed. If it were, two responses would come back.
    smuggled = (f"GET /api/status HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n").encode()
    first = (f"POST /api/answer HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nOrigin: https://evil.example\r\n"
             f"Content-Type: application/json\r\nContent-Length: {len(smuggled)}\r\n\r\n").encode()
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(first + smuggled)
        chunks = []
        try:
            while True:
                part = sock.recv(65536)
                if not part:
                    break
                chunks.append(part)
        except socket.timeout:
            pass
    reply = b"".join(chunks)
    check("rejected POST closes the connection; smuggled request not executed",
          reply.count(b"HTTP/1.1 ") == 1 and b"403" in reply.split(b"\r\n", 1)[0], reply[:200])

    srv.shutdown()
    srv.server_close()
    print("ALL APP CHECKS PASSED" if not failures else f"{len(failures)} FAILED: {failures}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
