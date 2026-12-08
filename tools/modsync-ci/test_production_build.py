"""Verify sealed and unsealed exact-head production binary handoffs."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock
import zipfile

import ports
import production_build as pb


def _fake_elf():
    header = bytearray(64)
    header[:7] = b"\x7fELF\x02\x01\x01"
    header[16:18] = (2).to_bytes(2, "little")
    header[18:20] = (62).to_bytes(2, "little")
    return bytes(header) + b"\x00" * 64


class ProductionBuildOptionalEncryption(unittest.TestCase):
    def _seed_source(self, root):
        (root / ".github/workflows").mkdir(parents=True)
        (root / "Cargo.toml").write_text('[package]\nname="modsync"\nversion="0.1.0"\n', encoding="utf-8")
        (root / "Cargo.lock").write_text("version = 3\n", encoding="utf-8")
        (root / pb.WORKFLOW).write_text("name: prod\n", encoding="utf-8")
        (root / pb.FULLRUN_WORKFLOW).write_text("name: fullrun\n", encoding="utf-8")

    def _build_bundle(self, src, pub_dir, head, mode="cli"):
        binary = _fake_elf()
        rec = pb.recipe(mode, root=src)
        record = {
            "schema": 1,
            "mode": mode,
            "repository": pb.REPOSITORY,
            "ref": "refs/heads/main",
            "head_sha": head,
            "repository_id": "101",
            "repository_owner_id": "202",
            "run_id": "303",
            "run_attempt": "1",
            "workflow_ref": f"{pb.REPOSITORY}/{pb.WORKFLOW}@refs/heads/main",
            "workflow_sha": head,
            "job": "production",
            "event": "workflow_dispatch",
            "recipe": rec,
            "recipe_sha256": pb.digest(pb.stable(rec)),
            "compiler": "rustc 1.95.0 (fixture)\nhost: x86_64-unknown-linux-gnu\n",
            "cargo": "cargo 1.95.0 (fixture)",
            "binary": {"filename": "modsync", "bytes": len(binary), "sha256": pb.digest(binary)},
        }
        pub_dir.mkdir(parents=True)
        (pub_dir / "modsync").write_bytes(binary)
        (pub_dir / "build-provenance.json").write_bytes(pb.stable(record))
        return binary, rec, record

    def _mock_api_for_zip(self, zip_bytes, head, mode="cli"):
        zip_digest = "sha256:" + hashlib.sha256(zip_bytes).hexdigest()
        repo = {"full_name": pb.REPOSITORY, "id": 101, "owner": {"id": 202}}
        workflow = {"id": 55, "path": pb.WORKFLOW}
        run = {
            "id": 303, "run_attempt": 1, "head_sha": head, "head_branch": "main",
            "workflow_id": 55, "path": pb.WORKFLOW, "event": "workflow_dispatch",
            "status": "completed", "conclusion": "success",
            "repository": {"id": 101}, "head_repository": {"id": 101},
        }
        art_name = pb.artifact_name(mode, head, 303, 1)
        artifact = {
            "id": 909, "name": art_name, "expired": False,
            "expires_at": "2099-01-01T00:00:00Z",
            "size_in_bytes": len(zip_bytes), "digest": zip_digest,
            "workflow_run": {
                "id": 303, "head_sha": head, "head_branch": "main",
                "repository_id": 101, "head_repository_id": 101,
            },
        }

        class FakeAPI:
            def get(self, suffix):
                if suffix == "":
                    return repo
                if suffix == "/actions/workflows/production-build.yml":
                    return workflow
                if suffix.startswith("/actions/workflows/55/runs"):
                    return {"workflow_runs": [run]}
                if suffix == "/actions/runs/303/attempts/1":
                    return run
                if suffix == "/actions/runs/303/attempts/1/jobs?per_page=100":
                    return {"total_count": 1, "jobs": [{
                        "name": f"production-{mode}", "status": "completed",
                        "conclusion": "success", "head_sha": head, "run_id": 303,
                    }]}
                if suffix == "/actions/runs/303/artifacts?per_page=100":
                    return {"total_count": 1, "artifacts": [artifact]}
                if suffix == "/actions/artifacts/909":
                    return artifact
                raise AssertionError(f"Unexpected GET {suffix}")

            def download(self, aid):
                assert aid == 909
                return zip_bytes

        return FakeAPI()

    def test_unsealed_seal_fetch_and_ports_consume_without_cache_key(self):
        head = "a" * 40
        orig_recipe = pb.recipe
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            self._seed_source(src)
            pub_dir = root / "publish"
            staged_dir = root / "staged"
            env = {
                "GITHUB_REPOSITORY": pb.REPOSITORY,
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_SHA": head,
                "GITHUB_REPOSITORY_ID": "101",
                "GITHUB_REPOSITORY_OWNER_ID": "202",
            }
            with mock.patch.object(pb, "recipe", side_effect=lambda m, root=None: orig_recipe(m, root=src)), \
                 mock.patch.dict(os.environ, env, clear=True):
                binary, rec, _ = self._build_bundle(src, pub_dir, head)
                pb.seal_bundle(argparse.Namespace(mode="cli", input=str(pub_dir), output=str(staged_dir)))

            self.assertEqual(sorted(p.name for p in staged_dir.iterdir()),
                             ["build-provenance.json", "inner-provenance.json", "modsync"])
            outer = json.loads((staged_dir / "build-provenance.json").read_text())
            self.assertEqual(outer["encryption"], "none")
            self.assertEqual(outer["binary_sha256"], pb.digest(binary))

            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                for p in staged_dir.iterdir():
                    zf.write(p, p.name)
            api = self._mock_api_for_zip(buf.getvalue(), head)
            ident = {"repository": pb.REPOSITORY, "ref": "refs/heads/main", "head_sha": head}
            with mock.patch.dict(os.environ, env, clear=True):
                fetched_bin, verified = pb.fetch_once(api, ident, rec, "cli")
            self.assertEqual(fetched_bin, binary)
            self.assertIsNone(verified["ciphertext_sha256"])

            # Verify ports.consume_verified_build accepts ciphertext_sha256=None.
            target_bin = src / "target/release/modsync"
            target_bin.parent.mkdir(parents=True)
            target_bin.write_bytes(binary)
            target_bin.chmod(0o755)
            receipt = {
                "schema": 1, "status": "verified", **ident, "mode": "cli",
                "binary_path": str(target_bin), "binary_sha256": pb.digest(binary),
                "binary_bytes": len(binary), **verified,
            }
            payload = json.dumps({"schema_version": 1, "source_path": str(src), "receipt": receipt}).encode()
            with tempfile.TemporaryFile(dir=root) as tf:
                tf.write(payload)
                tf.flush()
                os.fchmod(tf.fileno(), 0o400)
                fd = os.open(f"/proc/self/fd/{tf.fileno()}", os.O_RDONLY | os.O_CLOEXEC)
            private = root / "private"
            private.mkdir()
            report = {}
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(subprocess, "check_output", return_value=head), \
                 mock.patch.object(pb, "ROOT", src):
                dest = ports.consume_verified_build(fd, src, "cli", private, report)
            self.assertEqual(dest.read_bytes(), binary)
            self.assertIsNone(report["production_build"]["ciphertext_sha256"])

    def test_sealed_bundle_requires_cache_key_when_fetched(self):
        head = "a" * 40
        orig_recipe = pb.recipe
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            self._seed_source(src)
            pub_dir = root / "publish"
            staged_dir = root / "staged"
            env = {
                "GITHUB_REPOSITORY": pb.REPOSITORY,
                "GITHUB_REF": "refs/heads/main",
                "GITHUB_SHA": head,
                "ARTIFACT_SEAL_KEY": "k" * 32,
            }
            with mock.patch.object(pb, "recipe", side_effect=lambda m, root=None: orig_recipe(m, root=src)), \
                 mock.patch.dict(os.environ, env, clear=True):
                binary, rec, _ = self._build_bundle(src, pub_dir, head)
                pb.seal_bundle(argparse.Namespace(mode="cli", input=str(pub_dir), output=str(staged_dir)))

            self.assertEqual(sorted(p.name for p in staged_dir.iterdir()),
                             ["build-provenance.json", "production.seal"])
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                for p in staged_dir.iterdir():
                    zf.write(p, p.name)
            api = self._mock_api_for_zip(buf.getvalue(), head)
            ident = {"repository": pb.REPOSITORY, "ref": "refs/heads/main", "head_sha": head}
            env_no_key = {"GITHUB_REPOSITORY_ID": "101", "GITHUB_REPOSITORY_OWNER_ID": "202"}
            with mock.patch.dict(os.environ, env_no_key, clear=True):
                with self.assertRaisesRegex(ValueError, "ARTIFACT_SEAL_KEY"):
                    pb.fetch_once(api, ident, rec, "cli")
            with mock.patch.dict(os.environ, {**env_no_key, "ARTIFACT_SEAL_KEY": "k" * 32}, clear=True):
                fetched_bin, verified = pb.fetch_once(api, ident, rec, "cli")
            self.assertEqual(fetched_bin, binary)
            self.assertEqual(len(verified["ciphertext_sha256"]), 64)


if __name__ == "__main__":
    unittest.main()
