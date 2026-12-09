#!/usr/bin/env python3
"""Create the one BitTorrent v1 identity that belongs to a pinned archive version.

A pinned version is its archive bytes (SHA-256) plus its file name. This module
derives the info dictionary, info hash and magnet for that pair with the same
rules as ``src/p2p.rs::rebuild_single_info``: one file, 2 MiB pieces, bencode keys
``length``/``name``/``piece length``/``pieces`` and the final-piece behaviour of
the pinned librqbit 9.0.1 creator. The result is a pure function of
(bytes, name), so the same pinned version always yields the same info hash.

No network access, no torrent session and no external program is used.

Pin files (``fixtures/ci/{k1,k2}-p2p-identity.json``) sit beside the manual plans
because the plan parser rejects unknown keys. Shape::

    {"schema": 1, "piece_length": 2097152,
     "archives": {"{archives}/Name.zip": {"sha256": "<hex>", "bytes": 123,
                  "name": "Name.zip", "info_hash": "<40 hex>",
                  "magnet": "magnet:?xt=urn%3Abtih%3A<40 hex>&dn=Name.zip"}}}
"""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import urllib.parse

PIECE_LENGTH = 2 * 1024 * 1024
MAX_INFO = 256 * 1024
SCHEMA = 1
PREFIX = "{archives}/"
SHA256 = re.compile(r"[0-9a-f]{64}")
INFO_HASH = re.compile(r"[0-9a-f]{40}")
_REFUSED = set(':\0<>|"*?/\\')
_DEVICES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
_FORM_SAFE = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789*-._")


class IdentityError(ValueError):
    """The pair (bytes, name) cannot carry a ModSync torrent identity."""


def _reserved(name):
    stem = name.split(".")[0].rstrip(" ").upper()
    stem = "".join(chr(ord(char) - 32) if "a" <= char <= "z" else char for char in stem)
    if stem in _DEVICES:
        return True
    for prefix in ("COM", "LPT"):
        rest = stem[len(prefix):] if stem.startswith(prefix) else ""
        if len(rest) == 1 and rest in "0123456789¹²³":
            return True
    return False


def safe_name(name):
    """Mirror of ``p2p.rs::safe_file_name``: one literal, portable file name."""
    return (isinstance(name, str) and name not in ("", ".", "..")
            and len(name.encode("utf-8", "surrogatepass")) <= 255
            and not _REFUSED.intersection(name) and not name.endswith((" ", "."))
            and not _reserved(name))


def _encode(text):
    """``application/x-www-form-urlencoded`` exactly as the engine's URL library writes it."""
    return "".join(chr(byte) if byte in _FORM_SAFE else "+" if byte == 0x20 else "%%%02X" % byte
                   for byte in text.encode("utf-8"))


def magnet(info_hash, name):
    """The canonical magnet for a pinned version: the info hash and its name, nothing else."""
    if INFO_HASH.fullmatch(info_hash or "") is None or not safe_name(name):
        raise IdentityError("a magnet needs a lowercase 40-digit info hash and a safe name")
    return "magnet:?xt=" + _encode("urn:btih:" + info_hash) + "&dn=" + _encode(name)


def parse_magnet(uri):
    """Return (info_hash, name or None). Refuses conflicting or missing BTv1 hashes."""
    if not isinstance(uri, str) or not uri.startswith("magnet:?"):
        raise IdentityError("a magnet URI is required")
    info_hash, name = None, None
    for key, value in urllib.parse.parse_qsl(uri[len("magnet:?"):], keep_blank_values=True):
        if key == "xt" and value.startswith("urn:btih:"):
            found = value[len("urn:btih:"):].lower()
            if INFO_HASH.fullmatch(found) is None or info_hash not in (None, found):
                raise IdentityError("the magnet needs exactly one 40-digit hex BTv1 info hash")
            info_hash = found
        elif key == "dn" and value:
            name = value
    if info_hash is None:
        raise IdentityError("the magnet needs a BTv1 info hash")
    return info_hash, name


