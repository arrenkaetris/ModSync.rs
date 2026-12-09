import hashlib
import struct
import tempfile
import unittest
from pathlib import Path

import kotor_canonical as kc


def build_2da(columns: list[bytes], rows: list[bytes], cells: list[bytes], *, compact_pool: bool = False) -> bytes:
    out = bytearray(b"2DA V2.b\n")
    for col in columns:
        out.extend(col + b"\t")
    out.append(0)
    out.extend(struct.pack("<I", len(rows)))
    for row in rows:
        out.extend(row + b"\t")

    pool = bytearray()
    seen_offsets: dict[bytes, int] = {}
    offsets: list[int] = []
    for raw_cell in cells:
        val = b"" if raw_cell == b"****" else raw_cell
        if compact_pool and val in seen_offsets:
            offsets.append(seen_offsets[val])
        else:
            off = len(pool)
            pool.extend(val + b"\x00")
            seen_offsets[val] = off
            offsets.append(off)
    for off in offsets:
        out.extend(struct.pack("<H", off))
    out.extend(struct.pack("<H", len(pool)))
    out.extend(pool)
    return bytes(out)


def build_tlk(language_id: int, entries: list[tuple[int, bytes, bytes, float]], *, reverse_text: bool = False) -> bytes:
    count = len(entries)
    text_base = 20 + count * 40
    blob = bytearray()
    offsets: list[tuple[int, int]] = [(-1, 0)] * count
    order = range(count - 1, -1, -1) if reverse_text else range(count)
    for idx in order:
        text = entries[idx][2]
        off = len(blob)
        blob.extend(text)
        offsets[idx] = (off, len(text))

    out = bytearray(b"TLK V3.0")
    out.extend(struct.pack("<III", language_id, count, text_base))
    for idx, (flags, sound_raw, _text, sound_len) in enumerate(entries):
        off, size = offsets[idx]
        sound_padded = (sound_raw + b"\x00" * 16)[:16]
        vol = 99 if reverse_text else 0
        pitch = 42 if reverse_text else 0
        out.extend(struct.pack("<I16sIIIIf", flags, sound_padded, vol, pitch, off, size, sound_len))
    out.extend(blob)
    return bytes(out)


def build_gff(fields: list[tuple[str, int, bytes]], *, extra_label_pad: bool = False) -> bytes:
    """Build a minimal valid GFF V3.2 root struct with arbitrary field list."""
    # fields entries: (label, type_id, encoded_or_direct_payload)
    # Use a flat struct 0 and list any field data sequentially.
    structs_off = 56
    fields_off = structs_off + 12
    labels_off = fields_off + 12 * len(fields)
    labels_cnt = len(fields) + (1 if extra_label_pad else 0)
    field_data_off = labels_off + 16 * labels_cnt
    field_data = bytearray()
    field_entries = bytearray()
    label_entries = bytearray()
    field_indices = bytearray()

    for idx, (label, ftype, payload) in enumerate(fields):
        label_bytes = label.encode("ascii")[:16].ljust(16, b"\x00")
        label_entries.extend(label_bytes)
        if ftype in (0, 1, 2, 3, 4, 5, 8):
            data_or_offset = struct.unpack("<I", payload)[0]
        else:
            data_or_offset = len(field_data)
            field_data.extend(payload)
        field_entries.extend(struct.pack("<III", ftype, idx, data_or_offset))
        field_indices.extend(struct.pack("<I", idx))

    if extra_label_pad:
        label_entries.extend(b"UNUSED_LABEL\x00\x00\x00\x00")

    field_indices_off = field_data_off + len(field_data)
    list_indices_off = field_indices_off + len(field_indices)
    s_data = field_indices[0:4] if len(fields) == 1 else b"\x00\x00\x00\x00"
    struct_bytes = struct.pack("<II", 0xFFFFFFFF, struct.unpack("<I", s_data)[0] if len(fields) == 1 else 0) + struct.pack("<I", len(fields))
    if len(fields) <= 1:
        field_indices = b""
        field_indices_cnt = 0
        list_indices_off = field_indices_off
    else:
        field_indices_cnt = len(fields)

    hdr = bytearray(b"UTC V3.2")
    hdr.extend(struct.pack(
        "<12I",
        structs_off, 1,
        fields_off, len(fields),
        labels_off, labels_cnt,
        field_data_off, len(field_data),
        field_indices_off, field_indices_cnt,
        list_indices_off, 0,
    ))
    return bytes(hdr) + struct_bytes + field_entries + label_entries + field_data + field_indices


