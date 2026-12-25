"""Streaming authenticated encryption (Scrypt + AES-256-GCM) for cloud backups.

Header format (42 bytes):
  MAGIC (6 bytes)       : b"COBK01"
  salt (16 bytes)       : random per-archive Scrypt salt
  base_nonce (12 bytes) : random per-archive base nonce
  chunk_size (4 bytes)  : uint32 big-endian plaintext chunk size
  kdf_params (4 bytes)  : (log2_n, r, p, reserved)

Chunk framing:
  length (4 bytes)      : uint32 big-endian ciphertext length (includes 16-byte GCM tag)
  is_last (1 byte)      : 0 for intermediate chunks, 1 for the final chunk
  ciphertext (length B) : AES-256-GCM ciphertext with tag

Per-chunk nonce:
  base_nonce[:4] || ((int.from_bytes(base_nonce[4:], "big") ^ chunk_index) as 8B BE)
Per-chunk AAD:
  struct.pack(">QB", chunk_index, is_last)

A final chunk with is_last == 1 is always emitted (even with 0-byte plaintext
when the input ends exactly on a chunk boundary), so truncation and tail
injection are both detected deterministically.
"""

from __future__ import annotations

import hashlib
import os
import struct
from collections.abc import Callable
from pathlib import Path
from typing import BinaryIO

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"COBK01"
HEADER_STRUCT = struct.Struct(">6s16s12sIBBBB")
FRAME_HEADER_STRUCT = struct.Struct(">IB")
GCM_TAG_LEN = 16
DEFAULT_CHUNK_SIZE = 4 * 1024 * 1024  # 4 MiB
MAX_CHUNK_SIZE = 64 * 1024 * 1024  # 64 MiB sanity cap
SCRYPT_LOG2_N = 17  # N = 131072
SCRYPT_R = 8
SCRYPT_P = 1


class WrongPasswordError(ValueError):
    """Raised when decryption fails on chunk 0 due to an incorrect password (or altered header)."""


class CorruptArchiveError(ValueError):
    """Raised when the archive format is invalid, truncated, or fails integrity checks."""


def _derive_key(password: str, salt: bytes, log2_n: int, r: int, p: int) -> bytes:
    if not password:
        raise WrongPasswordError("Encryption password is required")
    if not (10 <= log2_n <= 22) or not (1 <= r <= 32) or not (1 <= p <= 16):
        raise CorruptArchiveError("Invalid KDF parameters in archive header")
    kdf = Scrypt(salt=salt, length=32, n=1 << log2_n, r=r, p=p)
    return kdf.derive(password.encode("utf-8"))


def _chunk_nonce(base_nonce: bytes, chunk_index: int) -> bytes:
    low = int.from_bytes(base_nonce[4:], "big") ^ chunk_index
    return base_nonce[:4] + low.to_bytes(8, "big")


def _chunk_aad(chunk_index: int, is_last: int) -> bytes:
    return struct.pack(">QB", chunk_index, is_last)


