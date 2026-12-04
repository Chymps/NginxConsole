"""A stand-in for the acme-dns service, behaving like the real one in the way that matters.

The real service hands out a *new account per call*: a fresh uuid fulldomain, and its own
credentials. That is exactly why a registration cannot be made per host — two calls give two
targets, and DNS can hold only one. A stub that derived a stable value from the name would hide the
bug the two-host setup exists to catch, so this one is random per call and records every call.
"""
from __future__ import annotations

import json
import os
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

LOG = os.environ.get("ACME_LOG", "/shared/acme-calls.jsonl")


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - http.server's spelling
        subdomain = uuid.uuid4().hex[:12]
        payload = {
            "username": uuid.uuid4().hex,
            "password": uuid.uuid4().hex,
            "fulldomain": "%s.auth.acme-dns.io" % subdomain,
            "subdomain": subdomain,
        }
        try:
            with open(LOG, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload) + "\n")
        except OSError:
            pass
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:
        print("acme-dns: " + fmt % args, flush=True)


if __name__ == "__main__":
    os.makedirs("/shared", exist_ok=True)
    HTTPServer(("0.0.0.0", 8053), Handler).serve_forever()
