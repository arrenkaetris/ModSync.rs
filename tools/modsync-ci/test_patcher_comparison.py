import argparse
import contextlib
import hashlib
import io
import tempfile
import unittest
from pathlib import Path

import patcher_comparison as pc


MODE = {"readonly": False, "unix": 0o644}


def tree(**files):
    return {"rootMode": MODE, "entries": {
        name: {"kind": "file", "mode": MODE, "sha256": hashlib.sha256(body.encode()).hexdigest(),
               "size": len(body)} for name, body in files.items()}}


PATCHED = "aaaa-patched"
PLAIN = "bbbb-plain"
OPERATIONS = [[PATCHED, 0]]


def lanes(overrides=None):
    """Six cells with identical boundaries; overrides[(backend, mode)][key] replaces one tree."""
    base = {"sessionBaseline": tree(),
            f"component/{PATCHED}/1": tree(**{"override/a.2da": "patched"}),
            f"component/{PLAIN}/1": tree(**{"override/a.2da": "patched", "override/b.tga": "plain"})}
    cells = {}
    for backend in pc.BACKENDS:
        for mode in pc.MODES:
            cells[(backend, mode)] = {key: dict(base, **(overrides or {}).get((backend, mode), {}))[key]
                                      for key in base}
    return cells


def run(cells, operations=OPERATIONS):
    return pc.judge(cells, operations, lambda handle: handle)


class Pairs(unittest.TestCase):
    def test_every_lane_is_held_against_the_packaged_lane_of_its_route(self):
        self.assertEqual(pc.comparison_pairs(), [
            (("mod-packaged", "cli"), ("ody-patcher", "cli")),
            (("mod-packaged", "cli"), ("holo-patcher", "cli")),
            (("mod-packaged", "gui"), ("ody-patcher", "gui")),
            (("mod-packaged", "gui"), ("holo-patcher", "gui")),
            (("mod-packaged", "cli"), ("mod-packaged", "gui")),
        ])

    def test_only_preparation_and_patcher_components_are_compared(self):
        keys = ["sessionBaseline", "preparation", f"component/{PATCHED.upper()}/1", f"component/{PLAIN}/1"]
        self.assertEqual(pc.patcher_boundaries(keys, OPERATIONS),
                         ["preparation", f"component/{PATCHED.upper()}/1"])


