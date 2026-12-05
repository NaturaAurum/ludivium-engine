#!/usr/bin/env bash
# Generates the draft Ludivium game template with `dotnet new` into paths that contain spaces and
# non-ASCII characters, then restores (locked), builds, tests, publishes the browser host and loads it
# in headless Chrome. It uses a private template hive and NuGet cache under a temporary directory,
# so it does not install the template into the user's dotnet and removes everything on exit.
#
# Usage: templates/verify/verify-template.sh            (run from anywhere in the repository)
# Needs: dotnet SDK 11.0.100, network access to nuget.org for the first restore, and for the browser
#        steps node and $CHROME (Chrome for Testing or Chrome). Set SKIP_BROWSER=1 to skip them.
#        python3 (file edits and the app-host process group go through tools.py, so neither GNU/BSD
#        `sed -i` differences nor a `setsid` binary matter on macOS).
# Not measured: performance. This script does not use the CPU governor lock for that reason.
set -u

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
template="$(cd "$here/../ludivium-game" && pwd)"
export DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_GENERATE_ASPNET_CERTIFICATE=false DOTNET_CLI_WORKLOAD_UPDATE_NOTIFY_DISABLE=true

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
hive="$tmp/hive"
export NUGET_PACKAGES="$tmp/packages"
work="$tmp/work dir 공백"          # path with spaces and non-ASCII characters
mkdir -p "$hive" "$work"

failures=0
record() { # record <step> <exit status> [detail]
  if [ "$2" -eq 0 ]; then echo "RESULT $1: Pass"; else echo "RESULT $1: Fail ${3:-}"; failures=$((failures + 1)); fi
}
newgame() { (cd "$work" && dotnet new ludivium-game -n "$1" --debug:custom-hive "$hive" >"$tmp/new-$1.log" 2>&1); }

echo "== environment"
dotnet --version; dotnet workload list | tail -n +1 | sed -n '1,6p'
uname -srm
[ -n "${CHROME:-}" ] && "$CHROME" --version 2>/dev/null

echo "== template install (private hive)"
dotnet new install "$template" --debug:custom-hive "$hive" >"$tmp/install.log" 2>&1; record install $? "$(tail -n 3 "$tmp/install.log")"

echo "== generate"
newgame "Space Game"; record generate-name-with-space $?
newgame "MyGame"; record generate-default-name $?
game="$work/Space Game"
for f in "Space_Game.slnx" "src/Core/Space_Game.Core.csproj" "src/Browser/Space_Game.Browser.csproj" \
         "tests/Tests/Space_Game.Tests.csproj" "assets/sprites/sprite.svg" "assets/replay/sample.json" \
         global.json Directory.Build.props Directory.Packages.props .editorconfig \
         src/Core/packages.lock.json src/Browser/packages.lock.json tests/Tests/packages.lock.json; do
  [ -e "$game/$f" ]; record "layout:$f" $?
done
grep -q '<LudiviumTemplateVersion>' "$game/Directory.Build.props"; record template-version-marker $?
! grep -rIq -e 'MyGame' -e 'mygame' "$game" ; record no-unreplaced-source-name $?

echo "== static file-name portability (Linux-side check only; Windows and macOS runs are Not Tested)"
python3 -I - "$game" <<'PY'
import os, re, sys, unicodedata
root = sys.argv[1]
bad = []
seen = {}
reserved = re.compile(r'^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\..*)?$', re.I)
longest = 0
for base, dirs, files in os.walk(root):
    for name in dirs + files:
        rel = os.path.relpath(os.path.join(base, name), root)
        longest = max(longest, len(rel))
        key = unicodedata.normalize('NFC', rel).casefold()   # case-insensitive and normalization-insensitive file systems
        if key in seen: bad.append(('collision', rel, seen[key]))
        seen[key] = rel
        if re.search(r'[<>:"|?*\\]', name) or name != name.rstrip(' .') or reserved.match(name):
            bad.append(('invalid-for-windows', rel))
print('files and directories:', len(seen), 'longest relative path:', longest)
if longest > 100: bad.append(('relative path longer than 100 characters', longest))
print('problems:', bad or 'none')
sys.exit(1 if bad else 0)
PY
record filename-portability $?

echo "== restore (locked, empty NuGet cache), build, test"
(cd "$game" && dotnet restore Space_Game.slnx -p:RestoreLockedMode=true); record restore-locked $?
(cd "$game" && dotnet build Space_Game.slnx --no-restore -p:ContinuousIntegrationBuild=true); record build $?
(cd "$game" && dotnet test --solution Space_Game.slnx --no-build --minimum-expected-tests 5); record test $?

echo "== regeneration must not overwrite user edits"
script="$game/src/Core/Scripts/PlayerScript.cs"
python3 -I "$here/tools.py" replace "$script" 'StepSize = 1' 'StepSize = 2'
(cd "$work" && dotnet new ludivium-game -n "Space Game" --debug:custom-hive "$hive" >"$tmp/regen.log" 2>&1)
status=$?
[ "$status" -ne 0 ] && grep -q 'StepSize = 2' "$script"; record regenerate-refuses-and-keeps-edit $? "(exit $status)"

if [ "${SKIP_BROWSER:-0}" != 1 ]; then
  echo "== browser host: publish and headless smoke"
  # Edited script: StepSize = 2 moves the sprite to (12,10).
  (cd "$game" && dotnet publish src/Browser -c Debug --no-restore -p:ContinuousIntegrationBuild=true -o "$tmp/pub-edited"); record publish-edited $?
  node "$here/smoke.mjs" "$tmp/pub-edited/wwwroot" 12 10; record smoke-after-script-edit $?
  python3 -I "$here/tools.py" replace "$script" 'StepSize = 2' 'StepSize = 1'
  (cd "$game" && dotnet publish src/Browser -c Debug --no-restore -p:ContinuousIntegrationBuild=true -o "$tmp/pub"); record publish-debug $?
  node "$here/smoke.mjs" "$tmp/pub/wwwroot" 10 9; record smoke-debug $?
  echo "== dotnet run: SDK WebAssembly app host (not a Ludivium dev server)"
  # tools.py runs the host in its own process group (portable: no setsid binary) and stops the whole group.
  host_out="$(python3 -I "$here/tools.py" host "$game" "$tmp/run.log" / /_framework/dotnet.js /assets/replay/sample.json)"
  record dotnet-run-host-serves-files $? "($host_out)"
fi

echo "== summary: $failures failed step(s)"
[ "$failures" -eq 0 ]
