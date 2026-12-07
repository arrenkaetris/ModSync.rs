"""Credential-free CI contracts; no Rust harnesses or application tests."""
import copy
import json
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location("fullrun_contract", Path(__file__).with_name("fullrun_contract.py"))
ci = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ci)
OWN = "a" * 40
OTHER = "b" * 40

def config(role):
    return {"schema_version": 1, "role": role, "repository": "arrenkaetris/ModSync.rs" if role == "engine" else "kolto-labs/mod-builds",
            "engine_repository": "arrenkaetris/ModSync.rs", "guide_repository": "kolto-labs/mod-builds", "counterpart_sha": OTHER}

def report(mode="cli"):
    value = {"status": "installed", "implementation": "rust", "mode": mode, "partial": False,
             "omitted_components": [], "component_count": 20, "lane_errors": {"count": 0}, "guide_sha256": "c" * 64}
    if mode == "gui":
        value.update(gui={"coverage": "full"}, gui_not_covered={"excluded_widescreen": [], "widescreen_phase": "none_in_input"})
    return value

class Plans(unittest.TestCase):
    def test_engine_variant_tests_trigger_commit_and_pinned_guides(self):
        c = config("engine")
        p = ci.plan(c, c["repository"], OWN)
        self.assertEqual((p["engine_sha"], p["guide_sha"]), (OWN, OTHER))
    def test_guide_variant_tests_trigger_guides_and_pinned_engine(self):
        c = config("guides")
        p = ci.plan(c, c["repository"], OWN)
        self.assertEqual((p["engine_sha"], p["guide_sha"]), (OTHER, OWN))
    def test_counterpart_override_is_exact_and_changes_plan_identity(self):
        c = config("engine")
        self.assertNotEqual(ci.plan(c, c["repository"], OWN)["plan_id"],
                            ci.plan(c, c["repository"], OWN, "c" * 40)["plan_id"])
        for ref in ("main", "", "a" * 39, "A" * 40, "a" * 40 + "\n"):
            if ref == "":
                continue
            with self.subTest(ref=ref), self.assertRaises(ValueError):
                ci.plan(c, c["repository"], OWN, ref)
    def test_cross_repository_execution_is_not_shared_ci(self):
        with self.assertRaisesRegex(ValueError, "owning repository"):
            ci.plan(config("engine"), "other/caller", OWN)
    def test_owner_role_cannot_substitute_another_repository(self):
        c = config("engine"); c["engine_repository"] = "other/engine"
        with self.assertRaises(ValueError): ci.plan(c, c["repository"], OWN)
    def test_owned_engine_push_admits_full_run_and_producer_writes(self):
        c = config("engine")
        p = ci.plan(c, c["repository"], OWN, operation="full", write_cache=True, event="push")
        self.assertEqual(p["operation"], "full")
        self.assertTrue(p["cache_writer"])
        self.assertEqual((p["engine_sha"], p["guide_sha"]), (OWN, OTHER))
    def test_untrusted_events_and_guide_push_cannot_admit_private_operations(self):
        for role, event in (("engine", "pull_request"), ("engine", "pull_request_target"),
                            ("engine", "workflow_run"), ("guides", "push")):
            c = config(role)
            for operation in ci.OPERATIONS:
                if operation == "check":
                    ci.plan(c, c["repository"], OWN, operation=operation, event=event)
                else:
                    with self.subTest(role=role, event=event, operation=operation), self.assertRaises(ValueError):
                        ci.plan(c, c["repository"], OWN, operation=operation, event=event)
    def test_invalid_modes_and_writer_types_fail_closed(self):
        c = config("engine")
        for kw in ({"game":"k3"}, {"mode":"manual"}, {"operation":"renew"}, {"write_cache":"false"}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                ci.plan(c, c["repository"], OWN, **kw)
    def test_nonproducer_operations_ignore_the_producer_checkbox(self):
        c = config("engine")
        for operation in ("check", "install", "seed", "p2p"):
            self.assertFalse(ci.plan(c, c["repository"], OWN, operation=operation, write_cache=True)["cache_writer"])

def _dummy_age_recipient():
    alphabet = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
    data = [0] * 52
    prefix = [ord(c) >> 5 for c in "age"] + [0] + [ord(c) & 31 for c in "age"]
    gen = (0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)
    chk = 1
    for v in prefix + data + [0] * 6:
        b = chk >> 25
        chk = ((chk & 0x1ffffff) << 5) ^ v
        for i in range(5):
            if (b >> i) & 1:
                chk ^= gen[i]
    chk ^= 1
    checksum = [(chk >> (5 * (5 - i))) & 31 for i in range(6)]
    return "age1" + "".join(alphabet[i] for i in data + checksum)


class StageCredentials(unittest.TestCase):
    def test_optional_stages_succeed_without_secrets_and_install_needs_cache_key_only(self):
        for stage in ("archives", "seed"):
            with self.subTest(stage=stage), mock.patch.dict(os.environ, {}, clear=True):
                res = ci.require_stage_credentials(stage)
                self.assertEqual(res["status"], "credentials-present")
                self.assertEqual(res["diagnostics_retention"], "disabled")
        for stage in ("games", "install"):
            with self.subTest(stage=stage), mock.patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(ValueError, "CACHE_ENCRYPTION_KEY"):
                    ci.require_stage_credentials(stage)
            present = {"CACHE_ENCRYPTION_KEY": "test-private-value" * 2}
            with self.subTest(stage=stage), mock.patch.dict(os.environ, present, clear=True):
                res = ci.require_stage_credentials(stage)
                self.assertEqual(res["status"], "credentials-present")
                self.assertEqual(res["diagnostics_retention"], "disabled")
    def test_optional_diagnostics_credentials_are_validated_when_present(self):
        valid_recipient = _dummy_age_recipient()
        with mock.patch.dict(os.environ, {"DIAGNOSTICS_ENCRYPTION_KEY": "short"}, clear=True):
            with self.assertRaisesRegex(ValueError, "DIAGNOSTICS_ENCRYPTION_KEY"):
                ci.require_stage_credentials("archives")
        with mock.patch.dict(os.environ, {"DIAGNOSTICS_ENCRYPTION_RECIPIENT": "age1invalid"}, clear=True):
            with self.assertRaises(ValueError):
                ci.require_stage_credentials("archives")
        with mock.patch.dict(os.environ, {"DIAGNOSTICS_ENCRYPTION_RECIPIENT": valid_recipient,
                                          "DIAGNOSTICS_ENCRYPTION_KEY": "short"}, clear=True):
            res = ci.require_stage_credentials("archives")
            self.assertEqual(res["diagnostics_retention"], "recipient")
    def test_cli_failure_names_missing_or_short_cache_key_without_exposing_values(self):
        import contextlib
        import io
        errors = io.StringIO()
        with mock.patch.dict(os.environ, {"CACHE_ENCRYPTION_KEY": "test-private-value"}, clear=True), contextlib.redirect_stderr(errors):
            self.assertEqual(ci.main(["check-credentials", "--stage", "install"]), 1)
        self.assertIn("shorter than 32 bytes: CACHE_ENCRYPTION_KEY", errors.getvalue())
        self.assertIn("docs/ci-fullruns.md#minimum-setup", errors.getvalue())
        self.assertNotIn("test-private-value", errors.getvalue())
        errors = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(errors):
            self.assertEqual(ci.main(["check-credentials", "--stage", "games"]), 1)
        self.assertIn("missing: CACHE_ENCRYPTION_KEY", errors.getvalue())

class CompleteCoverage(unittest.TestCase):
    def test_complete_cli_and_gui_are_single_lane_evidence_only(self):
        for mode in ("cli", "gui"):
            self.assertEqual(ci.require_complete(report(mode), mode)["cross_lane_parity"], "unverified")
    def test_missing_partial_omitted_and_quarantined_reports_fail(self):
        for patch in ({"status":"partial"}, {"status":"blocked"}, {"partial":True},
                      {"partial":None}, {"omitted_components":[{}]}, {"omitted_components":None},
                      {"component_count":0}, {"component_count":True}, {"lane_errors":{"count":1}},
                      {"lane_errors":None}, {"mode":"gui"}):
            r = report(); r.update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                ci.require_complete(r, "cli")
    def test_guide_mismatch_fails(self):
        with self.assertRaisesRegex(ValueError, "digest"):
            ci.require_complete(report(), "cli", "d" * 64)
    def test_gui_subset_and_widescreen_omission_fail(self):
        for patch in ({"gui":{"coverage":"subset"}}, {"gui":None},
                      {"gui_not_covered":{"excluded_widescreen":[{}],"widescreen_phase":"not_covered_by_gui_lane"}}):
            r = report("gui"); r.update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                ci.require_complete(r, "gui")

class Aggregate(unittest.TestCase):
    def test_failure_retains_a_failed_verdict_and_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / "result.json"
            with mock.patch.dict(os.environ, {"NEEDS_JSON": "{}"}):
                self.assertEqual(ci.main(["aggregate", "--operation", "full", "--output", str(output)]), 1)
            self.assertEqual(json.loads(output.read_text())["status"], "failed")
    def test_failure_skip_cancel_and_missing_all_fail(self):
        for state in ("failure", "skipped", "cancelled", None):
            with self.subTest(state=state), self.assertRaises(ValueError):
                ci.aggregate("install", {"plan":{"result":"success"}, "toolkit":{"result":"success"},
                                         "install":{"result":state}})
    def test_requested_scope_is_explicit(self):
        self.assertEqual(ci.aggregate("check", {"plan":{"result":"success"}, "toolkit":{"result":"success"}})["operation"], "check")
        with self.assertRaises(ValueError): ci.aggregate("full", {"plan":{"result":"success"}, "toolkit":{"result":"success"}})
    def test_full_requires_every_runtime_stage_but_never_implicit_seed(self):
        results = {name: {"result": "success"} for name in ("plan", "toolkit", "games", "archives", "install", "p2p")}
        results["seed"] = {"result": "skipped"}
        self.assertEqual(ci.aggregate("full", results)["status"], "passed")
        for name in ("games", "archives", "install", "p2p"):
            changed = copy.deepcopy(results)
            changed[name]["result"] = "skipped"
            with self.subTest(stage=name), self.assertRaises(ValueError):
                ci.aggregate("full", changed)

if __name__ == "__main__":
    unittest.main()
