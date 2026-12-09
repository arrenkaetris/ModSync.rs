#!/usr/bin/env python3
"""Dynamic <owner>/<repo> repository resolution without hardcoded owner slugs."""
from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import tomllib

SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GITHUB_URL_RE = re.compile(
    r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$",
    re.IGNORECASE,
)
DEFAULT_ENGINE_REPO_NAME = "ModSync.rs"
ROOT = Path(__file__).resolve().parents[2]


def _extract_github_slug(url: object) -> str | None:
    if not isinstance(url, str):
        return None
    match = GITHUB_URL_RE.search(url.strip())
    if not match:
        return None
    slug = match.group(1)
    return slug if SLUG_RE.fullmatch(slug) else None


def _repo_slug_from_git(root: Path) -> str | None:
    if not root.exists():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return _extract_github_slug(result.stdout)


def _repo_slug_from_cargo(root: Path) -> str | None:
    cargo_toml = root / "Cargo.toml"
    if not cargo_toml.is_file():
        return None
    try:
        data = tomllib.loads(cargo_toml.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None
    package = data.get("package")
    if not isinstance(package, dict):
        return None
    return _extract_github_slug(package.get("repository"))


def resolve_engine_repository(environ=None, root: Path | str = ROOT) -> str:
    """Resolve the current engine repository as <owner>/<repo>."""
    env = os.environ if environ is None else environ
    gh_repo = str(env.get("GITHUB_REPOSITORY", "")).strip()
    if SLUG_RE.fullmatch(gh_repo):
        return gh_repo

    root_path = Path(root)
    detected = _repo_slug_from_git(root_path) or _repo_slug_from_cargo(root_path)

    gh_owner = str(env.get("GITHUB_REPOSITORY_OWNER", "")).strip()
    if gh_owner:
        repo_name = detected.split("/", 1)[1] if detected else DEFAULT_ENGINE_REPO_NAME
        candidate = f"{gh_owner}/{repo_name}"
        if SLUG_RE.fullmatch(candidate):
            return candidate

    if detected:
        return detected

    raise ValueError("cannot resolve engine repository identity")


def resolve_owner(environ=None, root: Path | str = ROOT) -> str:
    """Resolve the repository owner (<user-or-org>) from the engine repository."""
    return resolve_engine_repository(environ=environ, root=root).split("/", 1)[0]


def resolve_sibling_repository(repo_name: str, environ=None, root: Path | str = ROOT) -> str:
    """Resolve a sibling repository under the same owner, or validate an explicit slug."""
    if not isinstance(repo_name, str):
        raise ValueError("repository name must be a string")
    cleaned = repo_name.strip()
    if not cleaned:
        raise ValueError("repository name cannot be empty")
    if "/" in cleaned:
        if not SLUG_RE.fullmatch(cleaned):
            raise ValueError(f"invalid repository identity: {cleaned!r}")
        return cleaned
    candidate = f"{resolve_owner(environ=environ, root=root)}/{cleaned}"
    if not SLUG_RE.fullmatch(candidate):
        raise ValueError(f"invalid repository identity: {candidate!r}")
    return candidate