def create(path, name):
    """Hash ``path`` once and return its identity under ``name``.

    Returns ``{"sha256", "bytes", "name", "info_hash", "magnet"}``. Raises
    ``IdentityError`` when the engine would refuse to mint or rebuild this torrent.
    """
    if not safe_name(name):
        raise IdentityError("unsafe torrent name")
    encoded_name = name.encode("utf-8")
    content, piece = hashlib.sha256(), hashlib.sha1()
    pieces, length, remaining = bytearray(), 0, PIECE_LENGTH
    with open(path, "rb") as stream:
        while True:
            chunk = stream.read(min(remaining, 1 << 20))
            if not chunk:
                break
            content.update(chunk)
            piece.update(chunk)
            length += len(chunk)
            remaining -= len(chunk)
            if remaining == 0:
                pieces += piece.digest()
                piece, remaining = hashlib.sha1(), PIECE_LENGTH
                if len(pieces) > MAX_INFO:
                    raise IdentityError("torrent info exceeds the size limit")
    if length == 0:
        raise IdentityError("an empty file has no torrent identity")
    # The pinned creator closes with one more checksum whenever bytes were read,
    # so a file ending exactly on a piece boundary carries the SHA-1 of nothing.
    pieces += piece.digest()
    info = (b"d6:lengthi%de4:name%d:%s12:piece lengthi%de6:pieces%d:"
            % (length, len(encoded_name), encoded_name, PIECE_LENGTH, len(pieces))) + bytes(pieces) + b"e"
    if len(info) > MAX_INFO:
        raise IdentityError("torrent info exceeds the size limit")
    info_hash = hashlib.sha1(info).hexdigest()
    return {"sha256": content.hexdigest(), "bytes": length, "name": name,
            "info_hash": info_hash, "magnet": magnet(info_hash, name)}


