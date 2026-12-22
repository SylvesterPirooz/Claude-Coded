"""Decode a WikiGacha (.wgbak) encrypted backup.

Format (reverse-engineered from wikigacha.com's page chunk, Dec 2026):

* Key: PBKDF2-HMAC-SHA256(passphrase UTF-8, salt=b64decode(kdf.salt),
  iterations=kdf.iterations) -> 32-byte AES-256-GCM key.
* AES-GCM, 12-byte IV per encrypted blob, no AAD, 16-byte tag appended to the
  ciphertext (WebCrypto layout).
* Plaintext is gzip-compressed JSON when compression == "gzip".

payloadFormat "chunked-ndjson-v1" (current exports):
  line 1  = plaintext JSON header
  line 2+ = {"type":"chunk","store":S,"part":N,"count":K,"iv":b64,"ciphertext":b64}
            each decrypts to a JSON array of records of store S.

payloadFormat "snapshot-json-v1" (older exports, or no payloadFormat):
  one JSON object whose cipher.iv + ciphertext decrypt to
  {"schema":"wikigacha-idb-backup","version":2,"cards_en":[..],...}.
"""

from __future__ import annotations

import base64
import binascii
import gzip
import json
import zlib
from dataclasses import dataclass
from pathlib import Path

from . import WGTTSError

FORMAT = "wikigacha-idb-backup"
STORES = ("cards_jp", "cards_en", "cards_es", "cards_fr", "cards_pt", "cards_zh",
          "user_data", "sync_queue")
CARD_STORES = STORES[:6]


class WgbakError(WGTTSError):
    """Malformed or unsupported backup file."""


class WrongPassphrase(WgbakError):
    """AES-GCM authentication failed: wrong passphrase or tampered file."""


class BackupTooBig(WgbakError):
    """The decrypted backup is bigger than the caller's limits (DecodeLimits)."""


@dataclass
class DecodeLimits:
    """Caps for backups from other people (multiplayer imports), checked WHILE decoding, so a
    small crafted file can't expand into gigabytes (a gzip bomb). `plain_bytes`: decompressed
    JSON, all blocks together. `tokens`: JSON structure characters (, : [ {), all blocks
    together; this bounds the number of Python objects json.loads can create."""
    plain_bytes: int = 128 * 1024 * 1024
    tokens: int = 6_000_000
    used_bytes: int = 0
    used_tokens: int = 0

    def take(self, pt: bytes, what: str) -> None:
        self.used_bytes += len(pt)
        if self.used_bytes > self.plain_bytes:
            raise BackupTooBig(f"{what}: decrypted data is bigger than {self.plain_bytes:,} bytes.")
        self.used_tokens += pt.count(b",") + pt.count(b":") + pt.count(b"[") + pt.count(b"{")
        if self.used_tokens > self.tokens:
            raise BackupTooBig(f"{what}: decrypted data has too many entries.")


def _gunzip_limited(data: bytes, limit: int, what: str) -> bytes:
    """gzip.decompress() that stops past `limit` output bytes (multi-member safe)."""
    out = bytearray()
    while data:
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        try:
            out += d.decompress(data, max(1, limit - len(out) + 1))
        except zlib.error as e:
            raise OSError(str(e)) from None
        if len(out) > limit or d.unconsumed_tail:
            raise BackupTooBig(f"{what}: decrypted data is bigger than the limit.")
        if not d.eof:
            raise EOFError("truncated gzip data")
        data = d.unused_data
    return bytes(out)


def _b64(s: str, what: str) -> bytes:
    try:
        return base64.b64decode(s, validate=False)
    except (binascii.Error, ValueError, TypeError):
        raise WgbakError(f"{what}: invalid base64.") from None


def derive_key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    return PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt,
                      iterations=iterations).derive(passphrase.encode("utf-8"))


def _check_header(h) -> None:
    if not isinstance(h, dict) or h.get("format") != FORMAT:
        raise WgbakError("Not a WikiGacha backup (header format mismatch).")
    if h.get("version") not in (1, 2):
        raise WgbakError(f"Unsupported backup version {h.get('version')!r}.")
    kdf, cipher = h.get("kdf") or {}, h.get("cipher") or {}
    if (kdf.get("name"), kdf.get("hash"), cipher.get("name")) != ("PBKDF2", "SHA-256", "AES-GCM") \
            or not isinstance(kdf.get("iterations"), int) or not isinstance(kdf.get("salt"), str):
        raise WgbakError("Unsupported KDF/cipher in backup header.")
    if not 1 <= kdf["iterations"] <= 10_000_000:
        raise WgbakError("Implausible KDF iteration count in backup header.")


