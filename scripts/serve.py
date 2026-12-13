#!/usr/bin/env python3
"""evolve serve: show the latest reports with working Accept / Reject / Later buttons.

Standard-library HTTP server bound to 127.0.0.1 only, with a random per-run token in every URL. It serves the
report folder's HTML read-only and records decisions to ~/.evolve/decisions.jsonl. Nothing is hosted.

  uv run python scripts/serve.py --open           # latest report, random port
  uv run python scripts/serve.py --dry-run        # buttons work, nothing is written
"""

from __future__ import annotations

import argparse
import json
import secrets
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import decisions as dec
from evolve_config import evolve_home

MAX_BODY = 10_000


def make_handler(report_dir: Path, token: str, home: Path, dry_run: bool):
    pages = {p.name for p in report_dir.glob("*.html")}  # only what the report wrote; no paths from the request

    class Handler(BaseHTTPRequestHandler):
        server_version = "evolve"
        sys_version = ""

        def log_message(self, fmt, *a):  # keep the token out of terminal logs
            sys.stderr.write(f"{self.command} {self.path.replace(token, '…')} {a[1] if len(a) > 1 else ''}\n")

        def _host_ok(self) -> bool:
            port = self.server.server_address[1]
            return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: dict) -> None:
            self._send(code, json.dumps(obj).encode(), "application/json")

        def _route(self) -> str | None:
            prefix = f"/{token}/"
            if not self._host_ok() or not self.path.startswith(prefix):
                return None
            return self.path[len(prefix) :].split("?", 1)[0]

        def do_GET(self):  # noqa: N802
            name = self._route()
            if name is None:
                return self._send(404, b"not found", "text/plain")
            name = name or "index.html"
            if name not in pages:
                return self._send(404, b"not found", "text/plain")
            self._send(200, (report_dir / name).read_bytes(), "text/html; charset=utf-8")

        def do_POST(self):  # noqa: N802
            if self._route() != "decide":
                return self._send(404, b"not found", "text/plain")
            port = self.server.server_address[1]
            origin = self.headers.get("Origin")
            if origin and origin not in (f"http://127.0.0.1:{port}", f"http://localhost:{port}"):
                return self._json(403, {"error": "bad origin"})
            if "application/json" not in (self.headers.get("Content-Type") or ""):
                return self._json(415, {"error": "send JSON"})
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > MAX_BODY:
                return self._json(413, {"error": "body too large"})
            try:
                body = json.loads(self.rfile.read(n))
                row = dec.record(
                    home,
                    str(body["item_id"]),
                    str(body["decision"]),
                    str(body.get("note") or ""),
                    source="serve",
                    account=str(body["account"]),
                    dry_run=dry_run,
                    date=report_dir.name,
                )
            except (ValueError, KeyError, TypeError) as e:
                return self._json(400, {"error": str(e)})
            except LookupError as e:
                return self._json(404, {"error": str(e)})
            except PermissionError as e:
                return self._json(403, {"error": str(e)})
            self._json(200, {"ok": True, "decision": row["decision"], "item_id": row["item_id"], "dry_run": dry_run})

    return Handler


def make_server(report_dir: Path, home: Path, port: int = 0, dry_run: bool = False) -> tuple[ThreadingHTTPServer, str]:
    token = secrets.token_urlsafe(18)
    srv = ThreadingHTTPServer(("127.0.0.1", port), make_handler(report_dir, token, home, dry_run))
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/{token}/"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", help="report folder (default: newest)")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--open", action="store_true", help="open the index in the browser")
    ap.add_argument("--dry-run", action="store_true", help="accept clicks but write nothing")
    args = ap.parse_args(argv)
    home = evolve_home()
    dirs = [home / "reports" / args.date] if args.date else dec.report_dirs(home)
    if not dirs or not dirs[0].is_dir():
        print("No report to serve. Run report.py first.", file=sys.stderr)
        return 1
    srv, url = make_server(dirs[0], home, args.port, args.dry_run)
    print(f"Serving {dirs[0]} at {url}  (127.0.0.1 only{', dry run' if args.dry_run else ''}; Ctrl-C to stop)", flush=True)
    if args.open:
        subprocess.run(["open", url], check=False)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
