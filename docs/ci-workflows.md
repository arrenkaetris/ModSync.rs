# CI workflows, step by step

Every workflow in `.github/workflows`, what starts it, and what each job does in order. For stage credentials and configuration details, see `docs/ci-fullruns.md`.

## Itemized list

| Workflow | File | Started by | Purpose |
| --- | --- | --- | --- |
| Engine full-run CI | `fullrun.yml` | push, pull request, manual run | Entry point. Plans coverage (`quick` on push, `full` default on PR/dispatch, `exhaustive` on release candidates, credential-free `check` on fork PRs), runs tooling and Rust lint/build gates, triggers production builds, executes the 12-lane install matrix and per-game comparisons, and reconciles the final verdict. |
| Exact-head production application builds | `production-build.yml` | called by `fullrun.yml`, manual run | Builds the CLI and GUI release binaries from the exact commit under test in a clean environment. |
| Release | `release.yml` | manual run, tag push (`v*.*.*`) | Builds and smoke-tests every packaged target across Linux, Windows, and macOS; optionally publishes a GitHub release and uploads to Nexus Mods when `publish` is true. |
| Pages | `pages.yml` | push to `main` (`site/**`), manual run | Validates `site/` links, binds `site/assets/site.js` to the current repository, and deploys to GitHub Pages. |

## Engine full-run CI

File: `.github/workflows/fullrun.yml`. Started by: push, pull request, manual run.

### Job `plan`

1. Checkout owned CI
2. Freeze repository-specific source and guide identities
3. Quick syntax and configuration checks
4. Quick workflow validation
5. Retain public plan

### Job `toolkit`

Waits for: `plan`. Runs when `install_profile != 'quick'` or on fork pull requests.

1. Checkout owned CI
2. Use `actions/setup-python`
3. Install pinned Python test dependencies
4. Verify repository-owned Python tooling and workflow contracts
5. Validate workflow syntax and expressions

### Job `lint`

Waits for: `plan`. Runs when `install_profile != 'quick'` or on fork pull requests (no `cargo test` or `--all-targets`).

1. Use `actions/checkout`
2. Use `dtolnay/rust-toolchain`
3. Install system and MinGW packages
4. Run `cargo fmt --all -- --check`
5. Run `cargo build --locked --no-default-features --lib --bin modsync`
6. Preinstall validator rejects impossible instructions
7. Run `cargo clippy --locked --no-default-features --lib --bin modsync -- -D warnings`
8. Run `cargo build --locked --lib --bin modsync`
9. Run `cargo clippy --locked --lib --bin modsync -- -D warnings`
10. Windows cross-check headers
11. Run `cargo clippy` for `x86_64-pc-windows-gnu` (CLI and GUI)

### Job `production`

Waits for: `plan`. Calls `.github/workflows/production-build.yml` when `install_profile != 'quick'` and `operation` is `full` or `install`.

### Job `install`

Waits for: `plan`, `production`. Matrix of `game` (`k1`, `k2`), `mode` (`cli`, `gui`), and `patcher_backend` (`ody-patcher`, `holo-patcher`, `mod-packaged`).

1. Checkout owned CI
2. Check install-stage credentials before materialization
3. Checkout admitted guides
4. Use `actions/setup-python`
5. Verify actual engine and guide identities
6. Reserve space on the disposable hosted runner
7. Prepare native production runtime (single `apt-get` pass including optional `cloudflare-warp` when reachable)
8. Install native GUI input libraries (`gui` mode)
9. Prepare private copy-on-write storage for exhaustive installs (`exhaustive` profile)
10. Enable network tunnel
11. Restore base game installation
12. Install the admitted full guide and require complete coverage
13. Disable network tunnel
14. Stage comparison manifests for the same-run comparison job
15. Upload comparison manifests for the same-run comparison job
16. Retain encrypted lane evidence
17. Release disposable exhaustive storage

### Job `comparison`

Waits for: `plan`, `install`. Matrix over `games`.

1. Checkout owned comparison implementation
2. Use `actions/setup-python`
3. Reserve space for complete checkpoint manifests
4. Verify same-run provenance and compare every component and final tree
5. Retain complete encrypted file differences

### Job `result`

Waits for: `plan`, `toolkit`, `lint`, `production`, `install`, `comparison`.

1. Checkout owned CI
2. Fail on every required missing, incomplete, cancelled or failed result
3. Retain public requested-scope verdict

## Exact-head production application builds

File: `.github/workflows/production-build.yml`. Started by: called by `fullrun.yml`, manual run.

### Job `production`

1. Admit exact owned head
2. Use `actions/checkout`
3. Prepare production toolchain and native libraries
4. Build once with clean environment and record exact compiled inputs
5. Stage or seal application binary and provenance after credential-free build
6. Publish application bundle and nonsecret outer metadata

## Release

File: `.github/workflows/release.yml`. Started by: manual run, tag push.

### Job `prepare`

1. Resolve version and commit (and enforce duplicate-release/tag checks when `publish` is true)

### Job `package`

Waits for: `prepare`. Matrix across Linux (`x86_64`, `aarch64`), Windows (`i686`, `x86_64`, `aarch64`), and macOS (`x86_64`, `aarch64`).

1. Use `actions/checkout`
2. Initialize retained lane identity
3. Verify exact input and install selected toolchain
4. Linux build dependencies
5. Fetch locked dependencies
6. Produce build receipt and assemble package
7. Smoke-test the packaged binary on its native runner
8. Retain source-bound receipts and artifacts, including failed lanes

### Job `github-release`

Waits for: `prepare`, `package`. Runs when `publish == 'true'`.

1. Read the target list at the release commit
2. Download the packaged targets
3. Collect release files
4. Publish the GitHub release

### Job `nexus`

Waits for: `prepare`, `github-release`. Runs when `publish == 'true'` and `nexus == 'true'`.

1. Check Nexus Mods configuration
2. Download the released package
3. Build the Nexus archive
4. Read the file description
5. Upload to Nexus Mods
6. Record the Nexus upload so a retry does not repeat it

## Pages

File: `.github/workflows/pages.yml`. Started by: push, manual run.

### Job `build`

1. Checkout
2. Refuse a site with a missing entry page or broken local links
3. Stage site for repository
4. Configure Pages
5. Upload site

### Job `deploy`

Waits for: `build`.

1. Deploy
