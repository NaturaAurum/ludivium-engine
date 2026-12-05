#!/usr/bin/env python3
"""Minimal standalone web relay server (experiment-only, Q3).

Provides a `/__dev/*` endpoint family; standalone, not integrated into any dev server.

Endpoints:
  GET  /__dev/status               - relay state & connected page metadata
  POST /__dev/automation/poll      - browser page long-polls for next command
  POST /__dev/automation/reply     - browser page posts command response
  POST /__dev/automation/command   - agent/CLI submits one JSON command envelope
  GET  /*                          - static files from published browser wwwroot

Security (Q4 experimental boundary):
  - Strictly binds to 127.0.0.1 only.
  - Session file is created directly with 0o600 permissions (O_CREAT|O_EXCL) and atomically moved;
    stdout only emits non-secret endpoint info (host/port/url/pid).
  - Validates Host header against 127.0.0.1:<port> / localhost:<port>.
  - Requires exact Origin header (never omitted) + X-Ludivium-Page-Token + bound clientId on
    /__dev/automation/poll and /__dev/automation/reply.
  - Requires X-Ludivium-Token (distinct from pageToken) and valid Origin (when present) on
    /__dev/automation/command (unless --no-auth).
"""
import argparse
import collections
import hmac
import http.server
import json
import mimetypes
import os
import re
import secrets
import signal
import sys
import threading
import time
import urllib.parse
from pathlib import Path


CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
TOKEN_RE = re.compile(r"^[0-9a-f]{64}$")


def is_valid_client_id(value) -> bool:
    return isinstance(value, str) and bool(CLIENT_ID_RE.fullmatch(value))


def verify_token_value(provided, expected: str) -> bool:
    if not isinstance(provided, str) or not TOKEN_RE.fullmatch(provided):
        return False
    return hmac.compare_digest(provided.encode("ascii"), expected.encode("ascii"))


