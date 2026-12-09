"""Credential-free CI contracts; no Rust harnesses or application tests."""
import copy
import json
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import repo_identity

SPEC = importlib.util.spec_from_file_location("fullrun_contract", Path(__file__).with_name("fullrun_contract.py"))
ci = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ci)
OWN = "a" * 40
OTHER = "b" * 40

def config(role):
    engine_repo = repo_identity.resolve_engine_repository()
    guide_repo = repo_identity.resolve_sibling_repository("mod-builds")
    return {"schema_version": 1, "role": role, "repository": engine_repo if role == "engine" else guide_repo,
            "engine_repository": engine_repo, "guide_repository": guide_repo, "counterpart_sha": OTHER}

def dynamic_config(role):
    return {"schema_version": 1, "role": role,
            "engine_repo_name": "ModSync.rs", "guide_repo_name": "mod-builds", "counterpart_sha": OTHER}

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
    def test_owned_engine_push_admits_full_run(self):
        c = config("engine")
        p = ci.plan(c, c["repository"], OWN, operation="full", event="push")
        self.assertEqual(p["operation"], "full")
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
    def test_non_installation_operations_remain_valid(self):
        c = config("engine")
        self.assertEqual(ci.plan(c, c["repository"], OWN, operation="check")["claim"], "workflow-contract-only")
        self.assertEqual(ci.plan(c, c["repository"], OWN, operation="install")["operation"], "install")
    def test_dynamic_repo_name_config_works_for_any_owner(self):
        for owner in ("alice", "acme-org"):
            engine_plan = ci.plan(dynamic_config("engine"), f"{owner}/ModSync.rs", OWN, operation="full", event="push")
            self.assertEqual(engine_plan["owner_repository"], f"{owner}/ModSync.rs")
            self.assertEqual(engine_plan["engine_repository"], f"{owner}/ModSync.rs")
            self.assertEqual(engine_plan["guide_repository"], f"{owner}/mod-builds")
            self.assertEqual((engine_plan["engine_sha"], engine_plan["guide_sha"]), (OWN, OTHER))
            guide_plan = ci.plan(dynamic_config("guides"), f"{owner}/mod-builds", OWN)
            self.assertEqual(guide_plan["owner_repository"], f"{owner}/mod-builds")
            self.assertEqual(guide_plan["engine_repository"], f"{owner}/ModSync.rs")
            self.assertEqual(guide_plan["guide_repository"], f"{owner}/mod-builds")
            self.assertEqual((guide_plan["engine_sha"], guide_plan["guide_sha"]), (OTHER, OWN))
    def test_dynamic_repo_name_config_rejects_mismatches_and_untrusted_forks(self):
        with self.assertRaisesRegex(ValueError, "owning repository"):
            ci.plan(dynamic_config("engine"), "alice/other-repo", OWN)
        with self.assertRaisesRegex(ValueError, "owning repository"):
            ci.plan(dynamic_config("guides"), "alice/ModSync.rs", OWN)
        with self.assertRaises(ValueError):
            ci.plan(dynamic_config("engine"), "alice/ModSync.rs", OWN, operation="full",
                    event="pull_request", trusted_pull_request=False)
        for bad_config in (
            {"schema_version": 1, "role": "engine", "engine_repo_name": "ModSync.rs", "guide_repo_name": 123, "counterpart_sha": OTHER},
            {"schema_version": 1, "role": "engine", "engine_repo_name": "ModSync.rs", "counterpart_sha": OTHER},
            {"schema_version": 1, "role": "engine", "repository": "alice/ModSync.rs", "counterpart_sha": OTHER},
            {"schema_version": 1, "role": "engine", "engine_repo_name": "ModSync.rs", "guide_repo_name": "mod-builds"},
        ):
            with self.subTest(bad_config=bad_config), self.assertRaises(ValueError):
                ci.plan(bad_config, "alice/ModSync.rs", OWN)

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
    def test_install_requires_artifact_seal_key(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "ARTIFACT_SEAL_KEY"):
                ci.require_stage_credentials("install")
        present = {"ARTIFACT_SEAL_KEY": "test-private-value" * 2}
        with mock.patch.dict(os.environ, present, clear=True):
            res = ci.require_stage_credentials("install")
            self.assertEqual(res["status"], "credentials-present")
            self.assertEqual(res["diagnostics_retention"], "disabled")
    def test_optional_diagnostics_credentials_are_validated_when_present(self):
        valid_recipient = _dummy_age_recipient()
        base = {"ARTIFACT_SEAL_KEY": "test-private-value" * 2}
        with mock.patch.dict(os.environ, {**base, "DIAGNOSTICS_ENCRYPTION_KEY": "short"}, clear=True):
            with self.assertRaisesRegex(ValueError, "DIAGNOSTICS_ENCRYPTION_KEY"):
                ci.require_stage_credentials("install")
        with mock.patch.dict(os.environ, {**base, "DIAGNOSTICS_ENCRYPTION_RECIPIENT": "age1invalid"}, clear=True):
            with self.assertRaises(ValueError):
                ci.require_stage_credentials("install")
        with mock.patch.dict(os.environ, {**base, "DIAGNOSTICS_ENCRYPTION_RECIPIENT": valid_recipient,
                                          "DIAGNOSTICS_ENCRYPTION_KEY": "short"}, clear=True):
            res = ci.require_stage_credentials("install")
            self.assertEqual(res["diagnostics_retention"], "recipient")
    def test_cli_failure_names_missing_or_short_seal_key_without_exposing_values(self):
        import contextlib
        import io
        errors = io.StringIO()
        with mock.patch.dict(os.environ, {"ARTIFACT_SEAL_KEY": "test-private-value"}, clear=True), contextlib.redirect_stderr(errors):
            self.assertEqual(ci.main(["check-credentials", "--stage", "install"]), 1)
        self.assertIn("shorter than 32 bytes: ARTIFACT_SEAL_KEY", errors.getvalue())
        self.assertIn("docs/ci-fullruns.md#minimum-setup", errors.getvalue())
        self.assertNotIn("test-private-value", errors.getvalue())
        errors = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), contextlib.redirect_stderr(errors):
            self.assertEqual(ci.main(["check-credentials", "--stage", "install"]), 1)
        self.assertIn("missing: ARTIFACT_SEAL_KEY", errors.getvalue())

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
    def test_full_requires_every_runtime_stage(self):
        results = {name: {"result": "success"} for name in ("plan", "toolkit", "install")}
        self.assertEqual(ci.aggregate("full", results)["status"], "passed")
        changed = copy.deepcopy(results)
        changed["install"]["result"] = "skipped"
        with self.assertRaises(ValueError):
            ci.aggregate("full", changed)
        with self.assertRaises(ValueError):
            ci.aggregate("full", results, require_production=True, require_comparison=True)
        results.update(production={"result": "success"}, comparison={"result": "success"})
        self.assertEqual(ci.aggregate("full", results, require_production=True, require_comparison=True)["cross_lane_parity"], "compared")
        with self.assertRaises(ValueError):
            ci.aggregate("full", results, require_production=True, require_comparison=True, require_lint=True)
        results["lint"] = {"result": "success"}
        self.assertEqual(ci.aggregate("full", results, require_production=True, require_comparison=True, require_lint=True)["status"], "passed")

    def test_full_and_install_require_acquire_when_present_or_requested(self):
        base = {name: {"result": "success"} for name in ("plan", "toolkit", "install")}
        for op in ("full", "install"):
            with self.assertRaisesRegex(ValueError, "acquire"):
                ci.aggregate(op, base, require_acquire=True)
            for state in ("failure", "skipped", "cancelled", None):
                with self.subTest(op=op, state=state), self.assertRaisesRegex(ValueError, "acquire"):
                    ci.aggregate(op, {**base, "acquire": {"result": state}})
            passed = ci.aggregate(op, {**base, "acquire": {"result": "success"}}, require_acquire=True)
            self.assertEqual(passed["status"], "passed")
            self.assertIn("acquire", passed["required_jobs"])
        self.assertEqual(ci.aggregate("check", {"plan": {"result": "success"}, "toolkit": {"result": "success"}, "acquire": {"result": "skipped"}})["status"], "passed")
        with self.assertRaises(ValueError):
            ci.aggregate("check", {"plan": {"result": "success"}, "toolkit": {"result": "success"}, "acquire": {"result": "success"}}, require_acquire=True)

    def test_default_workflow_policy_uses_full_for_pr_and_dispatch(self):
        self.assertEqual(ci.workflow_policy("push")["install_profile"], "quick")
        self.assertEqual(ci.workflow_policy("pull_request")["install_profile"], "full")
        self.assertEqual(ci.workflow_policy("workflow_dispatch")["install_profile"], "full")

if __name__ == "__main__":
    unittest.main()
