# Ludivium

An early-stage C# game engine and development toolkit focused on browser-first iteration and automation-friendly game testing.

**Status:** research and foundational implementation. This is not a production-ready engine, a stable SDK, or a claim of support for every platform.

## Included in this snapshot

- **Development build pipeline** — internal .NET components for watching project files, incremental compilation, validating preview artifacts, and retaining the last successful preview. This is not a packaged public API or a complete development server.
- **Game project template** — a shared C# game core, a browser WebAssembly host, a small sprite/replay fixture, and five core tests. Generated projects use the .NET SDK's browser host; a `ludivium create` CLI is not included.
- **Automation proof of concept** — debug-only scene inspection, deterministic input and stepping, snapshots, and browser capture. Desktop and browser hosts share the command model. The experimental protocol is not a stable API; the full Linux validation is separate from the smaller checks below.

The automation sample is relevant to coding-agent and game-testing workflows. It does not include a Grok integration or require a specific AI provider.

## Start with the game template

Install .NET SDK **11.0.100**. The repository pins this version in `global.json`.

```sh
git clone https://github.com/NaturaAurum/ludivium-engine.git
cd ludivium-engine
dotnet new install ./templates/ludivium-game
dotnet new ludivium-game -n MyGame -o ../MyGame
cd -P ../MyGame
dotnet restore MyGame.slnx
dotnet build MyGame.slnx --no-restore
dotnet test --solution MyGame.slnx --no-build --minimum-expected-tests 5
dotnet run --project src/Browser
```

Open the loopback HTTP address printed by the browser host. The first restore needs access to NuGet. The sample uses browser Debug/Release IL; it does not demonstrate WASM AOT, mobile deployment, or a native graphics backend.

See [template requirements and verification](docs/templates.md), including the macOS verifier limitation, and the [automation sample](experiments/90-automation/README.md).

## Source layout

| Path | Purpose |
| --- | --- |
| `src/Ludivium.DevBuild/` | Internal preview-build components |
| `templates/ludivium-game/` | Experimental `dotnet new` template |
| `templates/verify/` | Template checks, including a headless browser check |
| `experiments/90-automation/` | Automation sample and its verification tools |
| Other `experiments/` files | Shared source and fixtures required by the automation sample |

## Local checks

From the repository root:

```sh
dotnet build src/Ludivium.DevBuild/Ludivium.DevBuild.csproj
node experiments/90-automation/test_adapter.mjs
```

The template and automation guides document their additional checks and prerequisites. Tests run locally; this repository does not run GitHub Actions.

## Development and contributions

Development and internal planning take place in a private repository. This repository contains selected, reviewed snapshots published by the maintainer. The private repository remains the development source of truth; changes are not synchronized back from this repository.

Issues and discussions are open for bug reports, questions, and feedback. Pull requests and GitHub Actions remain disabled; external code contributions are not being accepted. The detailed publication and maintenance policy is still being finalized. The first public commit is an export of existing work, not the start date of the project.

Private deployment configuration, internal project-management links, raw environment logs, and the private Git history are not part of this snapshot.

## License

The project source is available under the [MIT License](LICENSE). Dependencies retain their own licenses. If you distribute a built application or browser bundle, review and include the licenses and notices required by the dependencies you ship.
