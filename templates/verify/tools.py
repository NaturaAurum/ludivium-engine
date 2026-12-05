"""Portable helpers for verify-template.sh (Python 3 only, no GNU/BSD sed or setsid dependency).

  tools.py replace FILE OLD NEW         replace exactly one occurrence of OLD with NEW, fail otherwise
  tools.py host GAME_DIR LOG PATH...    run `dotnet run` for the browser host in its own process group,
                                        wait for its URL, request each PATH, then stop the whole group
"""
import os, re, signal, subprocess, sys, time, urllib.request


def replace(path, old, new):
    with open(path, encoding="utf-8", newline="") as f:
        text = f.read()
    if text.count(old) != 1:
        print(f"expected exactly one '{old}' in {path}, found {text.count(old)}", file=sys.stderr)
        return 1
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text.replace(old, new))
    return 0


def host(game, log_path, paths):
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(["dotnet", "run", "--project", "src/Browser", "--no-restore"], cwd=game,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    status = 1
    try:
        url = None
        for _ in range(60):
            with open(log_path, encoding="utf-8", errors="replace") as f:
                m = re.search(r"http://127\.0\.0\.1:\d+", f.read())
            if m:
                url = m.group(0)
                break
            if proc.poll() is not None:
                break
            time.sleep(1)
        if url is None:
            print("no URL in log", file=sys.stderr)
            return 2
        codes = []
        for p in paths:
            try:
                with urllib.request.urlopen(url + p, timeout=10) as r:
                    codes.append(r.status)
            except Exception as e:  # HTTPError carries a status code too
                codes.append(getattr(e, "code", 0))
        print(url, codes)
        status = 0 if all(c == 200 for c in codes) else 1
    finally:
        # The process group holds dotnet and the app host child; stop it as a whole.
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except ProcessLookupError:
                break
            time.sleep(1)
        proc.wait()
    return status


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "replace" and len(sys.argv) == 5:
        sys.exit(replace(*sys.argv[2:]))
    if cmd == "host" and len(sys.argv) >= 5:
        sys.exit(host(sys.argv[2], sys.argv[3], sys.argv[4:]))
    print(__doc__, file=sys.stderr)
    sys.exit(64)