class RelayState:
    def __init__(self, wwwroot: Path, token: str, page_token: str, require_auth: bool, poll_timeout_s: float = 15.0):
        self.wwwroot = wwwroot.resolve()
        self.token = token
        self.page_token = page_token
        self.require_auth = require_auth
        self.poll_timeout_s = poll_timeout_s

        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)

        self.pending_queue = collections.deque()  # list of item dicts
        self.in_flight = {}  # req_id -> item dict
        self.active_pollers = 0
        self.bound_client_id = None
        self.last_client_id = None
        self.last_poll_mono = 0.0
        self.last_page_meta = {}
        self.stopping = False
        self.seq = 0

    def bind_or_verify_client(self, client_id: str, allow_bind: bool) -> tuple[bool, str]:
        if not is_valid_client_id(client_id):
            return False, "INVALID_CLIENT_ID"
        with self.lock:
            if self.bound_client_id is None:
                if not allow_bind:
                    return False, "FORBIDDEN_CLIENT"
                self.bound_client_id = client_id
                return True, "OK"
            if self.bound_client_id == client_id:
                return True, "OK"
            return False, "FORBIDDEN_CLIENT"

    def is_page_connected(self) -> bool:
        with self.lock:
            if self.active_pollers > 0:
                return True
            if self.in_flight:
                return True
            # Grace window for immediate next poll after a reply
            return self.last_client_id is not None and (time.monotonic() - self.last_poll_mono) < 1.5

    def status_dict(self) -> dict:
        with self.lock:
            return {
                "connected": self.is_page_connected(),
                "activePollers": self.active_pollers,
                "inFlight": len(self.in_flight),
                "pending": len(self.pending_queue),
                "client": self.last_client_id,
                "pageMeta": self.last_page_meta,
                "auth": self.require_auth,
            }

    def submit_command(self, payload: dict, transport_grace_ms: int = 1200) -> dict:
        submit_mono = time.monotonic()
        req_id = str(payload.get("id") or "")
        cmd_timeout_ms = payload.get("timeoutMs")
        if not isinstance(cmd_timeout_ms, (int, float)) or cmd_timeout_ms <= 0:
            args = payload.get("args")
            if isinstance(args, dict) and isinstance(args.get("timeoutMs"), (int, float)) and args["timeoutMs"] > 0:
                cmd_timeout_ms = args["timeoutMs"]
            else:
                cmd_timeout_ms = 2000

        wait_budget_s = (float(cmd_timeout_ms) + float(transport_grace_ms)) / 1000.0

        with self.cond:
            if not self.is_page_connected():
                return {
                    "v": 1,
                    "id": req_id,
                    "ok": False,
                    "tick": None,
                    "error": {
                        "code": "PAGE_NOT_CONNECTED",
                        "stage": "transport",
                        "tick": None,
                        "message": "no browser page connected to relay",
                    },
                    "meta": {
                        "transport": "web-relay",
                        "host": "relay-server",
                        "elapsedMs": round((time.monotonic() - submit_mono) * 1000.0, 4),
                        "captureAvailable": False,
                        "domMirrorAvailable": False,
                        "pollWaitMs": 0.0,
                    },
                }

            self.seq += 1
            relay_req_id = f"relay-{self.seq}"
            item = {
                "relayReqId": relay_req_id,
                "payload": payload,
                "submitMono": submit_mono,
                "dispatchedMono": None,
                "repliedMono": None,
                "response": None,
                "done": False,
            }
            self.pending_queue.append(item)
            self.cond.notify_all()

            deadline = submit_mono + wait_budget_s
            while not item["done"] and not self.stopping:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cond.wait(timeout=remaining)

            if item["done"] and item["response"] is not None:
                resp = item["response"]
                poll_wait_ms = (
                    round((item["dispatchedMono"] - item["submitMono"]) * 1000.0, 4)
                    if item["dispatchedMono"] is not None
                    else 0.0
                )
                total_ms = round((time.monotonic() - submit_mono) * 1000.0, 4)
                meta = resp.setdefault("meta", {})
                meta["transport"] = "web-relay"
                meta["pollWaitMs"] = poll_wait_ms
                meta["relayTotalMs"] = total_ms
                return resp

            # Clean up pending / in-flight entry
            was_dispatched = item["dispatchedMono"] is not None
            try:
                self.pending_queue.remove(item)
            except ValueError:
                pass
            self.in_flight.pop(relay_req_id, None)

            if was_dispatched:
                return {
                    "v": 1,
                    "id": req_id,
                    "ok": False,
                    "tick": None,
                    "error": {
                        "code": "OUTCOME_UNKNOWN",
                        "stage": "transport",
                        "tick": None,
                        "message": "command was dispatched to browser page but no reply arrived before transport deadline",
                    },
                    "meta": {
                        "transport": "web-relay",
                        "host": "relay-server",
                        "elapsedMs": round((time.monotonic() - submit_mono) * 1000.0, 4),
                        "captureAvailable": False,
                        "domMirrorAvailable": False,
                        "pollWaitMs": round((item["dispatchedMono"] - item["submitMono"]) * 1000.0, 4),
                    },
                }

            return {
                "v": 1,
                "id": req_id,
                "ok": False,
                "tick": None,
                "error": {
                    "code": "PAGE_NOT_CONNECTED",
                    "stage": "transport",
                    "tick": None,
                    "message": "browser page did not pick up queued command before deadline",
                },
                "meta": {
                    "transport": "web-relay",
                    "host": "relay-server",
                    "elapsedMs": round((time.monotonic() - submit_mono) * 1000.0, 4),
                    "captureAvailable": False,
                    "domMirrorAvailable": False,
                    "pollWaitMs": round((time.monotonic() - submit_mono) * 1000.0, 4),
                },
            }

    def poll_command(self, client_id: str, page_meta: dict) -> dict:
        deadline = time.monotonic() + self.poll_timeout_s
        with self.cond:
            self.active_pollers += 1
            self.last_client_id = client_id
            self.last_poll_mono = time.monotonic()
            self.last_page_meta = page_meta
            try:
                while not self.pending_queue and not self.stopping:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return {"action": "none"}
                    self.cond.wait(timeout=remaining)

                if self.stopping or not self.pending_queue:
                    return {"action": "none"}

                item = self.pending_queue.popleft()
                item["dispatchedMono"] = time.monotonic()
                item["clientId"] = client_id
                self.in_flight[item["relayReqId"]] = item
                return {
                    "action": "command",
                    "reqId": item["relayReqId"],
                    "payload": item["payload"],
                }
            finally:
                self.active_pollers -= 1
                self.last_poll_mono = time.monotonic()

    def record_reply(self, client_id: str, relay_req_id: str, response: dict) -> tuple[bool, str]:
        with self.cond:
            ok_client, client_reason = self.bind_or_verify_client(client_id, allow_bind=False)
            if not ok_client:
                return False, client_reason
            self.last_poll_mono = time.monotonic()
            item = self.in_flight.get(relay_req_id)
            if item is None:
                return False, "GONE"
            if item.get("clientId") != client_id:
                return False, "FORBIDDEN_CLIENT"
            self.in_flight.pop(relay_req_id, None)
            item["repliedMono"] = time.monotonic()
            item["response"] = response
            item["done"] = True
            self.cond.notify_all()
            return True, "OK"


