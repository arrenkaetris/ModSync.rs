"""First P2P test: a pinned archive version has exactly one creatable BitTorrent identity.

The golden vectors are the info hashes the production CLI rebuilds for these exact
bytes and names (``modsync torrent-seed --authored-magnet``, which reports its own
``rebuilt`` hash). They are recreated here without the CLI. The second P2P test,
``p2p_loopback.py``, compares this module with what the pinned torrent creator mints
in the binary it transfers with.
"""
import base64
import gzip
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import selectors
import shutil
import ssl
import struct
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
import zlib
from contextlib import redirect_stdout

import torrent_identity as identity

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
FIXTURES = HERE.parents[1] / "fixtures" / "ci"
PIN_FIXTURES = HERE / "fixtures"
MIB = 1024 * 1024


def stored_zip(total, member=b"payload.bin"):
    """A deterministic one-member stored ZIP that is exactly ``total`` bytes long."""
    size = total - (30 + len(member)) - (46 + len(member)) - 22
    assert size > 0
    payload = hashlib.shake_256(b"modsync-p2p-identity-%d" % total).digest(size)
    crc = zlib.crc32(payload)
    local = struct.pack("<4sHHHHHIIIHH", b"PK\x03\x04", 20, 0, 0, 0, 0x21, crc, size, size, len(member), 0) + member
    central = struct.pack("<4sHHHHHHIIIHHHHHII", b"PK\x01\x02", 20, 20, 0, 0, 0, 0x21, crc, size, size,
                          len(member), 0, 0, 0, 0, 0, 0) + member
    end = struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, 1, 1, len(central), len(local) + size, 0)
    return local + payload + central + end


# (torrent name, archive bytes, archive SHA-256, info hash rebuilt by the production CLI)
VECTORS = (
    ("small.zip", 4096,
     "500dcd5130be2f28c1736d5ee3dc8134cd0a0027366fbf28135999f3437b9a13", "a34d54cfb632bbbccb775347f33abd20deccdc0b"),
    ("Exactly One Piece.zip", 2 * MIB,
     "1b205ff0f6a821840f787ff9a2e5849ed81cead03866628402f50be5aa55c78c", "5e0f030badd37537996d8361edf79843c1d7db32"),
    ("one-piece-plus-one.zip", 2 * MIB + 1,
     "7f880c764694ec564e6905c7c179ef112d3f9936fea79c2b64876efd5bd9c5bb", "f5a7cf1d6a091b383e1b84d10528bdf2a3bf0603"),
    ("exactly_two_pieces.zip", 4 * MIB,
     "5ede203784d9d4a48c16db385de36636db7caa7e91f46f062c48cd00117703c8", "969b7441a518bab160b54b2314199b88413d927e"),
    ("Odd [v1.2] ~ café + more.zip", 5 * MIB + 7,
     "aa95b4296414b8f29d65e6139d4f38af2a865680617b6f58ce70c6f6031f6b86", "df7190fc13c0e3fe9d6b5a89853a4802692504f6"),
)


