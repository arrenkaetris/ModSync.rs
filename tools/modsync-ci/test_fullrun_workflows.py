"""Validate actual owned workflow graph and pins, not copies of YAML strings."""
import json
import contextlib
import io
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
import yaml
import fullrun_contract
import repo_identity

ROOT = Path(__file__).resolve().parents[2]

class WorkflowGraph(unittest.TestCase):
    def test_workflows_consolidated_to_four_files(self):
        files = {path.name for path in (ROOT / ".github/workflows").iterdir() if path.is_file()}
        self.assertLessEqual(len(files), 4)
        self.assertEqual(files, {"fullrun.yml", "production-build.yml", "pages.yml", "release.yml"})

    def test_every_local_workflow_action_and_python_entrypoint_exists(self):
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            document = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
            for job in document.get("jobs", {}).values():
                uses = job.get("uses", "")
                if uses:
                    self.assertTrue(uses.startswith("./.github/workflows/"), "CI runtime must remain repository owned")
                    self.assertTrue((ROOT / uses[2:]).is_file(), (path.name, uses))
                for step in job.get("steps", []):
                    action = step.get("uses", "")
                    if action.startswith("./"):
                        self.assertTrue((ROOT / action[2:] / "action.yml").is_file())
                    for tool in re.findall(r"tools/modsync-ci/[A-Za-z0-9_-]+\.py", step.get("run", "")):
                        self.assertTrue((ROOT / tool).is_file(), tool)
    def test_every_installation_plan_runs_and_requires_the_patcher_comparison(self):
        # A single-route dispatch still runs all three backends, so it must still be
        # compared against the packaged lane rather than pass as "unverified".
        main = yaml.load((ROOT / ".github/workflows/fullrun.yml").read_text(), Loader=yaml.BaseLoader)
        comparison = main["jobs"]["comparison"]
        self.assertNotIn("modes", comparison["if"])
        compare_step = next(s for s in comparison["steps"] if "MODES" in s.get("env", {}))
        self.assertEqual(compare_step["env"]["MODES"], "${{ join(fromJSON(needs.plan.outputs.modes), ',') }}")
        required = main["jobs"]["result"]["steps"][1]["env"]["REQUIRE_COMPARISON"]
        self.assertNotIn("modes", required)
        self.assertIn("install", required)

    def test_matrix_has_no_fail_fast_and_honest_final_collector(self):
        main = yaml.load((ROOT / ".github/workflows/fullrun.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(main["jobs"]["install"]["strategy"]["fail-fast"], "false")
        self.assertEqual(main["jobs"]["install"]["strategy"]["matrix"]["patcher_backend"],
                         ["ody-patcher", "holo-patcher", "mod-packaged"])
        self.assertEqual(main["jobs"]["comparison"]["strategy"]["fail-fast"], "false")
        gate = main["jobs"]["result"]
        self.assertIn("always()", gate["if"])
        self.assertEqual(set(gate["needs"]), {"plan", "toolkit", "lint", "production", "acquire", "install", "comparison"})
        collector = next(step for step in gate["steps"] if "NEEDS_JSON" in step.get("env", {}))
        self.assertIn("REQUIRE_COMPARISON", collector["env"])
        self.assertIn("REQUIRE_PRODUCTION", collector["env"])
        self.assertIn("REQUIRE_ACQUIRE", collector["env"])
        self.assertIn("REQUIRE_LINT", collector["env"])
        self.assertIn("!= 'quick'", main["jobs"]["lint"]["if"])
        self.assertIn("!= 'quick'", collector["env"]["REQUIRE_LINT"])
        producer = main["jobs"]["production"]
        self.assertEqual(producer["uses"], "./.github/workflows/production-build.yml")
        self.assertEqual(producer["with"]["modes"], "${{ needs.plan.outputs.modes }}")
        self.assertIn("!= 'quick'", producer["if"])
        self.assertIn("production", main["jobs"]["install"]["needs"])
        self.assertIn("acquire", main["jobs"]["install"]["needs"])
    def test_install_admits_skipped_producers_but_not_cancelled_or_invalid_plans(self):
        main = yaml.load((ROOT / ".github/workflows/fullrun.yml").read_text(), Loader=yaml.BaseLoader)
        expression = main["jobs"]["install"]["if"][3:-2].strip()
        for operation, plan, production, acquire, cancelled, expected in (
                ("install", "success", "success", "success", False, True),
                ("full", "success", "success", "success", False, True),
                ("check", "success", "success", "success", False, False),
                ("install", "failure", "success", "success", False, False),
                ("install", "success", "failure", "success", False, False),
                ("install", "success", "skipped", "success", False, False),
                ("install", "success", "success", "failure", False, False),
                ("install", "success", "success", "skipped", False, False),
                ("install", "success", "success", "success", True, False)):
            value = expression.replace("needs.plan.outputs.operation", repr(operation)).replace("needs.plan.result", repr(plan))
            value = value.replace("needs.production.result", repr(production)).replace("needs.acquire.result", repr(acquire))
            for name, result in (("success",False),("failure",False),("cancelled",cancelled)):
                value = value.replace(name+"()", repr(result))
            value = value.replace("&&", " and ").replace("||", " or ").replace("!", " not ")
            self.assertEqual(eval(value, {"__builtins__": {}}), expected)
    def test_acquire_runs_once_per_game_before_install_with_headroom(self):
        main = yaml.load((ROOT / ".github/workflows/fullrun.yml").read_text(), Loader=yaml.BaseLoader)
        acquire = main["jobs"]["acquire"]
        self.assertEqual(acquire["needs"], ["plan", "production"])
        self.assertEqual(acquire["strategy"]["fail-fast"], "false")
        self.assertEqual(acquire["strategy"]["matrix"], {"game": "${{ fromJSON(needs.plan.outputs.games) }}"})
        self.assertGreaterEqual(int(acquire["timeout-minutes"]), 120)
        acquire_expr = acquire["if"][3:-2].strip()
        for operation, plan, production, cancelled, expected in (
                ("install", "success", "success", False, True),
                ("full", "success", "success", False, True),
                ("check", "success", "success", False, False),
                ("full", "failure", "success", False, False),
                ("full", "success", "skipped", False, False),
                ("full", "success", "success", True, False)):
            value = acquire_expr.replace("needs.plan.outputs.operation", repr(operation)).replace("needs.plan.result", repr(plan))
            value = value.replace("needs.production.result", repr(production))
            for name, result in (("success", False), ("failure", False), ("cancelled", cancelled)):
                value = value.replace(name + "()", repr(result))
            value = value.replace("&&", " and ").replace("||", " or ").replace("!", " not ")
            self.assertEqual(eval(value, {"__builtins__": {}}), expected)
        acquire_step = next(s for s in acquire["steps"] if s.get("id") == "acquisition")
        self.assertIn("fullrun_stage.py acquire", acquire_step["run"])
        self.assertIn("--bundle-out", acquire_step["run"])
        upload_step = next(s for s in acquire["steps"] if s.get("uses", "").startswith("actions/upload-artifact@"))
        self.assertEqual(upload_step["with"]["name"], "acquired-inputs-${{ matrix.game }}-${{ github.run_id }}-${{ github.run_attempt }}")

        install = main["jobs"]["install"]
        self.assertGreaterEqual(int(install["timeout-minutes"]), 180)
        download_step = next(s for s in install["steps"] if s.get("uses", "").startswith("actions/download-artifact@"))
        self.assertEqual(download_step["with"]["name"], "acquired-inputs-${{ matrix.game }}-${{ github.run_id }}-${{ github.run_attempt }}")
        install_step = next(s for s in install["steps"] if s.get("id") == "installation")
        self.assertIn("--acquired-bundle", install_step["run"])
    def test_pins_are_valid_and_variants_bind_their_own_subject(self):
        config = json.loads((ROOT / ".github/fullrun.json").read_text())
        self.assertRegex(config["counterpart_sha"], r"^[0-9a-f]{40}$")
        self.assertIn(config["role"], ("engine", "guides"))
        self.assertEqual(config["engine_repo_name"], "ModSync.rs")
        self.assertEqual(config["guide_repo_name"], "mod-builds")
        planned = fullrun_contract.plan(config, "example-org/ModSync.rs", "a" * 40)
        self.assertEqual(planned["engine_repository"], "example-org/ModSync.rs")
        self.assertEqual(planned["guide_repository"], "example-org/mod-builds")
    def test_event_defaults_bind_trusted_pr_heads_and_keep_pushes_quick(self):
        main = yaml.load((ROOT / ".github/workflows/fullrun.yml").read_text(), Loader=yaml.BaseLoader)
        step = next(s for s in main["jobs"]["plan"]["steps"] if s.get("id") == "request")
        defaults = json.loads(main["env"]["FULLRUN_DEFAULTS"])
        self.assertEqual(defaults["pull_request"], "full")
        self.assertEqual(defaults["workflow_dispatch"], "full")
        self.assertEqual(main["on"]["workflow_dispatch"]["inputs"]["install_profile"]["default"], "full")
        self.assertIn("!= 'quick'", main["jobs"]["lint"]["if"])
        for event, head_repo, requested, base, expected, profile in (
                ("push", None, "", "feature", "check", "quick"),
                ("pull_request", None, "", "feature", "full", "full"),
                ("pull_request", None, "", "main", "full", "full"),
                ("pull_request", None, "", "release/v1", "full", "full"),
                ("pull_request", "fork/ModSync.rs", "", "feature", "check", "quick"),
                ("workflow_dispatch", None, "full", "feature", "full", "full"),
                ("workflow_dispatch", None, "install", "feature", "install", "full"),
                ("workflow_dispatch", None, "check", "feature", "check", "full")):
            repository = repo_identity.resolve_engine_repository()
            pr_repo = repository if head_repo is None else head_repo
            context = {"github.event_name": event, "github.repository": repository,
                       "github.event.pull_request.head.repo.full_name": pr_repo,
                       "inputs.operation": requested,
                       "inputs.install_profile": "",
                       "inputs.counterpart_sha": "", "inputs.game": "", "inputs.mode": ""}
            env = {"FULLRUN_DEFAULTS": json.dumps(defaults)}
            for key, expression in step["env"].items():
                value = re.sub(r"\b(?:github|inputs|secrets)(?:\.[A-Za-z_]+)+",
                               lambda match: repr(context[match[0]]), expression[3:-2])
                value = re.sub(r"\bfalse\b", "False", value).replace("&&", " and ").replace("||", " or ")
                result = eval(value, {"__builtins__": {}})
                env[key] = str(result).lower() if type(result) is bool else result
            with self.subTest(event=event, head_repo=pr_repo, operation=requested, base=base), tempfile.TemporaryDirectory() as root:
                payload = Path(root) / "event.json"
                payload.write_text(json.dumps({"pull_request": {"head": {"sha": "b" * 40,
                    "ref": "feature", "repo": {"full_name": pr_repo}}, "base": {"ref": base}}}
                    if event == "pull_request" else {}))
                env.update(GITHUB_REPOSITORY=repository, GITHUB_SHA="a" * 40,
                           GITHUB_EVENT_NAME=event, GITHUB_EVENT_PATH=str(payload),
                           GITHUB_OUTPUT=str(Path(root) / "outputs"))
                output = Path(root) / "plan.json"
                with mock.patch.dict(os.environ, env, clear=True), contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(fullrun_contract.main(["plan", "--config", str(ROOT / ".github/fullrun.json"),
                                                           "--output", str(output)]), 0)
                plan = json.loads(output.read_text())
                self.assertEqual((plan["operation"], plan["install_profile"]), (expected, profile))
                self.assertEqual(plan["engine_sha"], ("b" if event == "pull_request" else "a") * 40)
                self.assertFalse(plan["release_candidate"])
                for key in ("ARTIFACT_SEAL_KEY", "DIAGNOSTICS_ENCRYPTION_KEY"):
                    self.assertNotIn(key, env, "planning must not gate independent stages on private keys")

    def test_release_policy_cannot_be_downgraded_and_forks_cannot_acquire(self):
        config = json.loads((ROOT / ".github/fullrun.json").read_text())
        for pull in ({"head": {"ref": "release/v1"}}, {"labels": [{"name": "release-candidate"}]}):
            policy = fullrun_contract.workflow_policy("pull_request", {"pull_request": pull},
                                                     requested_profile="minimal")
            self.assertEqual(policy["install_profile"], "exhaustive")
            self.assertTrue(policy["release_candidate"])
        with self.assertRaises(ValueError):
            fullrun_contract.plan(config, repo_identity.resolve_engine_repository(), "a" * 40, operation="full",
                                  event="pull_request", trusted_pull_request=False)

    def test_quick_push_uses_one_runner_and_new_runs_cancel_prior_same_branch(self):
        main = yaml.load((ROOT / ".github/workflows/fullrun.yml").read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(main["concurrency"]["cancel-in-progress"], "true")
        self.assertIn("github.head_ref || github.ref_name", main["concurrency"]["group"])
        self.assertIn("!= 'quick'", main["jobs"]["toolkit"]["if"])
        self.assertIn("!= 'quick'", main["jobs"]["lint"]["if"])
        self.assertIn("!= 'quick'", main["jobs"]["result"]["if"])
        # Narrow non-CI push triggers: site deploy from main and version-tag releases.
        allowed_push = {
            "pages.yml": {"branches": ["main"]},
            "release.yml": {"tags": ["v[0-9]+.[0-9]+.[0-9]+"]},
        }
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            document = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
            if path.name == "fullrun.yml":
                continue
            push = document.get("on", {}).get("push")
            if path.name in allowed_push:
                for key, value in allowed_push[path.name].items():
                    self.assertEqual(push.get(key), value, path.name)
                self.assertNotIn("branches-ignore", push, path.name)
            else:
                self.assertIsNone(push, path.name)
    def test_workflows_have_no_caching_or_p2p_references(self):
        banned = re.compile(
            "|".join([
                "actions/" + "cache",
                "Swatinem/rust-" + "cache",
                "MOD_" + "CACHE_",
                "CACHE_ENCRYPTION_" + "KEY",
                r"\bp2p\b",
                r"\bi2p\b",
                r"\btorrent\b",
                r"\bseeder\b",
            ])
        )
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            text = path.read_text()
            self.assertNotRegex(text, banned)

    def test_no_workflow_call_secret_is_marked_required(self):
        for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
            document = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
            secrets = document.get("on", {}).get("workflow_call", {}).get("secrets", {})
            for name, cfg in secrets.items():
                self.assertEqual(cfg.get("required"), "false", (path.name, name, cfg))

    def test_install_stage_checks_its_credentials_before_materialization(self):
        document = yaml.load((ROOT / ".github/workflows/fullrun.yml").read_text(), Loader=yaml.BaseLoader)
        checkout, gate = document["jobs"]["install"]["steps"][:2]
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertEqual(gate["run"], "python tools/modsync-ci/fullrun_contract.py check-credentials --stage install")
        self.assertEqual(gate["env"], {
            "ARTIFACT_SEAL_KEY": "${{ secrets.ARTIFACT_SEAL_KEY }}",
            "DIAGNOSTICS_ENCRYPTION_KEY": "${{ secrets.DIAGNOSTICS_ENCRYPTION_KEY }}",
            "DIAGNOSTICS_ENCRYPTION_RECIPIENT": "${{ vars.DIAGNOSTICS_ENCRYPTION_RECIPIENT || secrets.DIAGNOSTICS_ENCRYPTION_RECIPIENT }}",
        })
    def test_synthetic_cli_and_gui_workflows_are_removed(self):
        for path in (ROOT / ".github/workflows").glob("synthetic-*.yml"):
            self.assertFalse(path.name.startswith(("synthetic-full-cli-", "synthetic-gui-")), path.name)
    def test_game_seed_restores_directly_in_install_lane(self):
        doc = yaml.load((ROOT / ".github/workflows/fullrun.yml").read_text(), Loader=yaml.BaseLoader)
        seed = next(step for step in doc["jobs"]["install"]["steps"] if step.get("id") == "seed")
        self.assertEqual(seed["env"]["GAME_SEED_RCLONE_CONF_B64"], "${{ secrets.GAME_SEED_RCLONE_CONF_B64 }}")
        for game in ("k1", "k2"):
            for item in ("URL", "KEY", "SHA256"):
                variable = f"GAME_SEED_{item}_{game.upper()}"
                expression = seed["env"][variable]
                self.assertIn(f"matrix.game == '{game}'", expression)
                self.assertIn(f"secrets.{variable}", expression)
                self.assertEqual(f"vars.{variable}" in expression, item == "SHA256")
        self.assertIn("game_seed.py restore", seed["run"])
    def test_production_build_is_dynamic_and_release_supports_publish_toggle(self):
        prod = yaml.load((ROOT / ".github/workflows/production-build.yml").read_text(), Loader=yaml.BaseLoader)
        prod_if = prod["jobs"]["production"]["if"]
        self.assertNotIn("bodencrouch", prod_if)
        self.assertIn("github.repository", prod_if)
        release = yaml.load((ROOT / ".github/workflows/release.yml").read_text(), Loader=yaml.BaseLoader)
        publish_input = release["on"]["workflow_dispatch"]["inputs"]["publish"]
        self.assertEqual(publish_input["default"], "true")
        self.assertIn("matrix", release["jobs"]["package"]["strategy"])
        self.assertIn("needs.prepare.outputs.publish == 'true'", release["jobs"]["github-release"]["if"])
        self.assertIn("needs.prepare.outputs.publish == 'true'", release["jobs"]["nexus"]["if"])
    def test_evidence_upload_requires_a_successful_new_seal_or_skips_when_unconfigured(self):
        action = yaml.load((ROOT / ".github/actions/retain-fullrun-evidence/action.yml").read_text(), Loader=yaml.BaseLoader)
        seal, upload = action["runs"]["steps"]
        self.assertEqual(seal["id"], "seal")
        self.assertIn("mktemp -d", seal["run"])
        self.assertIn("retained=false", seal["run"])
        self.assertIn("steps.seal.outcome == 'success'", upload["if"])
        self.assertIn("steps.seal.outputs.retained == 'true'", upload["if"])
        self.assertEqual(upload["with"]["path"], "${{ steps.seal.outputs.path }}")
    def test_no_test_target_compilation_was_added_to_fullrun_workflows(self):
        for path in (ROOT / ".github/workflows").glob("fullrun*.yml"):
            text = path.read_text()
            self.assertNotRegex(text, r"cargo(?: \+\S+)? (?:test|nextest)\b|--all-targets")

    def test_lint_omits_unused_gui_debug_build_and_keeps_validator_and_clippy_gates(self):
        main = yaml.load((ROOT / ".github/workflows/fullrun.yml").read_text(), Loader=yaml.BaseLoader)
        runs = [step.get("run", "").strip() for step in main["jobs"]["lint"]["steps"] if "run" in step]
        self.assertIn("cargo build --locked --no-default-features --lib --bin modsync", runs)
        self.assertNotIn("cargo build --locked --lib --bin modsync", runs)
        clippy_runs = [r for r in runs if r.startswith("cargo clippy ")]
        self.assertEqual(len(clippy_runs), 4)

if __name__ == "__main__":
    unittest.main()
