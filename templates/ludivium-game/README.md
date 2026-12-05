# MyGame

This project was generated from the Ludivium sample game template (draft 0.1.0). It is experimental. It is not a public Ludivium API or CLI contract.

## Requirements

- .NET SDK **11.0.100**. `global.json` pins it, and the pin does not roll forward to other patch versions.
- The first restore needs access to nuget.org (test packages and the browser WebAssembly runtime pack).
- Browser checks use desktop Google Chrome (the template was verified with headless Chrome 158). Debug and Release IL builds do not need the `wasm-tools` workload. AOT and native relink are out of scope for this template.

## Layout

| Path | Purpose |
|---|---|
| `src/Core/` | Game core (fixed tick, input, snapshots) and gameplay code in `Scripts/`. No host, JS, or GPU references. |
| `src/Browser/` | Browser WebAssembly host (`Microsoft.NET.Sdk.WebAssembly`). Example JS entry point and `wwwroot`. |
| `assets/` | Assets shared by hosts (sprite, replay input). |
| `tests/Tests/` | Game core tests (xunit v3, Microsoft.Testing.Platform). |

## Commands

```sh
dotnet restore MyGame.slnx
dotnet build MyGame.slnx --no-restore
dotnet test --solution MyGame.slnx --no-build --minimum-expected-tests 5
dotnet run --project src/Browser
```

`dotnet run` starts the SDK's WebAssembly app host and serves the sample at `http://127.0.0.1:<port>/`. It is not a Ludivium development server. A development certificate warning may appear; you can use the HTTP address only.

The sample is working when the sprite is drawn at (10, 9). Change `StepSize` in `src/Core/Scripts/PlayerScript.cs` to 2 and run again: the sprite is drawn at (12, 10). Update the expected values in the tests at the same time.

## Reproducibility

- Package versions are in `Directory.Packages.props` (central management). Hashes are in each project's `packages.lock.json`. After changing a dependency, run `dotnet restore --force-evaluate` to refresh the lock files and commit them with the change.
- When `ContinuousIntegrationBuild=true` (as in CI), restore runs in locked mode.
- `LudiviumTemplateVersion` in `Directory.Build.props` is the template version this project follows. Use it as the baseline when comparing changes after a template update.
