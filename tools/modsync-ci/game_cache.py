#!/usr/bin/env python3
"""Data-driven game layout cache management: pack, unpack, inventory, and normalize-case.

All game-specific directory roles, protected filename patterns, required markers,
strip rules, and archive matchers are loaded from a declarative layout config
(defaulting to `game_layouts.json`).

`inventory` is read-only and is never part of a cache key.
`normalize-case` runs after `unpack` has verified the cache and never before `pack`.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

SEAL = Path(__file__).with_name("seal.py")
DEFAULT_LAYOUT_CONFIG = Path(__file__).with_name("game_layouts.json")
SUPPORTED_SCHEMA_VERSION = 1
DETAIL_LIMIT = 20


def _string_tuple(value, *, lower=False) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"Expected list of strings in layout config, got {type(value).__name__}")
    items = []
    for item in value:
        if not isinstance(item, str) or not item:
            raise ValueError("Layout config string entries must be non-empty strings")
        items.append(item.lower() if lower else item)
    return tuple(items)


@dataclass(frozen=True)
class SurveyBucket:
    """Declarative file counter specification for a container directory role."""

    key: str
    label: str
    role: str
    include_patterns: tuple[str, ...] = ("*",)
    exclude_patterns: tuple[str, ...] = ()
    recursive: bool = False

    def matches(self, filename: str) -> bool:
        lowered = filename.lower()
        included = not self.include_patterns or any(
            fnmatch.fnmatchcase(lowered, pattern) for pattern in self.include_patterns
        )
        excluded = any(fnmatch.fnmatchcase(lowered, pattern) for pattern in self.exclude_patterns)
        return included and not excluded

    @classmethod
    def from_dict(cls, raw: dict) -> SurveyBucket:
        if not isinstance(raw, dict):
            raise ValueError("Survey bucket specification must be an object")
        key = raw.get("key")
        label = raw.get("label")
        role = raw.get("role")
        if not all(isinstance(v, str) and v for v in (key, label, role)):
            raise ValueError("Survey bucket requires non-empty string key, label, and role")
        return cls(
            key=key,
            label=label,
            role=role,
            include_patterns=_string_tuple(raw.get("include_patterns", ["*"]), lower=True),
            exclude_patterns=_string_tuple(raw.get("exclude_patterns", []), lower=True),
            recursive=bool(raw.get("recursive", False)),
        )


@dataclass(frozen=True)
class LauncherManifestRule:
    """Optional launcher metadata file matcher for read-only inventory summaries."""

    directory: str
    glob: str
    fields: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, raw: dict | None) -> LauncherManifestRule | None:
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ValueError("launcher_manifest specification must be an object")
        directory = raw.get("dir")
        glob = raw.get("glob")
        if not isinstance(directory, str) or not directory or not isinstance(glob, str) or not glob:
            raise ValueError("launcher_manifest requires non-empty dir and glob strings")
        return cls(directory=directory, glob=glob, fields=_string_tuple(raw.get("fields", [])))


@dataclass(frozen=True)
class GameLayout:
    """Declarative game tree layout rules loaded from game_layouts.json."""

    game: str | None = None
    schema_version: int = SUPPORTED_SCHEMA_VERSION
    normalize_all_top_level_dirs: bool = True
    canonical_dirs: tuple[str, ...] = ()
    archive_dirs: tuple[str, ...] = ()
    override_dirs: tuple[str, ...] = ()
    data_dirs: tuple[str, ...] = ()
    lowercased_trees: tuple[str, ...] = ()
    protected_patterns: tuple[str, ...] = ()
    required_files: tuple[str, ...] = ()
    executable_patterns: tuple[str, ...] = ()
    inspect_files: tuple[str, ...] = ()
    strip_dirs: tuple[str, ...] = ()
    strip_extensions: tuple[str, ...] = ()
    module_archive_patterns: tuple[str, ...] = ()
    survey_buckets: tuple[SurveyBucket, ...] = ()
    launcher_manifest: LauncherManifestRule | None = None
    cache_prefix: str = "baseline"

    def is_protected(self, name: str) -> bool:
        lowered = name.lower()
        return any(fnmatch.fnmatchcase(lowered, pattern) for pattern in self.protected_patterns)

    def matches_module_archive(self, name: str) -> bool:
        if not self.module_archive_patterns:
            return False
        lowered = name.lower()
        return any(fnmatch.fnmatchcase(lowered, pattern) for pattern in self.module_archive_patterns)

    def role_candidates(self) -> dict[str, tuple[str, ...]]:
        return {
            "archive": self.archive_dirs,
            "override": self.override_dirs,
            "data": self.data_dirs,
        }

    @classmethod
    def from_mapping(cls, merged: dict, *, game: str | None = None,
                     schema_version: int = SUPPORTED_SCHEMA_VERSION) -> GameLayout:
        buckets_raw = merged.get("survey_buckets", [])
        if not isinstance(buckets_raw, list):
            raise ValueError("survey_buckets must be a list")
        normalize_all = merged.get("normalize_all_top_level_dirs", True)
        if type(normalize_all) is not bool:
            raise ValueError("normalize_all_top_level_dirs must be a boolean")
        cache_prefix = merged.get("cache_prefix", "baseline")
        if not isinstance(cache_prefix, str) or not cache_prefix:
            raise ValueError("cache_prefix must be a non-empty string")
        return cls(
            game=game,
            schema_version=schema_version,
            normalize_all_top_level_dirs=normalize_all,
            canonical_dirs=_string_tuple(merged.get("canonical_dirs", []), lower=True),
            archive_dirs=_string_tuple(merged.get("archive_dirs", [])),
            override_dirs=_string_tuple(merged.get("override_dirs", [])),
            data_dirs=_string_tuple(merged.get("data_dirs", [])),
            lowercased_trees=_string_tuple(merged.get("lowercased_trees", []), lower=True),
            protected_patterns=_string_tuple(merged.get("protected_patterns", []), lower=True),
            required_files=_string_tuple(merged.get("required_files", [])),
            executable_patterns=_string_tuple(merged.get("executable_patterns", []), lower=True),
            inspect_files=_string_tuple(merged.get("inspect_files", [])),
            strip_dirs=_string_tuple(merged.get("strip_dirs", []), lower=True),
            strip_extensions=tuple(
                ext if ext.startswith(".") else f".{ext}"
                for ext in _string_tuple(merged.get("strip_extensions", []), lower=True)
            ),
            module_archive_patterns=_string_tuple(merged.get("module_archive_patterns", []), lower=True),
            survey_buckets=tuple(SurveyBucket.from_dict(item) for item in buckets_raw),
            launcher_manifest=LauncherManifestRule.from_dict(merged.get("launcher_manifest")),
            cache_prefix=cache_prefix,
        )


def load_layout_config(config_path: Path | None = None) -> dict:
    path = DEFAULT_LAYOUT_CONFIG if config_path is None else Path(config_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
        raise ValueError(f"Unsupported game layout schema in {path}")
    if not isinstance(data.get("defaults", {}), dict) or not isinstance(data.get("games", {}), dict):
        raise ValueError(f"Invalid defaults/games mapping in {path}")
    return data


def available_games(config_path: Path | None = None) -> tuple[str, ...]:
    data = load_layout_config(config_path)
    return tuple(data["games"].keys())


def load_layout(game: str | None = None, config_path: Path | None = None) -> GameLayout:
    data = load_layout_config(config_path)
    defaults = dict(data.get("defaults", {}))
    games = data.get("games", {})
    if game is not None:
        if game not in games or not isinstance(games[game], dict):
            raise ValueError(f"Unknown game layout profile: {game}")
        merged = {**defaults, **games[game]}
    else:
        merged = defaults
    return GameLayout.from_mapping(merged, game=game, schema_version=data["schema_version"])


def inventory(directory: Path) -> dict:
    result = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise SystemExit(f"Game tree contains a symlink: {path.relative_to(directory)}")
        if path.is_file():
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                while chunk := stream.read(1 << 20):
                    digest.update(chunk)
            result[path.relative_to(directory).as_posix()] = {
                "size": path.stat().st_size,
                "sha256": digest.hexdigest(),
            }
    return result


def require_game(game: str | None, directory: Path, layout: GameLayout | None = None):
    layout = layout or load_layout(game)
    game_label = game or layout.game or "game"
    for name in layout.required_files:
        candidate = directory / name
        if candidate.is_symlink() or not candidate.is_file():
            raise SystemExit(f"{game_label} game is incomplete: {name} is missing")
    if layout.executable_patterns:
        top_files = [
            entry.name.lower()
            for entry in directory.iterdir()
            if entry.is_file() and not entry.is_symlink()
        ]
        for pattern in layout.executable_patterns:
            if not any(fnmatch.fnmatchcase(name, pattern) for name in top_files):
                raise SystemExit(f"{game_label} game is incomplete: no file matching {pattern} is present")


def child(directory: Path | None, name: str) -> Path | None:
    """Direct child whose name matches case-insensitively."""
    if directory is None or not directory.is_dir():
        return None
    exact = directory / name
    if exact.exists() or exact.is_symlink():
        return exact if not exact.is_symlink() else None
    target = name.casefold()
    for entry in sorted(directory.iterdir()):
        if not entry.is_symlink() and entry.name.casefold() == target:
            return entry
    return None


def first_child(directory: Path | None, names: tuple[str, ...]) -> Path | None:
    for name in names:
        matched = child(directory, name)
        if matched is not None:
            return matched
    return None


def tally(directory: Path | None, accept, recursive=False) -> tuple[int, int]:
    count = size = 0
    if directory is None or not directory.is_dir():
        return count, size
    stack = [directory]
    while stack:
        with os.scandir(stack.pop()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    if recursive:
                        stack.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False) and accept(entry.name.casefold()):
                    count += 1
                    size += entry.stat(follow_symlinks=False).st_size
    return count, size


def survey(directory: Path, layout: GameLayout | None = None) -> dict:
    """Compact facts about a game directory (never part of a cache key)."""
    layout = layout or load_layout()
    role_paths = {
        role: first_child(directory, names)
        for role, names in layout.role_candidates().items()
    }
    role_dirs = {role: (path.name if path else None) for role, path in role_paths.items()}
    buckets = {
        bucket.key: tally(role_paths.get(bucket.role), bucket.matches, recursive=bucket.recursive)
        for bucket in layout.survey_buckets
    }
    module_archives = tally(role_paths.get("archive"), layout.matches_module_archive, recursive=False)

    inspected_files = {}
    for name in layout.inspect_files:
        found = child(directory, name)
        inspected_files[name] = found.stat().st_size if found and found.is_file() else None

    manifests_summary = []
    if layout.launcher_manifest is not None:
        manifest_dir = child(directory, layout.launcher_manifest.directory)
        manifests = (
            sorted(manifest_dir.glob(layout.launcher_manifest.glob))
            if manifest_dir is not None and manifest_dir.is_dir()
            else []
        )
        for manifest in manifests:
            if manifest.is_symlink() or not manifest.is_file():
                continue
            text = manifest.read_text(errors="replace")
            fields = {
                key: re.search(r'"%s"\s+"([^"]*)"' % re.escape(key), text)
                for key in layout.launcher_manifest.fields
            }
            rendered_fields = " ".join(
                f"{key}={match.group(1)}" for key, match in fields.items() if match
            )
            manifests_summary.append(
                f"{manifest.name} {rendered_fields}".strip()
            )

    return {
        "top_level": sorted(entry.name + ("/" if entry.is_dir() else "") for entry in directory.iterdir()),
        "role_dirs": role_dirs,
        "buckets": buckets,
        "module_archives": module_archives,
        "inspected_files": inspected_files,
        "case": case_status(directory, layout=layout),
        "launcher_manifests": manifests_summary,
    }


def is_protected(name: str, layout: GameLayout | None = None) -> bool:
    layout = layout or load_layout()
    return layout.is_protected(name)


def inside(root: Path, path: Path) -> bool:
    resolved_root = Path(os.path.realpath(root))
    resolved = Path(os.path.realpath(path))
    return resolved == resolved_root or resolved_root in resolved.parents


def case_collisions(directory: Path, root: Path, names, problems):
    groups = {}
    for name in names:
        groups.setdefault(name.lower(), []).append(name)
    for variants in groups.values():
        if len(variants) > 1:
            where = directory.relative_to(root).as_posix() if directory != root else "."
            problems.append(f"case-insensitive collision in {where}/: {' and '.join(sorted(variants))}")


def _top_level_candidates(root: Path, layout: GameLayout, problems: list[str]):
    with os.scandir(root) as listing:
        top = sorted(listing, key=lambda entry: entry.name)
    strip_dirs = set(layout.strip_dirs)
    non_stripped = [
        entry for entry in top
        if not entry.name.startswith(".") and entry.name.lower() not in strip_dirs
    ]
    if layout.normalize_all_top_level_dirs:
        candidates = [
            entry for entry in non_stripped
            if entry.is_symlink() or entry.is_dir(follow_symlinks=False)
        ]
        groups = {}
        for entry in non_stripped:
            groups.setdefault(entry.name.lower(), []).append(entry)
        for variants in groups.values():
            if len(variants) > 1 and any(
                entry.is_dir(follow_symlinks=False) or entry.is_symlink() for entry in variants
            ):
                problems.append(
                    f"case-insensitive collision in ./: {' and '.join(sorted(e.name for e in variants))}"
                )
        return candidates

    canonical = set(layout.canonical_dirs)
    candidates = [entry for entry in non_stripped if entry.name.lower() in canonical]
    case_collisions(root, root, [entry.name for entry in candidates], problems)
    return candidates


def plan_case(root: Path, layout: GameLayout | None = None) -> dict:
    """Read-only plan of the renames normalize-case makes: {dirs, files, scanned, problems}."""
    layout = layout or load_layout()
    root = Path(root)
    lowercased_trees = tuple(layout.lowercased_trees)
    plan = {"dirs": [], "files": [], "scanned": {name: 0 for name in lowercased_trees}, "problems": []}
    problems = plan["problems"]
    if root.is_symlink():
        problems.append(f"symlink {root} at the game root (refusing to follow it)")
        return plan

    candidates = _top_level_candidates(root, layout, problems)
    trees = {}
    lowercased_tree_set = set(lowercased_trees)
    for entry in candidates:
        if entry.is_symlink():
            problems.append(f"symlink {entry.name} at the game root (refusing to follow it)")
        elif entry.is_dir(follow_symlinks=False):
            lowered = entry.name.lower()
            if entry.name != lowered:
                plan["dirs"].append((root / entry.name, root / lowered))
            if lowered in lowercased_tree_set:
                trees[lowered] = root / entry.name

    for tree_name, tree in sorted(trees.items()):
        stack = [tree]
        while stack:
            directory = stack.pop()
            if not inside(root, directory):
                problems.append(f"{directory} resolves outside the game directory")
                continue
            with os.scandir(directory) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
            case_collisions(directory, root, [entry.name for entry in entries], problems)
            for entry in entries:
                path = directory / entry.name
                if entry.is_symlink():
                    problems.append(f"symlink {path.relative_to(root).as_posix()} (refusing to follow it)")
                elif entry.is_dir(follow_symlinks=False):
                    stack.append(path)
                elif entry.is_file(follow_symlinks=False):
                    plan["scanned"][tree_name] += 1
                    if entry.name != entry.name.lower() and not layout.is_protected(entry.name):
                        plan["files"].append((tree_name, path, directory / entry.name.lower()))
    return plan


def case_status(root: Path, layout: GameLayout | None = None) -> str:
    layout = layout or load_layout()
    plan = plan_case(root, layout=layout)
    if plan["problems"]:
        return "BLOCKED (" + "; ".join(plan["problems"][:3]) + (" ..." if len(plan["problems"]) > 3 else "") + ")"
    if not plan["dirs"] and not plan["files"]:
        trees = "/".join(layout.lowercased_trees) if layout.lowercased_trees else "configured"
        return f"applied (top-level directories and {trees} file names are lowercase)"
    return (
        f"NOT applied ({len(plan['dirs'])} top-level directories and {len(plan['files'])} file names are not "
        "lowercase; normalize-case runs at install time, the packed cache keeps source spelling)"
    )


def format_bytes(size: int) -> str:
    return f"{size:,}B"


def render_survey(game: str, directory: Path, facts: dict, label: str = "",
                  layout: GameLayout | None = None) -> list[str]:
    layout = layout or load_layout(game)

    def counted(pair):
        count, size = pair
        return f"{count} files {format_bytes(size)}"

    archive_dir = facts["role_dirs"].get("archive")
    expected_archive = layout.archive_dirs[0] if layout.archive_dirs else "archive"
    casing = ""
    if archive_dir and archive_dir != expected_archive.lower():
        casing = f" (not lowercase: a case-sensitive lookup of {expected_archive.lower()}/ misses it)"

    lines = [
        f"game inventory {game}{' ' + label if label else ''}: {directory}",
        f"  top-level: {' '.join(facts['top_level'])}",
        f"  archive dir: {archive_dir or 'MISSING'}{casing}",
    ]
    for bucket in layout.survey_buckets:
        if bucket.key in facts["buckets"]:
            lines.append(f"  {bucket.label}: {counted(facts['buckets'][bucket.key])}")
    patterns = ", ".join(layout.module_archive_patterns) or "configured patterns"
    lines.append(f"  module archives ({patterns}): {counted(facts['module_archives'])}")
    for role in ("override", "data"):
        if role in facts["role_dirs"] and layout.role_candidates().get(role):
            lines.append(f"  {role} dir: {facts['role_dirs'][role] or 'MISSING'}")
    if facts["inspected_files"]:
        sizes = ", ".join(
            f"{name}={format_bytes(size) if size is not None else 'MISSING'}"
            for name, size in facts["inspected_files"].items()
        )
        lines.append(f"  {sizes}")
    lines.append(f"  case normalization: {facts['case']}")
    lines.append(f"  launcher manifests: {'; '.join(facts['launcher_manifests']) or 'none'}")
    return lines


def emit(title: str, lines: list[str]):
    print("\n".join(lines), flush=True)
    target = os.environ.get("GITHUB_STEP_SUMMARY")
    if target:
        with open(target, "a", encoding="utf-8") as stream:
            stream.write(f"#### {title}\n\n```\n" + "\n".join(lines[1:]) + "\n```\n\n")


def report_survey(game: str, directory: Path, label: str = "",
                  layout: GameLayout | None = None) -> dict:
    layout = layout or load_layout(game)
    facts = survey(directory, layout=layout)
    emit(f"Game inventory: {game}{' ' + label if label else ''}",
         render_survey(game, directory, facts, label, layout=layout))
    return facts


def normalize_case(game: str | None, game_dir: Path, label: str = "",
                   layout: GameLayout | None = None):
    layout = layout or load_layout(game)
    title = f"Case normalization: {game or 'game'}{' ' + label if label else ''}"
    if game_dir.is_symlink():
        raise SystemExit(f"Game directory is a symlink; refusing to follow it: {game_dir}")
    if not game_dir.is_dir():
        raise SystemExit(f"{game or 'game'} game directory is missing: {game_dir}")
    root = game_dir.resolve()
    if not sys.platform.startswith("linux"):
        emit(title, [f"case normalization {game or 'game'}: skipped, {sys.platform} is not Linux: {root}"])
        return
    plan = plan_case(root, layout=layout)
    if plan["problems"]:
        emit(title, [f"case normalization {game or 'game'} REFUSED, nothing renamed: {root}"]
             + [f"  {problem}" for problem in plan["problems"]])
        raise SystemExit(f"Case normalization refused for {root}: " + "; ".join(plan["problems"]))
    for _, source, target in plan["files"]:
        if not inside(root, source.parent) or (os.path.lexists(target) and not os.path.samefile(source, target)):
            raise SystemExit(f"Refusing to rename {source} to {target}")
        os.rename(source, target)
    for source, target in plan["dirs"]:
        if os.path.lexists(target) and not os.path.samefile(source, target):
            raise SystemExit(f"Refusing to rename {source} to {target}")
        os.rename(source, target)
    leftover = plan_case(root, layout=layout)
    if leftover["problems"] or leftover["dirs"] or leftover["files"]:
        raise SystemExit(
            f"Case normalization left {len(leftover['dirs']) + len(leftover['files'])} names "
            f"not lowercase under {root}"
        )
    if game or layout.required_files or layout.executable_patterns:
        require_game(game, root, layout=layout)
    per_tree = {name: sum(1 for tree, _, _ in plan["files"] if tree == name) for name in layout.lowercased_trees}
    renamed = len(plan["dirs"]) + len(plan["files"])
    details = [f"{source.relative_to(root).as_posix()} -> {target.name}" for source, target in plan["dirs"]]
    details += [f"{source.relative_to(root).as_posix()} -> {target.name}" for _, source, target in plan["files"]]
    lines = [
        f"case normalization {game or 'game'}{' ' + label if label else ''}: {root}",
        f"  top-level directories renamed: {len(plan['dirs'])}"
        + (f" ({', '.join(source.name + ' -> ' + target.name for source, target in plan['dirs'])})" if plan["dirs"] else ""),
    ]
    lines += [f"  {name}/ file names lowercased: {per_tree[name]} of {plan['scanned'][name]} files"
              for name in layout.lowercased_trees]
    lines += [f"    renamed {detail}" for detail in details[:DETAIL_LIMIT]]
    if len(details) > DETAIL_LIMIT:
        lines.append(f"    ... and {len(details) - DETAIL_LIMIT} more")
    lines.append("  result: " + (f"{renamed} names renamed" if renamed else "already normalized, nothing to rename"))
    emit(title, lines)


def require_modules(game: str, facts: dict, layout: GameLayout | None = None):
    layout = layout or load_layout(game)
    count, _ = facts["module_archives"]
    if count == 0:
        archive_label = layout.archive_dirs[0] if layout.archive_dirs else "archive"
        patterns = ", ".join(layout.module_archive_patterns) or "configured archive patterns"
        found_dir = facts["role_dirs"].get("archive") or "missing"
        raise SystemExit(
            f"{game} game is incomplete: {archive_label}/ holds no matching archives ({patterns}; "
            f"archive dir: {found_dir}). Verify the game acquisition before caching."
        )


def seal(command: str, source: Path, destination: Path):
    subprocess.run(
        [sys.executable, str(SEAL), command, "--source", str(source), "--destination", str(destination)],
        check=True,
    )


def _remove_strip_dirs(root: Path, layout: GameLayout):
    for name in layout.strip_dirs:
        matched = child(root, name)
        if matched and matched.is_dir() and not matched.is_symlink():
            shutil.rmtree(matched, ignore_errors=True)


def pack(game: str, source: Path, output: Path, layout: GameLayout | None = None):
    layout = layout or load_layout(game)
    require_modules(game, survey(source, layout=layout), layout=layout)
    _remove_strip_dirs(source, layout)
    strip_exts = set(layout.strip_extensions)
    if strip_exts:
        for path in list(source.rglob("*")):
            if path.is_file() and path.suffix.lower() in strip_exts:
                path.unlink()
    require_game(game, source, layout=layout)
    prefix = f"{layout.cache_prefix}-{game}"
    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        staging = Path(staging)
        tree = staging / prefix
        source.rename(tree)
        (staging / f"{prefix}.json").write_text(json.dumps(inventory(tree), sort_keys=True), encoding="utf-8")
        output.unlink(missing_ok=True)
        seal("seal", staging, output)
    print(f"Packed {game} game cache.")


def unpack(game: str, sealed: Path, destination: Path, layout: GameLayout | None = None):
    layout = layout or load_layout(game)
    if not sealed.is_file():
        raise SystemExit(f"No {game} game cache was restored; the game job must acquire it first.")
    if destination.exists():
        raise SystemExit(f"Destination already exists: {destination}")
    prefix = f"{layout.cache_prefix}-{game}"
    strip_prefixes = tuple(d.rstrip("/") + "/" for d in layout.strip_dirs)
    strip_exts = tuple(layout.strip_extensions)
    with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
        staging = Path(staging) / "unsealed"
        seal("unseal", sealed, staging)
        tree = staging / prefix
        receipt = json.loads((staging / f"{prefix}.json").read_text(encoding="utf-8"))
        _remove_strip_dirs(tree, layout)
        receipt = {
            path: meta for path, meta in receipt.items()
            if not path.lower().startswith(strip_prefixes)
            and not path.lower().endswith(strip_exts)
        }
        if inventory(tree) != receipt:
            raise SystemExit(f"{game} game cache failed inventory verification.")
        require_game(game, tree, layout=layout)
        tree.rename(destination)
    print(f"Restored verified {game} game to {destination}.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("pack", "unpack", "inventory", "normalize-case"))
    parser.add_argument("--game", help="game layout key from layout config (required except for normalize-case)")
    parser.add_argument("--game-dir", type=Path, required=True)
    parser.add_argument("--seal", type=Path)
    parser.add_argument("--label", default="",
                        help="inventory, normalize-case: lane name shown in the log and step summary")
    parser.add_argument("--require-modules", action="store_true",
                        help="inventory: exit nonzero when archive directory holds no matching module archives")
    parser.add_argument("--quiet", action="store_true", help="inventory: print nothing, only set the exit status")
    parser.add_argument("--layout-config", type=Path, default=DEFAULT_LAYOUT_CONFIG,
                        help="path to declarative game layout JSON config (default: game_layouts.json)")
    args = parser.parse_args(argv)

    try:
        games = available_games(args.layout_config)
        if args.game is not None and args.game not in games:
            parser.error(f"argument --game: invalid choice: {args.game!r} (choose from {', '.join(games)})")
        layout = load_layout(args.game, config_path=args.layout_config)
    except (OSError, ValueError) as error:
        parser.error(f"invalid --layout-config: {error}")
    if args.command == "normalize-case":
        normalize_case(args.game, args.game_dir, args.label, layout=layout)
        return
    if args.game is None:
        parser.error(f"--game is required for {args.command}")
    if args.command == "inventory":
        if not args.game_dir.is_dir():
            raise SystemExit(f"{args.game} game directory is missing: {args.game_dir}")
        game_dir = args.game_dir.resolve()
        facts = (
            survey(game_dir, layout=layout)
            if args.quiet
            else report_survey(args.game, game_dir, args.label, layout=layout)
        )
        if args.require_modules:
            require_modules(args.game, facts, layout=layout)
        return
    if args.seal is None:
        parser.error(f"--seal is required for {args.command}")
    args.seal.parent.mkdir(parents=True, exist_ok=True)
    if args.command == "pack":
        pack(args.game, args.game_dir.resolve(), args.seal.resolve(), layout=layout)
    else:
        args.game_dir.parent.mkdir(parents=True, exist_ok=True)
        unpack(args.game, args.seal.resolve(), args.game_dir.resolve(), layout=layout)


if __name__ == "__main__":
    main()