def _aes256_ctr_stream(path, key, iv):
    """Stream ciphertext bytes for ``path`` using AES-256-CTR via OpenSSL or pure Python."""
    openssl_bin = shutil.which("openssl")
    if openssl_bin is not None:
        proc = subprocess.Popen(
            [openssl_bin, "enc", "-aes-256-ctr", "-K", key.hex(), "-iv", iv.hex(), "-nopad", "-in", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            while True:
                chunk = proc.stdout.read(1 << 20)
                if not chunk:
                    break
                yield chunk
            stderr_data = proc.stderr.read()
            if proc.wait() != 0:
                raise IdentityError("openssl aes-256-ctr failed: %s" % stderr_data.decode("utf-8", "replace"))
            return
        finally:
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()
    # Pure-Python AES-256-CTR fallback (for environments without openssl CLI).
    SBOX = (
        0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
        0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
        0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
        0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
        0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
        0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
        0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
        0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
        0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
        0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
        0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
        0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
        0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
        0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
        0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
        0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
    )
    RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36)
    def xtime(a): return ((a << 1) ^ 0x1b) & 0xff if a & 0x80 else (a << 1)
    w = [list(key[i:i+4]) for i in range(0, 32, 4)]
    for i in range(8, 60):
        t = list(w[i - 1])
        if i % 8 == 0:
            t = [SBOX[t[(j + 1) % 4]] for j in range(4)]
            t[0] ^= RCON[i // 8 - 1]
        elif i % 8 == 4:
            t = [SBOX[x] for x in t]
        w.append([w[i - 8][j] ^ t[j] for j in range(4)])
    def enc_block(block):
        s = list(block)
        for j in range(16):
            s[j] ^= w[j // 4][j % 4]
        for rnd in range(1, 15):
            s = [SBOX[x] for x in s]
            s[1], s[5], s[9], s[13] = s[5], s[9], s[13], s[1]
            s[2], s[6], s[10], s[14] = s[10], s[14], s[2], s[6]
            s[3], s[7], s[11], s[15] = s[15], s[3], s[7], s[11]
            if rnd < 14:
                for c in range(0, 16, 4):
                    a0, a1, a2, a3 = s[c], s[c+1], s[c+2], s[c+3]
                    u = a0 ^ a1 ^ a2 ^ a3
                    s[c] ^= u ^ xtime(a0 ^ a1)
                    s[c+1] ^= u ^ xtime(a1 ^ a2)
                    s[c+2] ^= u ^ xtime(a2 ^ a3)
                    s[c+3] ^= u ^ xtime(a3 ^ a0)
            rk = w[rnd*4:(rnd+1)*4]
            for j in range(16):
                s[j] ^= rk[j // 4][j % 4]
        return bytes(s)
    ctr = int.from_bytes(iv, "big")
    with open(path, "rb") as stream:
        while True:
            plain = stream.read(65536)
            if not plain:
                break
            out = bytearray(len(plain))
            for off in range(0, len(plain), 16):
                ks = enc_block(ctr.to_bytes(16, "big"))
                ctr = (ctr + 1) & ((1 << 128) - 1)
                n = min(16, len(plain) - off)
                for i in range(n):
                    out[off + i] = plain[off + i] ^ ks[i]
            yield bytes(out)


def opaque_name(plaintext_sha256):
    """Mirror of ``p2p.rs::opaque_torrent_name``: ``<32hex>.bin``."""
    if SHA256.fullmatch((plaintext_sha256 or "").strip().lower()) is None:
        raise IdentityError("SHA-256 must be 64 hex characters")
    raw = bytes.fromhex(plaintext_sha256.strip())
    return hashlib.sha256(b"modsync-p2p-opaque-name-v1:" + raw).hexdigest()[:32] + ".bin"


def derive_cipher(plaintext_sha256):
    """Mirror of ``p2p.rs::derive_p2p_cipher``: returns ``(key, iv)``."""
    if SHA256.fullmatch((plaintext_sha256 or "").strip().lower()) is None:
        raise IdentityError("SHA-256 must be 64 hex characters")
    raw = bytes.fromhex(plaintext_sha256.strip())
    key = hashlib.sha256(b"modsync-p2p-aes256ctr-key-v1:" + raw).digest()
    iv = hashlib.sha256(b"modsync-p2p-aes256ctr-iv-v1:" + raw).digest()[:16]
    return key, iv


def create_encrypted(path):
    """Derive the canonical encrypted BitTorrent v1 identity for ``path``."""
    path = Path(path)
    name = path.name
    if not safe_name(name):
        raise IdentityError("unsafe torrent name")
    sha = hashlib.sha256()
    length = 0
    with open(path, "rb") as stream:
        while True:
            chunk = stream.read(1 << 20)
            if not chunk:
                break
            sha.update(chunk)
            length += len(chunk)
    if length == 0:
        raise IdentityError("an empty file has no torrent identity")
    plaintext_sha256 = sha.hexdigest()
    key, iv = derive_cipher(plaintext_sha256)
    opaque = opaque_name(plaintext_sha256)
    encoded_opaque = opaque.encode("utf-8")

    pieces, remaining, piece = bytearray(), PIECE_LENGTH, hashlib.sha1()
    for cipher_chunk in _aes256_ctr_stream(path, key, iv):
        offset = 0
        while offset < len(cipher_chunk):
            take = min(remaining, len(cipher_chunk) - offset)
            piece.update(cipher_chunk[offset:offset + take])
            remaining -= take
            offset += take
            if remaining == 0:
                pieces += piece.digest()
                piece, remaining = hashlib.sha1(), PIECE_LENGTH
                if len(pieces) > MAX_INFO:
                    raise IdentityError("torrent info exceeds the size limit")
    pieces += piece.digest()
    info = (b"d6:lengthi%de4:name%d:%s12:piece lengthi%de6:pieces%d:"
            % (length, len(encoded_opaque), encoded_opaque, PIECE_LENGTH, len(pieces))) + bytes(pieces) + b"e"
    if len(info) > MAX_INFO:
        raise IdentityError("torrent info exceeds the size limit")
    info_hash = hashlib.sha1(info).hexdigest()
    return {
        "sha256": plaintext_sha256,
        "bytes": length,
        "name": name,
        "opaque_name": opaque,
        "info_hash": info_hash,
        "magnet": f"magnet:?xt=urn:btih:{info_hash}&dn={opaque}",
        "torrent_info": base64.b64encode(info).decode("ascii"),
        "encrypted": True,
    }


def canonical_url(raw):
    """Mirror of ``src/resource_index.rs::canonical_url``."""
    trimmed = raw.strip()
    if trimmed[:6].lower() == "nxm://":
        parts = urllib.parse.urlsplit("https://" + trimmed[6:])
        segs = [s for s in parts.path.split("/") if s]
        if parts.netloc and len(segs) >= 4 and segs[0].lower() == "mods" and segs[2].lower() == "files":
            if segs[1].isdigit() and segs[3].isdigit():
                return f"https://nexusmods.com/{parts.netloc.lower()}/mods/{int(segs[1])}?file_id={int(segs[3])}"
    try:
        parsed = urllib.parse.urlsplit(trimmed)
    except ValueError:
        return trimmed.rstrip("/")
    if not parsed.scheme or not parsed.netloc:
        return trimmed.rstrip("/")
    scheme = "https" if parsed.scheme.lower() == "http" else parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if host in ("www.deadlystream.com", "www.nexusmods.com", "www.moddb.com", "www.gamefront.com"):
        host = host[4:]
    netloc = f"[{host}]" if ":" in host else host
    if port is not None:
        if not ((scheme == "https" and port == 443) or (scheme == "http" and port == 80)):
            netloc = f"{netloc}:{port}"
    path = parsed.path or "/"
    query = parsed.query
    if host in ("mega.nz", "mega.co.nz") and parsed.fragment:
        frag_digest = hashlib.sha256(parsed.fragment.encode("utf-8")).hexdigest()[:16]
        if not path.strip("/"):
            path = f"/modsync-fragment/{frag_digest}"
        else:
            path = f"{path.rstrip('/')}/modsync-fragment/{frag_digest}"
        query = ""
    elif host == "nexusmods.com" or host.endswith(".nexusmods.com"):
        if len(path) > 1:
            path = path.rstrip("/")
        if query:
            pairs = [
                (k, v)
                for k, v in urllib.parse.parse_qsl(query, keep_blank_values=True)
                if not (k == "" and v == "") and k.lower() not in ("tab", "nmm")
            ]
            pairs.sort()
            query = urllib.parse.urlencode(pairs)
    elif host == "deadlystream.com" or host.endswith(".deadlystream.com"):
        if len(path) > 1:
            path = path.rstrip("/")
        if query:
            pairs = [
                (k, v)
                for k, v in urllib.parse.parse_qsl(query, keep_blank_values=True)
                if not (k == "" and v == "")
            ]
            pairs.sort()
            query = urllib.parse.urlencode(pairs)
    text = urllib.parse.urlunsplit((scheme, netloc, path, query, ""))
    if not query and text.endswith("/"):
        text = text[:-1]
    return text


def plan_archives(plan):
    """``{plan path: sha256}`` for every archive a manual plan pins."""
    archives = plan.get("archive_sha256")
    if not isinstance(archives, dict) or not archives:
        raise IdentityError("the plan pins no archives")
    for key, checksum in archives.items():
        if (not isinstance(key, str) or not key.startswith(PREFIX) or not isinstance(checksum, str)
                or SHA256.fullmatch(checksum) is None):
            raise IdentityError("the plan has a malformed archive pin")
    return archives


def validate_pins(document, archives):
    """Check a pin file against a plan's archives without any archive bytes.

    Every pinned entry must name a plan archive with the same SHA-256, carry a safe
    name equal to the plan's file name, and a magnet that states that name (``dn``)
    and that info hash and nothing else. One info hash never serves two contents.
    Returns the list of plan paths that are not pinned yet.
    """
    if (not isinstance(document, dict) or document.get("schema") != SCHEMA
            or document.get("piece_length") != PIECE_LENGTH or not isinstance(document.get("archives"), dict)
            or set(document) != {"schema", "piece_length", "archives"}):
        raise IdentityError("unsupported P2P identity pin file")
    owners = {}
    for key, entry in document["archives"].items():
        if key not in archives:
            raise IdentityError("P2P identity for an archive the plan does not pin: %s" % key)
        if not isinstance(entry, dict) or set(entry) != {"sha256", "bytes", "name", "info_hash", "magnet"}:
            raise IdentityError("malformed P2P identity: %s" % key)
        name, info_hash = entry["name"], entry["info_hash"]
        if entry["sha256"] != archives[key]:
            raise IdentityError("P2P identity is for other bytes than the plan pins: %s" % key)
        if name != key[len(PREFIX):] or not safe_name(name):
            raise IdentityError("P2P identity name must be the plan's safe file name: %s" % key)
        if (not isinstance(entry["bytes"], int) or isinstance(entry["bytes"], bool) or entry["bytes"] <= 0
                or not isinstance(info_hash, str) or INFO_HASH.fullmatch(info_hash) is None):
            raise IdentityError("malformed P2P identity: %s" % key)
        stated_hash, stated_name = parse_magnet(entry["magnet"])
        if stated_name is None:
            raise IdentityError("pinned magnet has no name (dn): %s" % key)
        if stated_hash != info_hash or stated_name != name or entry["magnet"] != magnet(info_hash, name):
            raise IdentityError("pinned magnet does not match its identity: %s" % key)
        if owners.setdefault(info_hash, entry["sha256"]) != entry["sha256"]:
            raise IdentityError("one info hash is pinned for two different contents: %s" % key)
    return sorted(set(archives) - set(document["archives"]))


def survey(archives, objects, pins):
    """Create the identity of every plan archive whose verified bytes are in ``objects``.

    ``objects`` is a content-addressed directory (``<sha256>`` regular files).
    Returns ``(entries, problems)``. A problem is a version whose identity cannot be
    created, or whose created identity differs from its pin.
    """
    entries, problems = {}, []
    pinned = pins.get("archives", {}) if pins else {}
    for key in sorted(archives):
        checksum, name = archives[key], key[len(PREFIX):]
        record = {"sha256": checksum, "name": name}
        source = Path(objects) / checksum
        if not safe_name(name):
            record["status"] = "unsafe-name"
            problems.append(key)
        elif source.is_symlink() or not source.is_file():
            record["status"] = "bytes-unavailable"
        else:
            try:
                identity = create(source, name)
            except IdentityError as error:
                record.update(status="not-creatable", reason=str(error))
                problems.append(key)
            except OSError as error:
                # Unreadable bytes are not evidence about the version; report, do not guess.
                record.update(status="bytes-unverified", reason=type(error).__name__)
            else:
                if identity["sha256"] != checksum:
                    record["status"] = "bytes-unverified"
                else:
                    record.update(identity)
                    if key not in pinned:
                        record["status"] = "created-unpinned"
                    elif pinned[key] == identity:
                        record["status"] = "created-matches-pin"
                    else:
                        record["status"] = "pin-mismatch"
                        problems.append(key)
        entries[key] = record
    return entries, problems


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _pin_document(entries):
    return {"schema": SCHEMA, "piece_length": PIECE_LENGTH,
            "archives": {key: {field: entries[key][field] for field in ("sha256", "bytes", "name", "info_hash", "magnet")}
                         for key in sorted(entries) if entries[key]["status"].startswith("created")}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("create", help="print the identity of one archive file")
    one.add_argument("archive", type=Path)
    one.add_argument("--name", help="torrent name; defaults to the file name")
    many = commands.add_parser("survey", help="create identities for a plan's pinned archives from a hash-object cache")
    many.add_argument("--plan", type=Path, required=True)
    many.add_argument("--pins", type=Path, required=True)
    many.add_argument("--objects", type=Path, required=True)
    many.add_argument("--receipt", type=Path, required=True)
    many.add_argument("--require-bytes", action="store_true",
                      help="also fail when any pinned archive has no verified bytes in the cache")
    many.add_argument("--write-pins", action="store_true",
                      help="record newly created identities in the pin file; an existing pin is never replaced")
    args = parser.parse_args(argv)
    if args.command == "create":
        try:
            print(json.dumps(create(args.archive, args.name or args.archive.name), sort_keys=True))
        except (IdentityError, OSError) as error:
            print("torrent_identity: %s" % error, file=sys.stderr)
            return 1
        return 0
    try:
        archives = plan_archives(_load(args.plan))
        pins = _load(args.pins)
        validate_pins(pins, archives)
    except (IdentityError, OSError, ValueError) as error:
        print("torrent_identity: unusable plan or pin file: %s" % error, file=sys.stderr)
        return 1
    entries, problems = survey(archives, args.objects, pins)
    counts = {}
    for record in entries.values():
        counts[record["status"]] = counts.get(record["status"], 0) + 1
    missing = [key for key, record in entries.items() if record["status"] in ("bytes-unavailable", "bytes-unverified")]
    failed = bool(problems) or (args.require_bytes and bool(missing))
    receipt = {"schema": SCHEMA, "proof": "p2p-identity-creation", "piece_length": PIECE_LENGTH,
               "status": "failed" if failed else "passed", "plan": args.plan.name, "pinned_archives": len(archives),
               "counts": dict(sorted(counts.items())), "problems": problems, "archives": entries}
    try:
        args.receipt.parent.mkdir(parents=True, exist_ok=True)
        args.receipt.write_text(json.dumps(receipt, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        if args.write_pins and not problems:
            merged = dict(_pin_document(entries)["archives"])
            merged.update(pins["archives"])
            document = {"schema": SCHEMA, "piece_length": PIECE_LENGTH,
                        "archives": {key: merged[key] for key in sorted(merged)}}
            validate_pins(document, archives)
            args.pins.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")
    except OSError as error:
        print("torrent_identity: cannot write the receipt or pin file: %s" % type(error).__name__, file=sys.stderr)
        return 1
    except IdentityError as error:
        # The merged pins failed their own rules: nothing was written to the pin file.
        print("torrent_identity: new pins refused: %s" % error, file=sys.stderr)
        return 1
    print(json.dumps({"status": receipt["status"], "plan": receipt["plan"], "pinned_archives": len(archives),
                      "counts": receipt["counts"], "problems": problems}, sort_keys=True))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
