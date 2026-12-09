#!/usr/bin/env python3
"""Thin repository-local adapters for existing archive and install tools."""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import uuid

import cache
import evidence_receipt
import fullrun_contract as contract
import gui_diag
import k1_widescreen_inputs
import live_output
import repo_identity

HERE = Path(__file__).resolve().parent


def checked(command, log, env=None, pass_fds=()):
    log = Path(log)
    log.parent.mkdir(parents=True, exist_ok=True)
    options = {"pass_fds": pass_fds} if pass_fds else {}
    result = live_output.run(command, log, env=env, **options)
    if result.returncode:
        raise ValueError("stage failed; inspect its retained encrypted evidence")
    return result


def installer_environment():
    return {name: value for name, value in cache.scrubbed_env().items()
            if not gui_diag.SECRET_ENV_NAME.search(name)
            and not name.startswith(("SSH_", "GIT_CONFIG_"))}


def production_build_capability(engine, mode, output):
    """Acquire before credential scrubbing; only an anonymous readonly FD crosses it.

    The receipt is not standalone authority. This trusted parent verifies the
    artifact through the acquiring helper, then ports rechecks its source/bytes.
    Legacy, external-source and non-CI callers keep their original local build.
    """
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    if (os.name != "posix" or not Path("/proc/self/fd").is_dir()
            or os.environ.get("GITHUB_ACTIONS") != "true"
            or not repo_identity.SLUG_RE.fullmatch(repo)
            or repo != repo_identity.resolve_engine_repository()
            or not os.environ.get("GITHUB_TOKEN")):
        return None
    import production_build
    # Actions executes PRs at a merge ref, while the owned producer builds the
    # authenticated same-repository head. Reusable full runs admit valid owned
    # source branches; separate manual producers retain their legacy allowlist.
    source_identity = evidence_receipt.source_identity(os.environ)
    if not production_build.source_admitted({"repository": source_identity["source_repository"],
                                            "ref": source_identity["source_ref"],
                                            "head_sha": source_identity["source_sha"]}):
        return None
    engine = Path(engine).resolve(strict=True)
    if not (engine / ".git").exists():
        return None
    git = subprocess.run(["git", "rev-parse", "HEAD"], cwd=engine,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         text=True, check=False, env=installer_environment())
    if git.returncode or git.stdout.strip() != source_identity["source_sha"]:
        return None
    output = Path(output)
    receipt_path = output / "production-build-acquisition.json"
    command = [sys.executable, str(HERE / "production_build.py"), "fetch", "--mode", mode,
               "--source-root", str(engine), "--destination", str(engine / "target/release/modsync"),
               "--wait-seconds", "3300", "--receipt", str(receipt_path)]
    allowed = {"PATH", "HOME", "LANG", "RUNNER_TEMP", "TMPDIR", "TMP", "TEMP", "SYSTEMROOT", "WINDIR",
               "GITHUB_ACTIONS", "GITHUB_REPOSITORY", "GITHUB_REPOSITORY_ID", "GITHUB_REPOSITORY_OWNER_ID",
               "GITHUB_REF", "GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_WORKFLOW_REF",
               "GITHUB_WORKFLOW_SHA", "GITHUB_JOB", "GITHUB_EVENT_NAME", "GITHUB_API_URL",
               "GITHUB_TOKEN", "ARTIFACT_SEAL_KEY"}
    environment = {name: value for name, value in os.environ.items() if name in allowed}
    # Only fetch's source selector changes. Consumer execution/workflow IDs and
    # SHAs remain the original Actions values; producer provenance is checked
    # independently against its own API run, workflow and sealed source recipe.
    environment.update(GITHUB_SHA=source_identity["source_sha"], GITHUB_REF=source_identity["source_ref"])
    result = live_output.run(command, output / "production-build-acquisition-private.log",
                             env=environment)
    if result.returncode == 3:
        return None
    if result.returncode:
        raise ValueError("Verified production build admission failed; inspect encrypted acquisition evidence")
    with receipt_path.open("rb") as source:
        metadata = os.fstat(source.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 12 * 1024 * 1024:
            raise ValueError("Invalid verified build acquisition receipt")
        body = source.read(12 * 1024 * 1024 + 1)
    receipt = json.loads(body)
    if (receipt.get("status") != "verified" or receipt.get("head_sha") != git.stdout.strip()
            or receipt.get("repository") != os.environ["GITHUB_REPOSITORY"] or receipt.get("mode") != mode
            or receipt.get("ref") != source_identity["source_ref"]):
        raise ValueError("Verified build acquiring parent identity differs")
    payload = json.dumps({"schema_version": 1, "source_path": str(engine), "receipt": receipt}).encode()
    if len(payload) > 12 * 1024 * 1024:
        raise ValueError("Verified build capability exceeds bound")
    with tempfile.TemporaryFile(dir=output) as staging:
        staging.write(payload)
        staging.flush()
        os.fchmod(staging.fileno(), 0o400)
        descriptor = os.open("/proc/self/fd/" + str(staging.fileno()), os.O_RDONLY | os.O_CLOEXEC)
    return descriptor


def guides(root, games):
    result = []
    for game in games:
        if game not in ("k1", "k2"):
            raise ValueError("invalid game")
        path = Path(root) / "content" / game / "full.md"
        if path.is_symlink() or not path.is_file():
            raise ValueError("pinned guide file is unavailable")
        result.extend(["--guide", str(path)])
    return result


def identity(engine, guide_root, engine_sha, guide_sha, output):
    actual_engine = subprocess.check_output(["git", "-C", str(engine), "rev-parse", "HEAD"], text=True).strip()
    actual_guide = subprocess.check_output(["git", "-C", str(guide_root), "rev-parse", "HEAD"], text=True).strip()
    if actual_engine != contract.exact_sha(engine_sha) or actual_guide != contract.exact_sha(guide_sha):
        raise ValueError("checked-out engine or guide does not match the admitted immutable revision")
    execution = evidence_receipt.identity()
    contract.write_json(output, {"schema_version": 1, "engine_sha": actual_engine,
                                "guide_sha": actual_guide, "execution_repository": os.environ.get("GITHUB_REPOSITORY"),
                                "execution_sha": execution["sha"],
                                "execution_source_sha": execution.get("source_sha", execution["sha"]),
                                "execution_source_repository": execution.get("source_repository", execution["repository"]),
                                "execution_event": os.environ.get("GITHUB_EVENT_NAME", ""),
                                "execution_workflow_sha": execution["workflow_sha"],
                                "artifact_repository": os.environ.get("ARTSTORE_REPOSITORY") or os.environ.get("GITHUB_REPOSITORY"),
                                "plan_id": os.environ.get("PLAN_ID"), "run_id": os.environ.get("GITHUB_RUN_ID"),
                                "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"), "cross_lane_parity": "unverified"})


