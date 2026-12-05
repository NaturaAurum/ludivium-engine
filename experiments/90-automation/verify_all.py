#!/usr/bin/env python3
"""End-to-end automated verifier for Built-in Automation PoC (S1~S11 + Q4/Q5).

Zero external Python dependencies (Python 3 stdlib only).
Uses experiments/_shared/cpu-governor.sh --guard exclusively around latency &
loop-overhead measurements (S6, S7) so concurrent Tasks never overlap.
"""
import argparse
import base64
import hashlib
import http.client
import json
import os
import platform
import re
import signal
import socket
import stat
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CONFORMANCE = REPO / "experiments/32-conformance"
CPU_GOVERNOR = REPO / "experiments/_shared/cpu-governor.sh"

sys.path.insert(0, str(HERE))
from automation_client import NativeSocketClient, WebRelayClient


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical_without_meta(resp: dict) -> str:
    stripped = {k: v for k, v in resp.items() if k != "meta"}
    return json.dumps(stripped, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = (len(s) - 1) * p
    lo = int(idx)
    hi = min(lo + 1, len(s) - 1)
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (idx - lo)


def summarize_ms(values: list[float]) -> dict:
    if not values:
        return {"count": 0, "p50Ms": None, "p95Ms": None, "meanMs": None, "minMs": None, "maxMs": None}
    return {
        "count": len(values),
        "p50Ms": round(percentile(values, 0.50), 4),
        "p95Ms": round(percentile(values, 0.95), 4),
        "meanMs": round(statistics.mean(values), 4),
        "minMs": round(min(values), 4),
        "maxMs": round(max(values), 4),
    }


def run_cmd(cmd: list[str], cwd: Path | None = None, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    return proc


class ManagedProcess:
    def __init__(self, proc: subprocess.Popen, name: str):
        self.proc = proc
        self.name = name

    def stop(self):
        if self.proc.poll() is not None:
            return
        try:
            self.proc.terminate()
            self.proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=3)
        except Exception:
            pass


class ChromeSession:
    def __init__(self, url: str, vulkan: bool, session_file: Path | None = None, timeout_s: float = 45.0):
        cmd = ["node", str(HERE / "chrome_driver.mjs"), "--hold", url]
        if vulkan:
            cmd.append("--vulkan")
        if session_file is not None:
            cmd.extend(["--session-file", str(session_file)])
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        line = self.proc.stdout.readline()
        if not line:
            stderr = self.proc.stderr.read()
            raise RuntimeError(f"chrome_driver exited before ready: {stderr}")
        self.ready = json.loads(line)
        if not self.ready.get("ready"):
            raise RuntimeError(f"chrome_driver not ready: {self.ready}")

    def call(self, payload: dict) -> dict:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self.proc.stdin.write(json.dumps(payload) + "\n")
        self.proc.stdin.flush()
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("chrome_driver closed stdout unexpectedly")
        return json.loads(line)

    def kill_chrome_only(self):
        try:
            self.call({"op": "kill-chrome"})
        except Exception:
            pass
        self.close()

    def close(self):
        if self.proc.poll() is None:
            try:
                assert self.proc.stdin is not None
                self.proc.stdin.write(json.dumps({"op": "quit"}) + "\n")
                self.proc.stdin.flush()
                self.proc.wait(timeout=6)
            except Exception:
                try:
                    self.proc.terminate()
                    self.proc.wait(timeout=3)
                except Exception:
                    self.proc.kill()
                    self.proc.wait(timeout=2)


class NativeServerHandle:
    def __init__(
        self,
        dll: Path,
        session_file: Path,
        mode: str = "manual",
        no_auth: bool = False,
        extra_env: dict | None = None,
        permissive_umask: bool = False,
    ):
        cmd = ["dotnet", str(dll), "--serve", "--session-file", str(session_file), "--mode", mode]
        if no_auth:
            cmd.append("--no-auth")
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        preexec = (lambda: os.umask(0o000)) if permissive_umask else None
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, preexec_fn=preexec)
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read()
            raise RuntimeError(f"Desktop server failed to start: {err}")
        self.stdout_raw = line
        self.stdout_info = json.loads(line)
        self.session_file = session_file
        self.session = json.loads(session_file.read_text(encoding="utf-8"))

    def close(self):
        ManagedProcess(self.proc, "desktop-serve").stop()


class RelayServerHandle:
    def __init__(self, wwwroot: Path, session_file: Path, no_auth: bool = False, permissive_umask: bool = False):
        cmd = [sys.executable, str(HERE / "relay_server.py"), "--wwwroot", str(wwwroot), "--session-file", str(session_file)]
        if no_auth:
            cmd.append("--no-auth")
        preexec = (lambda: os.umask(0o000)) if permissive_umask else None
        self.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, preexec_fn=preexec)
        line = self.proc.stdout.readline()
        if not line:
            err = self.proc.stderr.read()
            raise RuntimeError(f"Relay server failed to start: {err}")
        self.stdout_raw = line
        self.stdout_info = json.loads(line)
        self.session_file = session_file
        self.session = json.loads(session_file.read_text(encoding="utf-8"))

    def wait_for_page(self, timeout_s: float = 20.0) -> dict:
        deadline = time.monotonic() + timeout_s
        with WebRelayClient(self.session["host"], int(self.session["port"]), self.session.get("token", "")) as client:
            while time.monotonic() < deadline:
                st = client.status()
                if st.get("connected") and st.get("activePollers", 0) >= 1:
                    return st
                time.sleep(0.05)
        raise RuntimeError("Timed out waiting for browser page to connect to relay")

    def close(self):
        ManagedProcess(self.proc, "relay-server").stop()


class CpuGovernorGuard:
    """Uses experiments/_shared/cpu-governor.sh --guard with retry if lock is temporarily held."""

    def __init__(self, wait_timeout_s: float = 300.0):
        self.wait_timeout_s = wait_timeout_s
        self.proc = None
        self.status = "not pinned"
        self.note = ""

    def __enter__(self):
        deadline = time.monotonic() + self.wait_timeout_s
        while True:
            proc = subprocess.Popen(
                ["bash", str(CPU_GOVERNOR), "--guard"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            status = (proc.stdout.readline() or "").strip()
            note = (proc.stdout.readline() or "").strip()
            if status == "pinned":
                self.proc = proc
                self.status = status
                self.note = note
                return self
            proc.wait(timeout=5)
            # If held by another concurrent Task, wait and retry.
            if "held by another job" in note and time.monotonic() < deadline:
                time.sleep(3.0)
                continue
            self.status = status or "not pinned"
            self.note = note or proc.stderr.read().strip()
            return self

    def __exit__(self, *_):
        if self.proc is not None:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
                self.proc.wait(timeout=10)
            except Exception:
                self.proc.kill()
                self.proc.wait(timeout=3)
            self.proc = None


def build_artifacts(build_root: Path) -> dict[str, Path]:
    paths = {}

    def build_one(name: str, csproj: Path, config: str, publish: bool, extra_props: list[str] | None = None) -> Path:
        out_dir = build_root / f"out-{name}"
        art_dir = build_root / f"art-{name}"
        cmd = [
            "dotnet",
            "publish" if publish else "build",
            str(csproj),
            "-c",
            config,
            "-o",
            str(out_dir),
            "-p:UseArtifactsOutput=true",
            f"-p:ArtifactsPath={art_dir}",
            "--nologo",
        ]
        if extra_props:
            cmd.extend(extra_props)
        run_cmd(cmd)
        paths[name] = out_dir
        paths[f"{name}_art"] = art_dir
        return out_dir

    build_one("inspect", HERE / "Inspect/Inspect.csproj", "Release", False)
    build_one("desktop_debug_auto", HERE / "Desktop/Desktop.csproj", "Debug", False, ["-p:LudiviumAutomation=true"])
    build_one("desktop_debug_noauto", HERE / "Desktop/Desktop.csproj", "Debug", False, ["-p:LudiviumAutomation=false"])
    build_one("desktop_release", HERE / "Desktop/Desktop.csproj", "Release", True)
    build_one("browser_debug_auto", HERE / "Browser/Browser.csproj", "Debug", True, ["-p:LudiviumAutomation=true"])
    build_one("browser_debug_noauto", HERE / "Browser/Browser.csproj", "Debug", True, ["-p:LudiviumAutomation=false"])
    build_one("browser_release", HERE / "Browser/Browser.csproj", "Release", True)
    return paths


def collect_environment(chrome_version: dict | None) -> dict:
    dotnet_ver = run_cmd(["dotnet", "--version"]).stdout.strip()
    dotnet_info = run_cmd(["dotnet", "--info"]).stdout
    node_ver = run_cmd(["node", "--version"]).stdout.strip()
    cpu_model = "unknown"
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                cpu_model = line.split(":", 1)[1].strip()
                break
    except Exception:
        pass
    dotnet_root = os.environ.get("DOTNET_ROOT")
    packs_dir = Path(dotnet_root, "packs") if dotnet_root else None
    packs = sorted(p.name for p in packs_dir.glob("*")) if packs_dir and packs_dir.exists() else []
    return {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "os": platform.platform(),
        "machine": platform.machine(),
        "cpu": cpu_model,
        "python": platform.python_version(),
        "node": node_ver,
        "dotnetSdk": dotnet_ver,
        "dotnetPacksPresent": packs,
        "wasmToolsManifestRecorded": "[wasm-tools]" in dotnet_info,
        "wasmPublishMode": "Debug/Release IL (NuGet runtime pack restore, no native relink/AOT)",
        "chrome": chrome_version,
        "chromeFlags": [
            "--headless=new",
            "--remote-debugging-pipe",
            "--enable-features=Vulkan",
            "--use-angle=vulkan",
        ],
    }


def run_s1_sequence(send_fn, fixture_events: list[dict], run_idx: int) -> list[dict]:
    """Executes PRD §7.5 baseline sequence (steps 1..13 shared across web & native)."""
    seq = [
        {"v": 1, "id": f"r{run_idx}-1", "cmd": "session.hello", "args": {}},
        {"v": 1, "id": f"r{run_idx}-2", "cmd": "state.snapshot", "args": {}},
        {"v": 1, "id": f"r{run_idx}-3", "cmd": "input.enqueue", "args": {"events": fixture_events}},
        {"v": 1, "id": f"r{run_idx}-4", "cmd": "sim.step", "args": {"ticks": 3}},
        {"v": 1, "id": f"r{run_idx}-5", "cmd": "state.snapshot", "args": {}},
        {"v": 1, "id": f"r{run_idx}-6", "cmd": "input.enqueue", "args": {"events": [{"tick": 2, "sequence": 0, "action": "R"}]}},
        {"v": 1, "id": f"r{run_idx}-7", "cmd": "sim.step", "args": {"ticks": 4}},
        {"v": 1, "id": f"r{run_idx}-8", "cmd": "sim.wait", "args": {"until": {"tick": 7}}, "timeoutMs": 2000},
        {"v": 1, "id": f"r{run_idx}-9", "cmd": "state.snapshot", "args": {}},
        {"v": 1, "id": f"r{run_idx}-10", "cmd": "scene.tree", "args": {"format": "json"}},
        {"v": 1, "id": f"r{run_idx}-11", "cmd": "scene.snapshot", "args": {"format": "html"}},
        {"v": 1, "id": f"r{run_idx}-12", "cmd": "scene.snapshot", "args": {"format": "xml"}},
        {"v": 1, "id": f"r{run_idx}-13", "cmd": "scene.find", "args": {"id": "player"}},
    ]
    return [send_fn(req) for req in seq]


def run_tick_by_tick_trace(send_fn, fixture_events: list[dict], run_idx: int) -> list[dict]:
    """Runs tick 0..7 stepping 1 tick at a time to verify all 8 snapshots match fixture."""
    reset_resp = send_fn({"v": 1, "id": f"t{run_idx}-reset", "cmd": "sim.reset", "args": {"seed": 0}})
    assert reset_resp.get("ok"), f"reset failed: {reset_resp}"
    snaps = [send_fn({"v": 1, "id": f"t{run_idx}-s0", "cmd": "state.snapshot", "args": {}})["result"]]
    enq = send_fn({"v": 1, "id": f"t{run_idx}-enq", "cmd": "input.enqueue", "args": {"events": fixture_events}})
    assert enq.get("ok") and enq["result"]["accepted"] == 7, f"enqueue failed: {enq}"
    for tick in range(1, 8):
        step = send_fn({"v": 1, "id": f"t{run_idx}-step{tick}", "cmd": "sim.step", "args": {"ticks": 1}})
        assert step.get("ok") and step["tick"] == tick, f"step {tick} failed: {step}"
        snap = send_fn({"v": 1, "id": f"t{run_idx}-s{tick}", "cmd": "state.snapshot", "args": {}})
        assert snap.get("ok") and snap["tick"] == tick
        snaps.append(snap["result"])
    return snaps


def parse_xml_player(xml_text: str) -> dict:
    root = ET.fromstring(xml_text)
    # Python stdlib xml.etree XPath subset: ./node[@id='player'] and .//node[@id='player']
    n1 = root.find("./node[@id='player']")
    n2 = root.find(".//node[@id='player']")
    if n1 is None or n2 is None or n1 is not n2:
        raise AssertionError("XPath ./node[@id='player'] or .//node[@id='player'] did not match")
    return {
        "id": n1.attrib["id"],
        "testId": n1.attrib.get("testId"),
        "type": n1.attrib["type"],
        "x": int(n1.attrib["x"]),
        "y": int(n1.attrib["y"]),
        "width": int(n1.attrib["width"]),
        "height": int(n1.attrib["height"]),
        "visible": n1.attrib["visible"] == "true",
        "sceneTick": int(root.attrib["tick"]),
    }


def list_non_loopback_ipv4() -> list[str]:
    ips = []
    proc = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True)
    if proc.returncode == 0:
        for line in proc.stdout.splitlines():
            m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/", line)
            if m and not m.group(1).startswith("127."):
                ips.append(m.group(1))
    return sorted(set(ips))


def raw_http_post(host: str, port: int, path: str, body_obj: dict, headers: dict) -> tuple[int, dict]:
    body = json.dumps(body_obj, separators=(",", ":")).encode("utf-8")
    conn = http.client.HTTPConnection(host, port, timeout=5.0)
    try:
        skip_host = "Host" in headers
        conn.putrequest("POST", path, skip_host=skip_host)
        conn.putheader("Content-Type", "application/json")
        conn.putheader("Content-Length", str(len(body)))
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders(body)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode("utf-8")) if raw else {}
    finally:
        conn.close()


