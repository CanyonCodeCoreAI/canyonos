# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

"""The key of the shared session in the OS keychain, in the entry the CanyonOS
desktop app writes through go-keyring v0.2.8: service `canyonos`, account
`session-key`, password the key in base64. Each OS is reached the way go-keyring
reaches it, with the standard library only: `security` on macOS, `secret-tool` (the
Secret Service) on Linux, the Credential Manager on Windows. A keychain that is
missing, locked, refuses or takes longer than a few seconds counts as no keychain:
the session store then keeps the key in a file."""

import base64
import binascii
import os
import shlex
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from typing import TypeVar

SERVICE = "canyonos"
ACCOUNT = "session-key"
KEY_BYTES = 32
TIMEOUT_SECONDS = 3

_SECURITY = "/usr/bin/security"
_BASE64_PREFIX = "go-keyring-base64:"
_HEX_PREFIX = "go-keyring-encoded:"
_LINUX_ATTRIBUTES = ["username", ACCOUNT, "service", SERVICE]
_WINDOWS_TARGET = f"{SERVICE}:{ACCOUNT}"
_CRED_TYPE_GENERIC = 1
_CRED_PERSIST_LOCAL_MACHINE = 2

_Result = TypeVar("_Result")


def _within_timeout(call: Callable[[], _Result]) -> _Result | None:
    """`call()`'s result, or None when it raises or outlasts the timeout."""
    outcome: list[_Result] = []

    def run() -> None:
        try:
            outcome.append(call())
        except Exception:  # noqa: BLE001 - any keychain failure means "no keychain"
            pass

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(TIMEOUT_SECONDS)
    return outcome[0] if outcome else None


def _run(args: list[str], stdin: str | None = None) -> str | None:
    result = subprocess.run(
        args,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    return result.stdout if result.returncode == 0 else None


def _macos_get() -> str | None:
    stored = _run([_SECURITY, "find-generic-password", "-s", SERVICE, "-wa", ACCOUNT])
    if stored is None:
        return None
    stored = stored.strip()
    if stored.startswith(_HEX_PREFIX):
        return bytes.fromhex(stored[len(_HEX_PREFIX) :]).decode()
    if stored.startswith(_BASE64_PREFIX):
        return base64.b64decode(stored[len(_BASE64_PREFIX) :], validate=True).decode()
    return stored


def _macos_set(password: str) -> bool:
    stored = _BASE64_PREFIX + base64.b64encode(password.encode()).decode()
    command = shlex.join(
        ["add-generic-password", "-U", "-s", SERVICE, "-a", ACCOUNT, "-w", stored]
    )
    return _run([_SECURITY, "-i"], stdin=f"{command}\n") is not None


def _has_secret_service() -> bool:
    return bool(
        shutil.which("secret-tool") and os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    )


def _linux_get() -> str | None:
    if not _has_secret_service():
        return None
    return _run(["secret-tool", "lookup", *_LINUX_ATTRIBUTES])


def _linux_set(password: str) -> bool:
    if not _has_secret_service():
        return False
    label = f"--label=Password for '{ACCOUNT}' on '{SERVICE}'"
    return (
        _run(["secret-tool", "store", label, *_LINUX_ATTRIBUTES], stdin=password)
        is not None
    )


def _credential_type():
    import ctypes
    from ctypes import wintypes

    class Credential(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    return Credential


def _windows_get() -> str | None:
    import ctypes

    credential_type = _credential_type()
    advapi32 = ctypes.windll.advapi32  # type: ignore[attr-defined]
    found = ctypes.POINTER(credential_type)()
    if not advapi32.CredReadW(
        _WINDOWS_TARGET, _CRED_TYPE_GENERIC, 0, ctypes.byref(found)
    ):
        return None
    try:
        credential = found.contents
        return ctypes.string_at(
            credential.CredentialBlob, credential.CredentialBlobSize
        ).decode()
    finally:
        advapi32.CredFree(found)


def _windows_set(password: str) -> bool:
    import ctypes

    credential_type = _credential_type()
    blob = password.encode()
    credential = credential_type()
    credential.Type = _CRED_TYPE_GENERIC
    credential.TargetName = _WINDOWS_TARGET
    credential.UserName = ACCOUNT
    credential.CredentialBlobSize = len(blob)
    buffer = ctypes.create_string_buffer(blob, len(blob))
    credential.CredentialBlob = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte))
    credential.Persist = _CRED_PERSIST_LOCAL_MACHINE
    advapi32 = ctypes.windll.advapi32  # type: ignore[attr-defined]
    return bool(advapi32.CredWriteW(ctypes.byref(credential), 0))


_BY_PLATFORM: dict[str, tuple[Callable[[], str | None], Callable[[str], bool]]] = {
    "darwin": (_macos_get, _macos_set),
    "linux": (_linux_get, _linux_set),
    "win32": (_windows_get, _windows_set),
}


def get() -> bytes | None:
    """The session key the keychain holds, or None when there is no keychain, no
    entry, or the entry is not a key."""
    access = _BY_PLATFORM.get(sys.platform)
    if access is None:
        return None
    password = _within_timeout(access[0])
    if not password:
        return None
    try:
        key = base64.b64decode(password.strip(), validate=True)
    except (binascii.Error, ValueError):
        return None
    return key if len(key) == KEY_BYTES else None


def set(key: bytes) -> bool:
    """Keep `key` in the keychain; return whether it was stored."""
    access = _BY_PLATFORM.get(sys.platform)
    if access is None:
        return False
    password = base64.b64encode(key).decode()
    return bool(_within_timeout(lambda: access[1](password)))
