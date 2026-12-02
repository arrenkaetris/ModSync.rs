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


if __name__ == "__main__":
    unittest.main()
