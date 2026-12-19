"""One encrypted value as text, and how it is told from plain text.

    wr-enc:1:<key id>:<base64 of nonce, ciphertext and tag>       AES-256-GCM, a fresh random 96-bit nonce per write
    wr-plain:1:<text>                                             plain text that itself starts with one of these marks

Table, row, column, format version and key id are the associated data, so a value that was moved, or whose key id was
edited, does not decrypt.

While a database is being converted both forms are in it, so they must never be confused. Text that starts with a mark
is always the work of this module: plain text that happens to start that way (a user can type anything) is stored
behind `wr-plain:1:`. A value that starts with a mark is therefore never taken for plain text, however broken it is.
That leaves text written before this module was in use. The database upgrade that brings it in has to pass such rows
through `protect_plain` once, in its own transaction.
"""
from __future__ import annotations

import binascii
import os
from typing import Iterable

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .errors import DecryptError

ENC, PLAIN = "wr-enc:", "wr-plain:"
ENC_1, PLAIN_1 = ENC + "1:", PLAIN + "1:"
NONCE, TAG = 12, 16

RowId = str | int | tuple[str | int, ...]


def reserved(text: str) -> bool:
    return text.startswith((ENC, PLAIN))


def protect_plain(text: str) -> str:
    """`text` as it is stored unencrypted. Not to be applied twice: the result is itself a marked value."""
    return PLAIN_1 + text if reserved(text) else text


def read_plain(stored: str) -> str:
    """The text of a stored value that is not ciphertext."""
    if stored.startswith(PLAIN_1):
        return stored[len(PLAIN_1):]
    if reserved(stored):
        raise DecryptError("a stored value has a mark this version of Wardroom does not know")
    return stored


def pack(*parts: str | bytes) -> bytes:
    """Several strings as one, each after its length, so that no two different lists give the same bytes."""
    out = [len(parts).to_bytes(4, "big")]
    for part in parts:
        raw = part.encode("utf-8") if isinstance(part, str) else part
        out += (len(raw).to_bytes(8, "big"), raw)
    return b"".join(out)


def associated(key_id: str, table: str, row_id: RowId, column: str) -> bytes:
    """The row id is one value, or several for a table whose key has several columns. A number and its decimal text
    are the same id: SQLite and the API do not agree on which of the two an id is."""
    ids: Iterable = row_id if isinstance(row_id, tuple) else (row_id,)
    texts = []
    for part in ids:
        if isinstance(part, bool) or not isinstance(part, (str, int)) or part == "":
            raise ValueError(f"not a row id for {table}.{column}: a value of type {type(part).__name__}")
        texts.append(str(part))
    if not (table and column and texts):
        raise ValueError("a value needs a table, a row id and a column")
    return pack("wardroom/value", "1", key_id, table, column, *texts)


def seal(key: AESGCM, data: bytes, aad: bytes) -> str:
    nonce = os.urandom(NONCE)
    return binascii.b2a_base64(nonce + key.encrypt(nonce, data, aad), newline=False).decode("ascii")


def unseal(key: AESGCM, sealed: str, aad: bytes) -> bytes | None:
    """None when it does not decrypt; what that means is for the caller to say."""
    try:
        raw = binascii.a2b_base64(sealed.encode("ascii"))
    except ValueError:           # binascii.Error and UnicodeEncodeError are both ValueErrors
        return None
    # The decoder skips what is not base64. Only the one spelling that `seal` writes is accepted.
    if len(raw) < NONCE + TAG or binascii.b2a_base64(raw, newline=False).decode("ascii") != sealed:
        return None
    try:
        return key.decrypt(raw[:NONCE], raw[NONCE:], aad)
    except InvalidTag:
        return None


def encrypt(key_id: str, key: AESGCM, table: str, row_id: RowId, column: str, text: str) -> str:
    if not isinstance(text, str):
        raise TypeError(f"{table}.{column}: only text is encrypted, not {type(text).__name__}")
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:
        data = None
    if data is None:             # raised out here: the original error carries the whole text
        raise ValueError(f"{table}.{column}: the text is not valid Unicode (half of a surrogate pair)")
    return f"{ENC_1}{key_id}:{seal(key, data, associated(key_id, table, row_id, column))}"


def key_id_of(stored: str) -> str | None:
    """The key id in a ciphertext; None for a value that is not marked as one."""
    if not stored.startswith(ENC):
        return None
    key_id, colon, _ = stored[len(ENC_1):].partition(":")
    if not stored.startswith(ENC_1) or not colon or not key_id:
        raise DecryptError("a stored value is marked as encrypted, but not in a form this version of Wardroom knows")
    return key_id


def decrypt(key_id: str, key: AESGCM, table: str, row_id: RowId, column: str, stored: str) -> str:
    data = unseal(key, stored[len(ENC_1) + len(key_id) + 1:], associated(key_id, table, row_id, column))
    if data is None:
        raise DecryptError(f"a value of {table}.{column} does not decrypt with key {key_id}: it was changed, cut short or moved")
    return data.decode("utf-8")


BLOB = b"wr-blob:1:"


def encrypt_blob(key_id: str, key: AESGCM, place: str, name: str, data: bytes) -> bytes:
    """The content of a file, bound to where it is kept and its name. Raw bytes rather than base64: files can be large."""
    nonce = os.urandom(NONCE)
    return BLOB + key_id.encode("ascii") + b":" + nonce + key.encrypt(nonce, data, associated(key_id, "file", name, place))


def blob_key_id(stored: bytes) -> str:
    key_id, colon, _ = stored[len(BLOB):len(BLOB) + 80].partition(b":")
    if not stored.startswith(BLOB) or not colon or not key_id.isalnum():
        raise DecryptError("a stored file is not in a form this version of Wardroom knows")
    return key_id.decode("ascii")


def decrypt_blob(key_id: str, key: AESGCM, place: str, name: str, stored: bytes) -> bytes:
    raw = stored[len(BLOB) + len(key_id) + 1:]
    try:
        return key.decrypt(raw[:NONCE], raw[NONCE:], associated(key_id, "file", name, place))
    except (InvalidTag, ValueError):
        raise DecryptError(f"a stored file does not decrypt with key {key_id}: it was changed, cut short or moved") from None