def build_erf(members: list[tuple[bytes, int, bytes]], *, build_year: int = 126, build_day: int = 1) -> bytes:
    header_size = 160
    loc_off = header_size
    key_off = loc_off
    res_off = key_off + 24 * len(members)
    data_off = res_off + 8 * len(members)
    hdr = bytearray(b"MOD V1.0")
    hdr.extend(struct.pack("<IIIIII", 0, 0, len(members), loc_off, key_off, res_off))
    hdr.extend(struct.pack("<III", build_year, build_day, 0xFFFFFFFF))
    hdr.extend(b"\x00" * (160 - len(hdr)))

    keys = bytearray()
    res_tbl = bytearray()
    data_blob = bytearray()
    for idx, (resref, rtype, payload) in enumerate(members):
        keys.extend(resref[:16].ljust(16, b"\x00"))
        keys.extend(struct.pack("<IHH", idx, rtype, 0))
        res_tbl.extend(struct.pack("<II", data_off + len(data_blob), len(payload)))
        data_blob.extend(payload)
    return bytes(hdr) + keys + res_tbl + data_blob


def build_rim(members: list[tuple[bytes, int, bytes]]) -> bytes:
    key_off = 120
    data_off = key_off + 32 * len(members)
    hdr = bytearray(b"RIM V1.0")
    hdr.extend(struct.pack("<III", 0, len(members), key_off))
    hdr.extend(b"\x00" * (120 - len(hdr)))
    tbl = bytearray()
    blob = bytearray()
    for idx, (resref, rtype, payload) in enumerate(members):
        tbl.extend(resref[:16].ljust(16, b"\x00"))
        tbl.extend(struct.pack("<HHHHII", rtype, 0, idx, 0, data_off + len(blob), len(payload)))
        blob.extend(payload)
    return bytes(hdr) + tbl + blob


def build_ncs(instructions: list[bytes]) -> bytes:
    body = b"".join(instructions)
    total = 13 + len(body)
    return b"NCS V1.0" + b"\x42" + struct.pack(">I", total) + body


