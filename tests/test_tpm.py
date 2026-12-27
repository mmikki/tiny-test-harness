"""Tests of the software TPM's token (tpm.py) that SoftHSM2 has no part in.
What both tokens do is tested in test_pkcs11.py, against each of them."""

from __future__ import annotations

import shutil
import socket
import subprocess

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from tiny_test_harness import HarnessError, tpm
from tiny_test_harness.tcp_proxy import reserve
from tiny_test_harness.tpm import TpmToken


def test_a_token_runs_its_own_tpm_and_stops_it(journal, tmp_path):
    start = journal.last_seq
    with TpmToken(journal, tmp_path / "token") as token:
        processes = list(token._processes)
        assert [p.args[0] for p in processes] == ["swtpm", "dbus-daemon", "tpm2-abrmd"]
        assert set(token.env) == {"TPM2_PKCS11_STORE", "TPM2_PKCS11_TCTI", "TPM2TOOLS_TCTI", "DBUS_SESSION_BUS_ADDRESS"}
        # tpm2-tools reach the TPM through the token's resource manager.
        subprocess.run(["tpm2_getrandom", "8"], env=token.env, check=True, capture_output=True)
        ports = [reserved.getsockname()[1] for reserved in token._ports]
        assert ports == [ports[0], ports[0] + 1]
    assert all(p.poll() is not None for p in processes)
    assert token._ports == ()  # its ports are free again
    [created] = [r for r in journal.records(start) if r.type == "token.created"]
    assert created.attributes == {"label": "device", "module": "libtpm2_pkcs11.so", "tpm": "swtpm"}
    token.close()  # a second close does nothing


def test_its_pin_is_a_secret_and_only_ec_and_rsa_keys_are_imported(journal, tmp_path):
    with TpmToken(journal, tmp_path / "token") as token:
        assert token.pin not in str(journal.append("message", "note", attributes={"pin": token.pin}).attributes)
        key = ed25519.Ed25519PrivateKey.generate()
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())  # fmt: skip
        with pytest.raises(ValueError, match="imports EC and RSA keys"):
            token.import_key(pem, "ed")


def test_missing_software_is_a_harness_error(journal, tmp_path, monkeypatch):
    monkeypatch.setattr(tpm, "TPM2_PKCS11_MODULES", (str(tmp_path / "none.so"),))
    with pytest.raises(HarnessError, match="tpm2-pkcs11 is not installed"):
        tpm.find_tpm2_pkcs11()
    monkeypatch.setattr(tpm.shutil, "which", lambda tool: None if tool == "swtpm" else "/usr/bin/" + tool)
    with pytest.raises(HarnessError, match="TpmToken needs swtpm"):
        TpmToken(journal, tmp_path / "token")


def test_a_tpm_that_cannot_start_is_a_harness_error_and_leaves_nothing_running(journal, tmp_path, monkeypatch):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        monkeypatch.setattr(tpm, "_reserve_port_pair", lambda: (taken, reserve()))
        started: list[subprocess.Popen] = []
        spawn = TpmToken._spawn

        def spawn_and_keep(self, command, env=None):
            spawn(self, command, env)
            started.append(self._processes[-1])

        monkeypatch.setattr(TpmToken, "_spawn", spawn_and_keep)
        # The error holds what swtpm said, as the log is gone with a CI job's files.
        with pytest.raises(HarnessError, match=r"(?s)swtpm exited with code .* ready: .*Address already in use"):
            TpmToken(journal, tmp_path / "token")
    assert started and all(p.poll() is not None for p in started)


def test_a_tpm_that_starts_slowly_is_waited_for(journal, tmp_path, monkeypatch):
    # tpm2-abrmd ends at once, with code 74, if swtpm doesn't listen yet.
    slow = tmp_path / "bin" / "swtpm"
    slow.parent.mkdir()
    slow.write_text(f'#!/bin/sh\nsleep 1\nexec {shutil.which("swtpm")} "$@"\n')
    slow.chmod(0o755)
    monkeypatch.setenv("PATH", str(slow.parent), prepend=":")
    with TpmToken(journal, tmp_path / "token") as token:
        subprocess.run(["tpm2_getrandom", "8"], env=token.env, check=True, capture_output=True)


def test_a_tool_that_fails_is_a_harness_error(journal, tmp_path):
    with (
        TpmToken(journal, tmp_path / "token") as token,
        pytest.raises(HarnessError, match="tpm2_getcap nonsense failed"),
    ):
        token._tool(["tpm2_getcap", "nonsense"])
