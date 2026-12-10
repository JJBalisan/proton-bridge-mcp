"""Tests for credential resolution: macOS Keychain, Windows Credential Manager,
then the PROTON_BRIDGE_PASS env var.

The dispatch tests stub the OS stores. The round-trip test at the bottom
talks to the real Windows Credential Manager and runs only on Windows; it
writes, reads and deletes a throwaway generic credential with a random
target name and a dummy value.
"""
from __future__ import annotations

import sys
import uuid

import pytest

import proton_bridge_mcp as pbm


@pytest.fixture
def user(monkeypatch):
    monkeypatch.setattr(pbm, "BRIDGE_USER", "me@example.com")
    monkeypatch.setattr(pbm, "KEYCHAIN_SERVICE", "proton_bridge_mcp")
    monkeypatch.delenv("PROTON_BRIDGE_PASS", raising=False)
    return "me@example.com"


def _fail(*_a, **_k):
    raise AssertionError("wrong credential store consulted")


class TestResolvePasswordDispatch:
    def test_windows_uses_credential_manager(self, monkeypatch, user):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(pbm, "_keychain_password", _fail)
        seen = []

        def fake(service, account):
            seen.append((service, account))
            return "from-wincred"

        monkeypatch.setattr(pbm, "_wincred_password", fake)
        assert pbm._resolve_password() == "from-wincred"
        assert seen == [("proton_bridge_mcp", user)]

    def test_macos_uses_keychain(self, monkeypatch, user):
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(pbm, "_wincred_password", _fail)
        monkeypatch.setattr(pbm, "_keychain_password", lambda s, a: "from-keychain")
        assert pbm._resolve_password() == "from-keychain"

    def test_windows_falls_back_to_env(self, monkeypatch, user):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(pbm, "_wincred_password", lambda s, a: None)
        monkeypatch.setenv("PROTON_BRIDGE_PASS", "from-env")
        assert pbm._resolve_password() == "from-env"

    def test_windows_error_names_cmdkey(self, monkeypatch, user):
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(pbm, "_wincred_password", lambda s, a: None)
        with pytest.raises(RuntimeError) as exc:
            pbm._resolve_password()
        msg = str(exc.value)
        assert "cmdkey /generic:proton_bridge_mcp /user:me@example.com /pass" in msg
        assert "security add-generic-password" not in msg


class TestWincredLookup:
    """_wincred_password picks the entry the same way `keyring` does: target
    = service when its UserName matches, else target = "account@service"."""

    def test_plain_target_with_matching_user(self, monkeypatch):
        store = {"svc": ("me@example.com", "pw1")}
        monkeypatch.setattr(pbm, "_wincred_read", store.get)
        assert pbm._wincred_password("svc", "me@example.com") == "pw1"

    def test_plain_target_with_other_user_uses_compound(self, monkeypatch):
        store = {
            "svc": ("someone@else.com", "wrong"),
            "me@example.com@svc": ("me@example.com", "pw2"),
        }
        monkeypatch.setattr(pbm, "_wincred_read", store.get)
        assert pbm._wincred_password("svc", "me@example.com") == "pw2"

    def test_plain_target_with_other_user_and_no_compound(self, monkeypatch):
        store = {"svc": ("someone@else.com", "wrong")}
        monkeypatch.setattr(pbm, "_wincred_read", store.get)
        assert pbm._wincred_password("svc", "me@example.com") is None

    def test_user_match_is_case_insensitive(self, monkeypatch):
        store = {"svc": ("Me@Example.com", "pw3")}
        monkeypatch.setattr(pbm, "_wincred_read", store.get)
        assert pbm._wincred_password("svc", "me@example.com") == "pw3"

    def test_nothing_stored(self, monkeypatch):
        monkeypatch.setattr(pbm, "_wincred_read", lambda t: None)
        assert pbm._wincred_password("svc", "me@example.com") is None

    def test_reader_error_returns_none(self, monkeypatch):
        def boom(_t):
            raise OSError("no advapi32")

        monkeypatch.setattr(pbm, "_wincred_read", boom)
        assert pbm._wincred_password("svc", "me@example.com") is None

    def test_off_windows_reader_returns_none(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "linux")
        assert pbm._wincred_read("anything") is None


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows Credential Manager")
def test_wincred_round_trip():
    import ctypes
    from ctypes import wintypes

    target = f"proton_bridge_mcp_test_{uuid.uuid4().hex}"
    secret = "dummy-not-a-real-password-é"
    blob = secret.encode("utf-16-le")

    class CREDENTIALW(ctypes.Structure):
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

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    buf = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
    cred = CREDENTIALW(
        Type=1,  # CRED_TYPE_GENERIC
        TargetName=target,
        CredentialBlobSize=len(blob),
        CredentialBlob=ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)),
        Persist=1,  # CRED_PERSIST_SESSION
        UserName="me@example.com",
    )
    assert advapi32.CredWriteW(ctypes.byref(cred), 0), ctypes.get_last_error()
    try:
        assert pbm._wincred_read(target) == ("me@example.com", secret)
        assert pbm._wincred_password(target, "me@example.com") == secret
    finally:
        advapi32.CredDeleteW(target, 1, 0)
    assert pbm._wincred_read(target) is None
