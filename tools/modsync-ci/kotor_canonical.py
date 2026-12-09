#!/usr/bin/env python3
"""Canonical KotOR binary digest computation for patcher-lane comparison."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
import hashlib
import os
from pathlib import Path
import stat
import struct

SCHEMA = "kotor-canonical-digests-v1"
STRUCTURE_SCHEMA = "kotor-final-structure-v1"

GFF_EXTS = frozenset({
    ".gff", ".utc", ".uti", ".utp", ".utd", ".utm", ".utt", ".utw", ".uts", ".ute",
    ".dlg", ".git", ".are", ".ifo", ".jrl", ".fac", ".pth", ".gui", ".gic", ".bic",
    ".res", ".itp", ".btp", ".btc", ".bti", ".btd", ".btm", ".btt", ".btw", ".bts", ".bte",
})
ERF_EXTS = frozenset({".mod", ".erf", ".sav", ".hak"})
RIM_EXTS = frozenset({".rim"})
STRUCTURED_EXTS = frozenset({".2da", ".tlk", ".ncs"}) | GFF_EXTS | ERF_EXTS | RIM_EXTS

# KotOR resource type IDs from BioWare/kotor-formats resource tables.
RES_TYPE_EXT = {
    2010: ".ncs",
    2012: ".are",
    2014: ".ifo",
    2016: ".bic",
    2017: ".2da",
    2018: ".tlk",
    2022: ".utp",
    2023: ".git",
    2025: ".uti",
    2027: ".utc",
    2029: ".dlg",
    2030: ".itp",
    2032: ".utt",
    2035: ".uts",
    2037: ".gff",
    2040: ".gff",
    2041: ".fac",
    2042: ".utd",
    2044: ".utm",
    2047: ".gui",
    2051: ".utw",
    2055: ".jrl",
    2058: ".ute",
    2060: ".pth",
    2061: ".gui",
    2062: ".gic",
    3003: ".pth",
}

NCS_VALID_DIGEST = hashlib.sha256(b"kotor-ncs-valid-v1").hexdigest()

# Exact instruction selector table from kotor-ncs-isa/src/lib.rs.
# Value is fixed operand byte length, or None for variable-length CONSTS.
NCS_OPCODES: dict[tuple[int, int], int | None] = {
    (0x01, 0x01): 6,  # CPDOWNSP
    (0x02, 0x03): 0, (0x02, 0x04): 0, (0x02, 0x05): 0, (0x02, 0x06): 0,
    (0x02, 0x10): 0, (0x02, 0x11): 0, (0x02, 0x12): 0, (0x02, 0x13): 0,
    (0x03, 0x01): 6,  # CPTOPSP
    (0x04, 0x03): 4, (0x04, 0x04): 4, (0x04, 0x05): None, (0x04, 0x06): 4,
    (0x05, 0x00): 3,  # ACTION
    (0x06, 0x20): 0, (0x07, 0x20): 0, (0x08, 0x20): 0, (0x09, 0x20): 0, (0x0A, 0x20): 0,
    (0x0B, 0x20): 0, (0x0B, 0x21): 0, (0x0B, 0x22): 0, (0x0B, 0x23): 0,
    (0x0B, 0x24): 2,
    (0x0B, 0x30): 0, (0x0B, 0x31): 0, (0x0B, 0x32): 0, (0x0B, 0x33): 0,
    (0x0C, 0x20): 0, (0x0C, 0x21): 0, (0x0C, 0x22): 0, (0x0C, 0x23): 0,
    (0x0C, 0x24): 2,
    (0x0C, 0x30): 0, (0x0C, 0x31): 0, (0x0C, 0x32): 0, (0x0C, 0x33): 0,
    (0x0D, 0x20): 0, (0x0D, 0x21): 0,
    (0x0E, 0x20): 0, (0x0E, 0x21): 0,
    (0x0F, 0x20): 0, (0x0F, 0x21): 0,
    (0x10, 0x20): 0, (0x10, 0x21): 0,
    (0x11, 0x20): 0, (0x12, 0x20): 0, (0x13, 0x20): 0,
    (0x14, 0x20): 0, (0x14, 0x21): 0, (0x14, 0x23): 0, (0x14, 0x25): 0, (0x14, 0x26): 0, (0x14, 0x3A): 0,
    (0x15, 0x20): 0, (0x15, 0x21): 0, (0x15, 0x25): 0, (0x15, 0x26): 0, (0x15, 0x3A): 0,
    (0x16, 0x20): 0, (0x16, 0x21): 0, (0x16, 0x25): 0, (0x16, 0x26): 0, (0x16, 0x3B): 0, (0x16, 0x3C): 0,
    (0x17, 0x20): 0, (0x17, 0x21): 0, (0x17, 0x25): 0, (0x17, 0x26): 0, (0x17, 0x3B): 0, (0x17, 0x3C): 0,
    (0x18, 0x20): 0,
    (0x19, 0x03): 0, (0x19, 0x04): 0,
    (0x1A, 0x03): 0,
    (0x1B, 0x00): 4,  # MOVSP
    (0x1D, 0x00): 4, (0x1E, 0x00): 4, (0x1F, 0x00): 4,  # JMP, JSR, JZ
    (0x20, 0x00): 0,  # RETN
    (0x21, 0x01): 6,  # DESTRUCT
    (0x22, 0x03): 0,  # NOTI
    (0x23, 0x03): 4, (0x24, 0x03): 4,  # DECxSP, INCxSP
    (0x25, 0x00): 4,  # JNZ
    (0x26, 0x01): 6, (0x27, 0x01): 6,  # CPDOWNBP, CPTOPBP
    (0x28, 0x03): 4, (0x29, 0x03): 4,  # DECxBP, INCxBP
    (0x2A, 0x00): 0, (0x2B, 0x00): 0,  # SAVEBP, RESTOREBP
    (0x2C, 0x10): 8,  # STORE_STATE
    (0x2D, 0x00): 0,  # NOP
}


def state_dir_for_game(game_dir: Path) -> Path:
    """Return the ModSync state directory path matching src/recovery.rs:state_dir."""
    key = hashlib.sha256(str(game_dir).encode("utf-8")).hexdigest()[:16]
    return game_dir.parent / f".modsync-{key}"


def object_path(store_dir: Path, sha256: str) -> Path:
    """Return the checkpoint object path matching src/checkpoint/read.rs:object_path."""
    return store_dir / "checkpoints-v1" / "objects" / "sha256" / sha256[:2] / sha256[2:]


def _put_bytes(hasher, payload: bytes) -> None:
    hasher.update(struct.pack("<I", len(payload)))
    hasher.update(payload)


def _norm_f32_bits(bits: int) -> bytes:
    if bits == 0x80000000:
        return b"\x00\x00\x00\x00"
    return struct.pack("<I", bits)


def _norm_f64_bits(bits: int) -> bytes:
    if bits == 0x8000000000000000:
        return b"\x00" * 8
    return struct.pack("<Q", bits)


def _parse_2da(data: bytes) -> tuple[list[bytes], list[bytes], list[bytes]] | None:
    """Parse a binary 2DA V2.b table into (lower_cols, row_labels, normalized_cells)."""
    if len(data) < 14 or data[:9] != b"2DA V2.b\n":
        return None
    nul = data.find(b"\x00", 9)
    if nul < 0 or nul + 5 > len(data):
        return None
    raw_cols = data[9:nul]
    if raw_cols == b"":
        cols: list[bytes] = []
    elif raw_cols.endswith(b"\t"):
        cols = [c.lower() for c in raw_cols[:-1].split(b"\t")]
    else:
        cols = [c.lower() for c in raw_cols.split(b"\t")]
    pos = nul + 1
    row_count = struct.unpack_from("<I", data, pos)[0]
    pos += 4
    if row_count > 1_000_000:
        return None
    row_labels: list[bytes] = []
    for _ in range(row_count):
        tab = data.find(b"\t", pos)
        if tab < 0:
            return None
        row_labels.append(data[pos:tab])
        pos = tab + 1

    col_count = len(cols)
    cells: list[bytes] = []
    if row_count > 0 and col_count > 0:
        cell_count = row_count * col_count
        needed = cell_count * 2 + 2
        if pos + needed > len(data):
            return None
        offsets = struct.unpack_from(f"<{cell_count}H", data, pos)
        pos += cell_count * 2 + 2  # skip uint16 data_size
        data_start = pos
        for off in offsets:
            at = data_start + off
            if at > len(data):
                return None
            end = data.find(b"\x00", at)
            raw = data[at:] if end < 0 else data[at:end]
            cells.append(b"" if raw == b"****" else raw)
    return cols, row_labels, cells


def canonical_2da(data: bytes) -> str | None:
    """Canonical SHA-256 of a binary 2DA V2.b table independent of string pool layout."""
    parsed = _parse_2da(data)
    if parsed is None:
        return None
    cols, row_labels, cells = parsed
    h = hashlib.sha256(b"kotor-2da-v1\x00")
    h.update(struct.pack("<II", len(cols), len(row_labels)))
    for col in cols:
        _put_bytes(h, col)
    for label in row_labels:
        _put_bytes(h, label)
    for cell in cells:
        _put_bytes(h, cell)
    return h.hexdigest()


def canonical_tlk(data: bytes) -> str | None:
    """Canonical SHA-256 of a TLK V3.0 string table independent of text offsets."""
    if len(data) < 20 or data[:8] != b"TLK V3.0":
        return None
    language_id, count, text_base = struct.unpack_from("<III", data, 8)
    if count > 2_000_000:
        return None
    header_end = 20 + count * 40
    if header_end > len(data) or text_base > len(data):
        return None
    h = hashlib.sha256(b"kotor-tlk-v1\x00")
    h.update(struct.pack("<II", language_id, count))
    for i in range(count):
        flags, sound_raw, _vol, _pitch, text_off, text_size, sound_len_bits = struct.unpack_from(
            "<I16sIIIII", data, 20 + i * 40
        )
        sound = sound_raw.split(b"\x00", 1)[0].lower()
        if text_size > 0:
            end = text_base + text_off + text_size
            if end > len(data):
                return None
            text = data[text_base + text_off:end]
        else:
            text = b""
        sound_len_bytes = _norm_f32_bits(sound_len_bits) if (flags & 4) else b"\x00\x00\x00\x00"
        _put_bytes(h, sound)
        _put_bytes(h, text)
        h.update(sound_len_bytes)
    return h.hexdigest()


def canonical_gff(data: bytes) -> str | None:
    """Canonical SHA-256 of a GFF V3.2 tree independent of physical table ordering."""
    if len(data) < 56 or data[4:8] != b"V3.2":
        return None
    (
        s_off, s_cnt,
        f_off, f_cnt,
        l_off, l_cnt,
        fd_off, fd_cnt,
        fi_off, fi_cnt,
        li_off, li_cnt,
    ) = struct.unpack_from("<12I", data, 8)
    if s_cnt == 0 or s_off + s_cnt * 12 > len(data):
        return None
    if f_off + f_cnt * 12 > len(data) or l_off + l_cnt * 16 > len(data):
        return None
    if fd_off + fd_cnt > len(data) or fi_off + fi_cnt * 4 > len(data) or li_off + li_cnt * 4 > len(data):
        return None

    def read_fd(rel_off: int, size: int) -> bytes | None:
        at = fd_off + rel_off
        if at < fd_off or at + size > len(data):
            return None
        return data[at:at + size]

    def encode_struct(sid: int, visiting: set[int]) -> bytes | None:
        if sid >= s_cnt or sid in visiting:
            return None
        visiting.add(sid)
        try:
            s_type, s_data, s_fcnt = struct.unpack_from("<III", data, s_off + sid * 12)
            if s_fcnt == 0:
                field_indices: tuple[int, ...] = ()
            elif s_fcnt == 1:
                field_indices = (s_data,)
            else:
                at = fi_off + s_data
                if at < fi_off or at + s_fcnt * 4 > len(data):
                    return None
                field_indices = struct.unpack_from(f"<{s_fcnt}I", data, at)

            encoded_fields: list[tuple[bytes, int, bytes]] = []
            for fi in field_indices:
                if fi >= f_cnt:
                    return None
                ft, li, fv = struct.unpack_from("<III", data, f_off + fi * 12)
                if li >= l_cnt:
                    return None
                label = data[l_off + li * 16:l_off + (li + 1) * 16].split(b"\x00", 1)[0]
                eff_ft = ft
                val: bytes | None = None
                if ft == 0:  # BYTE
                    val = struct.pack("<B", fv & 0xFF)
                elif ft == 1:  # CHAR
                    val = bytes([fv & 0xFF])
                elif ft == 2:  # WORD
                    val = struct.pack("<H", fv & 0xFFFF)
                elif ft == 3:  # SHORT
                    val = struct.pack("<H", fv & 0xFFFF)
                elif ft in (4, 5):  # DWORD / INT
                    val = struct.pack("<I", fv)
                elif ft in (6, 7):  # DWORD64 / INT64
                    val = read_fd(fv, 8)
                elif ft == 8:  # FLOAT
                    val = _norm_f32_bits(fv)
                elif ft == 9:  # DOUBLE
                    raw = read_fd(fv, 8)
                    if raw is not None:
                        val = _norm_f64_bits(struct.unpack("<Q", raw)[0])
                elif ft == 10:  # CExoString
                    hdr = read_fd(fv, 4)
                    if hdr is not None:
                        slen = struct.unpack("<I", hdr)[0]
                        body = read_fd(fv + 4, slen)
                        if body is not None:
                            val = hdr + body
                elif ft == 11:  # CResRef
                    hdr = read_fd(fv, 1)
                    if hdr is not None:
                        slen = hdr[0]
                        body = read_fd(fv + 1, slen)
                        if body is not None:
                            val = hdr + body.lower()
                elif ft == 12:  # CExoLocString
                    hdr = read_fd(fv, 12)
                    if hdr is not None:
                        _bsz, strref_i32, sub_cnt = struct.unpack("<IiI", hdr)
                        if sub_cnt > 10_000:
                            return None
                        subs: list[tuple[int, bytes]] = []
                        cursor = fv + 12
                        for _ in range(sub_cnt):
                            shdr = read_fd(cursor, 8)
                            if shdr is None:
                                return None
                            sid_i32, slen = struct.unpack("<iI", shdr)
                            sbody = read_fd(cursor + 8, slen)
                            if sbody is None:
                                return None
                            subs.append((sid_i32, sbody))
                            cursor += 8 + slen
                        subs.sort()
                        buf = bytearray(struct.pack("<iI", strref_i32, sub_cnt))
                        for sid_i32, sbody in subs:
                            buf.extend(struct.pack("<iI", sid_i32, len(sbody)))
                            buf.extend(sbody)
                        val = bytes(buf)
                elif ft == 13:  # Void
                    hdr = read_fd(fv, 4)
                    if hdr is not None:
                        vlen = struct.unpack("<I", hdr)[0]
                        body = read_fd(fv + 4, vlen)
                        if body is not None:
                            val = hdr + body
                elif ft == 14:  # Struct
                    val = encode_struct(fv, visiting)
                elif ft == 15:  # List
                    at = li_off + fv
                    if at < li_off or at + 4 > len(data):
                        return None
                    cnt = struct.unpack_from("<I", data, at)[0]
                    if at + 4 + cnt * 4 > len(data):
                        return None
                    sids = struct.unpack_from(f"<{cnt}I", data, at + 4)
                    buf = bytearray(struct.pack("<I", cnt))
                    for child_sid in sids:
                        child_bytes = encode_struct(child_sid, visiting)
                        if child_bytes is None:
                            return None
                        buf.extend(struct.pack("<I", len(child_bytes)))
                        buf.extend(child_bytes)
                    val = bytes(buf)
                elif ft == 16:  # Orientation (4 x f32)
                    raw = read_fd(fv, 16)
                    if raw is not None:
                        bits = struct.unpack("<4I", raw)
                        val = b"".join(_norm_f32_bits(b) for b in bits)
                elif ft == 17:  # Position (3 x f32)
                    raw = read_fd(fv, 12)
                    if raw is not None:
                        bits = struct.unpack("<3I", raw)
                        val = b"".join(_norm_f32_bits(b) for b in bits)
                elif ft == 18:  # StrRef (OdyPatcher saves StrRef as INT=5)
                    raw = read_fd(fv, 8)
                    if raw is not None:
                        _bsz, val_i32 = struct.unpack("<Ii", raw)
                        eff_ft = 5
                        val = struct.pack("<i", val_i32)
                else:
                    return None
                if val is None:
                    return None
                encoded_fields.append((label, eff_ft, val))

            encoded_fields.sort(key=lambda item: (item[0], item[1]))
            out = bytearray(struct.pack("<II", s_type, len(encoded_fields)))
            for label, eff_ft, val in encoded_fields:
                out.extend(struct.pack("<I", len(label)))
                out.extend(label)
                out.extend(struct.pack("<II", eff_ft, len(val)))
                out.extend(val)
            return bytes(out)
        finally:
            visiting.remove(sid)

    root_bytes = encode_struct(0, set())
    if root_bytes is None:
        return None
    h = hashlib.sha256(b"kotor-gff-v1\x00")
    h.update(data[:4])
    _put_bytes(h, root_bytes)
    return h.hexdigest()


def valid_ncs(data: bytes) -> bool:
    """Return True if data is structurally valid KotOR NCS V1.0 bytecode."""
    if len(data) < 13 or data[:8] != b"NCS V1.0" or data[8] != 0x42:
        return False
    total_len = struct.unpack_from(">I", data, 9)[0]
    if total_len != len(data):
        return False
    pos = 13
    while pos < total_len:
        if pos + 2 > total_len:
            return False
        op = data[pos]
        qual = data[pos + 1]
        pos += 2
        if op == 0x00:
            continue
        width = NCS_OPCODES.get((op, qual), -1)
        if width == -1:
            return False
        if width is None:
            if pos + 2 > total_len:
                return False
            slen = struct.unpack_from(">H", data, pos)[0]
            pos += 2 + slen
        else:
            pos += width
        if pos > total_len:
            return False
    return pos == total_len


def _member_digests(res_type: int, data: bytes) -> tuple[str, str]:
    raw_sha = hashlib.sha256(data).hexdigest()
    ext = RES_TYPE_EXT.get(res_type)
    if ext is not None:
        canon = canonicalize_bytes(ext, data)
        if canon is not None:
            return canon["strict"], canon["cross_backend"]
    return raw_sha, raw_sha


def _norm_loc_strings(loc_strings: list[tuple[int, bytes]]) -> list[tuple[int, bytes]]:
    cleaned = [(lid, text.rstrip(b"\x00")) for lid, text in loc_strings]
    return sorted((lid, text) for lid, text in cleaned if text)


def _hash_archive(tag: bytes, loc_strings: list[tuple[int, bytes]],
                  members: list[tuple[bytes, int, str, str]]) -> tuple[str, str]:
    loc_sorted = _norm_loc_strings(loc_strings)

    def build(cross: bool) -> str:
        h = hashlib.sha256(tag)
        h.update(struct.pack("<I", len(loc_sorted)))
        for lid, text in loc_sorted:
            h.update(struct.pack("<I", lid))
            _put_bytes(h, text)
        idx = 3 if cross else 2
        sorted_members = sorted(members, key=lambda m: (m[0], m[1], m[idx]))
        h.update(struct.pack("<I", len(sorted_members)))
        for resref, rtype, strict_m, cross_m in sorted_members:
            _put_bytes(h, resref)
            h.update(struct.pack("<H", rtype))
            _put_bytes(h, (cross_m if cross else strict_m).encode("ascii"))
        return h.hexdigest()

    return build(False), build(True)


def _parse_erf(data: bytes) -> tuple[list[tuple[int, bytes]], list[tuple[bytes, int, str, str]]] | None:
    if len(data) < 160 or data[4:8] != b"V1.0" or data[:4] not in (b"ERF ", b"MOD ", b"SAV ", b"HAK "):
        return None
    loc_cnt, _loc_sz, entry_cnt, loc_off, key_off, res_off = struct.unpack_from("<6I", data, 8)
    if entry_cnt > 1_000_000:
        return None
    if key_off + entry_cnt * 24 > len(data) or res_off + entry_cnt * 8 > len(data):
        return None
    loc_strings: list[tuple[int, bytes]] = []
    cursor = loc_off
    for _ in range(loc_cnt):
        if cursor + 8 > len(data):
            return None
        lid, slen = struct.unpack_from("<II", data, cursor)
        if cursor + 8 + slen > len(data):
            return None
        loc_strings.append((lid, data[cursor + 8:cursor + 8 + slen]))
        cursor += 8 + slen
    members: list[tuple[bytes, int, str, str]] = []
    for i in range(entry_cnt):
        resref_raw, _res_id, res_type, _unused = struct.unpack_from("<16sIHH", data, key_off + i * 24)
        d_off, d_sz = struct.unpack_from("<II", data, res_off + i * 8)
        if d_off + d_sz > len(data):
            return None
        resref = resref_raw.split(b"\x00", 1)[0].lower()
        strict_m, cross_m = _member_digests(res_type, data[d_off:d_off + d_sz])
        members.append((resref, res_type, strict_m, cross_m))
    return loc_strings, members


def canonical_erf(data: bytes) -> tuple[str, str] | None:
    """Canonical (strict, cross_backend) digests for ERF/MOD/SAV/HAK V1.0 archives."""
    parsed = _parse_erf(data)
    if parsed is None:
        return None
    loc_strings, members = parsed
    return _hash_archive(b"kotor-erf-v1\x00", loc_strings, members)


def _parse_rim(data: bytes) -> list[tuple[bytes, int, str, str]] | None:
    if len(data) < 120 or data[:8] != b"RIM V1.0":
        return None
    entry_cnt, key_off = struct.unpack_from("<II", data, 12)
    if entry_cnt > 1_000_000 or key_off + entry_cnt * 32 > len(data):
        return None
    members: list[tuple[bytes, int, str, str]] = []
    for i in range(entry_cnt):
        resref_raw, res_type, _r1, _id, _r2, d_off, d_sz = struct.unpack_from(
            "<16sHHHHII", data, key_off + i * 32
        )
        if d_off + d_sz > len(data):
            return None
        resref = resref_raw.split(b"\x00", 1)[0].lower()
        strict_m, cross_m = _member_digests(res_type, data[d_off:d_off + d_sz])
        members.append((resref, res_type, strict_m, cross_m))
    return members


def canonical_rim(data: bytes) -> tuple[str, str] | None:
    """Canonical (strict, cross_backend) digests for RIM V1.0 archives."""
    members = _parse_rim(data)
    if members is None:
        return None
    return _hash_archive(b"kotor-rim-v1\x00", [], members)


def canonicalize_bytes(ext: str, data: bytes) -> dict[str, str] | None:
    """Compute {format, strict, cross_backend} canonical digests or None if unparsed."""
    ext = ext.lower()
    if ext not in STRUCTURED_EXTS:
        return None
    if ext == ".2da":
        h = canonical_2da(data)
        return {"format": "2da", "strict": h, "cross_backend": h} if h is not None else None
    if ext == ".tlk":
        h = canonical_tlk(data)
        return {"format": "tlk", "strict": h, "cross_backend": h} if h is not None else None
    if ext in GFF_EXTS:
        h = canonical_gff(data)
        return {"format": "gff", "strict": h, "cross_backend": h} if h is not None else None
    if ext in ERF_EXTS:
        pair = canonical_erf(data)
        return {"format": "erf", "strict": pair[0], "cross_backend": pair[1]} if pair else None
    if ext in RIM_EXTS:
        pair = canonical_rim(data)
        return {"format": "rim", "strict": pair[0], "cross_backend": pair[1]} if pair else None
    if ext == ".ncs":
        if not valid_ncs(data):
            return None
        raw_sha = hashlib.sha256(data).hexdigest()
        return {"format": "ncs", "strict": raw_sha, "cross_backend": NCS_VALID_DIGEST}
    return None


def _read_regular_verified(path: Path, expected_sha256: str) -> bytes:
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Expected regular nonsymlink file: {path}")
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != expected_sha256:
        raise ValueError(f"Object digest mismatch for {path.name}: {expected_sha256}")
    return payload


STRUCTURE_EXTS = frozenset({".2da"}) | ERF_EXTS | RIM_EXTS


def _default_process_workers() -> int:
    cpus = os.cpu_count() or 1
    return min(8, cpus) if cpus > 1 else 1


def _map_processes(fn, tasks: list, workers: int) -> list:
    if workers <= 1 or not tasks:
        return [fn(task) for task in tasks]
    try:
        pool = ProcessPoolExecutor(max_workers=min(workers, len(tasks)))
    except (PermissionError, OSError, NotImplementedError):
        return [fn(task) for task in tasks]
    chunksize = max(1, min(4, len(tasks) // (workers * 8)))
    try:
        with pool:
            return list(pool.map(fn, tasks, chunksize=chunksize))
    except (BrokenProcessPool, PermissionError, ConnectionError, EOFError, NotImplementedError):
        return [fn(task) for task in tasks]


def _canonicalize_path_task(task: tuple[str, str, str]) -> tuple[str, dict[str, str] | None]:
    ext, path_str, expected_sha256 = task
    payload = _read_regular_verified(Path(path_str), expected_sha256)
    return f"{ext}:{expected_sha256}", canonicalize_bytes(ext, payload)


def _collect_canonical_from_trees(
    trees: list[dict],
    load_payload=None,
    *,
    resolve_path=None,
    max_workers: int | None = None,
) -> dict[str, object]:
    needed: dict[tuple[str, str], str] = {}
    for tree in trees:
        for rel_path, entry in tree.get("entries", {}).items():
            if entry.get("kind") != "file":
                continue
            ext = Path(rel_path).suffix.lower()
            if ext in STRUCTURED_EXTS:
                needed.setdefault((ext, entry["sha256"]), rel_path)
    ordered = sorted(needed)
    workers = _default_process_workers() if max_workers is None else max_workers
    objects: dict[str, dict[str, str]] = {}
    if resolve_path is not None and len(ordered) >= 64 and workers > 1:
        tasks = [(ext, str(resolve_path(needed[(ext, digest)], digest)), digest) for ext, digest in ordered]
        for key, canon in _map_processes(_canonicalize_path_task, tasks, workers):
            if canon is not None:
                objects[key] = canon
        return {"schema": SCHEMA, "objects": objects}
    if load_payload is None:
        load_payload = lambda rel_path, digest: _read_regular_verified(resolve_path(rel_path, digest), digest)
    data_cache: dict[str, bytes] = {}
    for ext, digest in ordered:
        if digest not in data_cache:
            data_cache[digest] = load_payload(needed[(ext, digest)], digest)
        canon = canonicalize_bytes(ext, data_cache[digest])
        if canon is not None:
            objects[f"{ext}:{digest}"] = canon
    return {"schema": SCHEMA, "objects": objects}


def collect_canonical_digests(
    game_dir: Path, trees: list[dict], *, max_workers: int | None = None
) -> dict[str, object]:
    """Compute canonical digests for every structured KotOR object in the exported trees."""
    store_dir = state_dir_for_game(game_dir)
    return _collect_canonical_from_trees(
        trees,
        resolve_path=lambda _rel_path, digest: object_path(store_dir, digest),
        max_workers=max_workers,
    )


def collect_canonical_digests_from_game_dir(
    game_dir: Path, tree: dict, *, max_workers: int | None = None
) -> dict[str, object]:
    """Compute canonical digests directly from installed files in a final game directory."""
    return _collect_canonical_from_trees(
        [tree],
        resolve_path=lambda rel_path, _digest: game_dir / rel_path,
        max_workers=max_workers,
    )


def _archive_member_map(members: list[tuple[bytes, int, str, str]]) -> dict[str, list[str]]:
    encoded: dict[str, list[str]] = {}
    for resref, rtype, strict_m, cross_m in members:
        ext = RES_TYPE_EXT.get(rtype, f".{rtype}")
        base = f"{resref.decode('latin1')}{ext}"
        key = base
        if key in encoded:
            suffix = 1
            while f"{base}#{suffix}" in encoded:
                suffix += 1
            key = f"{base}#{suffix}"
        encoded[key] = [strict_m, cross_m]
    return encoded


def _describe_file_structure(ext: str, payload: bytes) -> dict[str, object] | None:
    if ext == ".2da":
        parsed = _parse_2da(payload)
        if parsed is None:
            return None
        cols, row_labels, cells = parsed
        col_count = len(cols)
        rows = []
        for idx, label in enumerate(row_labels):
            row_hasher = hashlib.sha256()
            for c in cells[idx * col_count:(idx + 1) * col_count] if col_count else ():
                _put_bytes(row_hasher, c)
            rows.append([label.decode("latin1"), row_hasher.hexdigest()])
        return {
            "format": "2da",
            "cols": [c.decode("latin1") for c in cols],
            "row_count": len(row_labels),
            "rows": rows,
        }
    if ext in ERF_EXTS:
        parsed = _parse_erf(payload)
        if parsed is None:
            return None
        loc_strings, members = parsed
        return {
            "format": "erf",
            "loc_strings": [
                [lid, hashlib.sha256(text).hexdigest()]
                for lid, text in _norm_loc_strings(loc_strings)
            ],
            "members": _archive_member_map(members),
        }
    if ext in RIM_EXTS:
        members = _parse_rim(payload)
        if members is None:
            return None
        return {
            "format": "rim",
            "loc_strings": [],
            "members": _archive_member_map(members),
        }
    return None


def _describe_structure_task(task: tuple[str, str, str, str, str]) -> tuple[str, dict[str, object] | None]:
    rel_path, ext, digest, game_dir_str, store_dir_str = task
    obj_path = object_path(Path(store_dir_str), digest)
    # Prefer the checkpoint object store when present (CLI checkpoints may point at
    # objects committed in checkpoints-v1), otherwise read the installed game file.
    if obj_path.exists() or obj_path.is_symlink():
        payload = _read_regular_verified(obj_path, digest)
    else:
        payload = _read_regular_verified(Path(game_dir_str) / rel_path, digest)
    return rel_path.lower(), _describe_file_structure(ext, payload)


def describe_final_structure(
    game_dir: Path, tree: dict, *, max_workers: int | None = None
) -> dict[str, object]:
    """Build compact structural metadata for ERF/MOD/RIM/2DA files in the final tree.

    Supports pinpoint diff diagnostics (naming exact inner resource names or 2DA rows)
    during cross-lane comparison without retaining full checkpoint stores on GUI lanes.
    Reads from game_dir if files are present there, or falls back to the local checkpoint
    object store if game_dir only has base files or objects live in checkpoints-v1."""
    store_dir = state_dir_for_game(game_dir)
    game_dir_str = str(game_dir)
    store_dir_str = str(store_dir)
    tasks: list[tuple[str, str, str, str, str]] = []
    for rel_path, entry in sorted(tree.get("entries", {}).items()):
        if entry.get("kind") != "file":
            continue
        ext = Path(rel_path).suffix.lower()
        if ext not in STRUCTURE_EXTS:
            continue
        tasks.append((rel_path, ext, entry["sha256"], game_dir_str, store_dir_str))
    workers = _default_process_workers() if max_workers is None else max_workers
    results = (
        _map_processes(_describe_structure_task, tasks, workers)
        if len(tasks) >= 32 and workers > 1
        else [_describe_structure_task(task) for task in tasks]
    )
    files: dict[str, dict[str, object]] = {}
    for low_path, info in results:
        if info is not None:
            files[low_path] = info
    return {"schema": STRUCTURE_SCHEMA, "files": files}


def diff_structure(left_info: dict | None, right_info: dict | None, *, cross_backend: bool = False) -> dict | None:
    """Summarize exact inner ERF/RIM member or 2DA row differences between two structures."""
    if not isinstance(left_info, dict) or not isinstance(right_info, dict):
        return None
    lfmt = left_info.get("format")
    if lfmt != right_info.get("format"):
        return None
    if lfmt in ("erf", "rim"):
        idx = 1 if cross_backend else 0
        l_mem = left_info.get("members", {})
        r_mem = right_info.get("members", {})
        added = sorted(k for k in r_mem if k not in l_mem)[:20]
        removed = sorted(k for k in l_mem if k not in r_mem)[:20]
        changed = sorted(
            k for k in (l_mem.keys() & r_mem.keys()) if l_mem[k][idx] != r_mem[k][idx]
        )[:20]
        return {
            "format": lfmt,
            "loc_strings_differ": left_info.get("loc_strings") != right_info.get("loc_strings"),
            "added_members": added,
            "removed_members": removed,
            "changed_members": changed,
        }
    if lfmt == "2da":
        l_rows = left_info.get("rows", [])
        r_rows = right_info.get("rows", [])
        diffs = []
        for idx in range(max(len(l_rows), len(r_rows))):
            lr = l_rows[idx] if idx < len(l_rows) else None
            rr = r_rows[idx] if idx < len(r_rows) else None
            if lr != rr:
                diffs.append({"row": idx, "left": lr, "right": rr})
                if len(diffs) >= 20:
                    break
        return {
            "format": "2da",
            "cols_differ": left_info.get("cols") != right_info.get("cols"),
            "left_row_count": left_info.get("row_count"),
            "right_row_count": right_info.get("row_count"),
            "differing_rows": diffs,
        }
    return None