def native_k1_scope(guide_root):
    path = Path(guide_root) / "content/k1/full.md"
    return (not path.is_symlink() and path.is_file()
            and cache.digest(path) == k1_widescreen_inputs.GUIDE_SHA256)


def install_scope(args, game):
    """Acquire a profile subset while the unchanged whole guide stays authoritative."""
    import install_profiles
    scope = install_profiles.plan(getattr(args, "install_profile", "minimal"), game)
    path = Path(args.guides) / "content" / game / "full.md"
    if path.is_symlink() or cache.digest(path) != scope["source_guide_sha256"]:
        raise ValueError("Install profile requires the exact complete original source guide")
    items = cache.discover([str(path)])
    discovered = {item["id"] for item in items}
    selected = set(scope["acquisition_source_ids"])
    if not selected or selected - discovered:
        raise ValueError("Install profile archive closure is empty or outside the original guide")
    excluded_headings = set(scope["excluded_headings"])
    inactive = set(scope["platform_inactive_source_ids"]) - selected
    retained = set(selected)
    for item in items:
        if item["id"] in retained or item["id"] in inactive:
            continue
        steps = cache.referencing_steps(item)
        if not steps or any(step["heading"] not in excluded_headings for step in steps):
            # Preamble/master/setup inputs have no root-component GUID. Preserve
            # them unless every reference belongs to a documented omission.
            retained.add(item["id"])
    scope = {**scope, "archive_source_ids": sorted(retained),
             "archive_omitted_source_ids": sorted(discovered - retained),
             "guide_only_archive_source_ids": sorted(retained - selected),
             "non_acquisition_policy_source_ids": sorted(item["id"] for item in items
                 if item["id"] in retained and cache.uncached_reason(item))}
    return scope


