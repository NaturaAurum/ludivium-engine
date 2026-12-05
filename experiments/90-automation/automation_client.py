#!/usr/bin/env python3
"""Zero-dependency client for automation PoC.

Speaks the identical v1 JSON command envelope over either:
  - native-socket (127.0.0.1 TCP JSONL)
  - web-relay     (127.0.0.1 HTTP POST /__dev/automation/command)
"""
import argparse
import http.client
import json
import socket
import sys
import time
from pathlib import Path


class NativeSocketClient:
    def __init__(self, host: str, port: int, token: str = "", timeout_s: float = 10.0):
        self.host = host
        self.port = port
        self.token = token
        self.timeout_s = timeout_s
        self.sock = socket.create_connection((host, port), timeout=timeout_s)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.settimeout(timeout_s)
        self.rfile = self.sock.makefile("rb")

    def send(self, req: dict, include_token: bool = True) -> dict:
        started = time.monotonic()
        wire = dict(req)
        if include_token and self.token and "token" not in wire:
            wire["token"] = self.token
        data = (json.dumps(wire, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self.sock.sendall(data)
            line = self.rfile.readline()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, socket.timeout, OSError) as ex:
            return {
                "v": 1,
                "id": str(req.get("id", "")),
                "ok": False,
                "tick": None,
                "error": {
                    "code": "OUTCOME_UNKNOWN",
                    "stage": "transport",
                    "tick": None,
                    "message": f"native socket error after send: {ex}",
                },
                "meta": {
                    "transport": "native-socket",
                    "host": "client",
                    "elapsedMs": round((time.monotonic() - started) * 1000.0, 4),
                    "captureAvailable": False,
                    "domMirrorAvailable": False,
                },
            }

        if not line:
            return {
                "v": 1,
                "id": str(req.get("id", "")),
                "ok": False,
                "tick": None,
                "error": {
                    "code": "OUTCOME_UNKNOWN",
                    "stage": "transport",
                    "tick": None,
                    "message": "native socket closed before receiving reply",
                },
                "meta": {
                    "transport": "native-socket",
                    "host": "client",
                    "elapsedMs": round((time.monotonic() - started) * 1000.0, 4),
                    "captureAvailable": False,
                    "domMirrorAvailable": False,
                },
            }

        return json.loads(line.decode("utf-8"))

    def close(self):
        try:
            self.rfile.close()
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class _NoDelayHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        super().connect()
        if self.sock is not None:
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


class WebRelayClient:
    def __init__(self, host: str, port: int, token: str = "", timeout_s: float = 15.0):
        self.host = host
        self.port = port
        self.token = token
        self.timeout_s = timeout_s
        self.conn = _NoDelayHTTPConnection(host, port, timeout=timeout_s)

    def send(
        self,
        req: dict,
        include_token: bool = True,
        extra_headers: dict | None = None,
        transport_grace_ms: int | None = None,
    ) -> tuple[int, dict]:
        started = time.monotonic()
        body = json.dumps(req, separators=(",", ":")).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Host": f"{self.host}:{self.port}",
        }
        if include_token and self.token:
            headers["X-Ludivium-Token"] = self.token
        if transport_grace_ms is not None:
            headers["X-Ludivium-Transport-Grace-Ms"] = str(transport_grace_ms)
        if extra_headers:
            headers.update(extra_headers)

        try:
            if extra_headers and "Host" in extra_headers:
                # Use low-level putrequest(skip_host=True) so spoofed Host isn't duplicated.
                self.conn.putrequest("POST", "/__dev/automation/command", skip_host=True)
                self.conn.putheader("Content-Length", str(len(body)))
                for k, v in headers.items():
                    self.conn.putheader(k, v)
                self.conn.endheaders(body)
            else:
                self.conn.request("POST", "/__dev/automation/command", body=body, headers=headers)
            resp = self.conn.getresponse()
            raw = resp.read()
            status = resp.status
            if resp.getheader("Connection", "").lower() == "close" or status >= 400:
                self.reconnect()
            return status, json.loads(raw.decode("utf-8"))
        except Exception as ex:
            self.reconnect()
            return 0, {
                "v": 1,
                "id": str(req.get("id", "")),
                "ok": False,
                "tick": None,
                "error": {
                    "code": "OUTCOME_UNKNOWN",
                    "stage": "transport",
                    "tick": None,
                    "message": f"web relay HTTP error: {ex}",
                },
                "meta": {
                    "transport": "web-relay",
                    "host": "client",
                    "elapsedMs": round((time.monotonic() - started) * 1000.0, 4),
                    "captureAvailable": False,
                    "domMirrorAvailable": False,
                },
            }

    def status(self) -> dict:
        self.conn.request("GET", "/__dev/status", headers={"Host": f"{self.host}:{self.port}"})
        resp = self.conn.getresponse()
        return json.loads(resp.read().decode("utf-8"))

    def reconnect(self):
        try:
            self.conn.close()
        except Exception:
            pass
        self.conn = _NoDelayHTTPConnection(self.host, self.port, timeout=self.timeout_s)

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", choices=("native-socket", "web-relay"), required=True)
    parser.add_argument("--session-file", type=Path, required=True)
    parser.add_argument("--cmd", required=True)
    parser.add_argument("--args", default="{}")
    parser.add_argument("--id", default="cli-1")
    parser.add_argument("--v", type=int, default=1)
    parser.add_argument("--timeout-ms", type=int, default=2000)
    args = parser.parse_args()

    session = json.loads(args.session_file.read_text(encoding="utf-8"))
    req = {
        "v": args.v,
        "id": args.id,
        "cmd": args.cmd,
        "args": json.loads(args.args),
        "timeoutMs": args.timeout_ms,
    }

    if args.transport == "native-socket":
        with NativeSocketClient(session["host"], int(session["port"]), session.get("token", "")) as client:
            reply = client.send(req)
    else:
        with WebRelayClient(session["host"], int(session["port"]), session.get("token", "")) as client:
            _, reply = client.send(req)

    print(json.dumps(reply, ensure_ascii=False))
    sys.exit(0 if reply.get("ok") else 1)


if __name__ == "__main__":
    main()