def _open(key: bytes, iv: bytes, ct: bytes, gz: bool, what: str, limits: DecodeLimits | None = None):
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    try:
        pt = AESGCM(key).decrypt(iv, ct, None)
    except InvalidTag:
        raise WrongPassphrase(
            f"Could not decrypt the backup ({what}): wrong passphrase or damaged file.") from None
    except ValueError as e:  # bad IV length etc.
        raise WgbakError(f"Could not decrypt {what}: {e}") from None
    try:
        if gz:
            if limits is not None:
                pt = _gunzip_limited(pt, limits.plain_bytes - limits.used_bytes, what)
            else:
                pt = gzip.decompress(pt)
        if limits is not None:
            limits.take(pt, what)
        return json.loads(pt.decode("utf-8"))
    except (OSError, EOFError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise WgbakError(f"Decrypted payload of {what} is invalid ({e.__class__.__name__}).") from None


def decode_wgbak(path, passphrase: str) -> dict:
    """Decrypt a .wgbak.

    Returns {"header": {...}, "stores": {store: [records...]}, "warnings": [str]}
    with every store in STORES present. Raises WrongPassphrase / WgbakError.
    """
    if not passphrase or len(passphrase) < 8:
        raise WgbakError("Passphrase must be at least 8 characters (site rule).")
    try:
        raw = Path(path).read_bytes()
    except OSError as e:
        raise WgbakError(f"Cannot read backup {path}: {e.strerror or e}") from None
    return decode_wgbak_bytes(raw, passphrase, Path(path).name)


def decode_wgbak_bytes(raw: bytes, passphrase: str, name: str = "backup",
                       limits: DecodeLimits | None = None) -> dict:
    """decode_wgbak() for a backup already in memory (e.g. downloaded; never written to disk).
    `name` is only used in error messages. `limits`: caps for untrusted backups (BackupTooBig)."""
    if not passphrase or len(passphrase) < 8:
        raise WgbakError("Passphrase must be at least 8 characters (site rule).")
    if limits is not None:
        # the file's own JSON (header and chunk lines) is parsed too: same object bound
        if raw.count(b",") + raw.count(b":") + raw.count(b"[") + raw.count(b"{") > limits.tokens:
            raise BackupTooBig(f"{name} has too many JSON entries for a backup.")
    first, _, rest = raw.partition(b"\n")
    try:
        header = json.loads(first.decode("utf-8-sig").strip())
    except (UnicodeDecodeError, json.JSONDecodeError):
        try:  # whole file as one JSON object (snapshot format)
            header = json.loads(raw.decode("utf-8-sig"))
            rest = b""
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise WgbakError(f"{name} is not a WikiGacha backup (header is not JSON).") from None
    _check_header(header)
    kdf = header["kdf"]
    key = derive_key(passphrase, _b64(kdf["salt"], "kdf.salt"), kdf["iterations"])
    gz = header.get("compression") == "gzip"
    stores: dict[str, list] = {s: [] for s in STORES}
    warnings: list[str] = []
    fmt = header.get("payloadFormat")

    if fmt == "chunked-ndjson-v1":
        expected_part: dict[str, int] = {}
        try:
            lines = rest.decode("utf-8").splitlines()
        except UnicodeDecodeError:
            raise WgbakError("Backup body is not UTF-8.") from None
        for lineno, line in enumerate(lines, start=2):
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                raise WgbakError(f"Line {lineno}: invalid JSON (file truncated?).") from None
            if not (isinstance(rec, dict) and rec.get("type") == "chunk" and rec.get("store") in STORES
                    and isinstance(rec.get("part"), int) and isinstance(rec.get("count"), int)
                    and isinstance(rec.get("iv"), str) and isinstance(rec.get("ciphertext"), str)):
                raise WgbakError(f"Line {lineno}: unsupported record.")
            s = rec["store"]
            items = _open(key, _b64(rec["iv"], f"line {lineno}"), _b64(rec["ciphertext"], f"line {lineno}"),
                          gz, f"line {lineno} ({s})", limits)
            if not isinstance(items, list):
                raise WgbakError(f"Line {lineno}: payload is not an array.")
            if len(items) != rec["count"]:
                warnings.append(f"line {lineno}: count {rec['count']} != {len(items)} items")
            if rec["part"] != expected_part.get(s, 0):
                warnings.append(f"{s} part {rec['part']} out of order")
            expected_part[s] = rec["part"] + 1
            stores[s].extend(items)
    elif fmt in (None, "snapshot-json-v1"):
        if not isinstance((header.get("cipher") or {}).get("iv"), str) or not isinstance(header.get("ciphertext"), str):
            raise WgbakError("Snapshot backup is missing cipher.iv / ciphertext.")
        snap = _open(key, _b64(header["cipher"]["iv"], "cipher.iv"), _b64(header["ciphertext"], "ciphertext"),
                     gz, "snapshot", limits)
        if not isinstance(snap, dict) or snap.get("schema") != FORMAT:
            raise WgbakError("Snapshot payload is unsupported.")
        for s in STORES:
            if isinstance(snap.get(s), list):
                stores[s] = snap[s]
        header = {**header, "ciphertext": f"<{len(header['ciphertext'])} b64 chars>",
                  "snapshot_meta": {k: snap.get(k) for k in ("schema", "version", "exportedAt", "scopes")}}
    else:
        raise WgbakError(f"Unknown payloadFormat {fmt!r}.")
    return {"header": header, "stores": stores, "warnings": warnings}


def card_records(data: dict) -> dict[str, list[dict]]:
    """{lang: [card records]} for every non-empty card store ('cards_en' -> 'en')."""
    out = {}
    for s in CARD_STORES:
        recs = [r for r in data["stores"].get(s) or [] if isinstance(r, dict)]
        if recs:
            out[s.removeprefix("cards_")] = recs
    return out