def _resolve_modsync_command(engine, mode):
    binary = Path(engine) / "target/release/modsync"
    if binary.is_file():
        return [str(binary)]
    cmd = ["cargo", "run", "--locked", "--manifest-path", str(Path(engine) / "Cargo.toml"), "--release"]
    if mode == "cli":
        cmd.append("--no-default-features")
    return [*cmd, "--bin", "modsync", "--"]


def _acquire_archives(args, scope, guide_file, temp, work, modsync_cmd):
    archives_dir = work / "archives"
    archives_dir.mkdir(parents=True, exist_ok=True)
    settings_dir = work / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    items = cache.discover([str(guide_file)])
    retained_ids = None if scope is None else set(scope["archive_source_ids"])
    retained = [item for item in items if retained_ids is None or item["id"] in retained_ids]
    skipped_steps = []
    acquirable = []
    components = []
    for item in retained:
        reason = cache.uncached_reason(item)
        if reason:
            for step in cache.referencing_steps(item):
                if step.get("section") and step.get("heading"):
                    skipped_steps.append({
                        "guide": str(guide_file),
                        "section": step["section"],
                        "heading": step["heading"],
                        "url": item["url"],
                        "reason": "intentionally not cached by policy: " + reason,
                    })
            continue
        acquirable.append(item)
        components.append({
            "Guid": str(uuid.uuid5(uuid.NAMESPACE_URL, item["id"])),
            "Name": item["id"][:16],
            "Author": "Guide",
            "Category": [],
            "Language": [],
            "ResourceRegistry": {item["url"]: {}},
            "ExcludedDownloads": [],
            "Dependencies": [],
            "Restrictions": [],
            "InstallBefore": [],
            "InstallAfter": [],
            "IsSelected": True,
            "Instructions": [],
            "Options": [],
            "WidescreenOnly": False,
        })
    if (scope is None or scope.get("requires_k1_widescreen_inputs")) and native_k1_scope(args.guides):
        for pin in k1_widescreen_inputs._pins():
            pin_url = k1_widescreen_inputs.SOURCES[pin["role"]][0]
            components.append({
                "Guid": str(uuid.uuid5(uuid.NAMESPACE_URL, "k1-aux:" + pin["sha256"])),
                "Name": pin["role"],
                "Author": "Guide",
                "Category": [],
                "Language": [],
                "ResourceRegistry": {
                    pin_url: {
                        "ContentHashSHA256": pin["sha256"],
                        "Files": {pin["filename"]: True},
                    }
                },
                "ExcludedDownloads": [],
                "Dependencies": [],
                "Restrictions": [],
                "InstallBefore": [],
                "InstallAfter": [],
                "IsSelected": True,
                "Instructions": [],
                "Options": [],
                "WidescreenOnly": False,
            })
    acquire_input = work / "acquire-input.json"
    contract.write_json(acquire_input, components)
    acquire_log = temp / "acquire-private.log"
    checked([*modsync_cmd, "fetch-downloads", "--workers", "16", "--input", str(acquire_input),
             "--source-dir", str(archives_dir), "--settings-dir", str(settings_dir),
             "--progress-json", "--fomod-skip", "--non-interactive"],
            acquire_log, env=installer_environment())
    summary = None
    if acquire_log.is_file():
        for raw_line in acquire_log.read_text(encoding="utf-8", errors="replace").splitlines():
            raw_line = raw_line.strip()
            if not raw_line.startswith("{"):
                continue
            try:
                parsed = json.loads(raw_line)
            except ValueError:
                continue
            if isinstance(parsed, dict) and parsed.get("type") == "summary":
                summary = parsed.get("summary")
    if components and summary is None:
        raise ValueError("acquisition summary missing")
    report_data = (summary or {}).get("report", {})
    by_link = {}
    for outcome in report_data.get("outcomes", []):
        if outcome.get("status") != "completed":
            raise ValueError("modsync fetch-downloads did not complete all required archives")
        url_key = cache.link_key(outcome["registryUrl"])
        fname = outcome.get("filename") or (Path(outcome["path"]).name if outcome.get("path") else None)
        if not fname:
            raise ValueError("completed download lacks filename")
        src_kind = ((outcome.get("source") or {}).get("kind")) or "origin"
        if src_kind == "existing":
            src_kind = "local"
        bucket = by_link.setdefault(url_key, {"files": [], "source": src_kind})
        if fname not in bucket["files"]:
            bucket["files"].append(fname)
    for skipped in report_data.get("skipped", []):
        if skipped.get("reason") != "alreadyPresent":
            continue
        url_key = cache.link_key(skipped["registryUrl"])
        fname = skipped.get("filename") or (Path(skipped["path"]).name if skipped.get("path") else None)
        if not fname:
            continue
        bucket = by_link.setdefault(url_key, {"files": [], "source": "local"})
        if fname not in bucket["files"]:
            bucket["files"].append(fname)
    archive_map = {}
    restore_entries = []
    archives_root = archives_dir.resolve(strict=True)
    for item in acquirable:
        url_key = cache.link_key(item["url"])
        bucket = by_link.get(url_key)
        if not bucket or not bucket["files"]:
            raise ValueError("acquired archive missing for " + item["id"])
        names = bucket["files"]
        file_records = []
        for name in names:
            fpath = archives_dir / name
            if fpath.is_symlink() or not fpath.is_file() or fpath.resolve().parent != archives_root:
                raise ValueError("acquired archive path is missing or unsafe")
            file_records.append({"file": name, "sha256": cache.digest(fpath), "size": fpath.stat().st_size})
        archive_map[url_key] = names[0] if len(names) == 1 else names
        restore_entries.append({
            "id": item["id"],
            "url": item["url"],
            "status": "restored",
            "source": bucket["source"],
            "files": file_records,
        })
    contract.write_json(temp / "archive-map.json", archive_map)
    contract.write_json(temp / "restore.json", {
        "command": "restore",
        "ok": True,
        "entries": restore_entries,
        "skipped_steps": skipped_steps,
        "unavailable_steps": [],
    })