def make_handler(relay: RelayState, server_port_ref: list):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, fmt, *args):
            pass

        def allowed_hosts(self):
            port = server_port_ref[0]
            return {f"127.0.0.1:{port}", f"localhost:{port}"}

        def check_host(self) -> bool:
            host = self.headers.get("Host", "")
            return host in self.allowed_hosts()

        def check_origin(self, require_present: bool) -> bool:
            origin = self.headers.get("Origin")
            if origin is None:
                return not require_present
            port = server_port_ref[0]
            return origin in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

        def check_page_auth(self) -> bool:
            if not relay.require_auth:
                return True
            provided = self.headers.get("X-Ludivium-Page-Token", "")
            return verify_token_value(provided, relay.page_token)

        def send_bytes(self, code: int, body: bytes, ctype: str = "text/plain; charset=utf-8", close: bool = False):
            if close:
                self.close_connection = True
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            if close:
                self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def send_json(self, code: int, obj: dict, close: bool = False):
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_bytes(code, data, "application/json; charset=utf-8", close=close or (code >= 400))

        def read_json_body(self, max_bytes: int = 1024 * 1024):
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > max_bytes:
                return None
            raw = self.rfile.read(length)
            return json.loads(raw.decode("utf-8"))

        def do_GET(self):
            if not self.check_host():
                return self.send_json(403, {"ok": False, "error": {"code": "FORBIDDEN_HOST", "stage": "auth"}})

            parsed = urllib.parse.urlsplit(self.path)
            path = urllib.parse.unquote(parsed.path)
            if path == "/__dev/status":
                return self.send_json(200, relay.status_dict())

            rel = "index.html" if path == "/" else path.lstrip("/")
            candidate = (relay.wwwroot / rel).resolve()
            try:
                candidate.relative_to(relay.wwwroot)
            except ValueError:
                return self.send_bytes(403, b"forbidden\n")

            if not candidate.is_file():
                return self.send_bytes(404, b"not found\n")

            data = candidate.read_bytes()
            if candidate.suffix == ".wasm":
                ctype = "application/wasm"
            elif candidate.suffix in (".js", ".mjs"):
                ctype = "text/javascript; charset=utf-8"
            elif candidate.suffix == ".svg":
                ctype = "image/svg+xml"
            elif candidate.suffix == ".wgsl":
                ctype = "text/plain; charset=utf-8"
            else:
                ctype = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
            self.send_bytes(200, data, ctype)

        do_HEAD = do_GET

        def do_POST(self):
            if not self.check_host():
                return self.send_json(403, {"ok": False, "error": {"code": "FORBIDDEN_HOST", "stage": "auth"}})

            path = urllib.parse.urlsplit(self.path).path
            if path == "/__dev/automation/poll":
                if not self.check_origin(require_present=True):
                    return self.send_json(403, {"ok": False, "error": {"code": "FORBIDDEN_ORIGIN", "stage": "auth"}})
                if not self.check_page_auth():
                    return self.send_json(401, {"ok": False, "error": {"code": "UNAUTHORIZED", "stage": "auth", "message": "missing or invalid X-Ludivium-Page-Token"}})
                try:
                    body = self.read_json_body(16384) or {}
                except Exception:
                    return self.send_json(400, {"ok": False, "error": {"code": "INVALID_ARGS", "stage": "transport"}})
                client_id = body.get("client")
                ok_client, client_reason = relay.bind_or_verify_client(client_id, allow_bind=True)
                if not ok_client:
                    if client_reason == "INVALID_CLIENT_ID":
                        return self.send_json(400, {"ok": False, "error": {"code": "INVALID_ARGS", "stage": "transport", "message": "client id must match ^[A-Za-z0-9._-]{1,64}$"}})
                    return self.send_json(403, {"ok": False, "error": {"code": "FORBIDDEN_CLIENT", "stage": "auth", "message": "relay session already bound to another page client"}})
                msg = relay.poll_command(client_id, {
                    "captureAvailable": bool(body.get("captureAvailable", False)),
                    "stepMode": str(body.get("stepMode", "manual")),
                })
                try:
                    return self.send_json(200, msg)
                except (BrokenPipeError, ConnectionResetError):
                    return

            if path == "/__dev/automation/reply":
                if not self.check_origin(require_present=True):
                    return self.send_json(403, {"ok": False, "error": {"code": "FORBIDDEN_ORIGIN", "stage": "auth"}})
                if not self.check_page_auth():
                    return self.send_json(401, {"ok": False, "error": {"code": "UNAUTHORIZED", "stage": "auth", "message": "missing or invalid X-Ludivium-Page-Token"}})
                try:
                    body = self.read_json_body(4 * 1024 * 1024)
                except Exception:
                    return self.send_json(400, {"ok": False, "error": {"code": "INVALID_ARGS", "stage": "transport"}})
                if not isinstance(body, dict) or "reqId" not in body or "response" not in body or not is_valid_client_id(body.get("client")):
                    return self.send_json(400, {"ok": False, "error": {"code": "INVALID_ARGS", "stage": "transport", "message": "invalid reply payload or client id"}})
                ok, reason = relay.record_reply(body["client"], str(body["reqId"]), body["response"])
                if reason == "INVALID_CLIENT_ID":
                    return self.send_json(400, {"ok": False, "error": {"code": "INVALID_ARGS", "stage": "transport", "message": "invalid client id"}})
                if reason == "FORBIDDEN_CLIENT":
                    return self.send_json(403, {"ok": False, "error": {"code": "FORBIDDEN_CLIENT", "stage": "auth", "message": "client does not match bound session"}})
                return self.send_json(200 if ok else 410, {"recorded": ok})

            if path == "/__dev/automation/command":
                if not self.check_origin(require_present=False):
                    return self.send_json(403, {"ok": False, "error": {"code": "FORBIDDEN_ORIGIN", "stage": "auth"}})
                if relay.require_auth:
                    provided = self.headers.get("X-Ludivium-Token", "")
                    if not verify_token_value(provided, relay.token):
                        return self.send_json(401, {
                            "v": 1,
                            "id": "",
                            "ok": False,
                            "tick": None,
                            "error": {
                                "code": "UNAUTHORIZED",
                                "stage": "auth",
                                "tick": None,
                                "message": "missing or invalid X-Ludivium-Token",
                            },
                            "meta": {"transport": "web-relay", "host": "relay-server", "elapsedMs": 0},
                        })
                try:
                    payload = self.read_json_body(256 * 1024)
                except Exception as ex:
                    return self.send_json(400, {
                        "v": 1,
                        "id": "",
                        "ok": False,
                        "tick": None,
                        "error": {"code": "INVALID_ARGS", "stage": "protocol", "tick": None, "message": str(ex)},
                        "meta": {"transport": "web-relay", "host": "relay-server", "elapsedMs": 0},
                    })
                if not isinstance(payload, dict):
                    return self.send_json(400, {
                        "v": 1,
                        "id": "",
                        "ok": False,
                        "tick": None,
                        "error": {"code": "INVALID_ARGS", "stage": "protocol", "tick": None, "message": "body must be JSON object"},
                        "meta": {"transport": "web-relay", "host": "relay-server", "elapsedMs": 0},
                    })

                grace_hdr = self.headers.get("X-Ludivium-Transport-Grace-Ms")
                grace_ms = int(grace_hdr) if grace_hdr and grace_hdr.isdigit() else 1200
                resp = relay.submit_command(payload, transport_grace_ms=grace_ms)
                return self.send_json(200, resp)

            return self.send_bytes(404, b"not found\n")

    return Handler


