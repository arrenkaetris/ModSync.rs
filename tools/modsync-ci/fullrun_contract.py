#!/usr/bin/env python3
"""Repository-owned full-run request, provenance and coverage contract.

No network access, credential disclosure, game mutation or Rust test compilation happens here.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from seal import MIN_KEY_BYTES, validate_recipient
import fullrun_guide_choices

OPERATIONS = ("check", "full", "install")
SHA = re.compile(r"[0-9a-f]{40}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def exact_sha(value):
    if not isinstance(value, str) or SHA.fullmatch(value) is None:
        raise ValueError("an exact lowercase 40-character commit SHA is required")
    return value


def repository(value):
    if not isinstance(value, str) or REPO.fullmatch(value) is None:
        raise ValueError("invalid repository identity")
    return value


def plan(config, execution_repository, own_sha, counterpart_sha="", operation="check",
         game="both", mode="both", write_cache=False, event="workflow_dispatch", trusted_pull_request=False):
    if config.get("schema_version") != 1 or config.get("role") not in ("engine", "guides"):
        raise ValueError("unsupported repository-owned CI configuration")
    exec_repo = repository(execution_repository)
    exec_owner, exec_name = exec_repo.split("/", 1)
    if "repository" in config:
        owner = repository(config["repository"])
        if exec_repo.lower() != owner.lower():
            raise ValueError("this CI variant must execute in its owning repository")
    else:
        engine_name = config.get("engine_repo_name")
        guide_name = config.get("guide_repo_name")
        if (not isinstance(engine_name, str) or not engine_name or "/" in engine_name
                or not isinstance(guide_name, str) or not guide_name or "/" in guide_name):
            raise ValueError("unsupported repository-owned CI configuration")
        expected_own_name = engine_name if config["role"] == "engine" else guide_name
        if exec_name.lower() != expected_own_name.lower():
            raise ValueError("this CI variant must execute in its owning repository")
        owner = exec_repo
    own_sha = exact_sha(own_sha)
    counterpart_sha = exact_sha(counterpart_sha or config.get("counterpart_sha", ""))
    if "engine_repository" in config:
        engine_repo = repository(config["engine_repository"])
    else:
        engine_name = config.get("engine_repo_name")
        if not isinstance(engine_name, str) or not engine_name or "/" in engine_name:
            raise ValueError("unsupported repository-owned CI configuration")
        engine_repo = repository(f"{exec_owner}/{engine_name}")
    if "guide_repository" in config:
        guide_repo = repository(config["guide_repository"])
    else:
        guide_name = config.get("guide_repo_name")
        if not isinstance(guide_name, str) or not guide_name or "/" in guide_name:
            raise ValueError("unsupported repository-owned CI configuration")
        guide_repo = repository(f"{exec_owner}/{guide_name}")
    if operation not in OPERATIONS or game not in ("both", "k1", "k2") or mode not in ("both", "cli", "gui"):
        raise ValueError("unsupported operation, game or mode")
    if type(write_cache) is not bool:
        raise ValueError("write_cache must be boolean")
    if (event != "workflow_dispatch" and operation != "check"
            and not (config["role"] == "engine" and (event == "push" or (event == "pull_request" and trusted_pull_request)))):
        raise ValueError("full-run operations require an owned branch, a same-repository PR, or manual dispatch")
    if config["role"] == "engine":
        if engine_repo.lower() != owner.lower():
            raise ValueError("engine variant must test its own commit")
        engine_sha, guide_sha = own_sha, counterpart_sha
    else:
        if guide_repo.lower() != owner.lower():
            raise ValueError("guide variant must test its own commit")
        engine_sha, guide_sha = counterpart_sha, own_sha
    result = {
        "schema_version": 1, "owner_repository": owner, "owner_sha": own_sha,
        "engine_repository": engine_repo, "engine_sha": engine_sha,
        "guide_repository": guide_repo, "guide_sha": guide_sha,
        "operation": operation, "games": ["k1", "k2"] if game == "both" else [game],
        "modes": ["cli", "gui"] if mode == "both" else [mode],
        "claim": "workflow-contract-only" if operation == "check" else "single-lane-installation",
        "cross_lane_parity": "unverified",
    }
    canonical = json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    result["plan_id"] = hashlib.sha256(canonical).hexdigest()
    return result


DEFAULT_WORKFLOW_POLICY = {
    "push": "quick", "pull_request": "full", "workflow_dispatch": "full",
    "release_candidate": "exhaustive", "release_target_branches": [],
    "release_branch_prefixes": ["release/", "release-please--"],
    "release_labels": ["release", "release-candidate"],
}


def workflow_policy(event, payload=None, overrides=None, requested_profile=""):
    """Resolve optional workflow-file defaults; release gates cannot be downgraded by inputs."""
    payload, policy = payload or {}, {**DEFAULT_WORKFLOW_POLICY, **(overrides or {})}
    pull = payload.get("pull_request") or {}
    labels = {label.get("name", "").lower() for label in pull.get("labels", [])}
    head, base = pull.get("head", {}).get("ref", ""), pull.get("base", {}).get("ref", "")
    release = bool(pull) and (base in policy["release_target_branches"]
        or any(head.startswith(prefix) for prefix in policy["release_branch_prefixes"])
        or bool(labels.intersection(policy["release_labels"])))
    profile = policy["release_candidate"] if release else (requested_profile or policy.get(event, "minimal"))
    if profile not in ("quick", "minimal", "full", "exhaustive"):
        raise ValueError("unsupported installation profile")
    if release and profile != "exhaustive":
        raise ValueError("release candidates require exhaustive installation")
    return {"install_profile": profile, "release_candidate": release}

def require_gui_phases(gui, count, definition_count=None):
    """Admit a complete native two-phase report only with cumulative receipt evidence."""
    def identities(value):
        if (not isinstance(value, list) or not value
                or any(not isinstance(each, str) or re.fullmatch(
                    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", each) is None
                    for each in value) or len(value) != len(set(value))):
            raise ValueError("GUI phase component identities missing or duplicate")
        return set(value)

    def checksum(value):
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None

    if (not isinstance(gui, dict) or gui.get("complete_guide") is not True
            or gui.get("coverage") != "full" or gui.get("excluded_widescreen") != []
            or gui.get("skipped_by_reviewed_policy") != []
            or gui.get("status") != "installed" or gui.get("ui_completed") is not True
            or gui.get("reason") != "native_gui_completed_and_receipt_verified"
            or gui.get("completed_components") != count or gui.get("expected_components") != count
            or gui.get("component_count") != (count if definition_count is None else definition_count)
            or not checksum(gui.get("receipt_sha256"))):
        raise ValueError("GUI full-guide final receipt evidence missing")
    phases = gui.get("phases")
    if not isinstance(phases, list) or len(phases) != 2:
        raise ValueError("GUI base and remaining phase receipts required")
    cumulative = set()
    for phase, name in zip(phases, ("base", "remaining")):
        if (not isinstance(phase, dict) or phase.get("phase") != name
                or phase.get("validation_passed") is not True
                or phase.get("snapshot_confirmed") is not True
                or phase.get("ui_completed") is not True
                or not checksum(phase.get("receipt_sha256"))
                or type(phase.get("verified_game_files")) is not int
                or phase["verified_game_files"] <= 0):
            raise ValueError("GUI phase validation, snapshot or receipt evidence missing")
        expected = identities(phase.get("expected_guids"))
        if cumulative & expected:
            raise ValueError("GUI phase component sets overlap")
        cumulative |= expected
        if identities(phase.get("completed_guids")) != cumulative:
            raise ValueError("GUI phase receipt does not cover cumulative component set")
    if (len(cumulative) != count or identities(gui.get("completed_guids")) != cumulative
            or gui["receipt_sha256"] != phases[-1]["receipt_sha256"]
            or gui.get("verified_game_files") != phases[-1]["verified_game_files"]):
        raise ValueError("GUI final receipt differs from verified remaining-phase receipt")
    return cumulative


def require_complete(report, mode, expected_guide_sha256=None, install_profile=None):
    if not isinstance(report, dict) or report.get("status") != "installed" or report.get("implementation") != "rust":
        raise ValueError("required Rust lane did not complete installation")
    if report.get("mode") != mode:
        raise ValueError("lane mode mismatch")
    if report.get("partial") is not False or report.get("omitted_components") != []:
        raise ValueError("partial or missing coverage cannot satisfy a full install")
    count = report.get("component_count")
    if type(count) is not int or count <= 0:
        raise ValueError("missing/nonpositive component coverage")
    errors = report.get("lane_errors")
    if not isinstance(errors, dict) or type(errors.get("count")) is not int or errors["count"] != 0:
        raise ValueError("missing or failing lane error reconciliation")
    if expected_guide_sha256 is not None and report.get("guide_sha256") != expected_guide_sha256:
        raise ValueError("report guide digest does not match the admitted guide")
    selection = report.get("guide_selection")
    scoped_profile = report.get("install_profile")
    if isinstance(scoped_profile, dict):
        import install_profiles
        admitted = install_profiles.validate_receipt(scoped_profile, expected_profile=install_profile)
        if (report.get("complete_guide") is not True
                or report.get("source_component_count") != scoped_profile["source_definition_count"]
                or report.get("original_converted_component_count") != scoped_profile["source_definition_count"]
                or report.get("converted_component_count") != scoped_profile["retained_definition_count"]
                or count != scoped_profile["selected_count"] or len(admitted) != count
                or report.get("admitted_component_count") != count
                or report.get("guide_sha256") != scoped_profile["source_guide_sha256"]
                or report.get("converted_sha256") != scoped_profile["admitted_input_sha256"]):
            raise ValueError("profile selection does not match actual input and completed coverage")
        if mode == "gui" and set((report.get("gui") or {}).get("completed_guids", [])) != admitted:
            raise ValueError("GUI receipt does not cover every selected profile component")
    elif install_profile is not None:
        raise ValueError("requested installation profile has no validated coverage receipt")
    elif report.get("complete_guide") is True or selection is not None:
        admitted = fullrun_guide_choices.validate_receipt(selection)
        if (report.get("complete_guide") is not True
                or report.get("installation_scope") != fullrun_guide_choices.CLAIM
                or report.get("guide_sha256") != selection["source_guide_sha256"]
                or report.get("source_component_count") != selection["original_component_count"]
                or report.get("original_converted_component_count") != selection["original_component_count"]
                or report.get("converted_component_count") != count
                or report.get("admitted_component_count") != count or len(admitted) != count
                or report.get("converted_sha256") != selection["admitted_input_sha256"]):
            raise ValueError("guide selection recipe does not match installed lane input or source coverage")
        if mode == "gui" and set((report.get("gui") or {}).get("completed_guids", [])) != admitted:
            raise ValueError("GUI receipt does not cover every admitted recipe component")
        if ("source_order_policy" in selection or "source_order" in report) and (
                report.get("source_order") != selection.get("source_order_policy")):
            raise ValueError("source-order provenance differs from admitted lane input")
    if mode == "gui":
        gui = report.get("gui")
        scope = report.get("gui_not_covered")
        if (not isinstance(gui, dict) or gui.get("coverage") != "full"
                or not isinstance(scope, dict) or scope.get("excluded_widescreen") != []):
            raise ValueError("GUI subset or unverified widescreen phase is incomplete")
        phase = scope.get("widescreen_phase")
        if phase == "completed_and_verified":
            require_gui_phases(gui, count, definition_count=(
                scoped_profile["retained_definition_count"] if isinstance(scoped_profile, dict) else None))
            if gui.get("widescreen_phase") != phase:
                raise ValueError("GUI widescreen phase evidence mismatch")
        elif phase != "none_in_input":
            raise ValueError("GUI subset or unverified widescreen phase is incomplete")
    return {"status": "complete", "component_count": count,
            "installation_scope": (scoped_profile["profile"] + "-installation") if isinstance(scoped_profile, dict)
                else fullrun_guide_choices.CLAIM if selection is not None else "all-input-components",
            "cross_lane_parity": "unverified"}


def aggregate(operation, results, require_comparison=False, require_production=False, require_lint=False,
              require_acquire=False):
    required = {"check": ("plan", "toolkit"),
                "full": ("plan", "toolkit", "install"),
                "install": ("plan", "toolkit", "install")}
    if operation not in required or not isinstance(results, dict):
        raise ValueError("unknown requested coverage")
    if require_lint:
        required[operation] += ("lint",)
    if require_comparison:
        required[operation] += ("comparison",)
    if require_production:
        if operation not in ("full", "install"):
            raise ValueError("production builds require an installation operation")
        required[operation] += ("production",)
    if require_acquire or (operation in ("full", "install") and "acquire" in results):
        if operation not in ("full", "install"):
            raise ValueError("acquisition requires an installation operation")
        required[operation] += ("acquire",)
    missing = [name for name in required[operation]
               if not isinstance(results.get(name), dict) or results[name].get("result") != "success"]
    if missing:
        raise ValueError("required jobs missing, skipped, cancelled or failed: " + ", ".join(missing))
    return {"operation": operation, "status": "passed", "required_jobs": list(required[operation]),
            "cross_lane_parity": "compared" if require_comparison else "unverified"}


def require_stage_credentials(stage):
    required = {"install": ("ARTIFACT_SEAL_KEY",)}
    if stage not in required:
        raise ValueError("unknown credential-bearing stage")
    # GitHub resolves repository-over-organization secrets/variables natively.
    # Diagnostics encryption is optional; if configured via age recipient or
    # legacy symmetric key, validate it before acquisition or installation.
    recipient = os.environ.get("DIAGNOSTICS_ENCRYPTION_RECIPIENT", "")
    diagnostics_key = os.environ.get("DIAGNOSTICS_ENCRYPTION_KEY", "")
    diagnostics_mode = "disabled"
    short = []
    if stage != "games":
        if recipient:
            validate_recipient(recipient)  # age also verifies its checksum before sealing.
            diagnostics_mode = "recipient"
        elif diagnostics_key:
            if len(diagnostics_key.encode()) < MIN_KEY_BYTES:
                short.append("DIAGNOSTICS_ENCRYPTION_KEY")
            else:
                diagnostics_mode = "symmetric"
    missing = [key for key in required[stage] if not os.environ.get(key)]
    short.extend(key for key in required[stage]
                 if key not in missing and len(os.environ[key].encode()) < MIN_KEY_BYTES)
    if missing or short:
        problems = []
        if missing:
            problems.append("missing: " + ", ".join(missing))
        if short:
            problems.append(f"shorter than {MIN_KEY_BYTES} bytes: " + ", ".join(short))
        raise ValueError(f"{stage} credential setup is incomplete ({'; '.join(problems)}). "
                         "Set or expose the named Actions secrets in the owning repository "
                         "or organization (repository values take priority). Diagnostics may optionally "
                         "use DIAGNOSTICS_ENCRYPTION_RECIPIENT or DIAGNOSTICS_ENCRYPTION_KEY; "
                         "see docs/ci-fullruns.md#minimum-setup.")
    return {"stage": stage, "status": "credentials-present", "diagnostics_retention": diagnostics_mode}


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def emit_outputs(value):
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as stream:
            for key, item in value.items():
                text = json.dumps(item, separators=(",", ":")) if not isinstance(item, str) else item
                if "\n" in text or "\r" in text:
                    raise ValueError("unsafe workflow output")
                stream.write(key + "=" + text + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--config", default=".github/fullrun.json")
    p.add_argument("--output", required=True)
    k = sub.add_parser("check-credentials")
    k.add_argument("--stage", choices=("install",), required=True)
    c = sub.add_parser("complete")
    c.add_argument("--report", required=True)
    c.add_argument("--guide", required=True)
    c.add_argument("--mode", choices=("cli", "gui"), required=True)
    c.add_argument("--output", required=True)
    a = sub.add_parser("aggregate")
    a.add_argument("--operation", required=True)
    a.add_argument("--output", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            event = os.environ["GITHUB_EVENT_NAME"]
            payload_path = os.environ.get("GITHUB_EVENT_PATH")
            payload = json.loads(Path(payload_path).read_text()) if payload_path else {}
            own_sha = os.environ["GITHUB_SHA"]
            trusted_pull = False
            if event == "pull_request":
                pull = payload.get("pull_request") or {}
                trusted_pull = (pull.get("head", {}).get("repo", {}).get("full_name", "").lower()
                                == os.environ["GITHUB_REPOSITORY"].lower())
                own_sha = exact_sha(pull.get("head", {}).get("sha", ""))
            policy = workflow_policy(event, payload,
                json.loads(os.environ.get("FULLRUN_DEFAULTS", "{}")),
                os.environ.get("REQUEST_INSTALL_PROFILE", ""))
            operation = os.environ.get("REQUEST_OPERATION") or ("check" if policy["install_profile"] == "quick" else "full")
            value = plan(json.loads(Path(args.config).read_text()), os.environ["GITHUB_REPOSITORY"],
                         own_sha, os.environ.get("REQUEST_COUNTERPART_SHA", ""),
                         operation, os.environ.get("REQUEST_GAME", "both"),
                         os.environ.get("REQUEST_MODE", "both"), False, event, trusted_pull)
            value.update(policy)
            value["claim"] = ("workflow-contract-only" if operation == "check" else
                              policy["install_profile"] + "-installation")
            value.pop("plan_id", None)
            value["plan_id"] = hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            emit_outputs(value)
        elif args.command == "check-credentials":
            value = require_stage_credentials(args.stage)
        elif args.command == "complete":
            digest = hashlib.sha256(Path(args.guide).read_bytes()).hexdigest()
            value = require_complete(json.loads(Path(args.report).read_text()), args.mode, digest)
        else:
            value = aggregate(args.operation, json.loads(os.environ.get("NEEDS_JSON", "{}")),
                              require_comparison=os.environ.get("REQUIRE_COMPARISON", "false") == "true",
                              require_production=os.environ.get("REQUIRE_PRODUCTION", "false") == "true",
                              require_lint=os.environ.get("REQUIRE_LINT", "false") == "true",
                              require_acquire=os.environ.get("REQUIRE_ACQUIRE", "false") == "true")
        if args.command != "check-credentials":
            write_json(args.output, value)
        print(json.dumps(value, sort_keys=True))
        return 0
    except (KeyError, OSError, TypeError, ValueError) as error:
        if args.command == "aggregate":
            write_json(args.output, {"operation": args.operation, "status": "failed", "reason": str(error),
                                     "cross_lane_parity": "unverified"})
        print("::error::full-run contract: " + str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