def install(args):
    temp = Path(args.output)
    temp.mkdir(parents=True, exist_ok=True)
    work = Path(args.work_dir)
    work.mkdir(parents=True, exist_ok=True)
    guide_file = (Path(args.guides) / "content" / args.game / "full.md").resolve()
    scope = install_scope(args, args.game) if hasattr(args, "install_profile") else None
    if scope is not None:
        contract.write_json(temp / "install-profile-source-scope.json", scope)
    build_descriptor = None
    try:
        build_descriptor = production_build_capability(args.engine, args.mode, temp)
        modsync_cmd = _resolve_modsync_command(args.engine, args.mode)
        _acquire_archives(args, scope, guide_file, temp, work, modsync_cmd)
        if (scope is None or scope["requires_k1_widescreen_inputs"]) and native_k1_scope(args.guides):
            auxiliary = k1_widescreen_inputs.ensure(
                work / "archives", work / "k1-aux", temp / "k1-native-inputs.json", remote=False)
            if auxiliary.get("ok") is not True:
                raise ValueError("Pinned K1 native inputs unavailable; inspect encrypted acquisition evidence")
        if args.game == "k1" and scope is not None:
            import source_text_diagnostics
            source_text_diagnostics.retain(work / "archives", temp / "source-text-diagnostics")
        build_arguments = [] if build_descriptor is None else ["--verified-build-fd", str(build_descriptor)]
        backend_arguments = []
        if getattr(args, "patcher_engine", None) is not None:
            backend_arguments += ["--patcher-engine", args.patcher_engine,
                                  "--comparison-output-dir", str(temp / "patcher-comparison")]
        if getattr(args, "patcher", None) is not None:
            backend_arguments += ["--patcher", str(args.patcher)]
        for name in ("execute_request_dir", "execute_xvfb", "execute_wine", "execute_wineserver", "execute_wine_prefix"):
            if getattr(args, name, None) is not None:
                backend_arguments += ["--" + name.replace("_", "-"), str(getattr(args, name))]
        checked([sys.executable, str(HERE / "ports.py"), "--implementation", "rust", "--mode", args.mode, "--complete-guide", "--max-quarantine", "0",
                 *(["--install-profile", scope["profile"]] if scope is not None else []),
                 "--source", args.engine, "--guide", str(guide_file),
                 "--game-dir", args.game_dir, "--archives", str(work / "archives"),
                 "--archive-map", str(temp / "archive-map.json"), "--restore-report", str(temp / "restore.json"),
                 "--work-dir", str(work / "work"), "--report", str(temp / "report.json"), *build_arguments, *backend_arguments], temp / "install-private.log",
                env=installer_environment(), pass_fds=() if build_descriptor is None else (build_descriptor,))
    finally:
        if build_descriptor is not None:
            os.close(build_descriptor)
        retain_port_diagnostics(work / "work", temp / "native-diagnostics")
    digest = hashlib.sha256(guide_file.read_bytes()).hexdigest()
    result = contract.require_complete(json.loads((temp / "report.json").read_text()), args.mode, digest,
                                       install_profile=scope["profile"] if scope is not None else None)
    contract.write_json(temp / "completion.json", result)


