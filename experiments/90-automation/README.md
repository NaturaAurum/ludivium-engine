# Built-in automation proof of concept

An experimental, minimal proof of concept for engine-built-in automation: an external agent or script inspects and steps a running game through one JSON protocol, over a native loopback socket or a browser relay.

> **Experimental, debug-only.** Command names (`scene.tree`, `input.enqueue`, ...), the `v: 1` JSON envelope, transport, authentication and stepping modes are experiments, not a product API or CLI contract. Automation is compiled in only for `Debug` with `LudiviumAutomation=true`; `Release` builds exclude the code, and building `Release` with `LudiviumAutomation=true` is a build error. Servers bind to `127.0.0.1` only. Do not ship or expose Debug builds.

## Layout

| Path | Role |
|---|---|
| `Core/` | Single-threaded baseline simulation session; shares `../32-conformance/Core.cs`. Does not reference the automation assembly. |
| `Automation/` | Protocol, HTML/XML snapshot serializer, and tick-boundary command dispatcher. References `Core` only. |
| `Desktop/` | Native host. In Debug it adds a loopback JSONL TCP server (`--serve`). |
| `Browser/` | Single-threaded `browser-wasm` host. Reuses `../32-conformance/fixture.json`, `../browser-loop/wwwroot/sprite.svg`, `../webgpu/wwwroot/{scene.wgsl,renderer.js}`. Debug adds `wwwroot-debug/automation-adapter.js`; Release publishes `wwwroot-release/main.js` only. |
| `relay_server.py` | Stdlib-only local relay that serves the published `wwwroot` and brokers commands to the page (`/__dev/*`). |
| `automation_client.py` | Stdlib-only CLI client for both transports. |
| `chrome_driver.mjs` | Dependency-free headless Chrome CDP driver used by the full run. |
| `test_adapter.mjs` | Dependency-free Node regression test for the browser adapter. |
| `Inspect/` | Scans Release output for leftover automation code. |
| `verify_all.py`, `run-all.sh` | Full verification run (Linux only). |

## Prerequisites

- .NET SDK matching the repository `global.json` (`11.0.100`).
- Python 3 and Node.js (standard library / built-in modules only; nothing to install).
- Browser path: `dotnet publish` of `Browser/` for `browser-wasm` restores packages from NuGet.
- Full run only: Linux, Chrome with WebGPU/Vulkan (set `CHROME` to the binary, default `chrome`), `ss`, `flock`, and `sudo -n cpupower` for CPU-governor pinning during latency measurements.

## Fast checks

Run from the repository root.

```bash
dotnet build experiments/90-automation/Desktop/Desktop.csproj -c Debug
dotnet build experiments/90-automation/Browser/Browser.csproj -c Debug
node experiments/90-automation/test_adapter.mjs
python3 -m py_compile experiments/90-automation/*.py
```

## Native entrypoint

Start the Debug server (prints non-secret endpoint JSON; the token goes to the session file):

```bash
dotnet run --project experiments/90-automation/Desktop/Desktop.csproj -c Debug -- \
  --serve --session-file /tmp/ludivium-session.json
```

In another shell:

```bash
python3 experiments/90-automation/automation_client.py \
  --transport native-socket --session-file /tmp/ludivium-session.json \
  --cmd scene.tree
```

`--mode manual` (default) advances only on `sim.step`/`sim.wait`; `--mode realtime` runs the loop on its own. `--no-auth` disables the token (no session file needed). Other Desktop modes: `--replay`, `--hold-ms <ms>`, `--bench-loop`.

## Browser entrypoint

```bash
dotnet publish experiments/90-automation/Browser/Browser.csproj -c Debug -o /tmp/ludivium-browser
python3 experiments/90-automation/relay_server.py \
  --wwwroot /tmp/ludivium-browser/wwwroot --session-file /tmp/ludivium-relay.json
```

Open `<url>#pageToken=<pageToken>` in a WebGPU-capable Chrome (`url` is printed; `pageToken` is in the session file, which is mode 0600; the page removes it from the URL hash immediately). Then send commands with `--transport web-relay --session-file /tmp/ludivium-relay.json`. With `--no-auth` on the relay, open `url` directly.

## Full run (Linux only)

```bash
bash experiments/90-automation/run-all.sh [date-tag]
```

Builds Debug and Release variants, runs the cross-transport equivalence, determinism, tick-boundary, snapshot, capture, loopback-only/auth, error-code, latency, loop-overhead and Release-exclusion checks, and writes results to `experiments/90-automation/evidence/linux-x64-<date-tag>/` (generated output; do not commit). Exit codes: `0` all required checks passed, `1` a check failed, `2` usage or environment error.

The latency and overhead measurements were designed for a dedicated Linux machine and are not reproduced on other platforms. The full run has not been verified on macOS or Windows.

## Not covered

Native GPU `screen.capture` (returns `NOT_AVAILABLE`), real desktop windows, other browsers, WASM AOT and multithreading, and BeautifulSoup/Playwright locators.
