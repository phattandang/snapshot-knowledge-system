#!/usr/bin/env python3
"""
Snapshot KB console: a local web UI for the knowledge system in solution/.

    python app/server.py                       # then open http://127.0.0.1:8765
    python app/server.py --port 9000 --snapshots path/to/snapshots

Standard library only. It loads the snapshots exactly the way harness/run_eval.py does (unpacking
snapshots_zip/ on first run), ingests them into solution/'s build() in a background thread, and serves:

    GET  /                  the console (static files are read once at start-up and served from memory)
    GET  /api/status        loading progress and per-snapshot statistics
    POST /api/answer        {"question": str, "as_of": "YYYY-MM-DD" | null} -> the contract's Answer, as JSON
    GET  /api/conflicts     the contract's conflicts(), as JSON

Security model: this is a single-user tool for your own machine.
  * It binds to 127.0.0.1 by default and only answers requests whose Host header names that address
    (stops DNS-rebinding pages from talking to it).
  * POST must be same-origin JSON: a foreign Origin / Sec-Fetch-Site is refused, and a JSON content type
    is required, so another website cannot submit to it.
  * Bodies are capped at 16 KiB, sockets time out, and errors never echo tracebacks.
  * Every response carries a strict Content-Security-Policy (no inline script, no third-party anything),
    nosniff, no-referrer, frame denial and cross-origin isolation headers.
  * Only a fixed list of in-memory assets is served, so no request can reach the file system.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
import threading
import time
import traceback
from dataclasses import asdict, is_dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
STATIC = HERE / "static"

MAX_BODY = 16 * 1024
MAX_QUESTION = 2000
SOCKET_TIMEOUT_S = 15
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# path -> (file name, content type); nothing outside this table is ever served
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/favicon.svg": ("favicon.svg", "image/svg+xml"),
}

SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
                                "connect-src 'self'; font-src 'self'; base-uri 'none'; form-action 'none'; "
                                "frame-ancestors 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
}


# =========================================================================== loading

def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Console:
    """Holds the knowledge system and its loading state. Answers are serialised by one lock."""

    def __init__(self, submission: Path, snapshots: Path):
        self.submission = submission
        self.snapshots_dir = snapshots
        self.lock = threading.Lock()
        self.ks = None
        self.state = "loading"
        self.loaded = 0
        self.total = 0
        self.current = ""
        self.error: Optional[str] = None
        self.snapshot_info: list[dict] = []
        self.ingest_seconds: Optional[float] = None
        self._conflicts_cache: Optional[list] = None

    # ----------------------------------------------------------------- start-up
    def load(self) -> None:
        try:
            sys.path.insert(0, str(ROOT / "harness"))
            run_eval = _load_module("run_eval", ROOT / "harness" / "run_eval.py")   # same loader as the scorer
            snaps = run_eval.load_snapshots(self.snapshots_dir)
            if not snaps:
                raise RuntimeError(f"no snapshots found in {self.snapshots_dir}")
            sys.path.insert(0, str(self.submission))
            ks = _load_module("solution", self.submission / "solution.py").build()
            self.total = len(snaps)
            t0 = time.time()
            for s in snaps:
                self.current = s.snapshot_id
                ks.ingest(s)
                self.loaded += 1
            self.ingest_seconds = round(time.time() - t0, 1)
            self.ks = ks
            self.snapshot_info = self._describe(ks, snaps)
            self.current = ""
            self.state = "ready"
        except Exception as e:  # report, keep serving the UI so the user sees what went wrong
            traceback.print_exc()
            self.error = f"{type(e).__name__}: {e}"
            self.state = "error"

    @staticmethod
    def _describe(ks, snaps) -> list[dict]:
        kbs = {k.id: k for k in getattr(getattr(ks, "engine", None), "kbs", [])}
        out = []
        for s in snaps:
            k = kbs.get(s.snapshot_id)
            out.append({
                "id": s.snapshot_id,
                "date": s.taken_on,
                "pages": len(s.pages),
                "carried": len(k.carried) if k is not None else None,
                "rate_rows": len(k.book.rows) if k is not None else None,
                "passages": len(k.index.passages) if k is not None else None,
            })
        return out

    # ----------------------------------------------------------------- API
    def status(self) -> dict:
        return {"state": self.state, "loaded": self.loaded, "total": self.total, "current": self.current,
                "error": self.error, "ingest_seconds": self.ingest_seconds, "snapshots": self.snapshot_info}

    def answer(self, question: str, as_of: Optional[str]) -> dict:
        with self.lock:
            t = time.perf_counter()
            ans = self.ks.answer(question, as_of)
            ms = (time.perf_counter() - t) * 1000
            route, snap_id = "", None
            engine = getattr(self.ks, "engine", None)
            if engine is not None:        # which handler answered and from which snapshot: cached, costs nothing
                try:
                    draft = engine.answer(question[:MAX_QUESTION], as_of)
                    route, snap_id = draft.tag.split(" ")[0], draft.snapshot_id
                except Exception:
                    route, snap_id = "", None
        body = _plain(ans)
        if snap_id is None and body.get("sources"):
            snap_id = body["sources"][0].get("snapshot_id")
        snap = next((s for s in self.snapshot_info if s["id"] == snap_id), None)
        return {"answer": body, "latency_ms": round(ms, 1), "route": route, "snapshot": snap}

    def conflicts(self) -> list:
        with self.lock:
            if self._conflicts_cache is None:
                self._conflicts_cache = [_plain(c) for c in self.ks.conflicts()]
            return self._conflicts_cache


def _plain(obj):
    """Contract dataclasses (or look-alikes) -> plain JSON-safe values."""
    if is_dataclass(obj) and not isinstance(obj, type):
        return {k: _plain(v) for k, v in asdict(obj).items()}
    if isinstance(obj, dict):
        return {str(k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    if obj is None or isinstance(obj, (str, int, float, bool)):
        return obj
    if hasattr(obj, "__dict__"):
        return {k: _plain(v) for k, v in vars(obj).items() if not k.startswith("_")}
    return str(obj)


# =========================================================================== HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "snapshot-kb"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = SOCKET_TIMEOUT_S

    console: Console          # set on the class by make_server()
    assets: dict
    allowed_hosts: frozenset

    # ----------------------------------------------------------------- plumbing
    def log_message(self, _format, *args):  # one terse line per request; never bodies or query text
        sys.stderr.write(f"{self.log_date_time_string()} {self.command} {urlsplit(self.path).path} {args[1] if len(args) > 1 else ''}\n")

    def _send(self, status: int, body: bytes, ctype: str, extra: Optional[dict] = None) -> None:
        if self.command == "POST" and not getattr(self, "_body_read", False):
            # answering before the request body was read: whatever is left on the socket must never be parsed
            # as the next request (request desync / smuggling), so this connection ends here
            self.close_connection = True
            extra = {**(extra or {}), "Connection": "close"}
        self.send_response(status)
        for k, v in SECURITY_HEADERS.items():
            self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json; charset=utf-8", {"Cache-Control": "no-store"})

    def _error(self, status: HTTPStatus, message: str) -> None:
        self._json(status, {"error": message})

    def _host_ok(self) -> bool:
        return (self.headers.get("Host") or "").lower() in self.allowed_hosts

    def _same_origin_post(self) -> bool:
        site = self.headers.get("Sec-Fetch-Site")
        if site is not None and site not in ("same-origin", "none"):
            return False
        origin = self.headers.get("Origin")
        if origin is not None:
            parts = urlsplit(origin)
            if parts.scheme != "http" or (parts.netloc or "").lower() not in self.allowed_hosts:
                return False
        return True

    # ----------------------------------------------------------------- verbs
    def do_GET(self) -> None:
        if not self._host_ok():
            return self._error(HTTPStatus.MISDIRECTED_REQUEST, "unknown host")
        path = urlsplit(self.path).path
        if path in self.assets:
            body, ctype = self.assets[path]
            cache = "no-cache" if path in ("/", "/index.html") else "public, max-age=300"
            return self._send(HTTPStatus.OK, body, ctype, {"Cache-Control": cache})
        if path == "/api/status":
            return self._json(HTTPStatus.OK, self.console.status())
        if path == "/api/conflicts":
            if self.console.state != "ready":
                return self._error(HTTPStatus.SERVICE_UNAVAILABLE, "still loading snapshots")
            try:
                return self._json(HTTPStatus.OK, {"conflicts": self.console.conflicts()})
            except Exception:
                traceback.print_exc()
                return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "could not list conflicts")
        if path == "/api/answer":
            return self._error(HTTPStatus.METHOD_NOT_ALLOWED, "use POST")
        return self._error(HTTPStatus.NOT_FOUND, "not found")

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802 (http.server naming)
        self._body_read = False
        if not self._host_ok():
            return self._error(HTTPStatus.MISDIRECTED_REQUEST, "unknown host")
        if urlsplit(self.path).path != "/api/answer":
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        if not self._same_origin_post():
            return self._error(HTTPStatus.FORBIDDEN, "cross-origin request refused")
        if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
            return self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "send application/json")
        if self.headers.get("Transfer-Encoding"):
            return self._error(HTTPStatus.LENGTH_REQUIRED, "Content-Length required")
        try:
            length = int(self.headers.get("Content-Length") or "-1")
        except ValueError:
            length = -1
        if length < 0:
            return self._error(HTTPStatus.LENGTH_REQUIRED, "Content-Length required")
        if length > MAX_BODY:
            self.close_connection = True
            return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request too large")
        try:
            raw = self.rfile.read(length)
            self._body_read = True
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._error(HTTPStatus.BAD_REQUEST, "invalid JSON")
        if not isinstance(data, dict):
            return self._error(HTTPStatus.BAD_REQUEST, "expected a JSON object")
        question, as_of = data.get("question"), data.get("as_of")
        if not isinstance(question, str) or not question.strip():
            return self._error(HTTPStatus.BAD_REQUEST, "question must be a non-empty string")
        if len(question) > MAX_QUESTION:
            return self._error(HTTPStatus.BAD_REQUEST, f"question longer than {MAX_QUESTION} characters")
        if as_of is not None and (not isinstance(as_of, str) or not DATE_RE.match(as_of)):
            return self._error(HTTPStatus.BAD_REQUEST, "as_of must be YYYY-MM-DD or null")
        if self.console.state != "ready":
            return self._error(HTTPStatus.SERVICE_UNAVAILABLE, "still loading snapshots")
        try:
            return self._json(HTTPStatus.OK, self.console.answer(question.strip(), as_of))
        except Exception:
            traceback.print_exc()
            return self._error(HTTPStatus.INTERNAL_SERVER_ERROR, "could not answer")

    def _refuse_method(self) -> None:
        self._error(HTTPStatus.METHOD_NOT_ALLOWED, "method not allowed")

    do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = do_CONNECT = _refuse_method


def load_assets(static_dir: Path = STATIC) -> dict:
    out = {}
    for path, (name, ctype) in ASSETS.items():
        out[path] = ((static_dir / name).read_bytes(), ctype)
    return out


def make_server(console: Console, host: str = "127.0.0.1", port: int = 8765,
                allow_hosts: tuple = ()) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {
        "console": console, "assets": load_assets(), "allowed_hosts": frozenset()})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    bound = server.server_address[1]           # the real port (port=0 lets the OS choose one)
    hosts = {f"{h}:{bound}" for h in ("127.0.0.1", "localhost", "[::1]")}
    hosts |= {f"{h}:{bound}".lower() for h in allow_hosts if h}
    handler.allowed_hosts = frozenset(hosts)
    return server


def main(argv: Optional[list] = None) -> None:
    ap = argparse.ArgumentParser(description="Local web console for the snapshot knowledge system.")
    ap.add_argument("--host", default="127.0.0.1", help="interface to bind (default 127.0.0.1: this machine only)")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--snapshots", type=Path, default=ROOT / "snapshots")
    ap.add_argument("--submission", type=Path, default=ROOT / "solution")
    ap.add_argument("--allow-host", action="append", default=[], metavar="NAME",
                    help="extra Host name the console answers to, e.g. this machine's LAN name (repeatable)")
    args = ap.parse_args(argv)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"warning: binding to {args.host} exposes the console to other machines; it has no login. "
              "Requests are still refused unless their Host header is listed with --allow-host.", file=sys.stderr)
    console = Console(args.submission.resolve(), args.snapshots.resolve())
    threading.Thread(target=console.load, name="ingest", daemon=True).start()
    server = make_server(console, args.host, args.port, tuple(args.allow_host))
    shown = "127.0.0.1" if args.host in ("127.0.0.1", "0.0.0.0", "::") else args.host  # noqa: S104  # nosec B104 (display only, not a bind)
    print(f"Snapshot KB console: http://{shown}:{args.port}"
          "  (loading snapshots in the background; Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