class KotorCanonicalTests(unittest.TestCase):
    def test_2da_string_pool_compaction_and_defaults_are_equivalent(self):
        a = build_2da([b"Label", b"Race"], [b"0", b"1"], [b"shared", b"****", b"shared", b"x"], compact_pool=False)
        b = build_2da([b"label", b"race"], [b"0", b"1"], [b"shared", b"", b"shared", b"x"], compact_pool=True)
        self.assertNotEqual(a, b)
        self.assertEqual(kc.canonical_2da(a), kc.canonical_2da(b))

        c = build_2da([b"Label", b"Race"], [b"0", b"1"], [b"shared", b"", b"shared", b"y"], compact_pool=True)
        self.assertNotEqual(kc.canonical_2da(a), kc.canonical_2da(c))

    def test_tlk_offset_order_and_padding_are_canonicalized(self):
        a = build_tlk(0, [(1, b"vo_One\x00GARBAGE", b"Hello", 0.0), (5, b"", b"World", -0.0)], reverse_text=False)
        b = build_tlk(0, [(1, b"VO_ONE\x00other", b"Hello", 0.0), (5, b"", b"World", 0.0)], reverse_text=True)
        self.assertNotEqual(a, b)
        self.assertEqual(kc.canonical_tlk(a), kc.canonical_tlk(b))

        c = build_tlk(0, [(1, b"vo_One", b"Changed", 0.0), (5, b"", b"World", 0.0)])
        self.assertNotEqual(kc.canonical_tlk(a), kc.canonical_tlk(c))

    def test_gff_field_order_label_dedup_strref_and_signed_zero_match(self):
        fields_a = [
            ("Alpha", 4, struct.pack("<I", 42)),
            ("NegZero", 8, struct.pack("<I", 0x80000000)),
            ("Ref", 11, struct.pack("<B", 4) + b"AbCd"),
            ("Desc", 18, struct.pack("<Ii", 4, 1234)),
        ]
        fields_b = [
            ("Desc", 5, struct.pack("<i", 1234)),
            ("Ref", 11, struct.pack("<B", 4) + b"abcd"),
            ("NegZero", 8, struct.pack("<I", 0x00000000)),
            ("Alpha", 4, struct.pack("<I", 42)),
        ]
        gff_a = build_gff(fields_a, extra_label_pad=False)
        gff_b = build_gff(fields_b, extra_label_pad=True)
        self.assertNotEqual(gff_a, gff_b)
        self.assertEqual(kc.canonical_gff(gff_a), kc.canonical_gff(gff_b))

        fields_c = list(fields_b)
        fields_c[0] = ("Desc", 5, struct.pack("<i", 1235))
        self.assertNotEqual(kc.canonical_gff(gff_a), kc.canonical_gff(build_gff(fields_c)))

    def test_erf_and_rim_timestamps_member_order_and_nested_resources(self):
        utc_a = build_gff([("Hp", 5, struct.pack("<i", 10)), ("Tag", 11, struct.pack("<B", 3) + b"FOO")])
        utc_b = build_gff([("Tag", 11, struct.pack("<B", 3) + b"foo"), ("Hp", 5, struct.pack("<i", 10))])
        ncs_a = build_ncs([b"\x04\x03\x00\x00\x00\x01", b"\x20\x00"])
        ncs_b = build_ncs([b"\x2d\x00", b"\x20\x00"])

        mod_a = build_erf([(b"Hero", 2027, utc_a), (b"script", 2010, ncs_a)], build_year=125, build_day=10)
        mod_b = build_erf([(b"SCRIPT", 2010, ncs_b), (b"hero", 2027, utc_b)], build_year=126, build_day=200)
        self.assertNotEqual(mod_a, mod_b)
        strict_a, cross_a = kc.canonical_erf(mod_a)
        strict_b, cross_b = kc.canonical_erf(mod_b)
        self.assertNotEqual(strict_a, strict_b)  # strict keeps exact ncs bytes distinct
        self.assertEqual(cross_a, cross_b)       # cross_backend accepts valid ncs + canonical gff

        rim_a = build_rim([(b"Hero", 2027, utc_a)])
        rim_b = build_rim([(b"hero", 2027, utc_b)])
        self.assertEqual(kc.canonical_rim(rim_a), kc.canonical_rim(rim_b))

        rim_diff = build_rim([(b"hero", 2027, build_gff([("Hp", 5, struct.pack("<i", 11))]))])
        self.assertNotEqual(kc.canonical_rim(rim_a), kc.canonical_rim(rim_diff))

    def test_ncs_validation(self):
        good = build_ncs([
            b"\x04\x05\x00\x03abc",
            b"\x05\x00\x00\x01\x01",
            b"\x1B\x00\xff\xff\xff\xfc",
            b"\x20\x00",
        ])
        self.assertTrue(kc.valid_ncs(good))
        bad_op = b"NCS V1.0\x42" + struct.pack(">I", 15) + b"\x1C\x00"
        self.assertFalse(kc.valid_ncs(bad_op))
        truncated = good[:-1]
        self.assertFalse(kc.valid_ncs(truncated))

    def test_collect_canonical_digests_verifies_store_object_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game = root / "game"
            game.mkdir()
            store = kc.state_dir_for_game(game)
            data = build_2da([b"Col"], [b"0"], [b"val"])
            digest = hashlib.sha256(data).hexdigest()
            obj = kc.object_path(store, digest)
            obj.parent.mkdir(parents=True)
            obj.write_bytes(data)

            trees = [{"rootMode": {"readonly": False, "unix": 0o755},
                      "entries": {"override/test.2da": {"kind": "file", "mode": {"readonly": False, "unix": 0o644},
                                                        "sha256": digest, "size": len(data)}}}]
            doc = kc.collect_canonical_digests(game, trees)
            self.assertEqual(doc["schema"], kc.SCHEMA)
            self.assertIn(f".2da:{digest}", doc["objects"])

            # Tampered object on disk must fail loudly.
            obj.write_bytes(data[:-1] + b"\xff")
            with self.assertRaisesRegex(ValueError, "digest mismatch"):
                kc.collect_canonical_digests(game, trees)

    def test_erf_trailing_nul_in_loc_string_normalizes_and_diff_structure_pinpoints(self):
        utc = build_gff([("Hp", 5, struct.pack("<i", 10))])
        # Build two MODs whose localized string differs only by trailing NUL bytes.
        mod_a = bytearray(build_erf([(b"hero", 2027, utc)]))
        mod_b = bytearray(build_erf([(b"hero", 2027, utc)]))

        def with_loc_string(buf: bytes, text: bytes) -> bytes:
            loc_entry = struct.pack("<II", 0, len(text)) + text
            loc_cnt = 1
            loc_sz = len(loc_entry)
            loc_off = 160
            key_off = loc_off + loc_sz
            res_off = key_off + 24
            data_off = res_off + 8
            old_key = buf[160:184]
            old_payload = buf[192:]
            hdr = bytearray(b"MOD V1.0")
            hdr.extend(struct.pack("<IIIIII", loc_cnt, loc_sz, 1, loc_off, key_off, res_off))
            hdr.extend(b"\x00" * (160 - len(hdr)))
            res_tbl = struct.pack("<II", data_off, len(old_payload))
            return bytes(hdr) + loc_entry + old_key + res_tbl + old_payload

        a_bytes = with_loc_string(bytes(mod_a), b"Title\x00\x00")
        b_bytes = with_loc_string(bytes(mod_b), b"Title")
        self.assertNotEqual(a_bytes, b_bytes)
        self.assertEqual(kc.canonical_erf(a_bytes), kc.canonical_erf(b_bytes))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            g1, g2 = root / "g1", root / "g2"
            (g1 / "override").mkdir(parents=True)
            (g2 / "override").mkdir(parents=True)
            da = build_2da([b"Col"], [b"0", b"1"], [b"same", b"old"])
            db = build_2da([b"Col"], [b"0", b"1"], [b"same", b"new"])
            (g1 / "override/spells.2da").write_bytes(da)
            (g2 / "override/spells.2da").write_bytes(db)
            t1 = {"rootMode": {"readonly": False, "unix": 0o755},
                  "entries": {"override/spells.2da": {"kind": "file", "mode": {"readonly": False, "unix": 0o644},
                                                      "sha256": hashlib.sha256(da).hexdigest(), "size": len(da)}}}
            t2 = {"rootMode": {"readonly": False, "unix": 0o755},
                  "entries": {"override/spells.2da": {"kind": "file", "mode": {"readonly": False, "unix": 0o644},
                                                      "sha256": hashlib.sha256(db).hexdigest(), "size": len(db)}}}
            d1 = kc.collect_canonical_digests_from_game_dir(g1, t1)
            self.assertIn(f".2da:{hashlib.sha256(da).hexdigest()}", d1["objects"])
            s1 = kc.describe_final_structure(g1, t1)
            s2 = kc.describe_final_structure(g2, t2)
            diff = kc.diff_structure(s1["files"]["override/spells.2da"], s2["files"]["override/spells.2da"])
            self.assertEqual(diff["format"], "2da")
            self.assertEqual([r["row"] for r in diff["differing_rows"]], [1])

    def test_multiprocess_canonical_and_structure_match_sequential_and_fallback(self):
        import json
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp) / "game"
            (game / "override").mkdir(parents=True)
            (game / "modules").mkdir(parents=True)
            entries = {}
            mode = {"readonly": False, "unix": 0o644}
            for idx in range(40):
                d2 = build_2da([b"Col"], [b"0"], [f"v{idx}".encode("ascii")])
                sha2 = hashlib.sha256(d2).hexdigest()
                rel2 = f"override/t_{idx:03d}.2da"
                (game / rel2).write_bytes(d2)
                entries[rel2] = {"kind": "file", "mode": mode, "sha256": sha2, "size": len(d2)}

                gff = build_gff([("Idx", 4, struct.pack("<I", idx))])
                shag = hashlib.sha256(gff).hexdigest()
                relg = f"override/c_{idx:03d}.utc"
                (game / relg).write_bytes(gff)
                entries[relg] = {"kind": "file", "mode": mode, "sha256": shag, "size": len(gff)}
            tree = {"rootMode": {"readonly": False, "unix": 0o755}, "entries": entries}

            canon_seq = kc.collect_canonical_digests_from_game_dir(game, tree, max_workers=1)
            canon_par = kc.collect_canonical_digests_from_game_dir(game, tree, max_workers=2)
            self.assertEqual(len(canon_par["objects"]), 80)
            self.assertEqual(json.dumps(canon_seq, sort_keys=False), json.dumps(canon_par, sort_keys=False))

            struct_seq = kc.describe_final_structure(game, tree, max_workers=1)
            struct_par = kc.describe_final_structure(game, tree, max_workers=2)
            self.assertEqual(len(struct_par["files"]), 40)
            self.assertEqual(json.dumps(struct_seq, sort_keys=False), json.dumps(struct_par, sort_keys=False))

            # Custom lambda loader and restricted-sandbox ProcessPoolExecutor fallback both work seamlessly.
            custom = kc._collect_canonical_from_trees(
                [tree], lambda rel, _sha: (game / rel).read_bytes(), max_workers=2
            )
            self.assertEqual(custom, canon_seq)
            with mock.patch.object(kc, "ProcessPoolExecutor", side_effect=PermissionError("sandbox")):
                self.assertEqual(kc.collect_canonical_digests_from_game_dir(game, tree, max_workers=2), canon_seq)
                self.assertEqual(kc.describe_final_structure(game, tree, max_workers=2), struct_seq)


if __name__ == "__main__":
    unittest.main()
