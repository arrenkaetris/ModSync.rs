"""Tests for dynamic repository identity resolution and data-driven GameLayout caching."""
import contextlib
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

import game_cache as gc
import k1_widescreen_inputs as k1w
import production_build as pb
import repo_identity as ri


def _write_file(path: Path, content: bytes = b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


class RepoIdentityTests(unittest.TestCase):
    def test_github_repository_env_takes_priority_for_arbitrary_owners(self):
        for slug in ("alice/ModSync.rs", "acme-org/ModSync.rs", "user_1/custom.repo"):
            env = {"GITHUB_REPOSITORY": slug, "GITHUB_REPOSITORY_OWNER": "other"}
            self.assertEqual(ri.resolve_engine_repository(environ=env), slug)
            self.assertEqual(ri.resolve_owner(environ=env), slug.split("/")[0])
            self.assertEqual(
                ri.resolve_sibling_repository("mod-builds", environ=env),
                f"{slug.split('/')[0]}/mod-builds",
            )

    def test_github_repository_owner_combines_with_detected_or_default_repo_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # No git, no Cargo.toml -> defaults repo name to ModSync.rs
            self.assertEqual(
                ri.resolve_engine_repository(environ={"GITHUB_REPOSITORY_OWNER": "alice"}, root=root),
                "alice/ModSync.rs",
            )
            # Cargo.toml gives custom repo name
            (root / "Cargo.toml").write_text(
                '[package]\nname = "engine"\nrepository = "https://github.com/orig/CustomEngine"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                ri.resolve_engine_repository(environ={"GITHUB_REPOSITORY_OWNER": "acme-org"}, root=root),
                "acme-org/CustomEngine",
            )

    def test_git_remote_origin_urls_are_parsed(self):
        urls = (
            ("https://github.com/alice/ModSync.rs.git", "alice/ModSync.rs"),
            ("https://github.com/alice/ModSync.rs", "alice/ModSync.rs"),
            ("https://github.com/alice/ModSync.rs/", "alice/ModSync.rs"),
            ("git@github.com:acme-org/ModSync.rs.git", "acme-org/ModSync.rs"),
            ("ssh://git@github.com/acme-org/my.git.repo.git", "acme-org/my.git.repo"),
            ("https://x-access-token:tok@github.com/carol/ModSync.rs.git", "carol/ModSync.rs"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for url, expected in urls:
                proc = subprocess.CompletedProcess(["git"], 0, stdout=url + "\n", stderr="")
                with self.subTest(url=url), mock.patch.object(ri.subprocess, "run", return_value=proc):
                    self.assertEqual(ri.resolve_engine_repository(environ={}, root=root), expected)

    def test_cargo_toml_fallback_and_failure_when_unresolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                ri.resolve_engine_repository(environ={}, root=root)
            (root / "Cargo.toml").write_text(
                '[package]\nname = "modsync"\nrepository = "https://github.com/alice/ModSync.rs"\n',
                encoding="utf-8",
            )
            self.assertEqual(ri.resolve_engine_repository(environ={}, root=root), "alice/ModSync.rs")
            self.assertEqual(ri.resolve_sibling_repository("mod-builds", environ={}, root=root), "alice/mod-builds")

    def test_resolve_sibling_repository_validates_explicit_and_invalid_inputs(self):
        env = {"GITHUB_REPOSITORY": "alice/ModSync.rs"}
        self.assertEqual(ri.resolve_sibling_repository("bob/mod-builds", environ=env), "bob/mod-builds")
        for bad in ("", "   ", "a/b/c", "bad owner/repo", "bad repo"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ri.resolve_sibling_repository(bad, environ=env)

    def test_production_build_expected_repository_tracks_dynamic_owner(self):
        head = "a" * 40
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "alice/ModSync.rs"}, clear=True):
            self.assertEqual(pb.expected_repository(), "alice/ModSync.rs")
            self.assertTrue(pb.source_admitted({
                "repository": "alice/ModSync.rs",
                "ref": "refs/heads/main",
                "head_sha": head,
            }))
            self.assertFalse(pb.source_admitted({
                "repository": "mallory/ModSync.rs",
                "ref": "refs/heads/main",
                "head_sha": head,
            }))


class GameCacheLayoutTests(unittest.TestCase):
    def _seed_k2_tree(self, root: Path):
        _write_file(root / "chitin.key", b"key")
        _write_file(root / "dialog.tlk", b"tlk")
        _write_file(root / "swkotor2.exe", b"exe")
        _write_file(root / "swkotor2.ini", b"ini")
        _write_file(root / "Modules/DANM13.rim", b"rim")
        _write_file(root / "Modules/DANM13_s.rim", b"rims")
        _write_file(root / "Modules/custom.mod", b"mod")
        _write_file(root / "Modules/DANM13_dlg.erf", b"erf")
        _write_file(root / "Override/SubDir/Texture.TGA", b"tga")
        _write_file(root / "Override/Dialog.tlk", b"protected-name")
        _write_file(root / "Lips/Movie.MOD", b"lips")
        _write_file(root / "StreamMusic/Track01.WAV", b"wav")
        _write_file(root / "Data/templates.bif", b"bif")
        _write_file(root / "CustomExtra/Readme.TXT", b"custom")
        _write_file(root / "Movies/intro.bik", b"bik")
        _write_file(root / ".hidden/KeepMe.TXT", b"hidden")
        _write_file(
            root / "SteamApps/appmanifest_208580.acf",
            b'"AppState"\n{\n\t"StateFlags"\t\t"4"\n\t"buildid"\t\t"12345"\n\t"SizeOnDisk"\t\t"999"\n}\n',
        )

    def test_game_cache_contains_no_hardcoded_kotor_literals(self):
        source = Path(gc.__file__).read_text(encoding="utf-8")
        for forbidden in (
            "swkotor",
            "chitin.key",
            "dialog.tlk",
            "streamsounds",
            "streammusic",
            "streamwaves",
            "streamvoice",
            "texturepacks",
            "appmanifest_",
            "steamapps",
            ".bik",
            ".rim",
        ):
            self.assertNotIn(forbidden, source.lower())

    def test_default_layouts_load_and_reject_unknown_game(self):
        self.assertEqual(set(gc.available_games()), {"k1", "k2"})
        k1 = gc.load_layout("k1")
        k2 = gc.load_layout("k2")
        default = gc.load_layout(None)
        self.assertTrue(k1.normalize_all_top_level_dirs)
        self.assertEqual(k1.required_files, ("chitin.key", "dialog.tlk", "swkotor.exe"))
        self.assertEqual(k2.required_files, ("chitin.key", "dialog.tlk", "swkotor2.exe"))
        self.assertEqual(default.required_files, ())
        with self.assertRaises(ValueError):
            gc.load_layout("k3")

    def test_plan_and_normalize_case_dynamic_dirs_and_protected_patterns(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "game"
            self._seed_k2_tree(root)
            layout = gc.load_layout("k2")
            plan = gc.plan_case(root, layout=layout)
            self.assertEqual(plan["problems"], [])
            dir_targets = {dst.name for _, dst in plan["dirs"]}
            self.assertEqual(
                dir_targets,
                {"modules", "override", "lips", "streammusic", "data", "customextra", "movies"},
            )
            file_targets = {(tree, dst.name) for tree, _, dst in plan["files"]}
            self.assertEqual(
                file_targets,
                {
                    ("modules", "danm13.rim"),
                    ("modules", "danm13_s.rim"),
                    ("modules", "danm13_dlg.erf"),
                    ("override", "texture.tga"),
                },
            )

            with contextlib.redirect_stdout(io.StringIO()):
                gc.normalize_case("k2", root, label="cli", layout=layout)

            self.assertTrue((root / "modules/danm13.rim").is_file())
            self.assertTrue((root / "override/SubDir/texture.tga").is_file())
            # Protected filename inside override stays untouched
            self.assertTrue((root / "override/Dialog.tlk").is_file())
            # Non-lowercased tree files keep casing while top-level dir normalized
            self.assertTrue((root / "lips/Movie.MOD").is_file())
            self.assertTrue((root / "customextra/Readme.TXT").is_file())
            # Excluded strip_dir and hidden dir stay untouched
            self.assertTrue((root / "SteamApps/appmanifest_208580.acf").is_dir() is False)
            self.assertTrue((root / "SteamApps").is_dir())
            self.assertTrue((root / ".hidden/KeepMe.TXT").is_file())
            # Idempotent second run
            post = gc.plan_case(root, layout=layout)
            self.assertEqual((post["dirs"], post["files"], post["problems"]), ([], [], []))

    def test_collision_refusal_top_level_and_nested(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "top-collision"
            self._seed_k2_tree(root)
            _write_file(root / "modules/extra.rim", b"dup")
            layout = gc.load_layout("k2")
            plan = gc.plan_case(root, layout=layout)
            self.assertTrue(any("Modules and modules" in p for p in plan["problems"]))
            self.assertTrue(gc.case_status(root, layout=layout).startswith("BLOCKED"))
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                gc.normalize_case("k2", root, layout=layout)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "nested-collision"
            self._seed_k2_tree(root)
            _write_file(root / "Override/SubDir/texture.tga", b"lower")
            layout = gc.load_layout("k2")
            plan = gc.plan_case(root, layout=layout)
            self.assertTrue(any("Texture.TGA and texture.tga" in p for p in plan["problems"]))
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                gc.normalize_case("k2", root, layout=layout)
            # Refusal must not rename anything
            self.assertTrue((root / "Modules").is_dir())

    def test_symlink_and_path_escape_refusal(self):
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside"
            outside.mkdir()
            _write_file(outside / "secret.txt", b"secret")

            root1 = Path(tmp) / "top-symlink"
            self._seed_k2_tree(root1)
            (root1 / "LinkDir").symlink_to(outside)
            layout = gc.load_layout("k2")
            plan1 = gc.plan_case(root1, layout=layout)
            self.assertTrue(any("symlink LinkDir" in p for p in plan1["problems"]))
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                gc.normalize_case("k2", root1, layout=layout)
            with self.assertRaises(SystemExit):
                gc.inventory(root1)

            root2 = Path(tmp) / "nested-symlink"
            self._seed_k2_tree(root2)
            (root2 / "Override/bad.tga").symlink_to(outside / "secret.txt")
            plan2 = gc.plan_case(root2, layout=layout)
            self.assertTrue(any("symlink Override/bad.tga" in p for p in plan2["problems"]))
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                gc.normalize_case("k2", root2, layout=layout)
            self.assertFalse(gc.inside(root2, outside))
            self.assertTrue(gc.inside(root2, root2 / "Override"))

    def test_survey_and_cli_inventory_with_k2_and_missing_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "game"
            self._seed_k2_tree(root)
            layout = gc.load_layout("k2")
            facts = gc.survey(root, layout=layout)
            self.assertEqual(facts["role_dirs"]["archive"], "Modules")
            self.assertEqual(facts["buckets"]["rim"], (1, 3))
            self.assertEqual(facts["buckets"]["rim_s"], (1, 4))
            self.assertEqual(facts["module_archives"], (2, 7))
            self.assertEqual(facts["inspected_files"], {"chitin.key": 3, "dialog.tlk": 3})
            self.assertEqual(len(facts["launcher_manifests"]), 1)
            self.assertIn("buildid=12345", facts["launcher_manifests"][0])
            with contextlib.redirect_stdout(io.StringIO()):
                gc.main(["inventory", "--game", "k2", "--game-dir", str(root), "--label", "cli", "--require-modules"])

            # Removing .rim archives triggers require_modules failure
            for rim in (root / "Modules").glob("*.rim"):
                rim.unlink()
            with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
                gc.main(["inventory", "--game", "k2", "--game-dir", str(root), "--quiet", "--require-modules"])

    def test_custom_game_layout_config_and_pack_unpack_round_trip(self):
        custom_config = {
            "schema_version": 1,
            "defaults": {
                "normalize_all_top_level_dirs": True,
                "strip_dirs": ["cache_tmp"],
                "strip_extensions": [".bak"],
            },
            "games": {
                "space-sim": {
                    "archive_dirs": ["paks"],
                    "override_dirs": ["mods"],
                    "data_dirs": ["assets"],
                    "lowercased_trees": ["paks", "mods"],
                    "protected_patterns": ["manifest.lock", "Config_*.ini"],
                    "required_files": ["engine.bin", "manifest.lock"],
                    "executable_patterns": ["engine.bin"],
                    "inspect_files": ["manifest.lock"],
                    "module_archive_patterns": ["*.pak"],
                    "survey_buckets": [
                        {
                            "key": "paks",
                            "label": "paks *.pak",
                            "role": "archive",
                            "include_patterns": ["*.pak"],
                            "exclude_patterns": [],
                            "recursive": False,
                        }
                    ],
                }
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_path = base / "custom_layouts.json"
            cfg_path.write_text(json.dumps(custom_config), encoding="utf-8")

            game_dir = base / "space-game"
            _write_file(game_dir / "engine.bin", b"elf")
            _write_file(game_dir / "manifest.lock", b"lock")
            _write_file(game_dir / "Paks/Base.PAK", b"pakdata")
            _write_file(game_dir / "Mods/Config_Main.ini", b"cfg")
            _write_file(game_dir / "Mods/Patch/Ship.DAT", b"ship")
            _write_file(game_dir / "Assets/World.BIN", b"world")
            _write_file(game_dir / "cache_tmp/stale.txt", b"stale")
            _write_file(game_dir / "Assets/old.bak", b"bak")

            def fake_seal(command, source, destination):
                if command == "seal":
                    with tarfile.open(destination, "w") as archive:
                        archive.add(source, arcname=".")
                else:
                    destination.mkdir(parents=True, exist_ok=True)
                    with tarfile.open(source, "r") as archive:
                        archive.extractall(destination, filter="data")

            seal_path = base / "sealed-cache.tar"
            restored_dir = base / "restored-game"
            with mock.patch.object(gc, "seal", side_effect=fake_seal), contextlib.redirect_stdout(io.StringIO()):
                gc.main([
                    "pack",
                    "--layout-config", str(cfg_path),
                    "--game", "space-sim",
                    "--game-dir", str(game_dir),
                    "--seal", str(seal_path),
                ])
                gc.main([
                    "unpack",
                    "--layout-config", str(cfg_path),
                    "--game", "space-sim",
                    "--game-dir", str(restored_dir),
                    "--seal", str(seal_path),
                ])
                gc.main([
                    "inventory",
                    "--layout-config", str(cfg_path),
                    "--game", "space-sim",
                    "--game-dir", str(restored_dir),
                    "--require-modules",
                ])
                gc.main([
                    "normalize-case",
                    "--layout-config", str(cfg_path),
                    "--game", "space-sim",
                    "--game-dir", str(restored_dir),
                ])

            # Stripped dir and extension were removed during pack
            self.assertFalse((restored_dir / "cache_tmp").exists())
            self.assertFalse((restored_dir / "Assets/old.bak").exists())
            self.assertFalse((restored_dir / "assets/old.bak").exists())
            # Normalized dirs and lowercased tree files
            self.assertTrue((restored_dir / "paks/base.pak").is_file())
            self.assertTrue((restored_dir / "mods/Patch/ship.dat").is_file())
            self.assertTrue((restored_dir / "assets/World.BIN").is_file())
            # Protected pattern preserved
            self.assertTrue((restored_dir / "mods/Config_Main.ini").is_file())

    def test_survey_skips_symlinked_launcher_manifest_and_invalid_cli_layout_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            secret = base / "secret.acf"
            secret.write_text('"buildid" "99999"', encoding="utf-8")
            game_dir = base / "game"
            self._seed_k2_tree(game_dir)
            (game_dir / "SteamApps/appmanifest_evil.acf").symlink_to(secret)
            facts = gc.survey(game_dir, layout=gc.load_layout("k2"))
            self.assertEqual(len(facts["launcher_manifests"]), 1)
            self.assertNotIn("99999", " ".join(facts["launcher_manifests"]))

            bad_cfg = base / "bad_layouts.json"
            bad_cfg.write_text(json.dumps({
                "schema_version": 1,
                "defaults": {},
                "games": {"broken": {"strip_extensions": [123]}},
            }), encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                gc.main([
                    "inventory",
                    "--layout-config", str(bad_cfg),
                    "--game", "broken",
                    "--game-dir", str(game_dir),
                ])
            self.assertEqual(caught.exception.code, 2)


class WidescreenProfilePinsTests(unittest.TestCase):
    def test_k1_widescreen_profile_and_galaxy_pins_stay_consistent(self):
        pins = k1w._pins()
        self.assertEqual(len(pins), 6)
        self.assertEqual({pin["role"] for pin in pins}, set(k1w.SOURCES))
        rust_source = (ri.ROOT / "src/k1_widescreen.rs").read_text(encoding="utf-8")
        match = re.search(r'const\s+DATA_SHA:\s*&str\s*=\s*"([0-9a-f]{64})";', rust_source)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), k1w.PROFILE_SHA256)


if __name__ == "__main__":
    unittest.main()