def retain_port_diagnostics(work, destination):
    """Retain bounded native text evidence, never build, archive or game trees.

    The workflow seals the entire private evidence directory before upload.
    Include failed/timed-out subprocess logs and exact converted recipes, which
    are otherwise outside that directory and lost when the runner exits.
    """
    if not work.exists():
        return
    if work.is_symlink() or not work.is_dir():
        raise ValueError("unsafe native diagnostics directory")
    allowed = {"resolved-archives.json", "gui-report.json"}
    # Compress complete raw streams in independently verifiable 16 MiB chunks.
    # Explicit budgets fail the lane; never silently truncate evidence.
    raw_remaining = 16 * 1024 ** 3
    compressed_remaining = 4 * 1024 ** 3
    destination.mkdir(mode=0o700)
    manifest = []
    game_envelopes = []
    for directory in sorted(work.iterdir()):
        if not directory.name.startswith("ports-"):
            continue
        if directory.is_symlink() or not directory.is_dir():
            raise ValueError("unsafe native diagnostics entry")
        paths = []
        for base, folders, files in os.walk(directory, followlinks=False):
            # Never descend into game baselines, builds, settings or archives.
            relative_parts = Path(base).relative_to(directory).parts
            installer_evidence = "windows-execute" in relative_parts
            if installer_evidence:
                # Backend backups can contain licensed game resources. Keep
                # those bodies behind the game key inside diagnostics encryption.
                for name in sorted(name for name in folders if name.endswith("-artifacts")):
                    source = Path(base) / name
                    if source.is_symlink():
                        raise ValueError("unsafe backend artifact directory")
                    total = 0
                    for member in source.rglob("*"):
                        if member.is_symlink() or not (member.is_file() or member.is_dir()):
                            raise ValueError("unsafe backend artifact member")
                        if member.is_file():
                            total += member.stat().st_size
                    raw_remaining -= total
                    if raw_remaining < 0:
                        raise ValueError("backend evidence exceeds explicit 16 GiB raw budget")
                    relative = source.relative_to(work)
                    target = destination / relative.parent / (name + ".seal")
                    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                    import seal
                    seal.seal(source, target)
                    compressed_remaining -= target.stat().st_size
                    if compressed_remaining < 0:
                        raise ValueError("backend evidence exceeds explicit 4 GiB encrypted budget")
                    game_envelopes.append({"source": str(relative), "path": str(target.relative_to(destination)),
                                           "plaintext_bytes": total, "ciphertext_bytes": target.stat().st_size,
                                           "ciphertext_sha256": cache.digest(target),
                                           "access": "ARTIFACT_SEAL_KEY"})
                folders[:] = sorted(name for name in folders if name.startswith("packaged-ui-"))
            else:
                folders[:] = sorted(name for name in folders
                                    if name.startswith(("gui-work", "gui-rust-")) or name == "windows-execute")
            if any((Path(base) / name).is_symlink() for name in folders):
                raise ValueError("unsafe native diagnostics directory link")
            paths.extend(Path(base) / name for name in sorted(files))
        for path in paths:
            if path.is_symlink():
                raise ValueError("unsafe native diagnostics entry")
            if path.is_dir():
                continue
            installer_evidence = "windows-execute" in path.relative_to(directory).parts
            if not (installer_evidence or path.suffix == ".log" or path.name.endswith(".command.json") or
                    path.name.startswith("converted") and path.suffix == ".toml" or
                    path.name in allowed or path.name == "command.json" or
                    path.name.startswith("review-query-") and path.suffix == ".json" or
                    path.name == "phase-plan.json"):
                continue
            relative = path.relative_to(work)
            target = destination / relative.parent
            target.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            checksum = hashlib.sha256()
            size = 0
            chunks = []
            with os.fdopen(descriptor, "rb") as incoming:
                if not stat.S_ISREG(os.fstat(incoming.fileno()).st_mode):
                    raise ValueError("native diagnostics must be regular files")
                while data := incoming.read(16 * 1024 ** 2):
                    size += len(data)
                    raw_remaining -= len(data)
                    if raw_remaining < 0:
                        raise ValueError("complete native evidence exceeds explicit 16 GiB raw budget")
                    checksum.update(data)
                    name = path.name + (".%06d.gz" % len(chunks))
                    archive = target / name
                    with archive.open("xb") as output:
                        os.chmod(archive, 0o600)
                        with gzip.GzipFile(filename="", fileobj=output, mode="wb", compresslevel=1, mtime=0) as zipped:
                            zipped.write(data)
                    compressed_remaining -= archive.stat().st_size
                    if compressed_remaining < 0:
                        raise ValueError("complete native evidence exceeds explicit 4 GiB compressed budget")
                    chunks.append({"path": str(archive.relative_to(destination)),
                                   "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
            manifest.append({"path": str(relative), "bytes": size,
                             "sha256": checksum.hexdigest(), "chunks": chunks})
            # Keep small structured inputs usable by existing encrypted-evidence readers.
            if path.suffix != ".log" and size <= 16 * 1024 ** 2:
                import shutil
                shutil.copyfile(path, target / path.name)
                os.chmod(target / path.name, 0o600)
    contract.write_json(destination / "complete-log-manifest.json",
                        {"schema_version": 1, "files": manifest})
    contract.write_json(destination / "game-output-envelopes.json",
                        {"schema_version": 1, "envelopes": game_envelopes})


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("install", "identity"):
        child = sub.add_parser(name)
        child.add_argument("--guides", required=True)
        child.add_argument("--output", required=True)
        child.add_argument("--engine", required=True)
        if name == "identity":
            child.add_argument("--engine-sha", required=True)
            child.add_argument("--guide-sha", required=True)
        if name == "install":
            child.add_argument("--install-profile", choices=("minimal", "full", "exhaustive"),
                               default="minimal", help="original guide coverage to acquire and install")
            child.add_argument("--patcher-engine", choices=("ody-patcher", "holo-patcher", "mod-packaged"))
            child.add_argument("--patcher", type=Path)
            for flag in ("execute-request-dir", "execute-xvfb", "execute-wine", "execute-wineserver", "execute-wine-prefix"):
                child.add_argument("--" + flag, type=Path)
            child.add_argument("--work-dir", required=True)
            child.add_argument("--game-dir", required=True)
            child.add_argument("--game", choices=("k1", "k2"), required=True)
            child.add_argument("--mode", choices=("cli", "gui"), required=True)
    args = parser.parse_args(argv)
    old = os.umask(0o077)
    try:
        if args.command == "identity":
            identity(args.engine, args.guides, args.engine_sha, args.guide_sha, args.output)
        else:
            install(args)
        return 0
    except (OSError, ValueError, subprocess.SubprocessError):
        print("::error::full-run stage failed; inspect retained stage evidence.", file=sys.stderr)
        return 1
    finally:
        os.umask(old)


if __name__ == "__main__":
    sys.exit(main())