class Judge(unittest.TestCase):
    def test_identical_lanes_pass(self):
        comparisons, wrong = run(lanes())
        self.assertEqual(wrong, [])
        self.assertEqual([b["key"] for b in comparisons[0]["boundaries"]],
                         [f"component/{PATCHED}/1", "final"])

    def test_a_lane_that_differs_from_the_packaged_patcher_is_named_wrong(self):
        bad = {("holo-patcher", "gui"): {f"component/{PATCHED}/1": tree(**{"override/a.2da": "drift"}),
                                         f"component/{PLAIN}/1": tree(**{"override/a.2da": "drift",
                                                                         "override/b.tga": "plain"})}}
        _, wrong = run(lanes(bad))
        self.assertEqual(len(wrong), 1)
        self.assertEqual(wrong[0]["lane"], ["holo-patcher", "gui"])
        self.assertEqual(wrong[0]["reference"], ["mod-packaged", "gui"])
        self.assertEqual(wrong[0]["first_differing_boundary"], f"component/{PATCHED}/1")

    def test_when_the_packaged_lane_differs_every_other_lane_on_its_route_is_flagged(self):
        # The reference is never blamed: the lanes compared with it are.
        bad = {("mod-packaged", "cli"): {f"component/{PATCHED}/1": tree(**{"override/a.2da": "other"})}}
        _, wrong = run(lanes(bad))
        self.assertEqual(sorted(tuple(w["lane"]) for w in wrong),
                         [("holo-patcher", "cli"), ("mod-packaged", "gui"), ("ody-patcher", "cli")])

    def test_a_difference_inside_a_component_without_a_patcher_is_not_compared_on_its_own(self):
        # Only the plain component's own boundary differs, and the final tree is the
        # last boundary, so the final comparison still catches it.
        bad = {("ody-patcher", "cli"): {f"component/{PLAIN}/1": tree(**{"override/a.2da": "patched",
                                                                        "override/b.tga": "other"})}}
        comparisons, wrong = run(lanes(bad))
        self.assertEqual([w["first_differing_boundary"] for w in wrong], ["final"])
        keys = [b["key"] for b in comparisons[0]["boundaries"]]
        self.assertNotIn(f"component/{PLAIN}/1", keys)

    def test_a_plan_with_no_patcher_operation_is_refused_as_vacuous(self):
        with self.assertRaisesRegex(ValueError, "vacuous"):
            run(lanes(), operations=[])

    def test_a_single_route_plan_compares_each_backend_with_the_packaged_lane_of_that_route(self):
        self.assertEqual(pc.comparison_pairs(("cli",)), [
            (("mod-packaged", "cli"), ("ody-patcher", "cli")),
            (("mod-packaged", "cli"), ("holo-patcher", "cli")),
        ])
        cells = {cell: trees for cell, trees in lanes().items() if cell[1] == "gui"}
        cells[("holo-patcher", "gui")] = dict(cells[("holo-patcher", "gui")],
                                              **{f"component/{PATCHED}/1": tree(**{"override/a.2da": "drift"})})
        _, wrong = pc.judge(cells, OPERATIONS, lambda handle: handle, ("gui",))
        self.assertEqual([w["lane"] for w in wrong], [["holo-patcher", "gui"]])

    def test_the_route_pair_compares_every_component_and_does_not_repeat_the_final_tree(self):
        comparisons, _ = run(lanes())
        route = [c for c in comparisons if c["candidate"] == ["mod-packaged", "gui"]][0]
        # The last component is the final tree, so it is diffed once, not twice.
        self.assertEqual([b["key"] for b in route["boundaries"]],
                         [f"component/{PATCHED}/1", f"component/{PLAIN}/1"])

    def test_a_route_difference_in_a_component_without_a_patcher_is_named_at_that_component(self):
        bad = {("mod-packaged", "gui"): {f"component/{PLAIN}/1": tree(**{"override/a.2da": "patched",
                                                                         "override/b.tga": "gui"})}}
        _, wrong = run(lanes(bad))
        route = [w for w in wrong if w["reference"] == ["mod-packaged", "cli"]]
        self.assertEqual(route, [{"lane": ["mod-packaged", "gui"], "reference": ["mod-packaged", "cli"],
                                  "first_differing_boundary": f"component/{PLAIN}/1", "differing_files": 1}])

    def test_preparation_is_compared_and_can_be_the_first_difference(self):
        cells = lanes()
        for cell in cells:
            cells[cell] = {"sessionBaseline": cells[cell]["sessionBaseline"], "preparation": tree(),
                           **{k: v for k, v in cells[cell].items() if k != "sessionBaseline"}}
        cells[("ody-patcher", "cli")]["preparation"] = tree(**{"dialog.tlk": "other"})
        _, wrong = run(cells)
        self.assertEqual([(w["lane"], w["first_differing_boundary"]) for w in wrong],
                         [(["ody-patcher", "cli"], "preparation")])


