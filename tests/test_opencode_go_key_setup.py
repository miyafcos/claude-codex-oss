from __future__ import annotations

import importlib.util
import io
import sys
import subprocess
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request

import pytest


ROOT = Path(__file__).resolve().parents[1]
USAGE_URL = "https://opencode.ai/inference/go/v1/usage"
TOKEN = "synthetic-token-for-registration-test"
spec = importlib.util.spec_from_file_location("opencode_go_key_setup_test", ROOT / "scripts" / "setup-opencode-go-key.py")
SETUP = importlib.util.module_from_spec(spec)
spec.loader.exec_module(SETUP)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("target", ["https://example.invalid/collect", "http://example.invalid/collect", "https://opencode.ai/other"])
def test_key_check_refuses_every_redirect(status, target):
    request = Request(USAGE_URL, headers={"Authorization": "Bearer " + TOKEN})
    with pytest.raises(HTTPError):
        SETUP._NoRedirect().redirect_request(request, None, status, "redirect", {}, target)


@pytest.mark.parametrize("status", [200, 201, 302, 401, 403, 429, 503])
def test_registration_requires_http_200_before_saving(monkeypatch, tmp_path, status):
    class Reply(io.BytesIO):
        pass

    class Opener:
        def open(self, request, timeout):
            assert request.get_method() == "GET"
            assert request.full_url == USAGE_URL
            assert request.get_header("Authorization") == "Bearer " + TOKEN
            assert request.get_header("User-agent") == "claude-codex/0.1.0"
            response = Reply()
            response.status = status
            return response

    monkeypatch.setattr(SETUP, "build_opener", lambda handler: Opener())
    calls = []
    target = tmp_path / "opencode-go.dpapi"

    def save(key):
        calls.append(key)
        return target

    monkeypatch.setattr(SETUP, "_save_key", save)
    if status == 200:
        assert SETUP._register_key(TOKEN) == target
        assert calls == [TOKEN]
    else:
        with pytest.raises(ValueError):
            SETUP._register_key(TOKEN)
        assert calls == []


@pytest.mark.skipif(sys.platform != "win32", reason="CurrentUser DPAPI requires Windows")
def test_key_replacement_keeps_an_encrypted_backup_and_sets_staging_acl(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(stdout='"SYNTHETIC\\fixture","S-1-5-21-1000"\n')

    monkeypatch.setattr(subprocess, "run", run)
    creds = SETUP._plugin_module("credentials")
    target = tmp_path / ".claude-codex" / "keys" / "opencode-go.dpapi"
    target.parent.mkdir(parents=True)
    old_secret = "previous-synthetic-key"
    old_ciphertext = creds.protect_key(old_secret)
    target.write_bytes(old_ciphertext)

    assert SETUP._save_key(TOKEN) == target
    assert creds.read_key(target) == TOKEN
    backup, = target.parent.glob(target.name + ".bak-*")
    assert backup.read_bytes() == old_ciphertext and creds.read_key(backup) == old_secret
    assert TOKEN.encode() not in target.read_bytes()
    assert commands[0] == ["whoami.exe", "/user", "/fo", "csv", "/nh"]
    acl = commands[1]
    assert acl[0] == "icacls.exe" and Path(acl[1]).name.startswith(target.name + ".pending-")
    assert acl[2:] == ["/inheritance:r", "/grant:r", "*S-1-5-21-1000:F"]
    assert commands[2] == ["icacls.exe", str(backup), *acl[2:]]
    assert len(commands) == 3


@pytest.mark.skipif(sys.platform != "win32", reason="CurrentUser DPAPI requires Windows")
@pytest.mark.parametrize("failure", ["pending_acl", "backup_acl", "replace"])
def test_failed_key_save_quarantines_encrypted_file_and_keeps_previous_key(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    def run(command, **kwargs):
        if command[0] == "whoami.exe":
            return SimpleNamespace(stdout='"SYNTHETIC\\fixture","S-1-5-21-1000"\n')
        name = Path(command[1]).name
        if (failure == "pending_acl" and ".pending-" in name or failure == "backup_acl" and ".bak-" in name):
            raise subprocess.CalledProcessError(1, command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)
    error = subprocess.CalledProcessError
    if failure == "replace":
        def deny_replace(source, target):
            raise PermissionError("synthetic replacement failure")

        monkeypatch.setattr(SETUP.os, "replace", deny_replace)
        error = PermissionError

    credentials = SETUP._plugin_module("credentials")
    target = tmp_path / ".claude-codex" / "keys" / "opencode-go.dpapi"
    target.parent.mkdir(parents=True)
    old_ciphertext = credentials.protect_key("previous-synthetic-key")
    target.write_bytes(old_ciphertext)

    with pytest.raises(error):
        SETUP._save_key(TOKEN)

    assert target.read_bytes() == old_ciphertext
    assert list(target.parent.glob(target.name + ".pending-*")) == []
    quarantine, = target.parent.glob(target.name + ".quarantine-*")
    assert credentials.read_key(quarantine) == TOKEN and TOKEN.encode() not in quarantine.read_bytes()
