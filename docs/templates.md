# Game template (experimental)

`templates/ludivium-game` is a draft `dotnet new` template: a tick-based game core, shared assets, xunit v3 tests, and a browser WebAssembly host. It is experimental. There is no `ludivium create` command; use `dotnet new`.

## Requirements

- .NET SDK 11.0.100 exactly (the template's SDK constraint is `[11.0.100]`, and the generated `global.json` disables roll-forward).
- Network access to nuget.org for the first restore.
- For browser verification: `node`, `python3`, and Chrome in `$CHROME`.
- Full verification was done on Linux. Other platforms are not fully verified.

## Quickstart

Run from the repository root.

```sh
dotnet new install ./templates/ludivium-game
dotnet new ludivium-game -n MyGame -o /path/to/MyGame
cd -P /path/to/MyGame
dotnet restore MyGame.slnx
dotnet build MyGame.slnx --no-restore
dotnet test --solution MyGame.slnx --no-build --minimum-expected-tests 5
dotnet run --project src/Browser
```

`-n` sets the project and namespace name. Invalid C# identifier characters become underscores, so `-n "Space Game"` creates `Space_Game.slnx`, `Space_Game.Core`, and so on. Without `-n`, the name is `MyGame`. Generating again over an existing project fails and keeps your edits.

To remove the template: `dotnet new uninstall ./templates/ludivium-game`.

`dotnet run` starts the SDK's WebAssembly app host (not a Ludivium server). The sprite appears at (10, 9).

## Verification

`templates/verify/verify-template.sh` installs the template into a temporary private hive and NuGet cache, so it does not change your dotnet setup. It then:

1. Generates projects named `Space Game` and `MyGame`, and checks the file layout, name replacement, and file-name portability.
2. Runs a locked restore, a build, and the 5 core tests.
3. Checks that regeneration does not overwrite edits.
4. Publishes the browser host and loads it in headless Chrome (`smoke.mjs`). It also checks `dotnet run` serving.

```sh
CHROME=/path/to/chrome templates/verify/verify-template.sh
SKIP_BROWSER=1 templates/verify/verify-template.sh   # without Chrome and node
```

Each step prints `RESULT <step>: Pass` or `Fail`, and the script exits non-zero if any step fails. Performance is not measured.

### macOS verification limitation

The full verifier failed on macOS with missing build artifacts in its temporary project and a process-group cleanup error. The generated project passed its build, all five core tests, browser publication, and headless browser smoke check when run from a physical directory. Use `cd -P` to enter the generated project without a symlinked working path. The full verification script is not yet verified on macOS.

## Updating dependencies

Versions are in `Directory.Packages.props`; hashes are in the `packages.lock.json` files. After a change, run `dotnet restore --force-evaluate` in a generated project and copy the updated lock files back into the template, keeping the `MyGame`/`mygame` names.
