"""Exercise owned stage boundaries without Rust compilation or live acquisition."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import artstore_client
import fullrun_stage as stage


class ObjectOwnership(unittest.TestCase):
    def test_artifact_read_owner_is_explicit_and_does_not_relocate_the_run(self):
        env = {"GITHUB_REPOSITORY": "owner/run", "ARTSTORE_REPOSITORY": "legacy/store", "ARTSTORE_TOKEN": "fixture"}
        self.assertEqual(artstore_client.from_environment(env).repo, "legacy/store")
        self.assertEqual(env["GITHUB_REPOSITORY"], "owner/run")
        del env["ARTSTORE_REPOSITORY"]
        self.assertEqual(artstore_client.from_environment(env).repo, "owner/run")

    def test_invalid_explicit_owner_never_silently_uses_the_caller(self):
        env = {"GITHUB_REPOSITORY": "owner/run", "ARTSTORE_REPOSITORY": "invalid", "ARTSTORE_TOKEN": "fixture"}
        self.assertIsNone(artstore_client.from_environment(env))


class StageInputs(unittest.TestCase):
    def test_identity_rejects_a_checkout_that_does_not_match_the_request(self):
        with tempfile.TemporaryDirectory() as root, mock.patch.object(stage.subprocess, "check_output", side_effect=["a" * 40, "c" * 40]):
            with self.assertRaises(ValueError):
                stage.identity("engine", "guides", "a" * 40, "b" * 40, Path(root) / "identity.json")

    def test_acquire_failure_does_not_launch_an_installer(self):
        with tempfile.TemporaryDirectory() as root:
            args = self.arguments(Path(root))
            with mock.patch.object(stage, "checked", side_effect=ValueError("missing archives")) as checked:
                with self.assertRaises(ValueError):
                    stage.install(args)
            self.assertEqual(checked.call_count, 1)

    def arguments(self, root):
        guides = root / "guides"
        (guides / "content/k1").mkdir(parents=True)
        (guides / "content/k1/full.md").write_text("# fixture\n")
        return argparse.Namespace(output=str(root / "evidence"), work_dir=str(root / "work"),
                                  guides=str(guides), engine=str(root / "engine"),
                                  game_dir=str(root / "game"), game="k1", mode="cli")

    def test_cli_defaults_explicitly_request_minimal(self):
        with mock.patch.object(stage, "install") as install:
            stage.main(["install", "--guides", "guides", "--output", "evidence",
                        "--engine", "engine", "--work-dir", "work",
                        "--game-dir", "game", "--game", "k1", "--mode", "cli"])
        args = install.call_args.args[0]
        self.assertEqual(args.install_profile, "minimal")

    def test_explicit_profile_rejects_changed_guide_before_acquisition(self):
        with tempfile.TemporaryDirectory() as root:
            args = self.arguments(Path(root))
            args.install_profile = "minimal"
            with mock.patch.object(stage, "checked") as checked:
                with self.assertRaisesRegex(ValueError, "exact complete original source guide"):
                    stage.install(args)
            checked.assert_not_called()

    def test_successful_process_with_partial_report_still_fails_coverage(self):
        with tempfile.TemporaryDirectory() as root:
            args = self.arguments(Path(root))

            def child(command, log, **kwargs):
                if "ports.py" in command[1]:
                    (Path(args.output) / "report.json").write_text(json.dumps({"status": "partial"}))

            with mock.patch.object(stage, "checked", side_effect=child), self.assertRaises(ValueError):
                stage.install(args)

    def test_work_payload_is_outside_the_uploaded_evidence_tree(self):
        with tempfile.TemporaryDirectory() as root:
            args = self.arguments(Path(root))
            commands = []

            def child(command, log, **kwargs):
                commands.append(command)
                if "ports.py" in command[1]:
                    digest = hashlib.sha256((Path(args.guides) / "content/k1/full.md").read_bytes()).hexdigest()
                    report = {"status": "installed", "implementation": "rust", "mode": "cli", "partial": False,
                              "component_count": 2, "lane_errors": {"count": 0}, "omitted_components": [], "guide_sha256": digest}
                    (Path(args.output) / "report.json").write_text(json.dumps(report))

            with mock.patch.object(stage, "checked", side_effect=child), mock.patch.dict(os.environ, {}, clear=True):
                stage.install(args)
            port = commands[1]
            self.assertEqual(port[port.index("--source") + 1], args.engine)
            self.assertEqual(port[port.index("--archives") + 1], str(Path(args.work_dir) / "archives"))
            self.assertEqual(port[port.index("--work-dir") + 1], str(Path(args.work_dir) / "work"))
            self.assertTrue((Path(args.output) / "archive-map.json").is_file())
            self.assertTrue((Path(args.output) / "restore.json").is_file())
            self.assertEqual(json.loads((Path(args.output) / "completion.json").read_text())["status"], "complete")

    def test_installer_environment_drops_storage_keys_runtime_tokens_and_credentials(self):
        secrets = {"ARTIFACT_SEAL_KEY": "fixture", "ARTSTORE_TOKEN": "fixture", "MODSYNC_SOURCE_TOKEN": "fixture",
                   "GAME_SEED_RCLONE_CONF_B64": "fixture", "RCLONE_CONFIG": "/tmp/fixture.conf",
                   "AWS_SECRET_ACCESS_KEY": "fixture", "ACTIONS_RUNTIME_TOKEN": "fixture",
                   "GIT_CONFIG_GLOBAL": "credential-file", "SSH_AUTH_SOCK": "agent"}
        with mock.patch.dict(os.environ, {**secrets, "RUSTUP_TOOLCHAIN": "1.95.0", "PATH": "/bin"}, clear=True):
            env = stage.installer_environment()
        self.assertFalse(set(secrets) & set(env))
        self.assertEqual(env["RUSTUP_TOOLCHAIN"], "1.95.0")

    def test_acquire_seals_bundle_and_install_consumes_it_without_redownloading(self):
        url = "https://example.invalid/mod-a.zip"
        uncached_url = "https://www.nexusmods.com/kotor/mods/1214?tab=description"
        guide_body = (
            "# Guide\n\n"
            "## Optional Install Assistant - Quicker TSLPatching\n\n"
            "### Quicker TSLPatching\n"
            f"[Helper]({uncached_url})\n\n"
            "## Mod List\n\n"
            "### Mod A\n"
            f"[Mod A]({url})\n"
        )
        payload = b"PK\x03\x04fixture-archive-bytes"
        with tempfile.TemporaryDirectory() as root_str:
            root = Path(root_str)
            acq_guides = root / "acq-guides"
            (acq_guides / "content/k1").mkdir(parents=True)
            (acq_guides / "content/k1/full.md").write_text(guide_body, encoding="utf-8")

            inst_guides = root / "inst-guides"
            (inst_guides / "content/k1").mkdir(parents=True)
            (inst_guides / "content/k1/full.md").write_text(guide_body, encoding="utf-8")

            bundle_out = root / "acquired-bundle.seal"
            acq_args = argparse.Namespace(
                output=str(root / "acq-evidence"),
                work_dir=str(root / "acq-work"),
                guides=str(acq_guides),
                engine=str(root / "engine"),
                bundle_out=str(bundle_out),
                game="k1",
                mode="cli",
            )
            fetch_commands = []

            def fake_acquire_checked(command, log, **kwargs):
                fetch_commands.append(command)
                src_dir = Path(command[command.index("--source-dir") + 1])
                (src_dir / "mod-a.zip").write_bytes(payload)
                summary = {
                    "type": "summary",
                    "summary": {
                        "report": {
                            "outcomes": [{
                                "status": "completed",
                                "registryUrl": url,
                                "filename": "mod-a.zip",
                                "source": {"kind": "origin"},
                            }],
                            "skipped": [],
                        }
                    },
                }
                Path(log).parent.mkdir(parents=True, exist_ok=True)
                Path(log).write_text(json.dumps(summary) + "\n", encoding="utf-8")

            seal_env = {"ARTIFACT_SEAL_KEY": "test-seal-key-material-0123456789abcdef"}
            with mock.patch.object(stage, "checked", side_effect=fake_acquire_checked), \
                    mock.patch.dict(os.environ, seal_env, clear=True):
                stage.acquire(acq_args)

            self.assertEqual(len(fetch_commands), 1)
            self.assertEqual(fetch_commands[0][fetch_commands[0].index("--workers") + 1], "16")
            self.assertTrue(bundle_out.is_file())
            self.assertFalse((root / "acq-work/archives").exists())
            receipt = json.loads((root / "acq-evidence/acquisition-receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["status"], "acquired")
            self.assertEqual(receipt["archive_count"], 1)
            self.assertEqual(receipt["archive_total_bytes"], len(payload))

            inst_commands = []

            def fake_install_checked(command, log, **kwargs):
                inst_commands.append(command)
                self.assertIn("ports.py", command[1])
                archives_arg = Path(command[command.index("--archives") + 1])
                self.assertEqual((archives_arg / "mod-a.zip").read_bytes(), payload)
                restore_arg = Path(command[command.index("--restore-report") + 1])
                restore_doc = json.loads(restore_arg.read_text(encoding="utf-8"))
                self.assertEqual(
                    Path(restore_doc["skipped_steps"][0]["guide"]).resolve(),
                    (inst_guides / "content/k1/full.md").resolve(),
                )
                digest = hashlib.sha256((inst_guides / "content/k1/full.md").read_bytes()).hexdigest()
                report = {
                    "status": "installed",
                    "implementation": "rust",
                    "mode": "cli",
                    "partial": False,
                    "component_count": 1,
                    "lane_errors": {"count": 0},
                    "omitted_components": [],
                    "guide_sha256": digest,
                }
                (Path(args_inst.output) / "report.json").write_text(json.dumps(report), encoding="utf-8")

            args_inst = argparse.Namespace(
                output=str(root / "inst-evidence"),
                work_dir=str(root / "inst-work"),
                guides=str(inst_guides),
                engine=str(root / "engine"),
                game_dir=str(root / "game"),
                game="k1",
                mode="cli",
                acquired_bundle=str(bundle_out),
                consume_acquired_bundle=False,
            )
            with mock.patch.object(stage, "checked", side_effect=fake_install_checked), \
                    mock.patch.dict(os.environ, seal_env, clear=True):
                stage.install(args_inst)
            self.assertEqual(len(inst_commands), 1)
            self.assertTrue(bundle_out.is_file())

            args_consume = argparse.Namespace(
                output=str(root / "inst-evidence-2"),
                work_dir=str(root / "inst-work-2"),
                guides=str(inst_guides),
                engine=str(root / "engine"),
                game_dir=str(root / "game"),
                game="k1",
                mode="cli",
                acquired_bundle=str(bundle_out),
                consume_acquired_bundle=True,
            )
            def fake_install_checked_2(command, log, **kwargs):
                digest = hashlib.sha256((inst_guides / "content/k1/full.md").read_bytes()).hexdigest()
                (Path(args_consume.output) / "report.json").write_text(json.dumps({
                    "status": "installed", "implementation": "rust", "mode": "cli",
                    "partial": False, "component_count": 1, "lane_errors": {"count": 0},
                    "omitted_components": [], "guide_sha256": digest,
                }), encoding="utf-8")

            with mock.patch.object(stage, "checked", side_effect=fake_install_checked_2), \
                    mock.patch.dict(os.environ, seal_env, clear=True):
                stage.install(args_consume)
            self.assertFalse(bundle_out.exists())

    def test_install_with_acquired_bundle_rejects_tampered_or_wrong_scope_bundles(self):
        url = "https://example.invalid/mod-a.zip"
        guide_body = f"# Guide\n\n## Mod List\n\n### Mod A\n[Mod A]({url})\n"
        with tempfile.TemporaryDirectory() as root_str:
            root = Path(root_str)
            guides = root / "guides"
            (guides / "content/k1").mkdir(parents=True)
            (guides / "content/k1/full.md").write_text(guide_body, encoding="utf-8")
            (guides / "content/k2").mkdir(parents=True)
            (guides / "content/k2/full.md").write_text(guide_body, encoding="utf-8")
            bundle_out = root / "acquired-bundle.seal"
            acq_args = argparse.Namespace(
                output=str(root / "acq-evidence"),
                work_dir=str(root / "acq-work"),
                guides=str(guides),
                engine=str(root / "engine"),
                bundle_out=str(bundle_out),
                game="k1",
                mode="cli",
            )

            def fake_acquire_checked(command, log, **kwargs):
                src_dir = Path(command[command.index("--source-dir") + 1])
                (src_dir / "mod-a.zip").write_bytes(b"PK\x03\x04valid")
                Path(log).parent.mkdir(parents=True, exist_ok=True)
                Path(log).write_text(json.dumps({
                    "type": "summary",
                    "summary": {"report": {
                        "outcomes": [{"status": "completed", "registryUrl": url, "filename": "mod-a.zip", "source": {"kind": "origin"}}],
                        "skipped": [],
                    }},
                }) + "\n", encoding="utf-8")

            seal_env = {"ARTIFACT_SEAL_KEY": "test-seal-key-material-0123456789abcdef"}
            with mock.patch.object(stage, "checked", side_effect=fake_acquire_checked), \
                    mock.patch.dict(os.environ, seal_env, clear=True):
                stage.acquire(acq_args)

            with mock.patch.object(stage, "checked") as checked, \
                    mock.patch.dict(os.environ, seal_env, clear=True):
                wrong_game = argparse.Namespace(
                    output=str(root / "e-game"), work_dir=str(root / "w-game"),
                    guides=str(guides), engine=str(root / "engine"), game_dir=str(root / "game"),
                    game="k2", mode="cli", acquired_bundle=str(bundle_out),
                )
                with self.assertRaisesRegex(ValueError, "identity"):
                    stage.install(wrong_game)
                checked.assert_not_called()

                (guides / "content/k1/full.md").write_text(guide_body + "\n### Extra\n", encoding="utf-8")
                changed_guide = argparse.Namespace(
                    output=str(root / "e-guide"), work_dir=str(root / "w-guide"),
                    guides=str(guides), engine=str(root / "engine"), game_dir=str(root / "game"),
                    game="k1", mode="cli", acquired_bundle=str(bundle_out),
                )
                with self.assertRaisesRegex(ValueError, "identity"):
                    stage.install(changed_guide)
                checked.assert_not_called()

                (guides / "content/k1/full.md").write_text(guide_body, encoding="utf-8")
                tampered = bytearray(bundle_out.read_bytes())
                tampered[-10] ^= 0xFF
                bundle_out.write_bytes(bytes(tampered))
                tampered_args = argparse.Namespace(
                    output=str(root / "e-tamper"), work_dir=str(root / "w-tamper"),
                    guides=str(guides), engine=str(root / "engine"), game_dir=str(root / "game"),
                    game="k1", mode="cli", acquired_bundle=str(bundle_out),
                )
                with self.assertRaises(ValueError):
                    stage.install(tampered_args)
                checked.assert_not_called()

    def test_acquire_and_install_cli_argument_parsing(self):
        with mock.patch.object(stage, "acquire") as acquire:
            stage.main(["acquire", "--guides", "guides", "--output", "evidence",
                        "--engine", "engine", "--work-dir", "work",
                        "--bundle-out", "bundle.seal", "--game", "k2"])
        acq_args = acquire.call_args.args[0]
        self.assertEqual(acq_args.mode, "cli")
        self.assertEqual(acq_args.install_profile, "minimal")
        self.assertEqual(acq_args.bundle_out, Path("bundle.seal"))

        with mock.patch.object(stage, "install") as install:
            stage.main(["install", "--guides", "guides", "--output", "evidence",
                        "--engine", "engine", "--work-dir", "work", "--game-dir", "game",
                        "--game", "k1", "--mode", "gui", "--acquired-bundle", "bundle.seal",
                        "--consume-acquired-bundle"])
        inst_args = install.call_args.args[0]
        self.assertEqual(inst_args.acquired_bundle, Path("bundle.seal"))
        self.assertTrue(inst_args.consume_acquired_bundle)

    def test_k1_widescreen_handles_absent_and_existing_ini_contracts(self):
        repo = Path(__file__).resolve().parents[2]
        widescreen_rs = (repo / "src/k1_widescreen.rs").read_text(encoding="utf-8")
        engine_rs = (repo / "src/engine/k1_widescreen.rs").read_text(encoding="utf-8")
        self.assertNotIn("K1 INI creation rejects every existing input", widescreen_rs)
        self.assertIn("fn prepare_widescreen_ini(", widescreen_rs)
        self.assertIn('"DeterministicWidescreenIniPatch"', widescreen_rs)
        self.assertIn('"DeliberateMinimalCreate"', widescreen_rs)
        self.assertIn('"Width=1920"', widescreen_rs)
        self.assertIn('"Height=1080"', widescreen_rs)
        self.assertIn("Graphics Options", widescreen_rs)
        self.assertIn("Display Options", widescreen_rs)
        self.assertIn("K1 existing INI changed before transactional replacement", engine_rs)
        self.assertIn("self.k1_publish(candidate, ini.is_some(), emit)?", engine_rs)
        self.assertIn('let overwrite = relative != "swkotor.ini" || allow_ini_overwrite;', engine_rs)

    def test_parallel_archive_verification_and_broken_archives_symlink_rejection(self):
        items = [(f"https://example.invalid/mod-{idx:02d}.zip", f"mod-{idx:02d}.zip",
                  f"payload-{idx:02d}".encode("utf-8")) for idx in range(12)]
        guide_lines = ["# Guide\n\n## Mod List\n"]
        for idx, (url, _, _) in enumerate(items):
            guide_lines.append(f"\n### Mod {idx:02d}\n[Mod {idx:02d}]({url})\n")
        guide_body = "".join(guide_lines)
        with tempfile.TemporaryDirectory() as root_str:
            root = Path(root_str)
            guides = root / "guides"
            (guides / "content/k1").mkdir(parents=True)
            guide_file = guides / "content/k1/full.md"
            guide_file.write_text(guide_body, encoding="utf-8")
            bundle_out = root / "bundle.seal"
            acq_args = argparse.Namespace(
                output=str(root / "acq-evidence"), work_dir=str(root / "acq-work"),
                guides=str(guides), engine=str(root / "engine"),
                bundle_out=str(bundle_out), game="k1", mode="cli",
            )

            def fake_acquire(command, log, **kwargs):
                src_dir = Path(command[command.index("--source-dir") + 1])
                outcomes = []
                for url, fname, data in items:
                    (src_dir / fname).write_bytes(data)
                    outcomes.append({"status": "completed", "registryUrl": url,
                                     "filename": fname, "source": {"kind": "origin"}})
                Path(log).parent.mkdir(parents=True, exist_ok=True)
                Path(log).write_text(json.dumps({
                    "type": "summary", "summary": {"report": {"outcomes": outcomes, "skipped": []}},
                }) + "\n", encoding="utf-8")

            seal_env = {"ARTIFACT_SEAL_KEY": "test-seal-key-material-0123456789abcdef"}
            with mock.patch.object(stage, "checked", side_effect=fake_acquire), \
                    mock.patch.dict(os.environ, seal_env, clear=True):
                stage.acquire(acq_args)

            # Broken symlink at work/archives must fail closed before unsealing.
            bad_work = root / "bad-inst-work"
            bad_work.mkdir()
            (bad_work / "archives").symlink_to(root / "nonexistent-target")
            bad_inst = argparse.Namespace(
                output=str(root / "bad-evidence"), work_dir=str(bad_work),
                guides=str(guides), engine=str(root / "engine"), game_dir=str(root / "game"),
                game="k1", mode="cli", acquired_bundle=str(bundle_out),
            )
            with mock.patch.dict(os.environ, seal_env, clear=True):
                with self.assertRaisesRegex(ValueError, "target archives directory is not empty"):
                    stage.install(bad_inst)

            # Direct _verify_acquired_archives preserves deterministic key ordering and catches corruption.
            archives_dir = root / "verify-archives"
            archives_dir.mkdir()
            for _, fname, data in items:
                (archives_dir / fname).write_bytes(data)
            verified, _, _ = stage._verify_acquired_archives(
                archives_dir, root / "acq-evidence/restore.json",
                root / "acq-evidence/archive-map.json", None, guide_file.resolve(),
            )
            self.assertEqual(list(verified), [fname for _, fname, _ in items])
            (archives_dir / "mod-07.zip").write_bytes(b"corrupt!!")
            with self.assertRaisesRegex(ValueError, "integrity check failed for mod-07.zip"):
                stage._verify_acquired_archives(
                    archives_dir, root / "acq-evidence/restore.json",
                    root / "acq-evidence/archive-map.json", None, guide_file.resolve(),
                )


if __name__ == "__main__":
    unittest.main()
