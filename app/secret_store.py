"""Encrypted local credentials: Windows DPAPI or a separate Linux server key.

Only encrypted bytes are written to disk. The browser never receives a
saved token; it can only replace or remove one through localhost endpoints.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import stat
import tempfile

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .account_registry import valid_token_account_id
from .config import BASE_DIR, get_settings


STORE_DIR = BASE_DIR / ".local_secrets"
SERVER_PREFIX = b"WBCRM-AESGCM-v1\x00"


class TokenStoreError(RuntimeError):
    pass


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]


def _blob(data: bytes) -> tuple[_DataBlob, object]:
    buffer = ctypes.create_string_buffer(data)
    return _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))), buffer


def _dpapi(data: bytes, account_id: str, *, protect: bool) -> bytes:
    if os.name != "nt":
        return _server_secret(data, account_id, protect=protect)
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    function = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    function.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_wchar_p if protect else ctypes.c_void_p,
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(_DataBlob),
    ]
    function.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    source, source_buffer = _blob(data)
    entropy, entropy_buffer = _blob(("WB Chat CRM:" + account_id).encode("utf-8"))
    output = _DataBlob()
    _keep_alive = (source_buffer, entropy_buffer)
    description = "WB Chat CRM API token" if protect else None
    if not function(ctypes.byref(source), description, ctypes.byref(entropy), None, None, 1, ctypes.byref(output)):
        raise TokenStoreError("windows_dpapi_failed")
    try:
        return ctypes.string_at(output.pbData, output.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(output.pbData, ctypes.c_void_p))


def _server_secret(data: bytes, account_id: str, *, protect: bool) -> bytes:
    configured = get_settings().server_secret_key_file
    if not configured:
        raise TokenStoreError("server_secret_key_required")
    try:
        with Path(configured).open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise TokenStoreError("server_secret_key_not_regular")
            if os.name != "nt" and (info.st_mode & 0o077 or info.st_uid != os.geteuid()):
                raise TokenStoreError("server_secret_key_permissions")
            key = stream.read(33)
    except OSError as exc:
        raise TokenStoreError("server_secret_key_unavailable") from exc
    if len(key) != 32:
        raise TokenStoreError("server_secret_key_invalid")
    cipher = AESGCM(key)
    context = ("WB Chat CRM:" + account_id).encode("utf-8")
    if protect:
        nonce = os.urandom(12)
        return SERVER_PREFIX + nonce + cipher.encrypt(nonce, data, context)
    if not data.startswith(SERVER_PREFIX) or len(data) < len(SERVER_PREFIX) + 28:
        raise TokenStoreError("server_secret_wrong_format")
    payload = data[len(SERVER_PREFIX):]
    try:
        return cipher.decrypt(payload[:12], payload[12:], context)
    except InvalidTag as exc:
        raise TokenStoreError("server_secret_decryption_failed") from exc


def _token_path(account_id: str, root: Path | None = None) -> Path:
    if not valid_token_account_id(account_id):
        raise TokenStoreError("unknown_account")
    configured = get_settings().local_secret_directory
    return (root or (Path(configured) if configured else STORE_DIR)) / f"{account_id}.dpapi"


def save_token(account_id: str, token: str, *, root: Path | None = None) -> None:
    cleaned = token.strip()
    if not cleaned or len(cleaned) > 20_000 or "\n" in cleaned or "\r" in cleaned:
        raise TokenStoreError("invalid_token")
    destination = _token_path(account_id, root)
    encrypted = _dpapi(cleaned.encode("utf-8"), account_id, protect=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".wb-token-", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encrypted)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_token(account_id: str, *, root: Path | None = None) -> str | None:
    path = _token_path(account_id, root)
    if not path.exists():
        return None
    try:
        return _dpapi(path.read_bytes(), account_id, protect=False).decode("utf-8")
    except (OSError, UnicodeError, TokenStoreError) as exc:
        raise TokenStoreError("stored_token_unavailable") from exc


def delete_token(account_id: str, *, root: Path | None = None) -> None:
    _token_path(account_id, root).unlink(missing_ok=True)