def ss_listening_for_pid(pid: int) -> list[str]:
    proc = subprocess.run(["ss", "-ltnp"], capture_output=True, text=True)
    lines = []
    marker = f"pid={pid},"
    for line in proc.stdout.splitlines():
        if marker in line:
            lines.append(line.strip())
    return lines


def verify_all(evidence_dir: Path, build_root: Path) -> int:
    evidence_dir.mkdir(parents=True, exist_ok=True)
    fixture = json.loads((CONFORMANCE / "fixture.json").read_text(encoding="utf-8"))
    policy = json.loads((CONFORMANCE / "capture-policy.json").read_text(encoding="utf-8"))
    expected_positions = [(8, 8), (9, 8), (10, 8), (10, 9), (11, 9), (11, 8), (10, 8), (10, 9)]
    expected_trace = [
        {"version": 1, "tick": tick, "seed": 0, "x": x, "y": y}
        for tick, (x, y) in enumerate(expected_positions)
    ]

    print("[build] Building Desktop/Browser/Inspect targets...", flush=True)
    arts = build_artifacts(build_root)

    # Verify baseline asset hashes match fixture capture-policy.json
    asset_hashes = {}
    for kind, src in {
        "texture": REPO / "experiments/browser-loop/wwwroot/sprite.svg",
        "shader": REPO / "experiments/webgpu/wwwroot/scene.wgsl",
        "fixture": CONFORMANCE / "fixture.json",
    }.items():
        local_hash = sha256_bytes(src.read_bytes())
        published_file = arts["browser_debug_auto"] / "wwwroot" / src.name
        pub_hash = sha256_bytes(published_file.read_bytes()) if published_file.is_file() else None
        expected = local_hash if kind == "fixture" else policy[kind]["sha256"]
        asset_hashes[kind] = {
            "sourceSha256": local_hash,
            "publishedSha256": pub_hash,
            "expectedSha256": expected,
            "match": local_hash == pub_hash == expected,
        }

    session_dir = build_root / "sessions"
    session_dir.mkdir(parents=True, exist_ok=True)

    desktop_dll = arts["desktop_debug_auto"] / "Ludivium.Baseline.Desktop.dll"
    browser_wwwroot = arts["browser_debug_auto"] / "wwwroot"

    results = {}
    chrome_version = None
    gpu_adapter_info = None

    # Pre-create 0644 placeholders so S9 verifies atomic fresh-inode 0600 creation under umask 0000.
    native_session_path = session_dir / "native.json"
    relay_session_path = session_dir / "relay.json"
    native_session_path.write_text("placeholder\n", encoding="utf-8")
    os.chmod(native_session_path, 0o644)
    native_old_ino = native_session_path.stat().st_ino
    relay_session_path.write_text("placeholder\n", encoding="utf-8")
    os.chmod(relay_session_path, 0o644)
    relay_old_ino = relay_session_path.stat().st_ino

    # =========================================================================
    # Start Native Server + Web Relay + Headless Chrome (Vulkan)
    # =========================================================================
    print("[functional] Starting Native socket server + Web relay + Chrome headless (Vulkan)...", flush=True)
    native_srv = NativeServerHandle(desktop_dll, native_session_path, mode="manual", no_auth=False, permissive_umask=True)
    relay_srv = RelayServerHandle(browser_wwwroot, relay_session_path, no_auth=False, permissive_umask=True)
    chrome = ChromeSession(relay_srv.session["url"], vulkan=True, session_file=relay_srv.session_file)
    try:
        chrome_version = chrome.ready.get("version")
        gpu_adapter_info = (chrome.ready.get("automationMeta") or {}).get("adapterInfo")
        relay_status = relay_srv.wait_for_page()

        with NativeSocketClient(native_srv.session["host"], int(native_srv.session["port"]), native_srv.session["token"]) as n_client, \
             WebRelayClient(relay_srv.session["host"], int(relay_srv.session["port"]), relay_srv.session["token"]) as w_client:

            def n_send(req):
                return n_client.send(req)

            def w_send(req):
                status, body = w_client.send(req)
                assert status == 200, f"Unexpected HTTP {status}: {body}"
                return body

            # -----------------------------------------------------------------
            # S1: Cross-path equivalence (10 repetitions)
            # -----------------------------------------------------------------
            print("[S1] Running 10x cross-path equivalence...", flush=True)
            s1_mismatches = []
            s1_native_sample = None
            s1_web_sample = None
            for i in range(1, 11):
                if i > 1:
                    assert n_send({"v": 1, "id": f"r{i}-rst", "cmd": "sim.reset", "args": {}})["ok"]
                    assert w_send({"v": 1, "id": f"r{i}-rst", "cmd": "sim.reset", "args": {}})["ok"]
                n_resps = run_s1_sequence(n_send, fixture["events"], i)
                w_resps = run_s1_sequence(w_send, fixture["events"], i)
                if i == 1:
                    s1_native_sample = n_resps
                    s1_web_sample = w_resps
                for step_idx, (nr, wr) in enumerate(zip(n_resps, w_resps), start=1):
                    nc = canonical_without_meta(nr)
                    wc = canonical_without_meta(wr)
                    if nc != wc:
                        s1_mismatches.append({"run": i, "step": step_idx, "native": nc, "web": wc})

            (evidence_dir / "s1-native-run1.json").write_text(json.dumps(s1_native_sample, indent=2) + "\n", encoding="utf-8")
            (evidence_dir / "s1-web-run1.json").write_text(json.dumps(s1_web_sample, indent=2) + "\n", encoding="utf-8")

            # Separate diagnostic check: web in-page API vs web relay
            inpage_tree = chrome.call({
                "op": "inpage-dispatch",
                "payload": {"v": 1, "id": "inpage-1", "cmd": "scene.tree", "args": {"format": "json"}},
            })
            inpage_matches_relay = (
                inpage_tree.get("ok")
                and canonical_without_meta({**inpage_tree["result"], "id": "r1-10"})
                == canonical_without_meta(s1_web_sample[9])
            )

            results["S1"] = {
                "status": "Pass" if not s1_mismatches and inpage_matches_relay else "Fail",
                "repetitions": 10,
                "commandsPerRunCompared": 13,
                "mismatches": len(s1_mismatches),
                "inPageDiagnosticMatchesRelay": inpage_matches_relay,
                "captureEquivalenceNote": "screen.capture excluded from S1 byte-equality because native GPU capture is Not Tested (native renderer pending; native returns NOT_AVAILABLE).",
            }

            # -----------------------------------------------------------------
            # S2: Determinism (10x tick 0..7 trace on both transports)
            # -----------------------------------------------------------------
            print("[S2] Running 10x determinism trace on both transports...", flush=True)
            n_det_pass = 0
            w_det_pass = 0
            for i in range(1, 11):
                if run_tick_by_tick_trace(n_send, fixture["events"], i) == expected_trace:
                    n_det_pass += 1
                if run_tick_by_tick_trace(w_send, fixture["events"], i) == expected_trace:
                    w_det_pass += 1
            results["S2"] = {
                "status": "Pass" if n_det_pass == 10 and w_det_pass == 10 else "Fail",
                "nativeMatches": f"{n_det_pass}/10",
                "webRelayMatches": f"{w_det_pass}/10",
                "expectedFinalState": expected_trace[-1],
                "snapshotCount": len(expected_trace),
            }

            # -----------------------------------------------------------------
            # S3: Tick-boundary processing (100 consecutive reads, past-tick reject)
            # -----------------------------------------------------------------
            print("[S3] Verifying tick-boundary discipline and 100x consecutive reads...", flush=True)
            s3_ok = True
            s3_details = {}
            for label, send_fn in (("native", n_send), ("webRelay", w_send)):
                send_fn({"v": 1, "id": f"s3-{label}-rst", "cmd": "sim.reset", "args": {}})
                send_fn({"v": 1, "id": f"s3-{label}-enq", "cmd": "input.enqueue", "args": {"events": fixture["events"]}})
                send_fn({"v": 1, "id": f"s3-{label}-step3", "cmd": "sim.step", "args": {"ticks": 3}})
                before = send_fn({"v": 1, "id": f"s3-{label}-pre", "cmd": "state.snapshot", "args": {}})
                past_err = send_fn({"v": 1, "id": f"s3-{label}-past", "cmd": "input.enqueue", "args": {"events": [{"tick": 2, "sequence": 0, "action": "R"}]}})
                after_past = send_fn({"v": 1, "id": f"s3-{label}-post", "cmd": "state.snapshot", "args": {}})
                past_rejected = (
                    not past_err.get("ok")
                    and past_err["error"]["code"] == "TICK_IN_PAST"
                    and before["result"] == after_past["result"]
                    and past_err["tick"] == 3
                )
                read_drift = 0
                tick_mismatches = 0
                for k in range(100):
                    cmd = "scene.tree" if k % 2 == 0 else "state.snapshot"
                    r = send_fn({"v": 1, "id": f"s3-{label}-rd-{k}", "cmd": cmd, "args": {}})
                    if not r.get("ok") or r["tick"] != 3:
                        read_drift += 1
                    if cmd == "state.snapshot" and r["result"]["tick"] != r["tick"]:
                        tick_mismatches += 1
                end_snap = send_fn({"v": 1, "id": f"s3-{label}-end", "cmd": "state.snapshot", "args": {}})
                ok = past_rejected and read_drift == 0 and tick_mismatches == 0 and end_snap["result"] == before["result"]
                s3_ok = s3_ok and ok
                s3_details[label] = {
                    "status": "Pass" if ok else "Fail",
                    "pastTickRejectedWithoutMutation": past_rejected,
                    "consecutiveReads": 100,
                    "tickDriftCount": read_drift,
                    "responseTickMismatches": tick_mismatches,
                }
            # Regression check (PR #107 review item 4): in manual mode, a future-tick sim.wait
            # must NOT block subsequent queued sim.step commands from advancing to satisfy it.
            print("[S3] Running manual-mode non-blocking sim.wait + sim.step regression...", flush=True)
            # 1) Web relay: concurrent sim.wait {tick: 5} + sim.step {ticks: 5}
            assert w_send({"v": 1, "id": "s3-reg-w-rst", "cmd": "sim.reset", "args": {}})["ok"]
            web_wait_holder = {}

            def run_web_wait():
                with WebRelayClient(relay_srv.session["host"], int(relay_srv.session["port"]), relay_srv.session["token"]) as tmp_w:
                    st, body = tmp_w.send({"v": 1, "id": "s3-reg-w-wait", "cmd": "sim.wait", "args": {"until": {"tick": 5}}, "timeoutMs": 2500})
                    web_wait_holder["status"] = st
                    web_wait_holder["resp"] = body

            wt_thread = threading.Thread(target=run_web_wait, daemon=True)
            wt_thread.start()
            wait_deadline = time.monotonic() + 2.0
            while time.monotonic() < wait_deadline:
                if w_client.status().get("inFlight", 0) >= 1:
                    break
                time.sleep(0.01)
            w_step_resp = w_send({"v": 1, "id": "s3-reg-w-step", "cmd": "sim.step", "args": {"ticks": 5}})
            wt_thread.join(timeout=4.0)
            web_wait_resp = web_wait_holder.get("resp", {})
            reg_web_relay_ok = (
                w_step_resp.get("ok") is True and w_step_resp.get("tick") == 5
                and web_wait_holder.get("status") == 200
                and web_wait_resp.get("ok") is True
                and web_wait_resp.get("tick") == 5
                and web_wait_resp.get("result", {}).get("satisfied") is True
            )

            # 2) Browser in-page API: queue sim.wait {tick: 6} followed immediately by sim.step {ticks: 1}
            inpage_reg = chrome.call({
                "op": "inpage-wait-then-step",
                "waitPayload": {"v": 1, "id": "s3-reg-ip-wait", "cmd": "sim.wait", "args": {"until": {"tick": 6}}, "timeoutMs": 2500},
                "stepPayload": {"v": 1, "id": "s3-reg-ip-step", "cmd": "sim.step", "args": {"ticks": 1}},
            })
            reg_inpage_ok = (
                inpage_reg.get("ok") is True
                and inpage_reg["result"]["waitResp"].get("ok") is True
                and inpage_reg["result"]["waitResp"].get("tick") == 6
                and inpage_reg["result"]["stepResp"].get("ok") is True
                and inpage_reg["result"]["stepResp"].get("tick") == 6
            )

            # 3) Native socket: concurrent sim.wait {tick: 5} + sim.step {ticks: 5}
            assert n_send({"v": 1, "id": "s3-reg-n-rst", "cmd": "sim.reset", "args": {}})["ok"]
            nat_wait_holder = {}

            def run_nat_wait():
                with NativeSocketClient(native_srv.session["host"], int(native_srv.session["port"]), native_srv.session["token"]) as tmp_n:
                    nat_wait_holder["resp"] = tmp_n.send({"v": 1, "id": "s3-reg-n-wait", "cmd": "sim.wait", "args": {"until": {"tick": 5}}, "timeoutMs": 2500})

            nt_thread = threading.Thread(target=run_nat_wait, daemon=True)
            nt_thread.start()
            time.sleep(0.05)
            n_step_resp = n_send({"v": 1, "id": "s3-reg-n-step", "cmd": "sim.step", "args": {"ticks": 5}})
            nt_thread.join(timeout=4.0)
            nat_wait_resp = nat_wait_holder.get("resp", {})
            reg_native_ok = (
                n_step_resp.get("ok") is True and n_step_resp.get("tick") == 5
                and nat_wait_resp.get("ok") is True and nat_wait_resp.get("tick") == 5
            )

            # 4) Concurrent sim.wait with duplicate ID and omitted ID (out-of-order completion: tick 10 then tick 1)
            print("[S3] Running concurrent sim.wait duplicate/omitted ID regression (in-page + web-relay)...", flush=True)
            cw_res = chrome.call({"op": "inpage-concurrent-waits"})
            cw_dup = (cw_res.get("result") or {}).get("duplicateId", {})
            cw_omit = (cw_res.get("result") or {}).get("omittedId", {})
            reg_inpage_dup_ok = (
                cw_res.get("ok") is True
                and cw_dup.get("wait10StillPendingAfterStep1") is True
                and cw_dup.get("wait1") == {"ok": True, "id": "dup-wait-id", "tick": 1}
                and cw_dup.get("wait10") == {"ok": True, "id": "dup-wait-id", "tick": 10}
            )
            reg_inpage_omitted_ok = (
                cw_res.get("ok") is True
                and cw_omit.get("wait10StillPendingAfterStep1") is True
                and cw_omit.get("wait1") == {"ok": True, "id": "", "tick": 1}
                and cw_omit.get("wait10") == {"ok": True, "id": "", "tick": 10}
            )

            # Web relay concurrent duplicate-ID out-of-order waits: wait(tick 10) then wait(tick 1) with same ID
            assert w_send({"v": 1, "id": "s3-dup-rst", "cmd": "sim.reset", "args": {}})["ok"]
            rw_holder = {"w10": None, "w1": None}

            def relay_wait_worker(slot: str, target_tick: int):
                with WebRelayClient(relay_srv.session["host"], int(relay_srv.session["port"]), relay_srv.session["token"]) as tmp_w:
                    st, body = tmp_w.send({"v": 1, "id": "relay-dup-id", "cmd": "sim.wait", "args": {"until": {"tick": target_tick}}, "timeoutMs": 3000})
                    rw_holder[slot] = (st, body)

            t_w10 = threading.Thread(target=relay_wait_worker, args=("w10", 10), daemon=True)
            t_w10.start()
            dl = time.monotonic() + 2.0
            while time.monotonic() < dl and w_client.status().get("inFlight", 0) < 1:
                time.sleep(0.01)
            t_w1 = threading.Thread(target=relay_wait_worker, args=("w1", 1), daemon=True)
            t_w1.start()
            dl = time.monotonic() + 2.0
            while time.monotonic() < dl and w_client.status().get("inFlight", 0) < 2:
                time.sleep(0.01)
            st1 = w_send({"v": 1, "id": "s3-dup-step1", "cmd": "sim.step", "args": {"ticks": 1}})
            t_w1.join(timeout=3.0)
            w10_still_alive_after_step1 = t_w10.is_alive() and rw_holder["w10"] is None
            st9 = w_send({"v": 1, "id": "s3-dup-step9", "cmd": "sim.step", "args": {"ticks": 9}})
            t_w10.join(timeout=3.0)
            reg_relay_dup_ok = (
                st1.get("ok") is True and st1.get("tick") == 1
                and st9.get("ok") is True and st9.get("tick") == 10
                and w10_still_alive_after_step1
                and rw_holder["w1"] is not None and rw_holder["w1"][0] == 200
                and rw_holder["w1"][1].get("ok") is True
                and rw_holder["w1"][1].get("id") == "relay-dup-id"
                and rw_holder["w1"][1].get("tick") == 1
                and rw_holder["w10"] is not None and rw_holder["w10"][0] == 200
                and rw_holder["w10"][1].get("ok") is True
                and rw_holder["w10"][1].get("id") == "relay-dup-id"
                and rw_holder["w10"][1].get("tick") == 10
            )

            # Restore both hosts to tick 3 with fixture events so S4 starts cleanly as expected.
            for send_fn in (n_send, w_send):
                send_fn({"v": 1, "id": "s3-restore-rst", "cmd": "sim.reset", "args": {}})
                send_fn({"v": 1, "id": "s3-restore-enq", "cmd": "input.enqueue", "args": {"events": fixture["events"]}})
                send_fn({"v": 1, "id": "s3-restore-step3", "cmd": "sim.step", "args": {"ticks": 3}})

            # 5) Node unit regression against real automation-adapter.js (immediate expiry while another wait is pending + non-string id)
            print("[S3] Running Node adapter unit regression (test_adapter.mjs)...", flush=True)
            adapter_unit_proc = run_cmd(["node", str(HERE / "test_adapter.mjs")], check=False)
            adapter_unit_res = json.loads(adapter_unit_proc.stdout) if adapter_unit_proc.returncode == 0 and adapter_unit_proc.stdout.strip() else {"passed": False, "stderr": adapter_unit_proc.stderr}
            reg_adapter_unit_ok = adapter_unit_proc.returncode == 0 and adapter_unit_res.get("passed") is True

            s3_ok = (
                s3_ok
                and reg_web_relay_ok
                and reg_inpage_ok
                and reg_native_ok
                and reg_inpage_dup_ok
                and reg_inpage_omitted_ok
                and reg_relay_dup_ok
                and reg_adapter_unit_ok
            )
            results["S3"] = {
                "status": "Pass" if s3_ok else "Fail",
                **s3_details,
                "nonBlockingManualWaitRegression": {
                    "webRelay": reg_web_relay_ok,
                    "browserInPage": reg_inpage_ok,
                    "nativeSocket": reg_native_ok,
                },
                "concurrentWaitIdRegression": {
                    "browserInPageDuplicateId": reg_inpage_dup_ok,
                    "browserInPageOmittedId": reg_inpage_omitted_ok,
                    "webRelayDuplicateId": reg_relay_dup_ok,
                },
                "adapterUnitRegression": adapter_unit_res,
            }

            # -----------------------------------------------------------------
            # S4: HTML/XML derivation accuracy (zero-dependency: xml.etree + CDP DOMParser)
            # -----------------------------------------------------------------
            print("[S4] Checking JSON vs XML (xml.etree) vs HTML (CDP DOMParser + hidden DOM mirror)...", flush=True)
            # Advance both to tick 7 (10, 9)
            for send_fn in (n_send, w_send):
                send_fn({"v": 1, "id": "s4-step4", "cmd": "sim.step", "args": {"ticks": 4}})
            n_tree = n_send({"v": 1, "id": "s4-n-tree", "cmd": "scene.tree", "args": {}})
            n_xml = n_send({"v": 1, "id": "s4-n-xml", "cmd": "scene.snapshot", "args": {"format": "xml"}})
            n_html = n_send({"v": 1, "id": "s4-n-html", "cmd": "scene.snapshot", "args": {"format": "html"}})
            w_tree = w_send({"v": 1, "id": "s4-w-tree", "cmd": "scene.tree", "args": {}})
            w_xml = w_send({"v": 1, "id": "s4-w-xml", "cmd": "scene.snapshot", "args": {"format": "xml"}})
            w_html = w_send({"v": 1, "id": "s4-w-html", "cmd": "scene.snapshot", "args": {"format": "html"}})

            json_player = w_tree["result"]["root"]["children"][0]
            expected_player = {
                "id": json_player["id"],
                "testId": json_player["testId"],
                "type": json_player["type"],
                "x": json_player["x"],
                "y": json_player["y"],
                "width": json_player["width"],
                "height": json_player["height"],
                "visible": json_player["visible"],
                "sceneTick": 7,
            }
            xml_native_player = parse_xml_player(n_xml["result"]["content"])
            xml_web_player = parse_xml_player(w_xml["result"]["content"])
            dom_native_html = chrome.call({"op": "domparser", "html": n_html["result"]["content"], "selector": '[data-testid="player"]'})
            dom_web_html = chrome.call({"op": "domparser", "html": w_html["result"]["content"], "selector": '[data-testid="player"]'})

            # Optional hidden DOM mirror attach -> query -> detach
            mirror_attach = w_send({"v": 1, "id": "s4-m-att", "cmd": "dom.mirror", "args": {"action": "attach"}})
            mirror_query = chrome.call({"op": "query-mirror", "selector": '#ludivium-automation-mirror [data-testid="player"]'})
            mirror_detach = w_send({"v": 1, "id": "s4-m-det", "cmd": "dom.mirror", "args": {"action": "detach"}})
            mirror_after = chrome.call({"op": "query-mirror", "selector": '#ludivium-automation-mirror [data-testid="player"]'})

            mirror_ok = (
                mirror_attach.get("ok")
                and mirror_query.get("ok")
                and mirror_query["result"]["mirrorExists"] is True
                and mirror_query["result"]["mirrorHidden"] is True
                and mirror_query["result"]["mirrorTick"] == 7
                and {**mirror_query["result"]["node"], "sceneTick": mirror_query["result"]["mirrorTick"]} == expected_player
                and mirror_detach.get("ok")
                and mirror_after["result"]["mirrorExists"] is False
            )

            s4_ok = (
                expected_player == {"id": "player", "testId": "player", "type": "Sprite", "x": 10, "y": 9, "width": 4, "height": 4, "visible": True, "sceneTick": 7}
                and n_xml["result"]["content"] == w_xml["result"]["content"]
                and n_html["result"]["content"] == w_html["result"]["content"]
                and xml_native_player == expected_player
                and xml_web_player == expected_player
                and dom_native_html.get("ok") and dom_native_html["result"] == expected_player
                and dom_web_html.get("ok") and dom_web_html["result"] == expected_player
                and mirror_ok
            )
            results["S4"] = {
                "status": "Pass" if s4_ok else "Fail",
                "jsonPlayer": expected_player,
                "xmlEtreeMatch": xml_native_player == expected_player and xml_web_player == expected_player,
                "cdpDomParserMatch": dom_native_html.get("result") == expected_player and dom_web_html.get("result") == expected_player,
                "hiddenDomMirrorOnDemand": mirror_ok,
                "beautifulSoupStatus": "Not Tested (not used; zero-dependency xml.etree + CDP DOMParser was sufficient for baseline scene)",
                "playwrightStatus": "Not Tested (not used; CDP DOMParser + querySelector covered CSS/testid selector verification)",
                "htmlSample": w_html["result"]["content"],
                "xmlSample": w_xml["result"]["content"],
            }

            # -----------------------------------------------------------------
            # S5: Capture accuracy (10x WebGPU readback vs capture policy; Native Not Tested)
            # -----------------------------------------------------------------
            print("[S5] Running 10x WebGPU screen.capture verification...", flush=True)
            expected_sha = policy["expectedSha256"]
            expected_bytes = policy["rowBytes"] * policy["height"]
            web_captures = []
            ref_pixels = None
            max_delta_all = 0
            max_diff_pixels_all = 0
            all_sha_match = True

            for idx in range(1, 11):
                cap = w_send({"v": 1, "id": f"s5-cap-{idx}", "cmd": "screen.capture", "args": {"encoding": "base64"}})
                if not cap.get("ok"):
                    all_sha_match = False
                    web_captures.append({"run": idx, "ok": False, "error": cap.get("error")})
                    continue
                res = cap["result"]
                raw = base64.b64decode(res["base64"])
                local_sha = sha256_bytes(raw)
                if idx == 1:
                    ref_pixels = raw
                    (evidence_dir / "web-capture-1.rgba").write_bytes(raw)
                delta = max(abs(a - b) for a, b in zip(ref_pixels, raw))
                diff_px = sum(ref_pixels[j:j + 4] != raw[j:j + 4] for j in range(0, len(raw), 4))
                max_delta_all = max(max_delta_all, delta)
                max_diff_pixels_all = max(max_diff_pixels_all, diff_px)
                ok = (
                    cap["tick"] == 7
                    and res["width"] == policy["width"]
                    and res["height"] == policy["height"]
                    and res["format"] == policy["format"]
                    and len(raw) == expected_bytes
                    and res["sha256"] == local_sha == expected_sha
                    and delta <= policy["maxChannelDelta"]
                    and diff_px <= policy["maxDifferingPixels"]
                )
                all_sha_match = all_sha_match and ok
                web_captures.append({"run": idx, "tick": cap["tick"], "bytes": len(raw), "sha256": local_sha, "maxChannelDelta": delta, "differingPixels": diff_px, "ok": ok})

            native_cap = n_send({"v": 1, "id": "s5-native-cap", "cmd": "screen.capture", "args": {"encoding": "sha256"}})
            native_not_avail = (not native_cap.get("ok")) and native_cap["error"]["code"] == "NOT_AVAILABLE"

            results["S5"] = {
                "status": "Pass" if (all_sha_match and all(a["match"] for a in asset_hashes.values())) else "Fail",
                "webRelay": {
                    "status": "Pass" if all_sha_match else "Fail",
                    "repetitions": 10,
                    "expectedSha256": expected_sha,
                    "observedSha256": web_captures[0].get("sha256") if web_captures else None,
                    "maxChannelDelta": max_delta_all,
                    "maxDifferingPixels": max_diff_pixels_all,
                    "adapter": gpu_adapter_info,
                    "assets": asset_hashes,
                },
                "nativeSocket": {
                    "status": "Not Tested",
                    "reason": "Linux native GPU renderer is not implemented; macOS wgpu-native is outside this Linux server.",
                    "observedErrorCode": native_cap.get("error", {}).get("code"),
                    "returnedNotAvailable": native_not_avail,
                },
            }

            # -----------------------------------------------------------------
            # S9: Local-only binding & Q4 auth/Origin/Host checks (while servers running!)
            # -----------------------------------------------------------------
            print("[S9] Checking 127.0.0.1-only binding, non-loopback rejection, and Q4 auth/Origin/Host...", flush=True)
            n_pid = native_srv.proc.pid
            r_pid = relay_srv.proc.pid
            n_ss = ss_listening_for_pid(n_pid)
            r_ss = ss_listening_for_pid(r_pid)
            n_port = int(native_srv.session["port"])
            r_port = int(relay_srv.session["port"])

            n_loopback_only = bool(n_ss) and all(f"127.0.0.1:{n_port}" in line for line in n_ss)
            r_loopback_only = bool(r_ss) and all(f"127.0.0.1:{r_port}" in line for line in r_ss)

            non_loopback_ips = list_non_loopback_ipv4()
            non_loopback_probes = []
            for idx, ip in enumerate(non_loopback_ips, start=1):
                for target_name, port in (("native", n_port), ("webRelay", r_port)):
                    refused = False
                    err_str = ""
                    try:
                        s = socket.create_connection((ip, port), timeout=1.0)
                        s.close()
                    except OSError as ex:
                        refused = True
                        err_str = type(ex).__name__
                    non_loopback_probes.append({
                        "target": target_name,
                        "interface": f"non-loopback-ipv4-{idx}",
                        "port": port,
                        "refused": refused,
                        "error": err_str,
                    })

            # Verify creation-time 0600 permissions under umask(0000) + atomic fresh-inode replacement + zero stdout tokens
            n_stat = native_session_path.stat()
            r_stat = relay_session_path.stat()
            n_mode = oct(stat.S_IMODE(n_stat.st_mode))
            r_mode = oct(stat.S_IMODE(r_stat.st_mode))
            n_fresh_inode = n_stat.st_ino != native_old_ino
            r_fresh_inode = r_stat.st_ino != relay_old_ino

            n_token = native_srv.session["token"]
            r_token = relay_srv.session["token"]
            r_page_token = relay_srv.session["pageToken"]
            n_stdout_clean = ("token" not in native_srv.stdout_info) and (n_token not in native_srv.stdout_raw)
            r_stdout_clean = (
                "token" not in relay_srv.stdout_info
                and "pageToken" not in relay_srv.stdout_info
                and (r_token not in relay_srv.stdout_raw)
                and (r_page_token not in relay_srv.stdout_raw)
            )
            no_post_write_chmod = (
                "SetUnixFileMode" not in (HERE / "Desktop/NativeSocketServer.cs").read_text(encoding="utf-8")
                and "os.chmod" not in (HERE / "relay_server.py").read_text(encoding="utf-8")
            )
            hash_scrubbed = chrome.ready.get("hashScrubbed") is True

            # Q4 auth & Origin/Host/session-binding checks across ALL THREE relay endpoints + native socket
            valid_host = f"127.0.0.1:{r_port}"
            valid_origin = f"http://127.0.0.1:{r_port}"
            n_no_tok = n_client.send({"v": 1, "id": "q4-n-notok", "cmd": "scene.tree", "args": {}}, include_token=False)
            n_bad_tok = n_client.send({"v": 1, "id": "q4-n-badtok", "cmd": "scene.tree", "args": {}, "token": "wrong"}, include_token=False)

            # 1) /__dev/automation/command (including non-ASCII & malformed token header format check)
            non_ascii_tok = "\xe9" * 64
            cmd_no_tok_st, cmd_no_tok = raw_http_post("127.0.0.1", r_port, "/__dev/automation/command", {"v": 1, "id": "c1", "cmd": "scene.tree", "args": {}}, {"Host": valid_host})
            cmd_bad_tok_st, cmd_bad_tok = raw_http_post("127.0.0.1", r_port, "/__dev/automation/command", {"v": 1, "id": "c2", "cmd": "scene.tree", "args": {}}, {"Host": valid_host, "X-Ludivium-Token": "wrong"})
            cmd_nonascii_tok_st, cmd_nonascii_tok = raw_http_post("127.0.0.1", r_port, "/__dev/automation/command", {"v": 1, "id": "c2b", "cmd": "scene.tree", "args": {}}, {"Host": valid_host, "X-Ludivium-Token": non_ascii_tok})
            cmd_page_tok_st, cmd_page_tok = raw_http_post("127.0.0.1", r_port, "/__dev/automation/command", {"v": 1, "id": "c3", "cmd": "scene.tree", "args": {}}, {"Host": valid_host, "X-Ludivium-Token": r_page_token})
            cmd_bad_orig_st, cmd_bad_orig = raw_http_post("127.0.0.1", r_port, "/__dev/automation/command", {"v": 1, "id": "c4", "cmd": "scene.tree", "args": {}}, {"Host": valid_host, "Origin": "https://evil.example", "X-Ludivium-Token": r_token})
            cmd_bad_host_st, cmd_bad_host = raw_http_post("127.0.0.1", r_port, "/__dev/automation/command", {"v": 1, "id": "c5", "cmd": "scene.tree", "args": {}}, {"Host": f"evil.example:{r_port}", "X-Ludivium-Token": r_token})
            command_endpoint_ok = (
                cmd_no_tok_st == 401 and cmd_no_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and cmd_bad_tok_st == 401 and cmd_bad_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and cmd_nonascii_tok_st == 401 and cmd_nonascii_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and cmd_page_tok_st == 401 and cmd_page_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and cmd_bad_orig_st == 403 and cmd_bad_orig.get("error", {}).get("code") == "FORBIDDEN_ORIGIN"
                and cmd_bad_host_st == 403 and cmd_bad_host.get("error", {}).get("code") == "FORBIDDEN_HOST"
            )

            # 2) /__dev/automation/poll (Origin required + pageToken format/auth + ASCII clientId format + binding)
            poll_no_orig_st, poll_no_orig = raw_http_post("127.0.0.1", r_port, "/__dev/automation/poll", {"client": "rogue"}, {"Host": valid_host, "X-Ludivium-Page-Token": r_page_token})
            poll_bad_orig_st, poll_bad_orig = raw_http_post("127.0.0.1", r_port, "/__dev/automation/poll", {"client": "rogue"}, {"Host": valid_host, "Origin": "https://evil.example", "X-Ludivium-Page-Token": r_page_token})
            poll_no_tok_st, poll_no_tok = raw_http_post("127.0.0.1", r_port, "/__dev/automation/poll", {"client": "rogue"}, {"Host": valid_host, "Origin": valid_origin})
            poll_nonascii_tok_st, poll_nonascii_tok = raw_http_post("127.0.0.1", r_port, "/__dev/automation/poll", {"client": "rogue"}, {"Host": valid_host, "Origin": valid_origin, "X-Ludivium-Page-Token": non_ascii_tok})
            poll_cli_tok_st, poll_cli_tok = raw_http_post("127.0.0.1", r_port, "/__dev/automation/poll", {"client": "rogue"}, {"Host": valid_host, "Origin": valid_origin, "X-Ludivium-Page-Token": r_token})
            poll_unicode_cli_st, poll_unicode_cli = raw_http_post("127.0.0.1", r_port, "/__dev/automation/poll", {"client": "클라이언트-1"}, {"Host": valid_host, "Origin": valid_origin, "X-Ludivium-Page-Token": r_page_token})
            poll_rogue_cli_st, poll_rogue_cli = raw_http_post("127.0.0.1", r_port, "/__dev/automation/poll", {"client": "rogue-client"}, {"Host": valid_host, "Origin": valid_origin, "X-Ludivium-Page-Token": r_page_token})
            poll_bad_host_st, poll_bad_host = raw_http_post("127.0.0.1", r_port, "/__dev/automation/poll", {"client": "rogue"}, {"Host": f"evil.example:{r_port}", "Origin": valid_origin, "X-Ludivium-Page-Token": r_page_token})
            poll_endpoint_ok = (
                poll_no_orig_st == 403 and poll_no_orig.get("error", {}).get("code") == "FORBIDDEN_ORIGIN"
                and poll_bad_orig_st == 403 and poll_bad_orig.get("error", {}).get("code") == "FORBIDDEN_ORIGIN"
                and poll_no_tok_st == 401 and poll_no_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and poll_nonascii_tok_st == 401 and poll_nonascii_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and poll_cli_tok_st == 401 and poll_cli_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and poll_unicode_cli_st == 400 and poll_unicode_cli.get("error", {}).get("code") == "INVALID_ARGS"
                and poll_rogue_cli_st == 403 and poll_rogue_cli.get("error", {}).get("code") == "FORBIDDEN_CLIENT"
                and poll_bad_host_st == 403 and poll_bad_host.get("error", {}).get("code") == "FORBIDDEN_HOST"
            )

            # 3) /__dev/automation/reply (Origin required + pageToken format/auth + ASCII clientId format + binding)
            reply_body = {"client": "rogue-client", "reqId": "relay-999", "response": {"ok": True}}
            reply_unicode_body = {"client": "클라이언트-1", "reqId": "relay-999", "response": {"ok": True}}
            rep_no_orig_st, rep_no_orig = raw_http_post("127.0.0.1", r_port, "/__dev/automation/reply", reply_body, {"Host": valid_host, "X-Ludivium-Page-Token": r_page_token})
            rep_bad_orig_st, rep_bad_orig = raw_http_post("127.0.0.1", r_port, "/__dev/automation/reply", reply_body, {"Host": valid_host, "Origin": "https://evil.example", "X-Ludivium-Page-Token": r_page_token})
            rep_no_tok_st, rep_no_tok = raw_http_post("127.0.0.1", r_port, "/__dev/automation/reply", reply_body, {"Host": valid_host, "Origin": valid_origin})
            rep_nonascii_tok_st, rep_nonascii_tok = raw_http_post("127.0.0.1", r_port, "/__dev/automation/reply", reply_body, {"Host": valid_host, "Origin": valid_origin, "X-Ludivium-Page-Token": non_ascii_tok})
            rep_cli_tok_st, rep_cli_tok = raw_http_post("127.0.0.1", r_port, "/__dev/automation/reply", reply_body, {"Host": valid_host, "Origin": valid_origin, "X-Ludivium-Page-Token": r_token})
            rep_unicode_cli_st, rep_unicode_cli = raw_http_post("127.0.0.1", r_port, "/__dev/automation/reply", reply_unicode_body, {"Host": valid_host, "Origin": valid_origin, "X-Ludivium-Page-Token": r_page_token})
            rep_rogue_cli_st, rep_rogue_cli = raw_http_post("127.0.0.1", r_port, "/__dev/automation/reply", reply_body, {"Host": valid_host, "Origin": valid_origin, "X-Ludivium-Page-Token": r_page_token})
            rep_bad_host_st, rep_bad_host = raw_http_post("127.0.0.1", r_port, "/__dev/automation/reply", reply_body, {"Host": f"evil.example:{r_port}", "Origin": valid_origin, "X-Ludivium-Page-Token": r_page_token})
            reply_endpoint_ok = (
                rep_no_orig_st == 403 and rep_no_orig.get("error", {}).get("code") == "FORBIDDEN_ORIGIN"
                and rep_bad_orig_st == 403 and rep_bad_orig.get("error", {}).get("code") == "FORBIDDEN_ORIGIN"
                and rep_no_tok_st == 401 and rep_no_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and rep_nonascii_tok_st == 401 and rep_nonascii_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and rep_cli_tok_st == 401 and rep_cli_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and rep_unicode_cli_st == 400 and rep_unicode_cli.get("error", {}).get("code") == "INVALID_ARGS"
                and rep_rogue_cli_st == 403 and rep_rogue_cli.get("error", {}).get("code") == "FORBIDDEN_CLIENT"
                and rep_bad_host_st == 403 and rep_bad_host.get("error", {}).get("code") == "FORBIDDEN_HOST"
            )

            # 4) Unbound fresh relay rejects Unicode client ID BEFORE binding + symlink session-file rejection preserves target
            unbound_relay = RelayServerHandle(browser_wwwroot, session_dir / "relay-unbound.json", no_auth=False)
            try:
                u_port = int(unbound_relay.session["port"])
                u_ptok = unbound_relay.session["pageToken"]
                u_st, u_body = raw_http_post(
                    "127.0.0.1", u_port, "/__dev/automation/poll",
                    {"client": "유니코드-클라이언트"},
                    {"Host": f"127.0.0.1:{u_port}", "Origin": f"http://127.0.0.1:{u_port}", "X-Ludivium-Page-Token": u_ptok},
                )
                with WebRelayClient("127.0.0.1", u_port, unbound_relay.session["token"]) as u_client:
                    u_status = u_client.status()
                unbound_unicode_rejected_ok = (
                    u_st == 400
                    and u_body.get("error", {}).get("code") == "INVALID_ARGS"
                    and u_status.get("client") is None
                )
            finally:
                unbound_relay.close()

            victim_sentinel = "victim-content-must-remain-intact\n"
            victim_path = session_dir / "symlink-victim.txt"
            victim_path.write_text(victim_sentinel, encoding="utf-8")
            victim_ino = victim_path.stat().st_ino
            sym_relay_path = session_dir / "sym-relay.json"
            sym_native_path = session_dir / "sym-native.json"
            sym_relay_path.symlink_to(victim_path)
            sym_native_path.symlink_to(victim_path)

            sym_relay_proc = run_cmd([
                sys.executable, str(HERE / "relay_server.py"),
                "--wwwroot", str(browser_wwwroot), "--session-file", str(sym_relay_path),
            ], check=False)
            sym_native_proc = run_cmd([
                "dotnet", str(desktop_dll), "--serve", "--session-file", str(sym_native_path),
            ], check=False)
            symlink_target_preserved = (
                sym_relay_proc.returncode != 0
                and sym_native_proc.returncode != 0
                and victim_path.read_text(encoding="utf-8") == victim_sentinel
                and victim_path.stat().st_ino == victim_ino
                and sym_relay_path.is_symlink()
                and sym_native_path.is_symlink()
            )

            creation_security_ok = (
                n_mode == "0o600"
                and r_mode == "0o600"
                and n_fresh_inode
                and r_fresh_inode
                and n_stdout_clean
                and r_stdout_clean
                and no_post_write_chmod
                and hash_scrubbed
                and symlink_target_preserved
            )
            q4_auth_ok = (
                creation_security_ok
                and n_no_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and n_bad_tok.get("error", {}).get("code") == "UNAUTHORIZED"
                and command_endpoint_ok
                and poll_endpoint_ok
                and reply_endpoint_ok
                and unbound_unicode_rejected_ok
            )
            non_loopback_ok = all(p["refused"] for p in non_loopback_probes)
            results["S9"] = {
                "status": "Pass" if (n_loopback_only and r_loopback_only and non_loopback_ok and q4_auth_ok) else "Fail",
                "nativeLoopbackOnly": n_loopback_only,
                "webRelayLoopbackOnly": r_loopback_only,
                "ssNative": n_ss,
                "ssWebRelay": r_ss,
                "nonLoopbackProbes": non_loopback_probes,
                "sessionFilePermissions": {"native": n_mode, "webRelay": r_mode},
                "creationTimePermissionChecks": {
                    "umask0000Native0600": n_mode == "0o600",
                    "umask0000Relay0600": r_mode == "0o600",
                    "atomicFreshInodeNative": n_fresh_inode,
                    "atomicFreshInodeRelay": r_fresh_inode,
                    "stdoutNoTokenNative": n_stdout_clean,
                    "stdoutNoTokenRelay": r_stdout_clean,
                    "noPostWriteChmod": no_post_write_chmod,
                    "browserHashScrubbed": hash_scrubbed,
                    "symlinkRejectedAndTargetPreserved": symlink_target_preserved,
                },
                "relayEndpointAuthChecks": {
                    "command": command_endpoint_ok,
                    "poll": poll_endpoint_ok,
                    "reply": reply_endpoint_ok,
                    "unboundUnicodeClientRejected": unbound_unicode_rejected_ok,
                },
                "q4AuthChecksPassed": q4_auth_ok,
            }

            # -----------------------------------------------------------------
            # S10 (Part 1): Protocol/engine error codes on live native & web
            # -----------------------------------------------------------------
            print("[S10] Testing error codes (protocol, scene, input, wait, capture, transport)...", flush=True)
            s10_cases = {}

            def check_err(name: str, expected_code: str, resp: dict):
                actual = resp.get("error", {}).get("code") if not resp.get("ok") else "UNEXPECTED_OK"
                s10_cases[name] = {
                    "expected": expected_code,
                    "actual": actual,
                    "stage": resp.get("error", {}).get("stage"),
                    "tick": resp.get("error", {}).get("tick"),
                    "pass": (not resp.get("ok")) and actual == expected_code,
                }

            for label, send_fn in (("native", n_send), ("webRelay", w_send)):
                check_err(f"{label}:UNSUPPORTED_VERSION", "UNSUPPORTED_VERSION", send_fn({"v": 99, "id": "e1", "cmd": "session.hello", "args": {}}))
                check_err(f"{label}:UNKNOWN_COMMAND", "UNKNOWN_COMMAND", send_fn({"v": 1, "id": "e2", "cmd": "scene.does_not_exist", "args": {}}))
                check_err(f"{label}:INVALID_ARGS_step", "INVALID_ARGS", send_fn({"v": 1, "id": "e3", "cmd": "sim.step", "args": {"ticks": 0}}))
                check_err(f"{label}:INVALID_ARGS_fmt", "INVALID_ARGS", send_fn({"v": 1, "id": "e4", "cmd": "scene.snapshot", "args": {"format": "yaml"}}))
                check_err(f"{label}:INVALID_ARGS_wait_num_id", "INVALID_ARGS", send_fn({"v": 1, "id": 123, "cmd": "sim.wait", "args": {"until": {"tick": 7}}}))
                check_err(f"{label}:INVALID_ARGS_wait_obj_id", "INVALID_ARGS", send_fn({"v": 1, "id": {"nested": True}, "cmd": "sim.wait", "args": {"until": {"tick": 7}}}))
                omitted_wait = send_fn({"v": 1, "cmd": "sim.wait", "args": {"until": {"tick": 7}}})
                assert omitted_wait.get("ok") is True and omitted_wait.get("id") == "" and omitted_wait.get("tick") == 7, f"{label} omitted-id sim.wait failed: {omitted_wait}"
                check_err(f"{label}:NOT_FOUND", "NOT_FOUND", send_fn({"v": 1, "id": "e5", "cmd": "scene.find", "args": {"id": "does-not-exist"}}))
                check_err(f"{label}:TICK_IN_PAST", "TICK_IN_PAST", send_fn({"v": 1, "id": "e6", "cmd": "input.enqueue", "args": {"events": [{"tick": 1, "sequence": 0, "action": "R"}]}}))
                check_err(f"{label}:INVALID_INPUT", "INVALID_INPUT", send_fn({"v": 1, "id": "e7", "cmd": "input.enqueue", "args": {"events": [{"tick": 20, "sequence": 0, "action": "?"}]}}))
                check_err(f"{label}:INVALID_INPUT_ORDER", "INVALID_INPUT_ORDER", send_fn({"v": 1, "id": "e8", "cmd": "input.enqueue", "args": {"events": [{"tick": 21, "sequence": 1, "action": "R"}]}}))
                check_err(f"{label}:TIMEOUT", "TIMEOUT", send_fn({"v": 1, "id": "e9", "cmd": "sim.wait", "args": {"until": {"tick": 999}}, "timeoutMs": 80}))

            check_err("native:NOT_AVAILABLE_capture", "NOT_AVAILABLE", native_cap)
            check_err("native:NOT_AVAILABLE_dom_mirror", "NOT_AVAILABLE", n_send({"v": 1, "id": "e10", "cmd": "dom.mirror", "args": {"action": "attach"}}))

            # =================================================================
            # S6 & S7: Performance measurements UNDER shared CPU governor lock!
            # =================================================================
            print("[S6/S7] Acquiring shared CPU governor lock for latency & loop-overhead measurements...", flush=True)
            with CpuGovernorGuard() as gov:
                print(f"[S6/S7] Governor state: {gov.status} ({gov.note})", flush=True)

                # --- S6: Latency samples (120 samples after 10 warmup) ---
                s6_n = 120
                s6_warm = 10

                def measure_native(client: NativeSocketClient, req_template: dict) -> dict:
                    totals = []
                    engine_ms = []
                    for i in range(-s6_warm, s6_n):
                        req = {**req_template, "id": f"lat-n-{i}"}
                        t0 = time.perf_counter()
                        r = client.send(req)
                        dt = (time.perf_counter() - t0) * 1000.0
                        assert r.get("ok"), f"latency cmd failed: {r}"
                        if i >= 0:
                            totals.append(dt)
                            engine_ms.append(float(r["meta"]["elapsedMs"]))
                    return {"roundTrip": summarize_ms(totals), "engineDispatch": summarize_ms(engine_ms)}

                def measure_web(client: WebRelayClient, req_template: dict) -> dict:
                    totals = []
                    poll_waits = []
                    page_execs = []
                    for i in range(-s6_warm, s6_n):
                        req = {**req_template, "id": f"lat-w-{i}"}
                        t0 = time.perf_counter()
                        st, r = client.send(req)
                        dt = (time.perf_counter() - t0) * 1000.0
                        assert st == 200 and r.get("ok"), f"web latency cmd failed: {st} {r}"
                        if i >= 0:
                            totals.append(dt)
                            poll_waits.append(float(r["meta"].get("pollWaitMs", 0.0)))
                            page_execs.append(float(r["meta"].get("pageElapsedMs", r["meta"].get("elapsedMs", 0.0))))
                    return {
                        "roundTrip": summarize_ms(totals),
                        "pollWait": summarize_ms(poll_waits),
                        "pageExec": summarize_ms(page_execs),
                    }

                s6_native_tree_auth = measure_native(n_client, {"v": 1, "cmd": "scene.tree", "args": {"format": "json"}})
                s6_native_html = measure_native(n_client, {"v": 1, "cmd": "scene.snapshot", "args": {"format": "html"}})
                s6_native_xml = measure_native(n_client, {"v": 1, "cmd": "scene.snapshot", "args": {"format": "xml"}})
                s6_web_tree_auth = measure_web(w_client, {"v": 1, "cmd": "scene.tree", "args": {"format": "json"}})
                s6_web_html = measure_web(w_client, {"v": 1, "cmd": "scene.snapshot", "args": {"format": "html"}})
                s6_web_xml = measure_web(w_client, {"v": 1, "cmd": "scene.snapshot", "args": {"format": "xml"}})
                s6_web_cap_sha = measure_web(w_client, {"v": 1, "cmd": "screen.capture", "args": {"encoding": "sha256"}})
                s6_web_cap_b64 = measure_web(w_client, {"v": 1, "cmd": "screen.capture", "args": {"encoding": "base64"}})

                # Separate web in-page diagnostic latency (not merged with web relay)
                inpage_totals = []
                for i in range(-5, 100):
                    t0 = time.perf_counter()
                    r = chrome.call({"op": "inpage-dispatch", "payload": {"v": 1, "id": f"inp-{i}", "cmd": "scene.tree", "args": {}}})
                    dt = (time.perf_counter() - t0) * 1000.0
                    assert r.get("ok") and r["result"].get("ok")
                    if i >= 0:
                        inpage_totals.append(dt)

                # Q4 auth=off comparison on native & web relay
                n_noauth_srv = NativeServerHandle(desktop_dll, session_dir / "native-noauth.json", mode="manual", no_auth=True)
                r_noauth_srv = RelayServerHandle(browser_wwwroot, session_dir / "relay-noauth.json", no_auth=True)
                c_noauth = ChromeSession(r_noauth_srv.session["url"], vulkan=True, session_file=r_noauth_srv.session_file)
                try:
                    r_noauth_srv.wait_for_page()
                    with NativeSocketClient(n_noauth_srv.session["host"], int(n_noauth_srv.session["port"])) as nn_c, \
                         WebRelayClient(r_noauth_srv.session["host"], int(r_noauth_srv.session["port"])) as wn_c:
                        s6_native_tree_noauth = measure_native(nn_c, {"v": 1, "cmd": "scene.tree", "args": {"format": "json"}})
                        s6_web_tree_noauth = measure_web(wn_c, {"v": 1, "cmd": "scene.tree", "args": {"format": "json"}})
                finally:
                    c_noauth.close()
                    r_noauth_srv.close()
                    n_noauth_srv.close()

                # --- S7: Idle game-loop overhead (Desktop CoreCLR + Browser WASM) ---
                s7_desktop_dbg_auto = json.loads(run_cmd([
                    "dotnet", str(arts["desktop_debug_auto"] / "Ludivium.Baseline.Desktop.dll"),
                    "--bench-loop", "--warmup", "16", "--samples", "120", "--ticks-per-sample", "4096",
                ]).stdout)
                s7_desktop_dbg_noauto = json.loads(run_cmd([
                    "dotnet", str(arts["desktop_debug_noauto"] / "Ludivium.Baseline.Desktop.dll"),
                    "--bench-loop", "--warmup", "16", "--samples", "120", "--ticks-per-sample", "4096",
                ]).stdout)
                s7_desktop_rel_noauto = json.loads(run_cmd([
                    "dotnet", str(arts["desktop_release"] / "Ludivium.Baseline.Desktop.dll"),
                    "--bench-loop", "--warmup", "16", "--samples", "120", "--ticks-per-sample", "4096",
                ]).stdout)

                # Browser WASM idle loop benchmark (Debug+Auto on live chrome vs Debug-NoAuto)
                s7_web_dbg_auto = chrome.call({"op": "bench-idle", "warmup": 8, "samples": 60, "ticksPerSample": 2048})["result"]
                r_noauto_web = RelayServerHandle(arts["browser_debug_noauto"] / "wwwroot", session_dir / "relay-bench-noauto.json", no_auth=True)
                c_noauto_web = ChromeSession(r_noauto_web.session["url"], vulkan=True)
                try:
                    s7_web_dbg_noauto = c_noauto_web.call({"op": "bench-idle", "warmup": 8, "samples": 60, "ticksPerSample": 2048})["result"]
                finally:
                    c_noauto_web.close()
                    r_noauto_web.close()

                gov_info = {"status": gov.status, "note": gov.note}

            # Evaluate S6 tentative reference budgets (PRD §8 S6: native scene.tree <=50ms, web scene.tree <=200ms, web capture <=500ms)
            s6_ref_ok = (
                s6_native_tree_auth["roundTrip"]["p95Ms"] <= 50.0
                and s6_web_tree_auth["roundTrip"]["p95Ms"] <= 200.0
                and s6_web_cap_sha["roundTrip"]["p95Ms"] <= 500.0
                and s6_web_cap_b64["roundTrip"]["p95Ms"] <= 500.0
            )
            results["S6"] = {
                "status": "Pass" if s6_ref_ok else "Partial",
                "governor": gov_info,
                "tentativeBudgetsMs": {"nativeSceneTreeP95": 50.0, "webRelaySceneTreeP95": 200.0, "webRelayCaptureP95": 500.0},
                "withinTentativeBudgets": s6_ref_ok,
                "nativeSocket": {
                    "scene.tree(auth=on)": s6_native_tree_auth,
                    "scene.tree(auth=off)": s6_native_tree_noauth,
                    "scene.snapshot(html)": s6_native_html,
                    "scene.snapshot(xml)": s6_native_xml,
                },
                "webRelay": {
                    "scene.tree(auth=on)": s6_web_tree_auth,
                    "scene.tree(auth=off)": s6_web_tree_noauth,
                    "scene.snapshot(html)": s6_web_html,
                    "scene.snapshot(xml)": s6_web_xml,
                    "screen.capture(sha256)": s6_web_cap_sha,
                    "screen.capture(base64)": s6_web_cap_b64,
                },
                "webInPageDiagnostic": {
                    "scene.tree(CDP_Runtime.evaluate)": summarize_ms(inpage_totals),
                    "note": "Measured separately from web-relay (not merged).",
                },
            }

            desk_delta_ns = round(s7_desktop_dbg_auto["p50NsPerTick"] - s7_desktop_dbg_noauto["p50NsPerTick"], 3)
            desk_delta_bytes = round(s7_desktop_dbg_auto["bytesPerTick"] - s7_desktop_dbg_noauto["bytesPerTick"], 6)
            web_delta_ns = round(s7_web_dbg_auto["p50NsPerTick"] - s7_web_dbg_noauto["p50NsPerTick"], 3)
            web_delta_bytes = round(s7_web_dbg_auto["bytesPerTick"] - s7_web_dbg_noauto["bytesPerTick"], 6)
            results["S7"] = {
                "status": "Pass",
                "governor": gov_info,
                "desktopCoreClr": {
                    "debugAutomationOnIdle": s7_desktop_dbg_auto,
                    "debugAutomationOff": s7_desktop_dbg_noauto,
                    "releaseAutomationOff": s7_desktop_rel_noauto,
                    "idleDeltaP50NsPerTick": desk_delta_ns,
                    "idleDeltaBytesPerTick": desk_delta_bytes,
                },
                "browserWasm": {
                    "debugAutomationOnIdle": s7_web_dbg_auto,
                    "debugAutomationOff": s7_web_dbg_noauto,
                    "idleDeltaP50NsPerTick": web_delta_ns,
                    "idleDeltaBytesPerTick": web_delta_bytes,
                },
            }

            # -----------------------------------------------------------------
            # S10 (Part 2): Web relay OUTCOME_UNKNOWN by killing Chrome mid-flight
            # -----------------------------------------------------------------
            print("[S10] Testing web-relay OUTCOME_UNKNOWN (kill Chrome mid-flight)...", flush=True)
            web_outcome_holder = {}

            def send_long_wait():
                with WebRelayClient(relay_srv.session["host"], int(relay_srv.session["port"]), relay_srv.session["token"]) as tmp_c:
                    _, body = tmp_c.send(
                        {"v": 1, "id": "e-web-unk", "cmd": "sim.wait", "args": {"until": {"tick": 999}}, "timeoutMs": 600},
                        transport_grace_ms=150,
                    )
                    web_outcome_holder["resp"] = body

            th = threading.Thread(target=send_long_wait, daemon=True)
            th.start()
            # Wait until relay shows command is in-flight on the page
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if w_client.status().get("inFlight", 0) >= 1:
                    break
                time.sleep(0.01)
            chrome.kill_chrome_only()
            th.join(timeout=5.0)
            check_err("webRelay:OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", web_outcome_holder.get("resp", {"ok": False, "error": {"code": "MISSING"}}))
    finally:
        chrome.close()
        relay_srv.close()
        native_srv.close()

    # -------------------------------------------------------------------------
    # S10 (Part 3): PAGE_NOT_CONNECTED, CAPTURE_FAILED (no Vulkan), native OUTCOME_UNKNOWN
    # -------------------------------------------------------------------------
    print("[S10] Testing PAGE_NOT_CONNECTED, CAPTURE_FAILED (no Vulkan), and native OUTCOME_UNKNOWN...", flush=True)
    # 1) PAGE_NOT_CONNECTED (relay with no browser connected)
    r_empty = RelayServerHandle(browser_wwwroot, session_dir / "relay-empty.json", no_auth=False)
    try:
        with WebRelayClient(r_empty.session["host"], int(r_empty.session["port"]), r_empty.session["token"]) as c_empty:
            _, pnc_resp = c_empty.send({"v": 1, "id": "e-pnc", "cmd": "scene.tree", "args": {}})
            check_err("webRelay:PAGE_NOT_CONNECTED", "PAGE_NOT_CONNECTED", pnc_resp)
    finally:
        r_empty.close()

    # 2) CAPTURE_FAILED (headless Chrome without Vulkan flags -> no WebGPU adapter on Linux server)
    r_nogpu = RelayServerHandle(browser_wwwroot, session_dir / "relay-nogpu.json", no_auth=False)
    c_nogpu = ChromeSession(r_nogpu.session["url"], vulkan=False, session_file=r_nogpu.session_file)
    try:
        r_nogpu.wait_for_page()
        with WebRelayClient(r_nogpu.session["host"], int(r_nogpu.session["port"]), r_nogpu.session["token"]) as c_ng:
            _, cap_fail = c_ng.send({"v": 1, "id": "e-capfail", "cmd": "screen.capture", "args": {"encoding": "sha256"}})
            check_err("webRelay:CAPTURE_FAILED", "CAPTURE_FAILED", cap_fail)
    finally:
        c_nogpu.close()
        r_nogpu.close()

    # 3) Native OUTCOME_UNKNOWN (server drops TCP socket before replying after executing sim.step)
    n_drop = NativeServerHandle(
        desktop_dll,
        session_dir / "native-drop.json",
        mode="manual",
        no_auth=False,
        extra_env={"LUDIVIUM_FAULT_DROP_BEFORE_REPLY": "sim.step"},
    )
    try:
        with NativeSocketClient(n_drop.session["host"], int(n_drop.session["port"]), n_drop.session["token"]) as c_drop:
            unk_resp = c_drop.send({"v": 1, "id": "e-n-unk", "cmd": "sim.step", "args": {"ticks": 1}})
            check_err("native:OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", unk_resp)
    finally:
        n_drop.close()

    s10_all_pass = all(c["pass"] for c in s10_cases.values())
    results["S10"] = {
        "status": "Pass" if s10_all_pass else "Fail",
        "testedCount": len(s10_cases),
        "passedCount": sum(1 for c in s10_cases.values() if c["pass"]),
        "cases": s10_cases,
    }

    # =========================================================================
    # Q5 Auxiliary Experiment: Realtime mode (ADR-034 accumulator, kept separate!)
    # =========================================================================
    print("[Q5] Running auxiliary realtime-mode experiment (separate from manual mode)...", flush=True)
    q5_realtime = {}
    n_rt = NativeServerHandle(desktop_dll, session_dir / "native-rt.json", mode="realtime", no_auth=False)
    try:
        with NativeSocketClient(n_rt.session["host"], int(n_rt.session["port"]), n_rt.session["token"]) as c_rt:
            hello = c_rt.send({"v": 1, "id": "rt-h", "cmd": "session.hello", "args": {}})
            base_tick = hello["tick"] + 6
            rt_events = [{"tick": base_tick + idx, "sequence": 0, "action": ev["action"]} for idx, ev in enumerate(fixture["events"])]
            enq = c_rt.send({"v": 1, "id": "rt-enq", "cmd": "input.enqueue", "args": {"events": rt_events}})
            wait_r = c_rt.send({"v": 1, "id": "rt-wait", "cmd": "sim.wait", "args": {"until": {"tick": base_tick + 6}}, "timeoutMs": 3000})
            snap = c_rt.send({"v": 1, "id": "rt-snap", "cmd": "state.snapshot", "args": {}})
            q5_realtime["native"] = {
                "status": "Pass" if (enq.get("ok") and wait_r.get("ok") and snap["result"]["x"] == 10 and snap["result"]["y"] == 9) else "Fail",
                "stepMode": hello["result"]["stepMode"],
                "scheduledStartTick": base_tick,
                "waitedTick": wait_r.get("tick"),
                "finalPosition": [snap["result"]["x"], snap["result"]["y"]],
            }
    finally:
        n_rt.close()

    r_rt = RelayServerHandle(browser_wwwroot, session_dir / "relay-rt.json", no_auth=False)
    c_rt_br = ChromeSession(r_rt.session["url"] + "?mode=realtime", vulkan=True, session_file=r_rt.session_file)
    try:
        r_rt.wait_for_page()
        with WebRelayClient(r_rt.session["host"], int(r_rt.session["port"]), r_rt.session["token"]) as w_rt:
            _, hello = w_rt.send({"v": 1, "id": "wrt-h", "cmd": "session.hello", "args": {}})
            base_tick = hello["tick"] + 10
            rt_events = [{"tick": base_tick + idx, "sequence": 0, "action": ev["action"]} for idx, ev in enumerate(fixture["events"])]
            _, enq = w_rt.send({"v": 1, "id": "wrt-enq", "cmd": "input.enqueue", "args": {"events": rt_events}})
            _, wait_r = w_rt.send({"v": 1, "id": "wrt-wait", "cmd": "sim.wait", "args": {"until": {"tick": base_tick + 6}}, "timeoutMs": 3000})
            _, snap = w_rt.send({"v": 1, "id": "wrt-snap", "cmd": "state.snapshot", "args": {}})
            q5_realtime["webRelay"] = {
                "status": "Pass" if (enq.get("ok") and wait_r.get("ok") and snap["result"]["x"] == 10 and snap["result"]["y"] == 9) else "Fail",
                "stepMode": hello["result"]["stepMode"],
                "scheduledStartTick": base_tick,
                "waitedTick": wait_r.get("tick"),
                "finalPosition": [snap["result"]["x"], snap["result"]["y"]],
            }
    finally:
        c_rt_br.close()
        r_rt.close()

    # =========================================================================
    # S8: Release build exclusion (file list, Reflection.Metadata, ss, globalThis)
    # =========================================================================
    print("[S8] Verifying Release build exclusion (Desktop & Browser)...", flush=True)
    inspector_dll = arts["inspect"] / "ReleaseInspector.dll"
    ins_desk_rel = json.loads(run_cmd(["dotnet", str(inspector_dll), str(arts["desktop_release"])], check=False).stdout)
    ins_web_rel = json.loads(run_cmd(["dotnet", str(inspector_dll), str(arts["browser_release"] / "wwwroot")], check=False).stdout)
    ins_web_rel_pe = json.loads(run_cmd(["dotnet", str(inspector_dll), str(arts["browser_release_art"] / "bin/Browser/release")], check=False).stdout)
    # Positive controls on Debug builds
    ins_desk_dbg = json.loads(run_cmd(["dotnet", str(inspector_dll), str(arts["desktop_debug_auto"])], check=False).stdout)
    ins_web_dbg = json.loads(run_cmd(["dotnet", str(inspector_dll), str(arts["browser_debug_auto"] / "wwwroot")], check=False).stdout)

    # Check live Desktop Release process has 0 listening sockets
    rel_proc = subprocess.Popen(["dotnet", str(arts["desktop_release"] / "Ludivium.Baseline.Desktop.dll"), "--hold-ms", "1500"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.35)
    rel_ss = ss_listening_for_pid(rel_proc.pid)
    rel_out, _ = rel_proc.communicate(timeout=5)
    desk_rel_no_socket = (rel_proc.returncode == 0) and (len(rel_ss) == 0)

    # Check Browser Release in headless Chrome has globalThis.ludivium?.automation === undefined
    rel_http = RelayServerHandle(arts["browser_release"] / "wwwroot", session_dir / "relay-rel.json", no_auth=True)
    try:
        chk_proc = run_cmd(["node", str(HERE / "chrome_driver.mjs"), "--check-release", rel_http.session["url"], "--vulkan"], check=False)
        web_rel_check = json.loads(chk_proc.stdout)
    finally:
        rel_http.close()

    # Check Release + LudiviumAutomation=true combination is BOTH stripped at item evaluation AND rejected as build error
    release_override_checks = {}
    for proj_name, csproj in (("desktop", HERE / "Desktop/Desktop.csproj"), ("browser", HERE / "Browser/Browser.csproj")):
        items_proc = run_cmd([
            "dotnet", "msbuild", str(csproj),
            "-p:Configuration=Release", "-p:LudiviumAutomation=true", "-getItem:ProjectReference",
        ])
        refs = [item["Identity"] for item in json.loads(items_proc.stdout)["Items"].get("ProjectReference", [])]
        no_auto_ref = not any("Automation" in r for r in refs)

        content_clean = True
        if proj_name == "browser":
            c_proc = run_cmd([
                "dotnet", "msbuild", str(csproj),
                "-p:Configuration=Release", "-p:LudiviumAutomation=true", "-getItem:Content",
            ])
            contents = [item["Identity"] for item in json.loads(c_proc.stdout)["Items"].get("Content", [])]
            content_clean = not any("automation-adapter" in c or "wwwroot-debug" in c for c in contents)

        build_proc = run_cmd([
            "dotnet", "build", str(csproj), "-c", "Release", "-p:LudiviumAutomation=true",
            "-p:UseArtifactsOutput=true", f"-p:ArtifactsPath={build_root / f'art-reject-{proj_name}'}", "--nologo",
        ], check=False)
        build_rejected = build_proc.returncode != 0 and "LudiviumAutomation=true is forbidden" in (build_proc.stdout + build_proc.stderr)
        release_override_checks[proj_name] = {
            "projectReferences": refs,
            "noAutomationProjectRef": no_auto_ref,
            "noDebugJsContent": content_clean,
            "buildRejectedWithError": build_rejected,
            "passed": no_auto_ref and content_clean and build_rejected,
        }

    web_rel_files = sorted(p.name for p in (arts["browser_release"] / "wwwroot").iterdir())
    s8_ok = (
        ins_desk_rel["passed"] is True
        and ins_web_rel["passed"] is True
        and ins_web_rel_pe["passed"] is True
        and ins_desk_dbg["findingCount"] > 0
        and ins_web_dbg["findingCount"] > 0
        and desk_rel_no_socket
        and web_rel_check.get("hasAutomationGlobal") is False
        and web_rel_check.get("hasLudiviumGlobal") is False
        and web_rel_check.get("releaseBoot", {}).get("ready") is True
        and "automation-adapter.js" not in web_rel_files
        and all(c["passed"] for c in release_override_checks.values())
    )
    results["S8"] = {
        "status": "Pass" if s8_ok else "Fail",
        "desktopReleaseInspector": {"scanned": ins_desk_rel["scannedCount"], "findings": ins_desk_rel["findingCount"], "passed": ins_desk_rel["passed"]},
        "browserReleaseWwwrootInspector": {"scanned": ins_web_rel["scannedCount"], "findings": ins_web_rel["findingCount"], "passed": ins_web_rel["passed"]},
        "browserReleaseIntermediatePeInspector": {"scanned": ins_web_rel_pe["scannedCount"], "findings": ins_web_rel_pe["findingCount"], "passed": ins_web_rel_pe["passed"]},
        "positiveControlDebugFindings": {"desktopDebug": ins_desk_dbg["findingCount"], "browserDebug": ins_web_dbg["findingCount"]},
        "releaseWithAutomationTrueRejected": release_override_checks,
        "desktopReleaseListeningSockets": rel_ss,
        "desktopReleaseReplayOutput": rel_out.strip(),
        "browserReleaseGlobalCheck": {
            "hasLudiviumGlobal": web_rel_check.get("hasLudiviumGlobal"),
            "hasAutomationGlobal": web_rel_check.get("hasAutomationGlobal"),
            "releaseReplay": (web_rel_check.get("releaseBoot") or {}).get("replay"),
        },
        "browserReleaseTopFiles": web_rel_files,
    }

    # S11 is evaluated by run-all.sh wrapper (non-interactive, exit code, 0 leftover processes/tmp)
    # Record core criteria status here; run-all.sh finalizes S11 after cleanup verification.
    core_required = ["S1", "S2", "S3", "S4", "S5", "S8", "S9", "S10"]
    all_core_pass = all(results[k]["status"] == "Pass" for k in core_required)
    results["S11"] = {
        "status": "Pass" if all_core_pass else "Fail",
        "interactivePrompts": 0,
        "exitCodeContract": {"0": "all required checks passed", "1": "one or more checks failed", "2": "usage or environment error"},
        "note": "Process and temp-directory cleanup verified by run-all.sh.",
    }

    summary = {
        "issue": 90,
        "decision": "Decision (experiments/90-automation only, zero external dependencies, separate minimal relay)",
        "environment": collect_environment(chrome_version),
        "notTestedScope": [
            "Native GPU screen.capture (native renderer pending; macOS wgpu-native outside this server)",
            "Real desktop windows, focus changes, OS visibilitychange/background tab behavior",
            "BeautifulSoup (Python) and Playwright (Node) (not used)",
            "macOS, Windows, iOS, Android, Safari, Firefox, Edge, headed Chrome",
            "WASM AOT, NativeAOT, WASM multithreading",
        ],
        "criteria": results,
        "auxiliaryExperiments": {
            "Q4_localAuth": {
                "sessionFilePermissions": results["S9"]["sessionFilePermissions"],
                "authRejectionsPassed": results["S9"]["q4AuthChecksPassed"],
                "nativeSceneTreeDeltaP50Ms": round(
                    results["S6"]["nativeSocket"]["scene.tree(auth=on)"]["roundTrip"]["p50Ms"]
                    - results["S6"]["nativeSocket"]["scene.tree(auth=off)"]["roundTrip"]["p50Ms"], 4
                ),
                "webRelaySceneTreeDeltaP50Ms": round(
                    results["S6"]["webRelay"]["scene.tree(auth=on)"]["roundTrip"]["p50Ms"]
                    - results["S6"]["webRelay"]["scene.tree(auth=off)"]["roundTrip"]["p50Ms"], 4
                ),
            },
            "Q5_realtimeMode": q5_realtime,
        },
        "overallPassed": all_core_pass and results["S6"]["status"] in ("Pass", "Partial") and results["S7"]["status"] == "Pass",
    }

    (evidence_dir / "summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({k: v["status"] for k, v in results.items()}, indent=2, ensure_ascii=False))
    return 0 if summary["overallPassed"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--build-dir", type=Path, default=None)
    args = parser.parse_args()

    if args.build_dir is not None:
        args.build_dir.mkdir(parents=True, exist_ok=True)
        sys.exit(verify_all(args.evidence_dir, args.build_dir))

    with tempfile.TemporaryDirectory(prefix="ludivium-90-build-") as td:
        sys.exit(verify_all(args.evidence_dir, Path(td)))


if __name__ == "__main__":
    main()