class Integration(unittest.TestCase):
    def test_load_boundary_reads_the_retained_game_tree_and_rejects_a_changed_document(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            game = tree(**{"override/a.2da": "x"})
            pc.write(root / "boundary-0000.json", {"key": "k", "game": game})
            handle = (root, {"document": "boundary-0000.json", "sha256": pc.file_hash(root / "boundary-0000.json")})
            self.assertEqual(pc.load_boundary(handle), game)
            with self.assertRaises(ValueError):
                pc.load_boundary((root, {"document": "boundary-0000.json", "sha256": "0" * 64}))

    def test_verdict_fails_and_names_the_incorrect_lane_with_its_route(self):
        wrong = [{"lane": ["mod-packaged", "gui"], "reference": ["mod-packaged", "cli"],
                  "first_differing_boundary": "component/x/1", "differing_files": 2}]
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(pc.verdict(wrong, "k1"), 1)
        self.assertIn("::error", err.getvalue())
        self.assertIn("mod-packaged (gui) is the incorrect lane", err.getvalue())

    def test_compare_requires_three_receipts_per_installed_route(self):
        for modes, receipts, expected in ((("cli",), 6, "Exactly 3"), (None, 3, "Exactly 6")):
            with self.assertRaisesRegex(ValueError, expected):
                pc.compare(argparse.Namespace(receipt=["r"] * receipts, output_dir="unused", modes=modes))
        with self.assertRaisesRegex(ValueError, "Unsupported route set"):
            pc.compare(argparse.Namespace(receipt=["r"] * 3, output_dir="unused", modes=("tui",)))

    def test_verdict_passes_when_every_lane_agrees(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(pc.verdict([], "k1"), 0)
        self.assertEqual(err.getvalue(), "")

    def test_validate_requests_accepts_resolved_policy_and_compacts_empty_defaults(self):
        with tempfile.TemporaryDirectory() as temp:
            game = Path(temp)
            log_text = "ok\n"
            log_sha = hashlib.sha256(log_text.encode()).hexdigest()
            common_fields = {
                "status": "processAndLogVerified",
                "writerQuiescenceVerified": True,
                "gameTarget": str(game),
                "processReceipt": {
                    "exitCode": 0,
                    "cancelled": False,
                    "failure": None,
                    "processGroupQuiescent": True,
                    "noChildStarted": False,
                },
                "backendIdentity": {
                    "kind": "executable",
                    "program": {"sha256": "a" * 64},
                },
                "launch": {"argv": ["holopatcher"]},
                "checkpointOperations": {"added": []},
                "rawPackage": {"files": []},
                "submittedPackage": {"files": []},
                "outputArtifacts": {},
                "installLog": {"text": log_text, "sha256": log_sha},
            }
            definitions = [
                {
                    "Guid": "aaaa-1111",
                    "Instructions": [{
                        "Action": "Patcher",
                        "Source": ["mod/tslpatchdata"],
                        "Destination": ".",
                        "Overwrite": True,
                    }],
                },
                {
                    "Guid": "bbbb-2222",
                    "Instructions": [{
                        "Action": "Patcher",
                        "Source": ["other/tslpatchdata"],
                        "Destination": ".",
                        "Overwrite": True,
                        "Arguments": "option=1",
                    }],
                },
            ]
            requests = [
                {
                    **common_fields,
                    "schemaVersion": 1,
                    "backend": "holo-patcher",
                    "componentGuid": "aaaa-1111",
                    "operationIndex": 0,
                    "originalSourceAuthority": {
                        "Policy": "fresh-original-external-package-v1",
                        "ComponentGuid": "aaaa-1111",
                        "InstructionIndex": 0,
                        "GuideSha256": "g" * 64,
                    },
                    "instruction": {
                        "Action": "Patcher",
                        "Source": ["mod/tslpatchdata"],
                        "Destination": ".",
                        "Arguments": "",
                        "Overwrite": True,
                        "Dependencies": [],
                        "Restrictions": [],
                    },
                },
                {
                    **common_fields,
                    "schemaVersion": 1,
                    "backend": "holo-patcher",
                    "componentGuid": "bbbb-2222",
                    "operationIndex": 0,
                    "originalSourceAuthority": {
                        "Policy": "fresh-resolved-external-package-v1",
                        "ComponentGuid": "bbbb-2222",
                        "InstructionIndex": 0,
                        "GuideSha256": "g" * 64,
                    },
                    "instruction": {
                        "Action": "Patcher",
                        "Source": ["other/tslpatchdata"],
                        "Destination": ".",
                        "Arguments": "option=1",
                        "Overwrite": True,
                        "Dependencies": [],
                        "Restrictions": [],
                    },
                },
            ]
            self.assertEqual(
                pc.validate_requests(requests, "holo-patcher", definitions, game.resolve(), "g" * 64),
                [("aaaa-1111", 0), ("bbbb-2222", 0)],
            )

            bad_policy = [dict(requests[0], originalSourceAuthority=dict(
                requests[0]["originalSourceAuthority"], Policy="unknown-policy"))]
            with self.assertRaisesRegex(ValueError, "External request differs"):
                pc.validate_requests(bad_policy, "holo-patcher", [definitions[0]], game.resolve(), "g" * 64)

            bad_args = [dict(requests[1], instruction=dict(requests[1]["instruction"], Arguments="option=2"))]
            with self.assertRaisesRegex(ValueError, "External request differs"):
                pc.validate_requests(bad_args, "holo-patcher", [definitions[1]], game.resolve(), "g" * 64)


class CanonicalComparisonTests(unittest.TestCase):
    def test_case_folding_non_game_exclusions_and_mode_insensitivity(self):
        mode_a = {"readonly": False, "unix": 0o644}
        mode_b = {"readonly": False, "unix": 0o700}
        digest = hashlib.sha256(b"wav-bytes").hexdigest()
        left = {
            "rootMode": mode_a,
            "entries": {
                "override/nwscript.nss": {"kind": "file", "mode": mode_a, "sha256": hashlib.sha256(b"nss1").hexdigest(), "size": 4},
                "unins000.dat": {"kind": "file", "mode": mode_a, "sha256": hashlib.sha256(b"u1").hexdigest(), "size": 2},
                "streamvoice/AVO/A_01.wav": {"kind": "file", "mode": mode_a, "sha256": digest, "size": 9},
                "override": {"kind": "directory", "mode": mode_a},
            },
        }
        right = {
            "rootMode": mode_b,
            "entries": {
                "unins000.dat": {"kind": "file", "mode": mode_b, "sha256": hashlib.sha256(b"u2").hexdigest(), "size": 3},
                "streamvoice/avo/a_01.wav": {"kind": "file", "mode": mode_b, "sha256": digest, "size": 9},
                "Override": {"kind": "directory", "mode": mode_b},
            },
        }
        self.assertEqual(pc.differences(left, right), [])

    def test_within_lane_case_collision_fails_closed(self):
        left = tree(**{"override/Foo.tga": "a", "override/foo.tga": "b"})
        right = tree(**{"override/foo.tga": "a"})
        with self.assertRaisesRegex(ValueError, "Case collision"):
            pc.differences(left, right)

    def test_judge_strict_for_same_backend_and_cross_backend_for_ncs(self):
        ncs1 = hashlib.sha256(b"ncs1").hexdigest()
        ncs2 = hashlib.sha256(b"ncs2").hexdigest()
        ncs_canon = hashlib.sha256(b"kotor-ncs-valid-v1").hexdigest()
        twoda1 = hashlib.sha256(b"2da1").hexdigest()
        twoda2 = hashlib.sha256(b"2da2").hexdigest()
        twoda_canon = hashlib.sha256(b"same-2da").hexdigest()

        base = lanes()
        for cell in base:
            val_ncs = ncs1 if cell[0] == "mod-packaged" else ncs2
            val_2da = twoda1 if cell[0] == "mod-packaged" else twoda2
            if cell == ("mod-packaged", "gui"):
                # Give mod-packaged gui a different raw ncs to ensure same-backend catches it!
                val_ncs = ncs2
            base[cell][f"component/{PATCHED}/1"] = {
                "rootMode": MODE,
                "entries": {
                    "override/k_test.ncs": {"kind": "file", "mode": MODE, "sha256": val_ncs, "size": 10},
                    "override/spells.2da": {"kind": "file", "mode": MODE, "sha256": val_2da, "size": 20},
                },
            }
            base[cell][f"component/{PLAIN}/1"] = base[cell][f"component/{PATCHED}/1"]

        canonical = {
            cell: {
                f".ncs:{ncs1}": {"format": "ncs", "strict": ncs1, "cross_backend": ncs_canon},
                f".ncs:{ncs2}": {"format": "ncs", "strict": ncs2, "cross_backend": ncs_canon},
                f".2da:{twoda1}": {"format": "2da", "strict": twoda_canon, "cross_backend": twoda_canon},
                f".2da:{twoda2}": {"format": "2da", "strict": twoda_canon, "cross_backend": twoda_canon},
            }
            for cell in base
        }
        # Test when mod-packaged gui matches mod-packaged cli strictly on ncs: 0 wrong!
        base_ok = lanes()
        for cell in base_ok:
            val_ncs = ncs1 if cell[0] == "mod-packaged" else ncs2
            val_2da = twoda1 if cell[0] == "mod-packaged" else twoda2
            base_ok[cell][f"component/{PATCHED}/1"] = {
                "rootMode": MODE,
                "entries": {
                    "override/k_test.ncs": {"kind": "file", "mode": MODE, "sha256": val_ncs, "size": 10},
                    "override/spells.2da": {"kind": "file", "mode": MODE, "sha256": val_2da, "size": 20},
                },
            }
            base_ok[cell][f"component/{PLAIN}/1"] = base_ok[cell][f"component/{PATCHED}/1"]
        _, wrong_ok = pc.judge(base_ok, OPERATIONS, lambda h: h, canonical=canonical)
        self.assertEqual(wrong_ok, [])

        # Same-backend (mod-packaged cli vs mod-packaged gui) still uses strict .ncs digests.
        _, wrong_route = pc.judge(base, OPERATIONS, lambda h: h, canonical=canonical)
        self.assertEqual([tuple(w["lane"]) for w in wrong_route], [("mod-packaged", "gui")])

    def test_validate_canonical_digests_rejects_malformed_entries(self):
        good = {
            "schema": "kotor-canonical-digests-v1",
            "objects": {
                f".2da:{'a' * 64}": {"format": "2da", "strict": "b" * 64, "cross_backend": "b" * 64},
            },
        }
        self.assertEqual(pc.validate_canonical_digests(good), good["objects"])
        with self.assertRaisesRegex(ValueError, "Invalid canonical digest key"):
            pc.validate_canonical_digests({"schema": "kotor-canonical-digests-v1", "objects": {"bad": {}}})


class GuiFinalTreeComparisonTests(unittest.TestCase):
    def test_judge_supports_final_tree_only_gui_cells(self):
        cells = lanes()
        for backend in pc.BACKENDS:
            cells[(backend, "gui")] = {"final": tree(**{"override/a.2da": "patched", "override/b.tga": "plain"})}
        _, wrong = run(cells)
        self.assertEqual(wrong, [])

        cells[("holo-patcher", "gui")]["final"] = tree(**{"override/a.2da": "drift", "override/b.tga": "plain"})
        _, wrong_one = run(cells)
        self.assertEqual([w["lane"] for w in wrong_one], [["holo-patcher", "gui"]])
        self.assertEqual([w["first_differing_boundary"] for w in wrong_one], ["final"])

    def test_scan_game_tree_and_gui_export_and_artifacts_roundtrip(self):
        import json
        from unittest import mock
        import patcher_comparison_artifacts as pca

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            archives = root / "archives"
            game.mkdir()
            archives.mkdir()
            (game / "override").mkdir()
            (game / "override" / "sample.tga").write_bytes(b"IMGDATA")
            guide = root / "converted.toml"
            guide.write_text('Name = "g"\n[[Components]]\nGuid = "c1"\nName = "C1"\nIsSelected = true\n[[Components.Instructions]]\nAction = "Copy"\nSource = ["a"]\nDestination = "."\n', encoding="utf-8")
            binary = root / "modsync"
            binary.write_bytes(b"#!/bin/sh\n")
            binary.chmod(0o755)
            bin_sha = pc.file_hash(binary)
            guide_sha = pc.file_hash(guide)
            state_dir = pc.kotor_canonical.state_dir_for_game(game.resolve())
            state_dir.mkdir(parents=True)
            comp_def = {
                "Guid": "c1",
                "Name": "C1",
                "IsSelected": True,
                "Instructions": [{"Action": "Copy", "Source": ["a"], "Destination": "."}],
            }
            (state_dir / "completion.json").write_text(json.dumps({
                "game": str(game.resolve()),
                "mods": str(archives.resolve()),
                "components": [comp_def],
            }), encoding="utf-8")
            report_path = root / "lane-report.json"
            report_path.write_text(json.dumps({
                "status": "installed",
                "implementation": "rust",
                "mode": "gui",
                "partial": False,
                "omitted_components": [],
                "component_count": 1,
                "lane_errors": {"count": 0},
                "guide_sha256": guide_sha,
                "converted_sha256": guide_sha,
                "ui_completed": True,
                "complete_guide": True,
                "install_profile": {
                    "game": "k2",
                    "profile": "exhaustive",
                    "selected_guids": ["c1"],
                },
                "patcher_comparison_execution": {
                    "schema_version": 1,
                    "backend": "ody-patcher",
                    "mode": "gui",
                    "command": [str(binary), "gui", "--patcher-engine", "ody-patcher"],
                    "binary_sha256": bin_sha,
                    "engine_sha": "a" * 40,
                    "guide_digest": guide_sha,
                    "input_digest": guide_sha,
                    "profile": "exhaustive",
                    "selected_guid_order": ["c1"],
                    "session_id": None,
                    "checkpoint_id": None,
                    "request_dir": None,
                    "binary": str(binary),
                    "converted_guide": str(guide),
                    "game_dir": str(game.resolve()),
                    "archives": str(archives.resolve()),
                    "output_dir": str(root / "export"),
                },
            }), encoding="utf-8")
            with mock.patch.object(pc.fullrun_contract, "require_complete"):
                rc = pc.export(argparse.Namespace(
                    backend="ody-patcher",
                    mode="gui",
                    binary=str(binary),
                    game_dir=str(game),
                    archives=str(archives),
                    converted_guide=str(guide),
                    lane_report=str(report_path),
                    output_dir=str(root / "export"),
                ))
            self.assertEqual(rc, None)
            receipt, docs = pca.export_documents(root / "export")
            self.assertFalse(receipt["checkpoint_commit_verified"])
            self.assertIn("final-structure.json", docs)
            self.assertEqual([b["key"] for b in receipt["boundaries"]], ["final"])

            # Symlinks in game tree are rejected by scan_game_tree.
            (game / "override" / "link").symlink_to(game / "override" / "sample.tga")
            with self.assertRaisesRegex(ValueError, "Symlinks"):
                pc.scan_game_tree(game)

    def test_scan_game_tree_parallel_matches_single_worker_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp) / "game"
            (game / "override").mkdir(parents=True)
            (game / "modules").mkdir(parents=True)
            for idx in range(40):
                sub = "override" if idx % 2 == 0 else "modules"
                (game / sub / f"file_{idx:03d}.dat").write_bytes(f"payload-{idx:03d}".encode("utf-8"))
            seq_tree = pc.scan_game_tree(game, max_workers=1)
            par_tree = pc.scan_game_tree(game, max_workers=4)
            self.assertEqual(pc.canonical(seq_tree), pc.canonical(par_tree))

    def test_compare_mixed_cli_checkpointed_and_gui_final_tree_end_to_end(self):
        import contextlib
        import io
        import json
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            guide = root / "converted.toml"
            guide.write_text('Name = "g"\n', encoding="utf-8")
            binary_cli = root / "modsync-cli"
            binary_gui = root / "modsync-gui"
            binary_cli.write_bytes(b"#!/bin/sh\ncli\n")
            binary_gui.write_bytes(b"#!/bin/sh\ngui\n")
            bin_sha_cli = pc.file_hash(binary_cli)
            bin_sha_gui = pc.file_hash(binary_gui)
            guide_sha = pc.file_hash(guide)
            game_dir = root / "game"
            game_dir.mkdir()
            comp_def = {
                "Guid": "c1",
                "Name": "C1",
                "IsSelected": True,
                "Instructions": [{"Action": "Copy", "Source": ["a"], "Destination": "."}],
            }
            baseline_tree = tree()
            final_tree_ok = tree(**{"override/a.2da": "same"})
            final_tree_bad = tree(**{"override/a.2da": "drift"})
            struct_ok = {"schema": pc.kotor_canonical.STRUCTURE_SCHEMA, "files": {
                "override/a.2da": {"format": "2da", "cols": ["label"], "row_count": 1, "rows": [["0", "h1"]]},
            }}
            struct_bad = {"schema": pc.kotor_canonical.STRUCTURE_SCHEMA, "files": {
                "override/a.2da": {"format": "2da", "cols": ["label"], "row_count": 1, "rows": [["0", "h2"]]},
            }}

            def write_cell(backend, mode, sid, bad=False):
                cell_dir = root / f"{backend}-{mode}"
                cell_dir.mkdir()
                bin_path = binary_cli if mode == "cli" else binary_gui
                bin_sha = bin_sha_cli if mode == "cli" else bin_sha_gui
                subcmd = "install" if mode == "cli" else "gui"
                report = {
                    "status": "installed",
                    "implementation": "rust",
                    "mode": mode,
                    "partial": False,
                    "omitted_components": [],
                    "component_count": 1,
                    "lane_errors": {"count": 0},
                    "guide_sha256": guide_sha,
                    "converted_sha256": guide_sha,
                    "install_profile": {"game": "k2", "profile": "exhaustive", "selected_guids": ["c1"]},
                    "patcher_comparison_execution": {
                        "schema_version": 1,
                        "backend": backend,
                        "mode": mode,
                        "command": [str(bin_path), subcmd, "--patcher-engine", backend],
                        "binary_sha256": bin_sha,
                        "engine_sha": "a" * 40,
                        "guide_digest": guide_sha,
                        "input_digest": guide_sha,
                        "profile": "exhaustive",
                        "selected_guid_order": ["c1"],
                        "game_dir": str(game_dir),
                    },
                }
                pc.write(cell_dir / "lane-report.json", report)
                pc.write(cell_dir / "external-requests.json", [])
                pc.write(cell_dir / "canonical-digests.json", {"schema": pc.kotor_canonical.SCHEMA, "objects": {}})
                pc.write(cell_dir / "final-structure.json", struct_bad if bad else struct_ok)
                ftree = final_tree_bad if bad else final_tree_ok
                if mode == "cli":
                    cp_base_id = "cp-base"
                    cp_comp_id = "cp-comp"
                    defs_sha = pc.value_hash([comp_def])
                    empty_sha = pc.value_hash([])
                    fin_receipt = {"installReport": {"checkpoint": {"sessionId": sid, "checkpointId": cp_comp_id}}}
                    session_obj = {
                        "sessionId": sid, "installScope": "install", "origin": "rust",
                        "definitionsSha256": defs_sha,
                        "roots": {"game": str(game_dir), "mods": str(root / "archives")},
                    }
                    insp_base = {
                        "schemaVersion": 1, "operation": "inspect", "sessionId": sid, "checkpointId": cp_base_id,
                        "pendingOperations": [], "headCheckpointId": cp_comp_id, "session": session_obj,
                        "finalizationReceipt": fin_receipt,
                        "checkpoint": {"sessionId": sid, "checkpointId": cp_base_id, "sequence": 0, "kind": "Baseline",
                                       "component": None, "completedComponents": [], "completedSha256": empty_sha, "game": baseline_tree},
                    }
                    insp_comp = {
                        "schemaVersion": 1, "operation": "inspect", "sessionId": sid, "checkpointId": cp_comp_id,
                        "pendingOperations": [], "headCheckpointId": cp_comp_id, "session": session_obj,
                        "finalizationReceipt": fin_receipt,
                        "checkpoint": {"sessionId": sid, "checkpointId": cp_comp_id, "sequence": 1, "kind": "Component",
                                       "component": {"guid": "c1"}, "completedComponents": [comp_def], "completedSha256": defs_sha, "game": ftree},
                    }
                    ver_base = {"schemaVersion": 1, "operation": "verify", "sessionId": sid, "checkpointId": cp_base_id}
                    ver_comp = {"schemaVersion": 1, "operation": "verify", "sessionId": sid, "checkpointId": cp_comp_id}
                    cmds = []
                    for fname, doc_obj in (("insp-0.json", insp_base), ("insp-1.json", insp_comp), ("ver-0.json", ver_base), ("ver-1.json", ver_comp)):
                        pc.write(cell_dir / fname, doc_obj)
                        cmds.append({"command": ["modsync"], "document": fname, "sha256": pc.file_hash(cell_dir / fname)})
                    pc.write(cell_dir / "b-0.json", {"key": "sessionBaseline", "session_id": sid, "checkpoint_id": cp_base_id, "definition_prefix_sha256": empty_sha, "game": baseline_tree})
                    pc.write(cell_dir / "b-1.json", {"key": "component/c1/1", "session_id": sid, "checkpoint_id": cp_comp_id, "definition_prefix_sha256": defs_sha, "game": ftree})
                    boundaries = [
                        {"key": "sessionBaseline", "document": "b-0.json", "sha256": pc.file_hash(cell_dir / "b-0.json"), "game_tree_sha256": pc.value_hash(baseline_tree), "definition_prefix_sha256": empty_sha},
                        {"key": "component/c1/1", "document": "b-1.json", "sha256": pc.file_hash(cell_dir / "b-1.json"), "game_tree_sha256": pc.value_hash(ftree), "definition_prefix_sha256": defs_sha},
                    ]
                    chain = [{"session_id": sid, "checkpoint_id": cp_comp_id, "definitions_sha256": defs_sha, "finalization_receipt": fin_receipt}]
                    baseline_sha = boundaries[0]["game_tree_sha256"]
                    commit_verified = True
                else:
                    defs_sha = pc.value_hash([comp_def])
                    pc.write(cell_dir / "b-0.json", {"key": "final", "definition_prefix_sha256": defs_sha, "completed_components": [comp_def], "game": ftree})
                    boundaries = [{"key": "final", "document": "b-0.json", "sha256": pc.file_hash(cell_dir / "b-0.json"), "game_tree_sha256": pc.value_hash(ftree), "definition_prefix_sha256": defs_sha}]
                    cmds, chain, baseline_sha, commit_verified = [], [], "", False
                pc.write(cell_dir / "receipt.json", {
                    "schema": pc.SCHEMA, "game": "k2", "backend": backend, "mode": mode,
                    "engine_sha": "a" * 40, "binary_sha256": bin_sha, "guide_sha256": guide_sha, "input_sha256": guide_sha,
                    "profile": "exhaustive", "selected_guid_order": ["c1"], "session_chain": chain, "boundaries": boundaries,
                    "final_game_tree_sha256": boundaries[-1]["game_tree_sha256"], "baseline_game_tree_sha256": baseline_sha,
                    "checkpoint_commit_verified": commit_verified, "patcher_operations": [["c1", 0]],
                    "external_requests_sha256": pc.file_hash(cell_dir / "external-requests.json"),
                    "canonical_digests_sha256": pc.file_hash(cell_dir / "canonical-digests.json"),
                    "final_structure_sha256": pc.file_hash(cell_dir / "final-structure.json"),
                    "lane_report_sha256": pc.file_hash(cell_dir / "lane-report.json"),
                    "checkpoint_commands": cmds,
                })
                return str(cell_dir / "receipt.json")

            ok_receipts = [
                write_cell(b, m, f"{b}-{m}")
                for b in pc.BACKENDS for m in pc.MODES
            ]
            # Remove requests empty-op check for this unit test by patching validate_requests & judge vacuous guard cleanly.
            with mock.patch.object(pc.fullrun_contract, "require_complete"), \
                 mock.patch.object(pc, "validate_requests", return_value=[("c1", 0)]):
                rc = pc.compare(argparse.Namespace(receipt=ok_receipts, modes=None, output_dir=str(root / "cmp-ok")))
                self.assertEqual(rc, 0)

                # Now make gui/holo-patcher differ on override/a.2da and verify exit=1 + row detail emitted.
                bad_receipts = [r for r in ok_receipts if "holo-patcher-gui" not in r]
                import shutil
                shutil.rmtree(root / "holo-patcher-gui")
                bad_receipts.append(write_cell("holo-patcher", "gui", "holo-gui", bad=True))
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
                    rc_bad = pc.compare(argparse.Namespace(receipt=bad_receipts, modes=None, output_dir=str(root / "cmp-bad")))
                self.assertEqual(rc_bad, 1)
                self.assertIn("patcher_comparison_file_detail", buf.getvalue())
                self.assertIn("differing_rows", buf.getvalue())

    def test_comparison_transport_stages_unsealed_and_sealed_envelopes(self):
        import json
        import os
        import zipfile
        from unittest import mock
        import patcher_comparison_artifacts as pca

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            export_dir = root / "export"
            export_dir.mkdir()
            b0 = {"key": "final", "game": {"override/a.tga": {"size": 1, "sha256": "a" * 64}}}
            ext, can, fstr, lrep = [], {"schema": pc.kotor_canonical.SCHEMA, "objects": {}}, {
                "schema": pc.kotor_canonical.STRUCTURE_SCHEMA, "files": {}}, {"status": "installed"}
            pc.write(export_dir / "b-0.json", b0)
            pc.write(export_dir / "external-requests.json", ext)
            pc.write(export_dir / "canonical-digests.json", can)
            pc.write(export_dir / "final-structure.json", fstr)
            pc.write(export_dir / "lane-report.json", lrep)
            pc.write(export_dir / "receipt.json", {
                "schema": pc.SCHEMA, "game": "k2", "backend": "ody-patcher", "mode": "cli",
                "engine_sha": "a" * 40, "binary_sha256": "b" * 64, "guide_sha256": "c" * 64,
                "input_sha256": "c" * 64, "profile": "minimal", "selected_guid_order": [],
                "session_chain": [],
                "boundaries": [{"key": "final", "document": "b-0.json", "sha256": pc.file_hash(export_dir / "b-0.json"),
                                "game_tree_sha256": "d" * 64, "definition_prefix_sha256": "e" * 64}],
                "final_game_tree_sha256": "d" * 64, "baseline_game_tree_sha256": "",
                "checkpoint_commit_verified": False, "patcher_operations": [],
                "external_requests_sha256": pc.file_hash(export_dir / "external-requests.json"),
                "canonical_digests_sha256": pc.file_hash(export_dir / "canonical-digests.json"),
                "final_structure_sha256": pc.file_hash(export_dir / "final-structure.json"),
                "lane_report_sha256": pc.file_hash(export_dir / "lane-report.json"),
                "checkpoint_commands": [],
            })
            ident = {
                "schema_version": 1, "repository": pca.REPOSITORY, "sha": "a" * 40,
                "ref": "refs/heads/main", "run_id": "123", "run_attempt": "1",
                "workflow_ref": pca.REPOSITORY + "/" + pca.WORKFLOW + "@refs/heads/main",
                "workflow_sha": "a" * 40, "job": "install",
            }
            runner_temp = root / "runner"
            runner_temp.mkdir()
            with mock.patch.dict(os.environ, {"RUNNER_TEMP": str(runner_temp)}, clear=True), \
                 mock.patch.object(pca.evidence_receipt, "identity", return_value=ident):
                # 1. Unsealed transport when ARTIFACT_SEAL_KEY is absent.
                out_plain = root / "stage-plain"
                res_plain = pca.stage_transport(export_dir, out_plain, {})
                self.assertEqual(res_plain["encryption"], "none")
                zip_plain = root / "plain.zip"
                with zipfile.ZipFile(zip_plain, "w") as zf:
                    zf.write(out_plain / pca.PACK_NAME, pca.PACK_NAME)
                    zf.write(out_plain / "fullrun-provenance.json", "fullrun-provenance.json")
                unpacked_plain = root / "unpacked-plain"
                unpacked_plain.mkdir()
                self.assertEqual(pca.unpack_envelope(zip_plain, unpacked_plain), "unsealed")
                outer_plain = json.loads((unpacked_plain / "fullrun-provenance.json").read_text())
                pca.validate_outer_provenance(outer_plain, ident, pc.file_hash(unpacked_plain / pca.PACK_NAME),
                                              encrypted=False)
                restored_plain = root / "restored-plain"
                pca.unpack_export(unpacked_plain / pca.PACK_NAME, restored_plain)
                pca.export_documents(restored_plain)

                # 2. Sealed transport when ARTIFACT_SEAL_KEY is set.
                out_sealed = root / "stage-sealed"
                res_sealed = pca.stage_transport(export_dir, out_sealed, {"ARTIFACT_SEAL_KEY": "k" * 32})
                self.assertEqual(res_sealed["encryption"], "legacy-v1")
                zip_sealed = root / "sealed.zip"
                with zipfile.ZipFile(zip_sealed, "w") as zf:
                    zf.write(out_sealed / "evidence.seal", "evidence.seal")
                    zf.write(out_sealed / "fullrun-provenance.json", "fullrun-provenance.json")
                unpacked_sealed = root / "unpacked-sealed"
                unpacked_sealed.mkdir()
                self.assertEqual(pca.unpack_envelope(zip_sealed, unpacked_sealed), "sealed")
                outer_sealed = json.loads((unpacked_sealed / "fullrun-provenance.json").read_text())
                pca.validate_outer_provenance(outer_sealed, ident, pc.file_hash(unpacked_sealed / "evidence.seal"),
                                              encrypted=True)


if __name__ == "__main__":
    unittest.main()