def _read_exact(stream: BinaryIO, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = stream.read(count - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _read_header(stream: BinaryIO) -> tuple[bytes, bytes, int, int, int, int]:
    raw = _read_exact(stream, HEADER_STRUCT.size)
    if len(raw) < HEADER_STRUCT.size:
        raise CorruptArchiveError("Archive is truncated before header end")
    magic, salt, base_nonce, chunk_size, log2_n, r, p, reserved = HEADER_STRUCT.unpack(raw)
    if magic != MAGIC:
        raise CorruptArchiveError("Invalid archive header magic")
    if reserved != 0 or not (1 <= chunk_size <= MAX_CHUNK_SIZE):
        raise CorruptArchiveError("Invalid archive header parameters")
    return salt, base_nonce, chunk_size, log2_n, r, p


def encrypt_stream(
    src_fileobj: BinaryIO,
    dst_path: Path,
    password: str,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    on_progress: Callable[[int, int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[int, int, str]:
    """Encrypt bytes read from ``src_fileobj`` into ``dst_path``.

    Returns ``(plaintext_bytes, encrypted_bytes, sha256_hex)`` where
    ``sha256_hex`` is the SHA-256 digest of the written encrypted file.
    """
    if not password:
        raise ValueError("Encryption password cannot be empty")
    if not (1 <= chunk_size <= MAX_CHUNK_SIZE):
        raise ValueError(f"chunk_size must be between 1 and {MAX_CHUNK_SIZE}")

    salt = os.urandom(16)
    base_nonce = os.urandom(12)
    key = _derive_key(password, salt, SCRYPT_LOG2_N, SCRYPT_R, SCRYPT_P)
    aead = AESGCM(key)

    header = HEADER_STRUCT.pack(
        MAGIC, salt, base_nonce, chunk_size, SCRYPT_LOG2_N, SCRYPT_R, SCRYPT_P, 0
    )

    hasher = hashlib.sha256()
    plaintext_bytes = 0
    encrypted_bytes = 0
    chunk_index = 0

    def write_all(f: BinaryIO, data: bytes) -> None:
        nonlocal encrypted_bytes
        f.write(data)
        hasher.update(data)
        encrypted_bytes += len(data)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with dst_path.open("wb") as dst:
        write_all(dst, header)
        current = _read_exact(src_fileobj, chunk_size)
        while True:
            if cancel_check and cancel_check():
                raise InterruptedError("Backup cancelled")
            if len(current) < chunk_size:
                is_last = 1
                nxt = b""
            else:
                nxt = _read_exact(src_fileobj, chunk_size)
                is_last = 1 if len(nxt) == 0 else 0

            nonce = _chunk_nonce(base_nonce, chunk_index)
            aad = _chunk_aad(chunk_index, is_last)
            ct = aead.encrypt(nonce, current, aad)
            write_all(dst, FRAME_HEADER_STRUCT.pack(len(ct), is_last))
            write_all(dst, ct)

            plaintext_bytes += len(current)
            chunk_index += 1
            if on_progress:
                on_progress(plaintext_bytes, encrypted_bytes)

            if is_last:
                break
            current = nxt

    return plaintext_bytes, encrypted_bytes, hasher.hexdigest()


def verify_encrypted_file(src_path: Path, password: str) -> None:
    """Fast-fail verification: parse header and decrypt/authenticate chunk 0."""
    with src_path.open("rb") as src:
        salt, base_nonce, chunk_size, log2_n, r, p = _read_header(src)
        key = _derive_key(password, salt, log2_n, r, p)
        aead = AESGCM(key)

        frame_hdr = _read_exact(src, FRAME_HEADER_STRUCT.size)
        if len(frame_hdr) < FRAME_HEADER_STRUCT.size:
            raise CorruptArchiveError("Archive is truncated before first chunk")
        ct_len, is_last = FRAME_HEADER_STRUCT.unpack(frame_hdr)
        if is_last not in (0, 1) or ct_len < GCM_TAG_LEN or ct_len > chunk_size + GCM_TAG_LEN:
            raise CorruptArchiveError("Invalid first chunk frame")
        ct = _read_exact(src, ct_len)
        if len(ct) < ct_len:
            raise CorruptArchiveError("Archive is truncated inside first chunk")
        try:
            aead.decrypt(_chunk_nonce(base_nonce, 0), ct, _chunk_aad(0, is_last))
        except InvalidTag as exc:
            raise WrongPasswordError("Wrong decryption password or corrupted archive header") from exc


def decrypt_stream(
    src_path: Path,
    dst_fileobj: BinaryIO,
    password: str,
    on_progress: Callable[[int, int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> int:
    """Decrypt ``src_path`` into ``dst_fileobj``, authenticating every chunk.

    Returns total plaintext bytes written.
    """
    total_written = 0
    encrypted_read = 0
    chunk_index = 0

    with src_path.open("rb") as src:
        salt, base_nonce, chunk_size, log2_n, r, p = _read_header(src)
        encrypted_read += HEADER_STRUCT.size
        key = _derive_key(password, salt, log2_n, r, p)
        aead = AESGCM(key)

        while True:
            if cancel_check and cancel_check():
                raise InterruptedError("Restore cancelled")

            frame_hdr = _read_exact(src, FRAME_HEADER_STRUCT.size)
            if not frame_hdr:
                raise CorruptArchiveError("Archive ended unexpectedly without final chunk")
            if len(frame_hdr) < FRAME_HEADER_STRUCT.size:
                raise CorruptArchiveError("Archive chunk header is truncated")
            encrypted_read += len(frame_hdr)

            ct_len, is_last = FRAME_HEADER_STRUCT.unpack(frame_hdr)
            if is_last not in (0, 1) or ct_len < GCM_TAG_LEN or ct_len > chunk_size + GCM_TAG_LEN:
                raise CorruptArchiveError(f"Invalid chunk frame at index {chunk_index}")

            ct = _read_exact(src, ct_len)
            if len(ct) < ct_len:
                raise CorruptArchiveError(f"Archive truncated inside chunk {chunk_index}")
            encrypted_read += len(ct)

            try:
                pt = aead.decrypt(_chunk_nonce(base_nonce, chunk_index), ct, _chunk_aad(chunk_index, is_last))
            except InvalidTag as exc:
                if chunk_index == 0:
                    raise WrongPasswordError("Wrong decryption password or corrupted archive header") from exc
                raise CorruptArchiveError(f"Integrity check failed at chunk {chunk_index}") from exc

            if pt:
                dst_fileobj.write(pt)
                total_written += len(pt)

            chunk_index += 1
            if on_progress:
                on_progress(encrypted_read, total_written)

            if is_last:
                trailing = src.read(1)
                if trailing:
                    raise CorruptArchiveError("Unexpected trailing data after final chunk")
                break

    return total_written