def write_owner_only_file(target_path: Path, content: str) -> None:
    if not target_path.name or target_path.name in (".", ".."):
        raise ValueError(f"Invalid session file path: {target_path}")
    # Resolve only the parent directory so a symlink at the final path component is never followed.
    parent_dir = target_path.parent.resolve()
    parent_dir.mkdir(parents=True, exist_ok=True)
    dest_path = parent_dir / target_path.name
    if dest_path.is_symlink():
        raise OSError(f"Refusing to write session file through symlink: {dest_path}")
    tmp_path = parent_dir / f".{target_path.name}.tmp.{secrets.token_hex(8)}"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
        os.replace(str(tmp_path), str(dest_path))
    except Exception:
        try:
            os.unlink(str(tmp_path))
        except OSError:
            pass
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wwwroot", type=Path, required=True)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--session-file", type=Path, default=None)
    parser.add_argument("--no-auth", action="store_true")
    parser.add_argument("--poll-timeout-s", type=float, default=15.0)
    args = parser.parse_args()

    wwwroot = args.wwwroot.resolve()
    if not (wwwroot / "index.html").is_file():
        sys.exit(f"Missing index.html in {wwwroot}")

    require_auth = not args.no_auth
    if require_auth and args.session_file is None:
        sys.exit("--session-file is required when auth is enabled (tokens are never printed to stdout)")

    token = secrets.token_hex(32) if require_auth else ""
    page_token = secrets.token_hex(32) if require_auth else ""
    relay = RelayState(wwwroot, token, page_token, require_auth, args.poll_timeout_s)

    port_ref = [0]
    http.server.ThreadingHTTPServer.daemon_threads = True
    http.server.ThreadingHTTPServer.allow_reuse_address = True
    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(relay, port_ref))
    port_ref[0] = server.server_port

    public_info = {
        "host": "127.0.0.1",
        "port": server.server_port,
        "url": f"http://127.0.0.1:{server.server_port}/",
        "commandUrl": f"http://127.0.0.1:{server.server_port}/__dev/automation/command",
        "statusUrl": f"http://127.0.0.1:{server.server_port}/__dev/status",
        "auth": require_auth,
        "pid": os.getpid(),
    }
    session = {
        **public_info,
        "token": token,
        "pageToken": page_token,
    }

    if args.session_file is not None:
        write_owner_only_file(args.session_file, json.dumps(session) + "\n")

    # Stdout reports only non-secret endpoint metadata (never tokens).
    print(json.dumps(public_info), flush=True)

    def shutdown(*_):
        with relay.cond:
            relay.stopping = True
            relay.cond.notify_all()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
