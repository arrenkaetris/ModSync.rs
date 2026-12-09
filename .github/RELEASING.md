# Checks and releases

## Checks on every commit

`.github/workflows/fullrun.yml` is the single CI entry point:

- Branch pushes run quick syntax/configuration checks and `actionlint` validation (`plan`).
- Same-repository pull requests and manual dispatches default to the `full` installation profile, running Python tooling tests (`toolkit`), Rust format/build/validator/Clippy gates including the Windows MinGW cross-check (`lint`), `production-build.yml` release builds (`production`), the 12-lane installation matrix (`install`), per-game patcher comparisons (`comparison`), and the final gate (`result`).
- Pull requests targeting release branches/prefixes or carrying release labels automatically upgrade to `exhaustive`.
- Fork pull requests run credential-free checks (`plan`, `toolkit`, `lint`, `result`) without accessing secrets or running `production`, `install`, or `comparison`.

The Rust test suite remains frozen while the parity freeze in `AGENTS.md` is in effect; `fullrun.yml` runs no `cargo test` or `--all-targets` commands.

## Making a release

Either:

- open Actions > Release > Run workflow and enter a version such as `0.2.0` (uncheck "Publish a GitHub release" to build and retain unverified package artifacts only), or
- push a tag such as `v0.2.0`.

The workflow then:

1. checks that the version is three numbers (and, when publishing, that no release or mismatched tag with that name exists yet),
2. builds and smoke-tests every target in `packaging/targets.json` in its `package` matrix job,
3. when `publish` is true, creates the tag and a GitHub release with the packages, their receipts, and a `SHA256SUMS.txt` (releases are marked as pre-releases by default, since the packages remain unsigned and `nativeAcceptance` is unverified), and
4. when `publish` is true, uploads to Nexus Mods if configured (see below).

## Nexus Mods (optional)

Publishing to Nexus Mods only happens when the repository has:

| Kind     | Name                     | Value                                            |
|----------|--------------------------|--------------------------------------------------|
| Secret   | `NEXUSMODS_API_KEY`      | A Nexus Mods API key that can upload to the page |
| Variable | `NEXUS_WINDOWS_FILE_ID`  | File group ID for the Windows x86_64 download    |
| Variable | `NEXUS_LINUX_FILE_ID`    | File group ID for the Linux x86_64 download      |
| Variable | `NEXUS_MACOS_FILE_ID`    | File group ID for the macOS Apple Silicon download |

When the secret is missing, every platform is skipped with a notice and the
release still succeeds. If one platform's variable is missing, only that
platform is skipped. This keeps forks and repositories without a Nexus page
releasing cleanly. Each platform needs its own file group, because uploading
archives the previous file in the same group.

A successful upload attaches `nexus-published-<platform>.json` to the GitHub
release. Re-running the job skips platforms that already have that marker, so a
retry never uploads twice. To leave Nexus Mods out of a single manual run,
untick "Also publish to Nexus Mods".