class Creation(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.addCleanup(self.directory.cleanup)

    def write(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_recreates_the_identities_the_production_cli_rebuilds(self):
        for name, total, sha256, info_hash in VECTORS:
            with self.subTest(name=name):
                created = identity.create(self.write("bytes", stored_zip(total)), name)
                self.assertEqual((created["bytes"], created["sha256"], created["info_hash"], created["name"]),
                                 (total, sha256, info_hash, name))
                self.assertEqual(identity.parse_magnet(created["magnet"]), (info_hash, name))

    def test_same_pinned_version_always_yields_the_same_info_hash(self):
        data = stored_zip(3 * MIB + 5)
        first = identity.create(self.write("a", data), "Mod 1.0.zip")
        second = identity.create(self.write("b", data), "Mod 1.0.zip")
        self.assertEqual(first, second)
        # The name is part of the identity: the same bytes under another name are another torrent.
        renamed = identity.create(self.write("c", data), "Mod 1.1.zip")
        self.assertEqual(renamed["sha256"], first["sha256"])
        self.assertNotEqual(renamed["info_hash"], first["info_hash"])
        changed = identity.create(self.write("d", data[:-1] + bytes([data[-1] ^ 1])), "Mod 1.0.zip")
        self.assertNotEqual((changed["sha256"], changed["info_hash"]), (first["sha256"], first["info_hash"]))

    def test_piece_layout_follows_the_pinned_creator(self):
        def info(total):
            created = identity.create(self.write("bytes", b"\x5a" * total), "n")
            return created["info_hash"]
        def expected(total, pieces):
            body = b"d6:lengthi%de4:name1:n12:piece lengthi2097152e6:pieces%d:" % (total, len(pieces)) + pieces + b"e"
            return hashlib.sha1(body).hexdigest()
        full, empty = hashlib.sha1(b"\x5a" * (2 * MIB)).digest(), hashlib.sha1(b"").digest()
        self.assertEqual(info(1), expected(1, hashlib.sha1(b"\x5a").digest()))
        # A file ending on a piece boundary carries one extra checksum of no bytes.
        self.assertEqual(info(2 * MIB), expected(2 * MIB, full + empty))
        self.assertEqual(info(2 * MIB + 1), expected(2 * MIB + 1, full + hashlib.sha1(b"\x5a").digest()))

    def test_refuses_what_the_engine_refuses(self):
        path = self.write("bytes", b"x")
        for name in ("", ".", "..", "a/b.zip", "a\\b.zip", "c:evil.zip", "trailing.", "trailing ", "what?.zip",
                     "star*.zip", "CON.zip", "com1", "LPT².7z", "n" * 256, 'quote".zip', "pipe|.zip"):
            with self.subTest(name=name):
                self.assertFalse(identity.safe_name(name))
                with self.assertRaises(identity.IdentityError):
                    identity.create(path, name)
        for name in ("COM10.zip", "com1x.zip", "Mod [v2] (final).7z", "café.rar", "n" * 255):
            self.assertTrue(identity.safe_name(name), name)
        with self.assertRaises(identity.IdentityError):
            identity.create(self.write("empty", b""), "empty.zip")

    def test_magnet_has_one_canonical_text(self):
        info_hash = "0123456789abcdef0123456789abcdef01234567"
        self.assertEqual(identity.magnet(info_hash, "A b~[1]+é_-.zip"),
                         "magnet:?xt=urn%3Abtih%3A" + info_hash + "&dn=A+b%7E%5B1%5D%2B%C3%A9_-.zip")
        with self.assertRaises(identity.IdentityError):
            identity.magnet(info_hash.upper(), "a.zip")
        self.assertEqual(identity.parse_magnet("magnet:?xt=urn:btih:" + info_hash.upper()), (info_hash, None))
        for bad in ("http://x", "magnet:?dn=a", "magnet:?xt=urn:btih:abc",
                    "magnet:?xt=urn:btih:%s&xt=urn:btih:%s" % (info_hash, "f" * 40)):
            with self.assertRaises(identity.IdentityError):
                identity.parse_magnet(bad)


class Pins(unittest.TestCase):
    def entry(self, name, data):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "bytes"
            path.write_bytes(data)
            return identity.create(path, name)

    def document(self, **archives):
        return {"schema": 1, "piece_length": identity.PIECE_LENGTH, "archives": archives}

    def test_pin_rules(self):
        one, two = self.entry("One.zip", b"one"), self.entry("Two.zip", b"two")
        archives = {"{archives}/One.zip": one["sha256"], "{archives}/Two.zip": two["sha256"]}
        self.assertEqual(identity.validate_pins(self.document(), archives), sorted(archives))
        good = {"{archives}/One.zip": one}
        self.assertEqual(identity.validate_pins(self.document(**good), archives), ["{archives}/Two.zip"])
        nameless = dict(one, magnet="magnet:?xt=urn%3Abtih%3A" + one["info_hash"])
        with self.assertRaisesRegex(identity.IdentityError, r"no name \(dn\)"):
            identity.validate_pins(self.document(**{"{archives}/One.zip": nameless}), archives)
        tracker = dict(one, magnet=one["magnet"] + "&tr=http%3A%2F%2F192.0.2.1%2Fannounce")
        other_name = dict(one, name="Other.zip", magnet=identity.magnet(one["info_hash"], "Other.zip"))
        other_bytes = dict(one, sha256=two["sha256"])
        other_hash = dict(one, info_hash=two["info_hash"])
        shared = {"{archives}/One.zip": one, "{archives}/Two.zip": dict(two, info_hash=one["info_hash"],
                  magnet=identity.magnet(one["info_hash"], "Two.zip"))}
        for label, broken in (("tracker", {"{archives}/One.zip": tracker}), ("name", {"{archives}/One.zip": other_name}),
                              ("bytes", {"{archives}/One.zip": other_bytes}), ("hash", {"{archives}/One.zip": other_hash}),
                              ("unknown", {"{archives}/Three.zip": one}), ("shared", shared),
                              ("extra", {"{archives}/One.zip": dict(one, peers=[])}),
                              ("size", {"{archives}/One.zip": dict(one, bytes=0)})):
            with self.subTest(label=label), self.assertRaises(identity.IdentityError):
                identity.validate_pins(self.document(**broken), archives)
        for broken in ({"schema": 2, "piece_length": identity.PIECE_LENGTH, "archives": {}},
                       {"schema": 1, "piece_length": 262144, "archives": {}}, {"schema": 1, "archives": {}}, []):
            with self.assertRaises(identity.IdentityError):
                identity.validate_pins(broken, archives)

    def test_committed_pins_agree_with_the_manual_plans(self):
        for game in ("k1", "k2"):
            with self.subTest(game=game):
                plan = json.loads((FIXTURES / ("%s-manual-plan.json" % game)).read_text(encoding="utf-8"))
                archives = identity.plan_archives(plan)
                pins = json.loads((PIN_FIXTURES / ("%s-p2p-identity.json" % game)).read_text(encoding="utf-8"))
                identity.validate_pins(pins, archives)
                # Every pinned version must be nameable as a torrent before any bytes are seen.
                self.assertEqual([key for key in archives if not identity.safe_name(key[len(identity.PREFIX):])], [])


class Survey(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.addCleanup(self.directory.cleanup)
        self.objects = self.root / "objects"
        self.objects.mkdir()
        self.archives = {}
        for name, data in (("Present.zip", b"present"), ("Second.7z", b"second"), ("Absent.rar", b"absent")):
            checksum = hashlib.sha256(data).hexdigest()
            self.archives["{archives}/" + name] = checksum
            if name != "Absent.rar":
                (self.objects / checksum).write_bytes(data)
        self.plan = self.root / "plan.json"
        self.plan.write_text(json.dumps({"archive_sha256": self.archives}))
        self.pins = self.root / "pins.json"
        self.pins.write_text(json.dumps({"schema": 1, "piece_length": identity.PIECE_LENGTH, "archives": {}}))
        self.receipt = self.root / "out" / "receipt.json"

    def run_survey(self, *extra):
        with redirect_stdout(io.StringIO()):
            code = identity.main(["survey", "--plan", str(self.plan), "--pins", str(self.pins),
                                  "--objects", str(self.objects), "--receipt", str(self.receipt), *extra])
        return code, json.loads(self.receipt.read_text())

    def test_creates_every_available_version_and_pins_it_once(self):
        code, receipt = self.run_survey()
        self.assertEqual((code, receipt["status"]), (0, "passed"))
        self.assertEqual(receipt["counts"], {"bytes-unavailable": 1, "created-unpinned": 2})
        self.assertEqual(json.loads(self.pins.read_text())["archives"], {})
        code, receipt = self.run_survey("--require-bytes")
        self.assertEqual((code, receipt["status"]), (1, "failed"))
        code, _ = self.run_survey("--write-pins")
        self.assertEqual(code, 0)
        pinned = json.loads(self.pins.read_text())["archives"]
        self.assertEqual(sorted(pinned), ["{archives}/Present.zip", "{archives}/Second.7z"])
        code, receipt = self.run_survey("--write-pins")
        self.assertEqual(receipt["counts"], {"bytes-unavailable": 1, "created-matches-pin": 2})
        self.assertEqual(json.loads(self.pins.read_text())["archives"], pinned)

    def test_a_pin_that_differs_from_the_bytes_fails_and_is_never_replaced(self):
        self.run_survey("--write-pins")
        document = json.loads(self.pins.read_text())
        entry = document["archives"]["{archives}/Present.zip"]
        entry["info_hash"] = "0" * 40
        entry["magnet"] = identity.magnet("0" * 40, "Present.zip")
        self.pins.write_text(json.dumps(document))
        code, receipt = self.run_survey("--write-pins")
        self.assertEqual((code, receipt["problems"]), (1, ["{archives}/Present.zip"]))
        self.assertEqual(receipt["archives"]["{archives}/Present.zip"]["status"], "pin-mismatch")
        self.assertEqual(json.loads(self.pins.read_text()), document)

    def test_wrong_object_bytes_are_never_given_an_identity(self):
        (self.objects / self.archives["{archives}/Present.zip"]).write_bytes(b"tampered")
        code, receipt = self.run_survey()
        record = receipt["archives"]["{archives}/Present.zip"]
        self.assertEqual((code, record["status"]), (0, "bytes-unverified"))
        self.assertNotIn("info_hash", record)

    def test_io_failures_are_reported_instead_of_raised(self):
        from contextlib import redirect_stderr
        from unittest import mock
        with mock.patch.object(identity, "create", side_effect=PermissionError("denied")):
            code, receipt = self.run_survey()
        record = receipt["archives"]["{archives}/Present.zip"]
        self.assertEqual((code, record["status"], record["reason"]), (0, "bytes-unverified", "PermissionError"))
        arguments = ["survey", "--objects", str(self.objects), "--receipt", str(self.receipt)]
        self.pins.write_text("{not json")
        with redirect_stderr(io.StringIO()) as errors:
            self.assertEqual(identity.main([*arguments, "--plan", str(self.plan), "--pins", str(self.pins)]), 1)
            self.assertEqual(identity.main([*arguments, "--plan", str(self.root / "absent"), "--pins", str(self.pins)]), 1)
        self.assertEqual(errors.getvalue().count("unusable plan or pin file"), 2)

    def test_refused_new_pins_are_reported_and_leave_the_pin_file_alone(self):
        from contextlib import redirect_stderr
        from unittest import mock
        before = self.pins.read_text()
        real = identity.validate_pins
        calls = []

        def refuse_second(document, archives):
            calls.append(document)
            if len(calls) == 2:
                raise identity.IdentityError("one info hash is pinned for two different contents")
            return real(document, archives)

        with mock.patch.object(identity, "validate_pins", side_effect=refuse_second), \
                redirect_stderr(io.StringIO()) as errors:
            code, _ = self.run_survey("--write-pins")
        self.assertEqual((code, self.pins.read_text()), (1, before))
        self.assertIn("new pins refused", errors.getvalue())


def _find_modsync_binary():
    env_bin = os.environ.get("MODSYNC_BIN")
    if env_bin and Path(env_bin).is_file():
        return Path(env_bin)
    candidates = []
    target_dir = os.environ.get("CARGO_TARGET_DIR")
    if target_dir:
        candidates.extend([
            Path(target_dir) / "debug" / "modsync",
            Path(target_dir) / "release" / "modsync",
        ])
    candidates.extend([
        Path("/run/media/brunner56/NVMe1TB/modsync-p2p-target/debug/modsync"),
        Path("/run/media/brunner56/NVMe1TB/modsync-p2p-target/release/modsync"),
        ROOT / "target" / "debug" / "modsync",
        ROOT / "target" / "release" / "modsync",
    ])
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _openssl_aes128(mode, key, iv, data):
    openssl_bin = shutil.which("openssl")
    assert openssl_bin is not None, "openssl binary required for MEGA fixture encryption"
    proc = subprocess.run(
        [openssl_bin, "enc", f"-aes-128-{mode}", "-K", key.hex(), "-iv", iv.hex(), "-nopad"],
        input=data,
        capture_output=True,
        check=True,
    )
    return proc.stdout


def _mega_encrypt_payload(plaintext, filename, key_seed):
    """Encrypt ``plaintext`` using MEGA's AES-128-CTR + condensed MAC + CBC attributes."""
    aes_key = hashlib.sha256(b"mega-key:" + key_seed).digest()[:16]
    iv = hashlib.sha256(b"mega-iv:" + key_seed).digest()[:8]
    padded_len = ((len(plaintext) + 15) // 16) * 16
    padded_plain = plaintext + b"\x00" * (padded_len - len(plaintext))
    # Single chunk (< 131072 bytes) condensed MAC matching mega 0.8.0 fingerprint.rs.
    cur_mac = _openssl_aes128("cbc", aes_key, iv + iv, padded_plain)[-16:]
    final_mac = _openssl_aes128("cbc", aes_key, b"\x00" * 16, cur_mac)[-16:]
    meta_mac = bytes(
        [final_mac[i] ^ final_mac[i + 4] for i in range(4)]
        + [final_mac[i + 8] ^ final_mac[i + 12] for i in range(4)]
    )
    k_first = bytes(a ^ b for a, b in zip(aes_key, iv + meta_mac))
    full_key_32 = k_first + iv + meta_mac
    b64_key = base64.urlsafe_b64encode(full_key_32).decode("ascii").rstrip("=")

    ciphertext = _openssl_aes128("ctr", aes_key, iv + b"\x00" * 8, plaintext)
    attr_raw = b"MEGA" + json.dumps({"n": filename}, separators=(",", ":")).encode("utf-8")
    attr_pad = ((len(attr_raw) + 15) // 16) * 16
    attr_enc = _openssl_aes128("cbc", aes_key, b"\x00" * 16, attr_raw + b"\x00" * (attr_pad - len(attr_raw)))
    at_b64 = base64.urlsafe_b64encode(attr_enc).decode("ascii").rstrip("=")
    return b64_key, at_b64, ciphertext


def _make_loopback_ca(temp_dir):
    openssl_bin = shutil.which("openssl")
    assert openssl_bin is not None, "openssl binary required for loopback TLS fixtures"
    ca_key = temp_dir / "ca.key"
    ca_pem = temp_dir / "ca.pem"
    srv_key = temp_dir / "srv.key"
    srv_csr = temp_dir / "srv.csr"
    srv_pem = temp_dir / "srv.pem"
    ext_cfg = temp_dir / "ext.cnf"
    ext_cfg.write_text(
        "[req]\ndistinguished_name=dn\n[dn]\n[v3_ca]\nbasicConstraints=critical,CA:TRUE\n"
        "keyUsage=critical,keyCertSign,cRLSign\n"
        "[v3_leaf]\nbasicConstraints=CA:FALSE\nsubjectAltName=IP:127.0.0.1,DNS:localhost\n",
        encoding="utf-8",
    )
    subprocess.run(
        [openssl_bin, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-keyout", str(ca_key), "-out", str(ca_pem), "-subj", "/CN=ModSyncLoopbackCA",
         "-config", str(ext_cfg), "-extensions", "v3_ca"],
        check=True, capture_output=True,
    )
    subprocess.run(
        [openssl_bin, "req", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(srv_key), "-out", str(srv_csr), "-subj", "/CN=127.0.0.1"],
        check=True, capture_output=True,
    )
    subprocess.run(
        [openssl_bin, "x509", "-req", "-in", str(srv_csr), "-CA", str(ca_pem),
         "-CAkey", str(ca_key), "-CAcreateserial", "-out", str(srv_pem), "-days", "2",
         "-extfile", str(ext_cfg), "-extensions", "v3_leaf"],
        check=True, capture_output=True,
    )
    return ca_pem, srv_pem, srv_key


class CatalogParity(unittest.TestCase):
    def test_embedded_catalog_parity_all_379_entries(self):
        catalog_gz = ROOT / "src" / "resource_index.gz"
        self.assertTrue(catalog_gz.is_file(), f"Missing {catalog_gz}")
        with gzip.open(catalog_gz, "rt", encoding="utf-8") as handle:
            catalog = json.load(handle)
        entries = catalog["entries"]
        self.assertEqual(len(entries), 379)
        for idx, entry in enumerate(entries):
            with self.subTest(index=idx, name=entry["name"]):
                self.assertTrue(entry["encrypted"])
                raw_info = base64.b64decode(entry["torrent_info"])
                self.assertEqual(hashlib.sha1(raw_info).hexdigest(), entry["info_hash"])
                opaque = identity.opaque_name(entry["sha256"])
                prefix = (
                    f"d6:lengthi{entry['bytes']}e4:name{len(opaque)}:{opaque}"
                    f"12:piece lengthi{identity.PIECE_LENGTH}e6:pieces"
                ).encode("utf-8")
                self.assertTrue(raw_info.startswith(prefix))
                self.assertTrue(raw_info.endswith(b"e"))

    def test_canonical_url_normalization_and_distinction(self):
        self.assertEqual(
            identity.canonical_url("http://www.deadlystream.com/files/file/2242-slug/"),
            "https://deadlystream.com/files/file/2242-slug",
        )
        self.assertNotEqual(
            identity.canonical_url("https://deadlystream.com/files/file/2242-slug/?do=download&r=12345"),
            identity.canonical_url("https://deadlystream.com/files/file/2242-slug/?do=download&r=67890"),
        )
        self.assertEqual(
            identity.canonical_url("https://deadlystream.com/files/file/2242-slug/?r=12345&do=download"),
            identity.canonical_url("https://deadlystream.com/files/file/2242-slug/?do=download&r=12345"),
        )
        nexus_a = identity.canonical_url("https://www.nexusmods.com/kotor/mods/4242?tab=files&file_id=101")
        nexus_b = identity.canonical_url("https://nexusmods.com/kotor/mods/4242/?file_id=101&tab=description")
        nexus_c = identity.canonical_url("nxm://kotor/mods/4242/files/101?key=secret&expires=999")
        self.assertEqual(nexus_a, "https://nexusmods.com/kotor/mods/4242?file_id=101")
        self.assertEqual(nexus_a, nexus_b)
        self.assertEqual(nexus_a, nexus_c)
        self.assertNotEqual(
            nexus_a,
            identity.canonical_url("https://nexusmods.com/kotor/mods/4242?file_id=102"),
        )
        self.assertNotEqual(
            identity.canonical_url("https://mega.nz/file/TestNode#KeyA"),
            identity.canonical_url("https://mega.nz/file/TestNode#KeyB"),
        )
        self.assertNotEqual(
            identity.canonical_url("https://mega.nz/#!NodeId!Key1"),
            identity.canonical_url("https://mega.nz/#!NodeId!Key2"),
        )
        self.assertEqual(
            identity.canonical_url("https://www.moddb.com/mods/example/"),
            "https://moddb.com/mods/example",
        )
        self.assertEqual(
            identity.canonical_url("https://www.gamefront.com/games/kotor/file/example/"),
            "https://gamefront.com/games/kotor/file/example",
        )


class CliLinkIdentityAndLoopback(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = _find_modsync_binary()
        if cls.binary is None:
            raise unittest.SkipTest("modsync binary not built; skipping live CLI P2P verification")

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.addCleanup(self.directory.cleanup)

    def run_cli(self, *args, timeout=60):
        return subprocess.run(
            [str(self.binary), *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )

    def _read_seeder_startup(self, proc, label, timeout=30.0):
        selector = selectors.DefaultSelector()
        selector.register(proc.stdout, selectors.EVENT_READ)
        try:
            events = selector.select(timeout=timeout)
        finally:
            selector.close()
        line = proc.stdout.readline() if events else ""
        if not line.strip():
            proc.kill()
            _, stderr_out = proc.communicate(timeout=5)
            self.fail(f"{label} failed to emit SeedInfo within {timeout}s (rc={proc.returncode}): {stderr_out}")
        return json.loads(line)

    def _stop_seeder(self, proc):
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                pipe.close()

    def test_help_has_no_p2p_or_torrent_jargon(self):
        res = self.run_cli("--help")
        combined = (res.stdout + "\n" + res.stderr).lower()
        for word in ("torrent", "p2p", "bittorrent", "magnet", "kolto"):
            self.assertNotIn(word, combined)

    def test_python_and_rust_encrypted_derivation_parity_and_idempotency(self):
        for label, size in (("small.zip", 4096), ("exact-2m.zip", 2 * MIB), ("plus-one.zip", 2 * MIB + 1)):
            with self.subTest(label=label, size=size):
                data = stored_zip(size)
                path_a = self.root / f"dir_a_{label}" / "Mod_v1.zip"
                path_b = self.root / f"dir_b_{label}" / "Mod-v1-copy.zip"
                path_a.parent.mkdir(parents=True, exist_ok=True)
                path_b.parent.mkdir(parents=True, exist_ok=True)
                path_a.write_bytes(data)
                path_b.write_bytes(data)

                py_entry = identity.create_encrypted(path_a)
                res_a = json.loads(self.run_cli("torrent-derive", "--archive", str(path_a)).stdout)
                res_b = json.loads(self.run_cli("torrent-derive", "--archive", str(path_b)).stdout)

                self.assertEqual(res_a["sha256"], py_entry["sha256"])
                self.assertEqual(res_a["bytes"], py_entry["bytes"])
                self.assertEqual(res_a["info_hash"], py_entry["info_hash"])
                self.assertEqual(res_a["magnet"], py_entry["magnet"])
                self.assertEqual(res_a["torrent_info"], py_entry["torrent_info"])
                self.assertTrue(res_a["encrypted"])
                # Filename independence & idempotency.
                self.assertEqual(res_a["info_hash"], res_b["info_hash"])
                self.assertEqual(res_a["magnet"], res_b["magnet"])
                self.assertEqual(res_a["torrent_info"], res_b["torrent_info"])

    def test_provider_link_derivation_idempotency_and_version_separation(self):
        ca_pem, srv_pem, srv_key = _make_loopback_ca(self.root)
        v1_bytes = stored_zip(4096, member=b"v1_payload.bin")
        v2_bytes = stored_zip(4096 + 128, member=b"v2_payload.bin")

        state = {
            "version": 1,
            "ds_payload": v1_bytes,
            "ds_release": "1001",
            "nexus_payload": v1_bytes,
            "direct_payload": v1_bytes,
            "mega_nodes": {},
        }
        mega_key_v1, mega_at_v1, mega_ct_v1 = _mega_encrypt_payload(v1_bytes, "mega_mod.zip", b"v1-seed")
        mega_key_v2, mega_at_v2, mega_ct_v2 = _mega_encrypt_payload(v2_bytes, "mega_mod.zip", b"v2-seed")
        state["mega_nodes"]["TestNdV1"] = {"at": mega_at_v1, "ct": mega_ct_v1, "size": len(v1_bytes)}
        state["mega_nodes"]["TestNdV2"] = {"at": mega_at_v2, "ct": mega_ct_v2, "size": len(v2_bytes)}
        state["mega_active"] = "TestNdV1"

        https_port_holder = {}

        class FixtureHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def send_bytes(self, status, body, content_type, headers=None):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                if headers:
                    for k, v in headers.items():
                        self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_HEAD(self):
                self.do_GET()

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                # DeadlyStream page / selection / download
                if parsed.path.startswith("/files/file/"):
                    if qs.get("do") == ["download"] and "r" in qs:
                        payload = state["ds_payload"]
                        self.send_bytes(
                            200,
                            payload,
                            "application/zip",
                            {"Content-Disposition": 'attachment; filename="ds_mod.zip"'},
                        )
                        return
                    if qs.get("do") == ["download"] and qs.get("csrfKey") == ["ds_csrf_1"]:
                        rel = state["ds_release"]
                        html = (
                            '<html><body><h1>Download your files</h1>'
                            f'<a href="/files/file/4242-test-mod/?do=download&r={rel}" '
                            'data-action="download">Download</a></body></html>'
                        ).encode("utf-8")
                        self.send_bytes(200, html, "text/html; charset=utf-8")
                        return
                    html = (
                        '<html><body><input type="hidden" name="csrfKey" value="ds_csrf_1">'
                        '<a href="/files/file/4242-test-mod/?do=download&csrfKey=ds_csrf_1">Download</a>'
                        "</body></html>"
                    ).encode("utf-8")
                    self.send_bytes(200, html, "text/html; charset=utf-8")
                    return
                # Nexus API mock (HTTP loopback)
                if parsed.path == "/v1/users/validate.json":
                    self.send_bytes(200, json.dumps({"is_premium": True}).encode(), "application/json")
                    return
                if parsed.path == "/v1/games/kotor/mods/4242/files.json":
                    body = {"files": [{"file_id": 101, "file_name": "nexus_mod.zip", "category_name": "MAIN"}]}
                    self.send_bytes(200, json.dumps(body).encode(), "application/json")
                    return
                if parsed.path == "/v1/games/kotor/mods/4242/files/101.json":
                    body = {"file_id": 101, "file_name": "nexus_mod.zip", "category_name": "MAIN"}
                    self.send_bytes(200, json.dumps(body).encode(), "application/json")
                    return
                if parsed.path == "/v1/games/kotor/mods/4242/files/101/download_link.json":
                    port = https_port_holder["port"]
                    body = [{"URI": f"https://127.0.0.1:{port}/cdn/nexus_mod.zip", "name": "Loopback"}]
                    self.send_bytes(200, json.dumps(body).encode(), "application/json")
                    return
                if parsed.path == "/cdn/nexus_mod.zip":
                    self.send_bytes(200, state["nexus_payload"], "application/zip")
                    return
                if parsed.path == "/downloads/direct_mod.zip":
                    self.send_bytes(200, state["direct_payload"], "application/zip")
                    return
                if parsed.path.startswith("/mega-storage/"):
                    node = state["mega_nodes"][state["mega_active"]]
                    self.send_bytes(200, node["ct"], "application/octet-stream")
                    return
                self.send_bytes(404, b"not found", "text/plain")

            def do_POST(self):
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/cs":
                    length = int(self.headers.get("Content-Length", "0"))
                    req_json = json.loads(self.rfile.read(length).decode("utf-8"))
                    handle = req_json[0]["p"]
                    node = state["mega_nodes"][handle]
                    state["mega_active"] = handle
                    port = https_port_holder["port"]
                    reply = [{
                        "g": f"https://127.0.0.1:{port}/mega-storage/{handle}",
                        "s": node["size"],
                        "at": node["at"],
                    }]
                    self.send_bytes(200, json.dumps(reply).encode(), "application/json")
                    return
                self.send_bytes(404, b"not found", "text/plain")

        https_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(srv_pem), keyfile=str(srv_key))
        https_srv.socket = ctx.wrap_socket(https_srv.socket, server_side=True)
        https_port = https_srv.server_address[1]
        https_port_holder["port"] = https_port

        http_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        http_port = http_srv.server_address[1]

        t1 = threading.Thread(target=https_srv.serve_forever, daemon=True)
        t2 = threading.Thread(target=http_srv.serve_forever, daemon=True)
        t1.start()
        t2.start()
        self.addCleanup(https_srv.shutdown)
        self.addCleanup(https_srv.server_close)
        self.addCleanup(http_srv.shutdown)
        self.addCleanup(http_srv.server_close)

        https_base = f"https://127.0.0.1:{https_port}"
        nexus_api_base = f"http://127.0.0.1:{http_port}/v1"

        # 1. DeadlyStream: idempotent v1 + canonical URL variants + v2 version separation.
        ds_settings = self.root / "ds_settings"
        ds_url = "https://deadlystream.com/files/file/4242-test-mod/"
        ds_url_www = "http://www.deadlystream.com/files/file/4242-test-mod/"
        ds_v1_a = json.loads(self.run_cli(
            "torrent-derive", "--url", ds_url,
            "--deadlystream-base", https_base, "--extra-ca-file", str(ca_pem),
            "--settings-dir", str(ds_settings),
        ).stdout)
        ds_v1_b = json.loads(self.run_cli(
            "torrent-derive", "--url", ds_url_www,
            "--deadlystream-base", https_base, "--extra-ca-file", str(ca_pem),
            "--settings-dir", str(ds_settings),
        ).stdout)
        self.assertEqual(ds_v1_a["info_hash"], ds_v1_b["info_hash"])
        state["ds_payload"] = v2_bytes
        state["ds_release"] = "1002"
        ds_v2 = json.loads(self.run_cli(
            "torrent-derive", "--url", ds_url,
            "--deadlystream-base", https_base, "--extra-ca-file", str(ca_pem),
            "--settings-dir", str(ds_settings),
        ).stdout)
        self.assertNotEqual(ds_v2["info_hash"], ds_v1_a["info_hash"])
        ds_local = json.loads((ds_settings / "resource_index_local.json").read_text(encoding="utf-8"))
        by_sha = {e["sha256"]: e for e in ds_local["entries"]}
        self.assertEqual(len(by_sha), 2)
        self.assertFalse(by_sha[ds_v1_a["sha256"]]["primary"])
        self.assertTrue(by_sha[ds_v2["sha256"]]["primary"])

        # 2. NexusMods: idempotent across ?tab variants and nxm://, plus v2 separation.
        nx_settings = self.root / "nx_settings"
        nx_u1 = "https://www.nexusmods.com/kotor/mods/4242?tab=files&file_id=101"
        nx_u2 = "https://nexusmods.com/kotor/mods/4242/?file_id=101&tab=description"
        nx_nxm = "nxm://kotor/mods/4242/files/101?key=tok1&expires=9999999999&user_id=1"
        nx_v1_a = json.loads(self.run_cli(
            "torrent-derive", "--url", nx_u1,
            "--nexus-api-base", nexus_api_base, "--nexus-mods-api-key", "test-key",
            "--extra-ca-file", str(ca_pem), "--settings-dir", str(nx_settings),
        ).stdout)
        nx_v1_b = json.loads(self.run_cli(
            "torrent-derive", "--url", nx_u2,
            "--nexus-api-base", nexus_api_base, "--nexus-mods-api-key", "test-key",
            "--extra-ca-file", str(ca_pem), "--settings-dir", str(nx_settings),
        ).stdout)
        nx_v1_c = json.loads(self.run_cli(
            "torrent-derive", "--url", nx_nxm,
            "--nexus-api-base", nexus_api_base, "--nexus-mods-api-key", "test-key",
            "--extra-ca-file", str(ca_pem), "--settings-dir", str(nx_settings),
        ).stdout)
        self.assertEqual(nx_v1_a["info_hash"], nx_v1_b["info_hash"])
        self.assertEqual(nx_v1_a["info_hash"], nx_v1_c["info_hash"])
        state["nexus_payload"] = v2_bytes
        nx_v2 = json.loads(self.run_cli(
            "torrent-derive", "--url", nx_u1,
            "--nexus-api-base", nexus_api_base, "--nexus-mods-api-key", "test-key",
            "--extra-ca-file", str(ca_pem), "--settings-dir", str(nx_settings),
        ).stdout)
        self.assertNotEqual(nx_v2["info_hash"], nx_v1_a["info_hash"])
        nx_local = json.loads((nx_settings / "resource_index_local.json").read_text(encoding="utf-8"))
        nx_by_sha = {e["sha256"]: e for e in nx_local["entries"]}
        self.assertEqual(len(nx_by_sha), 2)
        self.assertFalse(nx_by_sha[nx_v1_a["sha256"]]["primary"])
        self.assertTrue(nx_by_sha[nx_v2["sha256"]]["primary"])

        # 3. MEGA.nz: encrypted MEGA node resolution (both /file/<id>#<key> and /#!<id>!<key>)
        # + idempotent v1 + distinct v2 (including re-keyed same node).
        mg_settings = self.root / "mg_settings"
        mega_u1 = f"https://mega.nz/file/TestNdV1#{mega_key_v1}"
        mega_u1_legacy = f"https://mega.nz/#!TestNdV1!{mega_key_v1}"
        mega_u2 = f"https://mega.nz/file/TestNdV2#{mega_key_v2}"
        mg_v1_a = json.loads(self.run_cli(
            "torrent-derive", "--url", mega_u1,
            "--mega-api-base", https_base, "--extra-ca-file", str(ca_pem),
            "--settings-dir", str(mg_settings),
        ).stdout)
        mg_v1_b = json.loads(self.run_cli(
            "torrent-derive", "--url", mega_u1_legacy,
            "--mega-api-base", https_base, "--extra-ca-file", str(ca_pem),
            "--settings-dir", str(mg_settings),
        ).stdout)
        self.assertEqual(mg_v1_a["info_hash"], mg_v1_b["info_hash"])
        mg_v2 = json.loads(self.run_cli(
            "torrent-derive", "--url", mega_u2,
            "--mega-api-base", https_base, "--extra-ca-file", str(ca_pem),
            "--settings-dir", str(mg_settings),
        ).stdout)
        self.assertNotEqual(mg_v2["info_hash"], mg_v1_a["info_hash"])

        # 4. Direct HTTPS: idempotent v1 + v2 at exact same URL + torrent-seed --url loopback.
        dir_settings = self.root / "dir_settings"
        direct_url = f"{https_base}/downloads/direct_mod.zip"
        d_v1_a = json.loads(self.run_cli(
            "torrent-derive", "--url", direct_url,
            "--extra-ca-file", str(ca_pem), "--settings-dir", str(dir_settings),
        ).stdout)
        d_v1_b = json.loads(self.run_cli(
            "torrent-derive", "--url", direct_url,
            "--extra-ca-file", str(ca_pem), "--settings-dir", str(dir_settings),
        ).stdout)
        self.assertEqual(d_v1_a["info_hash"], d_v1_b["info_hash"])
        state["direct_payload"] = v2_bytes
        d_v2 = json.loads(self.run_cli(
            "torrent-derive", "--url", direct_url,
            "--extra-ca-file", str(ca_pem), "--settings-dir", str(dir_settings),
        ).stdout)
        self.assertNotEqual(d_v2["info_hash"], d_v1_a["info_hash"])
        d_local = json.loads((dir_settings / "resource_index_local.json").read_text(encoding="utf-8"))
        d_by_sha = {e["sha256"]: e for e in d_local["entries"]}
        self.assertEqual(len(d_by_sha), 2)
        self.assertFalse(d_by_sha[d_v1_a["sha256"]]["primary"])
        self.assertTrue(d_by_sha[d_v2["sha256"]]["primary"])

        url_seeder = subprocess.Popen(
            [
                str(self.binary), "torrent-seed",
                "--no-proxy", "--peer-proxy-list-url", "",
                "--url", direct_url, "--extra-ca-file", str(ca_pem),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            seed_info = self._read_seeder_startup(url_seeder, "URL seeder")
            self.assertEqual(seed_info["sha256"], d_v2["sha256"])
            self.assertEqual(seed_info["magnet"], d_v2["magnet"])
            out_from_url_seed = self.root / "from_url_seed.zip"
            self.run_cli(
                "torrent-download", "--no-proxy",
                "--peer", seed_info["peer"],
                "--sha256", seed_info["sha256"],
                seed_info["magnet"], str(out_from_url_seed),
            )
            self.assertEqual(out_from_url_seed.read_bytes(), v2_bytes)
        finally:
            self._stop_seeder(url_seeder)

    def test_live_encrypted_loopback_seed_and_download(self):
        payload = stored_zip(64 * 1024, member=b"live_loopback_transfer.bin")
        src_archive = self.root / "FreshLoopbackMod.zip"
        src_archive.write_bytes(payload)
        derived = json.loads(self.run_cli("torrent-derive", "--archive", str(src_archive)).stdout)

        seeder = subprocess.Popen(
            [str(self.binary), "torrent-seed", "--no-proxy", "--peer-proxy-list-url", "", str(src_archive)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            seed_info = self._read_seeder_startup(seeder, "Archive seeder")
            self.assertEqual(seed_info["sha256"], derived["sha256"])
            self.assertEqual(seed_info["magnet"], derived["magnet"])
            self.assertEqual(seed_info["torrentInfo"], derived["torrent_info"])
            self.assertIsNotNone(seed_info.get("peer"))

            out_with_info = self.root / "downloaded_with_info.zip"
            self.run_cli(
                "torrent-download", "--no-proxy",
                "--peer", seed_info["peer"],
                "--sha256", seed_info["sha256"],
                "--torrent-info", seed_info["torrentInfo"],
                seed_info["magnet"], str(out_with_info),
            )
            self.assertEqual(out_with_info.read_bytes(), payload)

            # Stateless download WITHOUT --torrent-info (resolves cipher via <32hex>.bin).
            out_stateless = self.root / "downloaded_stateless.zip"
            self.run_cli(
                "torrent-download", "--no-proxy",
                "--peer", seed_info["peer"],
                "--sha256", seed_info["sha256"],
                seed_info["magnet"], str(out_stateless),
            )
            self.assertEqual(out_stateless.read_bytes(), payload)

            # Inspect without --torrent-info validates rebuilt encrypted info.
            inspected = json.loads(
                self.run_cli(
                    "torrent-inspect", str(out_stateless), seed_info["magnet"],
                    "--sha256", seed_info["sha256"],
                ).stdout
            )
            self.assertTrue(inspected["torrentInfoValid"])
            self.assertTrue(inspected["matchesContentHash"])
            self.assertEqual(inspected["torrentLength"], len(payload))
        finally:
            self._stop_seeder(seeder)

    def test_guide_provenance_roundtrip_and_zero_metadata_parity(self):
        # 1. Zero-metadata guide: JSON stays a bare component array, XML has no <Metadata>,
        #    and Markdown has no <!-- modsync:metadata --> comment.
        bare_toml = self.root / "bare.toml"
        bare_toml.write_text(
            '[[thisMod]]\nGuid = "comp-bare-1"\nName = "Bare Mod"\nAuthor = "Tester"\n'
            'Category = ["Fixes"]\nTier = "1"\nDescription = "No provenance."\n'
            'Directions = "Install normally."\n',
            encoding="utf-8",
        )
        bare_json = self.root / "bare.json"
        bare_xml = self.root / "bare.xml"
        bare_md = self.root / "bare.md"
        self.run_cli("convert", str(bare_toml), str(bare_json), "--format", "json")
        self.run_cli("convert", str(bare_toml), str(bare_xml), "--format", "xml")
        self.run_cli("convert", str(bare_toml), str(bare_md), "--format", "md")
        self.assertIsInstance(json.loads(bare_json.read_text(encoding="utf-8")), list)
        self.assertNotIn("<Metadata>", bare_xml.read_text(encoding="utf-8"))
        self.assertNotIn("modsync:metadata", bare_md.read_text(encoding="utf-8"))

        # 2. Provenance-bearing guide round-trips losslessly across TOML -> JSON -> YAML -> XML -> MD -> TOML.
        prov_toml = self.root / "prov_in.toml"
        prov_toml.write_text(
            '[metadata]\n'
            'guideVersion = "4.2.0"\n'
            'guideDate = "2025-11-15"\n'
            'guideTag = "v4.2.0"\n'
            'guideRepository = "https://github.com/KOTORCommunityPatches/Vanilla_KOTOR_Script_Source"\n\n'
            '[[thisMod]]\nGuid = "comp-prov-1"\nName = "Provenance Mod"\nAuthor = "Tester"\n'
            'Category = ["Fixes"]\nTier = "1"\nDescription = "Has provenance."\n'
            'Directions = "Install normally."\n',
            encoding="utf-8",
        )
        p_json = self.root / "prov.json"
        p_yaml = self.root / "prov.yaml"
        p_xml = self.root / "prov.xml"
        p_md = self.root / "prov.md"
        p_out_toml = self.root / "prov_out.toml"
        p_out_json = self.root / "prov_final.json"

        self.run_cli("convert", str(prov_toml), str(p_json), "--format", "json")
        parsed_json = json.loads(p_json.read_text(encoding="utf-8"))
        self.assertEqual(parsed_json["metadata"]["guideVersion"], "4.2.0")
        self.assertEqual(parsed_json["metadata"]["guideDate"], "2025-11-15")
        self.assertEqual(parsed_json["metadata"]["guideTag"], "v4.2.0")
        self.assertIn("KOTORCommunityPatches", parsed_json["metadata"]["guideRepository"])

        self.run_cli("convert", str(p_json), str(p_yaml), "--format", "yaml")
        self.run_cli("convert", str(p_yaml), str(p_xml), "--format", "xml")
        self.assertIn("<Metadata>", p_xml.read_text(encoding="utf-8"))
        self.run_cli("convert", str(p_xml), str(p_md), "--format", "md")
        self.assertTrue(p_md.read_text(encoding="utf-8").startswith("<!-- modsync:metadata "))
        self.run_cli("convert", str(p_md), str(p_out_toml), "--format", "toml")
        self.run_cli("convert", str(p_out_toml), str(p_out_json), "--format", "json")

        final_json = json.loads(p_out_json.read_text(encoding="utf-8"))
        self.assertEqual(final_json["metadata"], parsed_json["metadata"])

    def test_deadlystream_version_selector_and_nexus_guidedate_disambiguation(self):
        ca_pem, srv_pem, srv_key = _make_loopback_ca(self.root)
        v1_bytes = stored_zip(4096, member=b"rev101.bin")
        v2_bytes = stored_zip(4096 + 256, member=b"rev102.bin")

        state = {
            "active_r": "101",
            "active_ver": "1.0",
            "active_date": "2025-10-01",
            "revisions": {
                "101": v1_bytes,
                "102": v2_bytes,
            },
        }
        https_port_holder = {}

        class VersionHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def send_bytes(self, status, body, content_type, headers=None):
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                if headers:
                    for k, v in headers.items():
                        self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def do_HEAD(self):
                self.do_GET()

            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path.startswith("/files/file/296-rev-mod"):
                    if qs.get("do") == ["download"] and "r" in qs:
                        rev = qs["r"][0]
                        if rev not in state["revisions"]:
                            self.send_bytes(404, b"unknown revision", "text/plain")
                            return
                        self.send_bytes(
                            200,
                            state["revisions"][rev],
                            "application/zip",
                            {"Content-Disposition": 'attachment; filename="rev_mod.zip"'},
                        )
                        return
                    if qs.get("do") == ["download"] and qs.get("csrfKey") == ["csrf_v"]:
                        rel = state["active_r"]
                        html = (
                            '<html><body><h1>Download your files</h1>'
                            f'<a href="/files/file/296-rev-mod/?do=download&r={rel}&confirm=1&csrfKey=csrf_v" '
                            'data-action="download">Download</a></body></html>'
                        ).encode("utf-8")
                        self.send_bytes(200, html, "text/html; charset=utf-8")
                        return
                    html = (
                        '<html><body><input type="hidden" name="csrfKey" value="csrf_v">'
                        f'<span itemprop="version">{state["active_ver"]}</span>'
                        f'<time datetime="{state["active_date"]}T12:00:00Z">{state["active_date"]}</time>'
                        '<a href="/files/file/296-rev-mod/?do=download&csrfKey=csrf_v">Download</a>'
                        "</body></html>"
                    ).encode("utf-8")
                    self.send_bytes(200, html, "text/html; charset=utf-8")
                    return
                if parsed.path == "/v1/users/validate.json":
                    self.send_bytes(200, json.dumps({"is_premium": True, "name": "ci"}).encode(), "application/json")
                    return
                if parsed.path == "/v1/games/kotor/mods/7777/files.json":
                    # Two MAIN files with identical file_name across two dates/versions.
                    body = {
                        "files": [
                            {
                                "file_id": 501,
                                "file_name": "same_name.zip",
                                "version": "1.0",
                                "category_name": "MAIN",
                                "uploaded_timestamp": 1760054400,  # 2025-10-10T00:00:00Z
                            },
                            {
                                "file_id": 502,
                                "file_name": "same_name.zip",
                                "version": "2.0",
                                "category_name": "MAIN",
                                "uploaded_timestamp": 1764547200,  # 2025-12-01T00:00:00Z
                            },
                        ]
                    }
                    self.send_bytes(200, json.dumps(body).encode(), "application/json")
                    return
                if parsed.path == "/v1/games/kotor/mods/7777/files/501.json":
                    body = {"file_id": 501, "file_name": "same_name.zip", "version": "1.0", "category_name": "MAIN"}
                    self.send_bytes(200, json.dumps(body).encode(), "application/json")
                    return
                if parsed.path == "/v1/games/kotor/mods/7777/files/501/download_link.json":
                    port = https_port_holder["port"]
                    body = [{"URI": f"https://127.0.0.1:{port}/cdn/501/same_name.zip"}]
                    self.send_bytes(200, json.dumps(body).encode(), "application/json")
                    return
                if parsed.path == "/v1/games/kotor/mods/7777/files/502/download_link.json":
                    port = https_port_holder["port"]
                    body = [{"URI": f"https://127.0.0.1:{port}/cdn/502/same_name.zip"}]
                    self.send_bytes(200, json.dumps(body).encode(), "application/json")
                    return
                if parsed.path == "/cdn/501/same_name.zip":
                    self.send_bytes(200, v1_bytes, "application/zip")
                    return
                if parsed.path == "/cdn/502/same_name.zip":
                    self.send_bytes(200, v2_bytes, "application/zip")
                    return
                self.send_bytes(404, b"not found", "text/plain")

        https_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), VersionHandler)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=str(srv_pem), keyfile=str(srv_key))
        https_srv.socket = ctx.wrap_socket(https_srv.socket, server_side=True)
        https_port = https_srv.server_address[1]
        https_port_holder["port"] = https_port

        http_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), VersionHandler)
        http_port = http_srv.server_address[1]

        threading.Thread(target=https_srv.serve_forever, daemon=True).start()
        threading.Thread(target=http_srv.serve_forever, daemon=True).start()
        self.addCleanup(https_srv.shutdown)
        self.addCleanup(https_srv.server_close)
        self.addCleanup(http_srv.shutdown)
        self.addCleanup(http_srv.server_close)

        https_base = f"https://127.0.0.1:{https_port}"
        nexus_api_base = f"http://127.0.0.1:{http_port}/v1"
        settings_dir = self.root / "ver_settings"

        # Derive r=101, then update live page to r=102 and derive r=102.
        d101 = json.loads(self.run_cli(
            "torrent-derive", "--url", "https://deadlystream.com/files/file/296-rev-mod/",
            "--deadlystream-base", https_base, "--extra-ca-file", str(ca_pem),
            "--settings-dir", str(settings_dir),
        ).stdout)
        state["active_r"] = "102"
        state["active_ver"] = "2.0"
        state["active_date"] = "2025-11-20"
        d102 = json.loads(self.run_cli(
            "torrent-derive", "--url", "https://deadlystream.com/files/file/296-rev-mod/",
            "--deadlystream-base", https_base, "--extra-ca-file", str(ca_pem),
            "--settings-dir", str(settings_dir),
        ).stdout)
        self.assertNotEqual(d101["info_hash"], d102["info_hash"])
        self.assertEqual(d101.get("file_id"), "101")
        self.assertEqual(d101.get("version"), "1.0")
        self.assertEqual(d101.get("uploaded_at"), "2025-10-01")
        self.assertEqual(d102.get("file_id"), "102")
        self.assertEqual(d102.get("version"), "2.0")
        self.assertTrue(any("r=101" in u for u in d101["urls"]))
        self.assertTrue(any("r=102" in u for u in d102["urls"]))

        # Even though live page now advertises r=102, explicit ?do=download&r=101 fetches v1_bytes!
        g_r101 = self.root / "guide_r101.toml"
        g_r101.write_text(
            '[[thisMod]]\nGuid = "ds-101"\nName = "DS 101"\nIsSelected = true\n'
            '[thisMod.ResourceRegistry."https://deadlystream.com/files/file/296-rev-mod/?do=download&r=101"]\n'
            'Files = { "rev_mod.zip" = true }\n',
            encoding="utf-8",
        )
        src_r101 = self.root / "src_r101"
        src_r101.mkdir(parents=True, exist_ok=True)
        self.run_cli(
            "fetch-downloads", "--input", str(g_r101), "--source-dir", str(src_r101),
            "--peer-mode", "off", "--deadlystream-base", https_base,
            "--extra-ca-file", str(ca_pem),
        )
        self.assertEqual((src_r101 / "rev_mod.zip").read_bytes(), v1_bytes)

        # Unknown revision r=999 fails closed instead of returning r=102.
        g_r999 = self.root / "guide_r999.toml"
        g_r999.write_text(
            '[[thisMod]]\nGuid = "ds-999"\nName = "DS 999"\nIsSelected = true\n'
            '[thisMod.ResourceRegistry."https://deadlystream.com/files/file/296-rev-mod/?do=download&r=999"]\n'
            'Files = { "rev_mod.zip" = true }\n',
            encoding="utf-8",
        )
        src_r999 = self.root / "src_r999"
        src_r999.mkdir(parents=True, exist_ok=True)
        bad_run = subprocess.run(
            [
                str(self.binary), "fetch-downloads", "--input", str(g_r999),
                "--source-dir", str(src_r999), "--peer-mode", "off",
                "--deadlystream-base", https_base, "--extra-ca-file", str(ca_pem),
            ],
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotIn(bad_run.returncode, (0, 2), bad_run.stderr)
        self.assertFalse((src_r999 / "rev_mod.zip").exists())

        # Nexus bare page with two MAIN files named same_name.zip:
        # without guideDate fails closed; with guideDate = "2025-11-15" selects file_id=501 (v1_bytes).
        g_nx_ambig = self.root / "guide_nx_ambig.toml"
        g_nx_ambig.write_text(
            '[[thisMod]]\nGuid = "nx-ambig"\nName = "NX Ambig"\nIsSelected = true\n'
            '[thisMod.ResourceRegistry."https://www.nexusmods.com/kotor/mods/7777"]\n'
            'Files = { "same_name.zip" = true }\n',
            encoding="utf-8",
        )
        src_nx_ambig = self.root / "src_nx_ambig"
        src_nx_ambig.mkdir(parents=True, exist_ok=True)
        ambig_run = subprocess.run(
            [
                str(self.binary), "fetch-downloads", "--input", str(g_nx_ambig),
                "--source-dir", str(src_nx_ambig), "--peer-mode", "off",
                "--nexus-api-base", nexus_api_base, "--nexus-mods-api-key", "test-key",
                "--extra-ca-file", str(ca_pem),
            ],
            capture_output=True, text=True, timeout=30,
        )
        self.assertNotIn(ambig_run.returncode, (0, 2), ambig_run.stderr)

        g_nx_dated = self.root / "guide_nx_dated.toml"
        g_nx_dated.write_text(
            '[metadata]\nguideDate = "2025-11-15"\n\n'
            '[[thisMod]]\nGuid = "nx-dated"\nName = "NX Dated"\nIsSelected = true\n'
            '[thisMod.ResourceRegistry."https://www.nexusmods.com/kotor/mods/7777"]\n'
            'Files = { "same_name.zip" = true }\n',
            encoding="utf-8",
        )
        src_nx_dated = self.root / "src_nx_dated"
        src_nx_dated.mkdir(parents=True, exist_ok=True)
        self.run_cli(
            "fetch-downloads", "--input", str(g_nx_dated), "--source-dir", str(src_nx_dated),
            "--peer-mode", "off", "--nexus-api-base", nexus_api_base,
            "--nexus-mods-api-key", "test-key", "--extra-ca-file", str(ca_pem),
        )
        self.assertEqual((src_nx_dated / "same_name.zip").read_bytes(), v1_bytes)

    def test_adaptive_cascade_failover_and_transport_health_persistence(self):
        import socket as pysocket

        # Verify fetch-downloads --help also contains zero P2P jargon.
        fd_help = self.run_cli("fetch-downloads", "--help")
        combined_help = (fd_help.stdout + "\n" + fd_help.stderr).lower()
        for word in ("torrent", "p2p", "bittorrent", "magnet", "kolto"):
            self.assertNotIn(word, combined_help)

        payload = stored_zip(64 * 1024, member=b"cascade_loopback.bin")
        seed_src = self.root / "CascadeMod.zip"
        seed_src.write_bytes(payload)

        settings_dir = self.root / "cascade_settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        settings_dir.chmod(0o700)
        # Unreachable origin URL that matches our local catalog entry so only P2P can succeed.
        dead_origin_url = "https://127.0.0.1:1/unreachable/CascadeMod.zip"

        derived = json.loads(
            self.run_cli("torrent-derive", "--archive", str(seed_src), "--settings-dir", str(settings_dir)).stdout
        )
        # Attach dead_origin_url to resource_index_local.json so bare URL resolves to this encrypted torrent.
        idx_path = settings_dir / "resource_index_local.json"
        idx_doc = json.loads(idx_path.read_text(encoding="utf-8"))
        idx_doc["entries"][0]["urls"].append(dead_origin_url)
        idx_path.write_text(json.dumps(idx_doc, indent=2), encoding="utf-8")

        seeder = subprocess.Popen(
            [str(self.binary), "torrent-seed", "--no-proxy", "--peer-proxy-list-url", "", str(seed_src)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            seed_info = self._read_seeder_startup(seeder, "Cascade seeder")
            _, peer_port_s = seed_info["peer"].rsplit(":", 1)
            peer_compact = pysocket.inet_aton("127.0.0.1") + struct.pack(">H", int(peer_port_s))

            # Minimal loopback BEP-15 UDP tracker + HTTP dead-proxy list server.
            udp_sock = pysocket.socket(pysocket.AF_INET, pysocket.SOCK_DGRAM)
            udp_sock.bind(("127.0.0.1", 0))
            udp_port = udp_sock.getsockname()[1]
            stop_udp = threading.Event()

            def udp_tracker_loop():
                udp_sock.settimeout(0.2)
                conn_id = 0x1122334455667788
                while not stop_udp.is_set():
                    try:
                        data, addr = udp_sock.recvfrom(2048)
                    except OSError:
                        continue
                    if len(data) >= 16:
                        action = struct.unpack(">I", data[8:12])[0]
                        tx_id = struct.unpack(">I", data[12:16])[0]
                        if action == 0:
                            resp = struct.pack(">IIQ", 0, tx_id, conn_id)
                            udp_sock.sendto(resp, addr)
                        elif action == 1 and len(data) >= 98:
                            resp = struct.pack(">IIIII", 1, tx_id, 60, 0, 1) + peer_compact
                            udp_sock.sendto(resp, addr)

            udp_thread = threading.Thread(target=udp_tracker_loop, daemon=True)
            udp_thread.start()
            self.addCleanup(udp_sock.close)
            self.addCleanup(stop_udp.set)

            class ProxyListHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    pass

                def do_GET(self):
                    if self.path.startswith("/dead-proxies.txt"):
                        body = b"127.0.0.1:1\n"
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    # HTTP tracker endpoint (used as health target for socks5 tier).
                    body = b"d8:intervali60e5:peers6:" + peer_compact + b"e"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            http_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ProxyListHandler)
            http_port = http_srv.server_address[1]
            threading.Thread(target=http_srv.serve_forever, daemon=True).start()
            self.addCleanup(http_srv.shutdown)
            self.addCleanup(http_srv.server_close)

            (settings_dir / "settings.json").write_text(
                json.dumps({
                    "peerSharing": True,
                    "peerKeepSharing": False,
                    "peerUploadWhileDownloading": False,
                    "peerTrackerListUrl": None,
                    "peerTrackers": [
                        f"udp://127.0.0.1:{udp_port}/announce",
                        f"http://127.0.0.1:{http_port}/announce",
                    ],
                }),
                encoding="utf-8",
            )

            guide_path = self.root / "cascade_guide.toml"
            guide_path.write_text(
                '[[thisMod]]\nGuid = "cascade-mod-1"\nName = "Cascade Mod"\nIsSelected = true\n'
                f'[thisMod.ResourceRegistry."{dead_origin_url}"]\n'
                'Files = { "CascadeMod.zip" = true }\n'
                f'ContentHashSHA256 = "{derived["sha256"]}"\n',
                encoding="utf-8",
            )

            # Force socks5 first (fails on dead proxy list) -> fails over to clearnet_outbound!
            out_dir_1 = self.root / "cascade_out_1"
            out_dir_1.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ)
            env["NO_PROXY"] = "127.0.0.1,localhost"
            env["no_proxy"] = "127.0.0.1,localhost"
            env["MODSYNC_ALLOW_LOOPBACK_P2P"] = "1"
            env["MODSYNC_P2P_TRANSPORT"] = "socks5,clearnet_outbound"
            env["MODSYNC_SOCKS5_LIST_URL"] = f"http://127.0.0.1:{http_port}/dead-proxies.txt"
            subprocess.run(
                [
                    str(self.binary), "fetch-downloads", "--input", str(guide_path),
                    "--source-dir", str(out_dir_1), "--settings-dir", str(settings_dir),
                ],
                env=env, capture_output=True, text=True, timeout=45, check=True,
            )
            self.assertEqual((out_dir_1 / "CascadeMod.zip").read_bytes(), payload)

            health_path = settings_dir / "peer-cache" / "transport-health.json"
            self.assertTrue(health_path.is_file())
            health = json.loads(health_path.read_text(encoding="utf-8"))
            self.assertEqual(health["schema"], 1)
            self.assertGreaterEqual(health["tiers"]["socks5"]["failures"], 1)
            self.assertGreater(health["tiers"]["socks5"]["cooldownUntil"], 0)
            self.assertEqual(health["tiers"]["clearnet_outbound"]["state"], "healthy")
            self.assertGreaterEqual(health["tiers"]["clearnet_outbound"]["successes"], 1)
            self.assertGreater(health["tiers"]["clearnet_outbound"]["ewmaThroughputBps"], 0.0)

            # Second run with DEFAULT cascade (no MODSYNC_P2P_TRANSPORT override):
            # clearnet_outbound is #1 both on cold-start and by throughput health score!
            out_dir_2 = self.root / "cascade_out_2"
            out_dir_2.mkdir(parents=True, exist_ok=True)
            env_default = dict(os.environ)
            env_default["NO_PROXY"] = "127.0.0.1,localhost"
            env_default["no_proxy"] = "127.0.0.1,localhost"
            env_default["MODSYNC_ALLOW_LOOPBACK_P2P"] = "1"
            env_default.pop("MODSYNC_P2P_TRANSPORT", None)
            subprocess.run(
                [
                    str(self.binary), "fetch-downloads", "--input", str(guide_path),
                    "--source-dir", str(out_dir_2), "--settings-dir", str(settings_dir),
                ],
                env=env_default, capture_output=True, text=True, timeout=45, check=True,
            )
            self.assertEqual((out_dir_2 / "CascadeMod.zip").read_bytes(), payload)
            health_after = json.loads(health_path.read_text(encoding="utf-8"))
            self.assertGreaterEqual(health_after["tiers"]["clearnet_outbound"]["successes"], 2)
        finally:
            self._stop_seeder(seeder)


if __name__ == "__main__":
    unittest.main()
