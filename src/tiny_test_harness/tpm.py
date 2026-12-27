"""A PKCS#11 token on a software TPM: a device's TPM 2.0 key store, in CI.

    with TpmToken(journal, tmp_path / "token") as token:
        token.provision_idevid(idevid_ca, "SN-0001")
        device = DutProcess(journal, command, env=token.env)

A TpmToken is a SoftToken (pkcs11.py) with a TPM below it: the same
methods generate keys, write certificates, provision an IDevID and inspect
what the token holds. Each token has its own stack, for one test:

    swtpm (TPM 2.0) <- tpm2-abrmd (resource manager) <- tpm2-pkcs11 <- the DUT
                       on a private D-Bus session bus

tpm2-abrmd stands in for the kernel's resource manager, /dev/tpmrm0 on a
device. Without one, the TPM's few object slots fill up, and only one
process can use the TPM at a time. A process finds the token through `env`.

What differs from SoftHSM2:
- **Keys can decrypt.** tpm2-pkcs11 creates every key able to encrypt and
  decrypt as well as sign, and refuses a template that says otherwise,
  with an error that names CKA_VERIFY rather than the attributes that
  differ. Keys are generated with CKA_ENCRYPT and CKA_DECRYPT, so a test
  can't check that a key only signs.
- **Importing a key goes through tpm2_ptool:** tpm2-pkcs11 refuses a
  private key through PKCS#11 (C_CreateObject). tpm2_ptool leaves the key
  extractable, so the harness then marks it unextractable, and, as with
  SoftHSM2, the token knows it was not generated there.
- **Starting takes about a second,** for the TPM, the bus, the resource
  manager and the token.

It needs swtpm, tpm2-abrmd, dbus-daemon, tpm2-pkcs11 with its tpm2_ptool,
and tpm2-tools; on Debian: swtpm tpm2-tools libtpm2-pkcs11-1
libtpm2-pkcs11-tools libtss2-tcti-swtpm0t64 tpm2-abrmd libtss2-tcti-tabrmd0
dbus-daemon.
"""

from __future__ import annotations

import os
import secrets
import shutil
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .channel import Channel
from .journal import HarnessError, Journal, Record
from .pkcs11 import HELPER_TIMEOUT, SoftToken
from .tcp_proxy import connect, reserve

__all__ = ["TpmToken"]

TPM2_PKCS11_MODULES = (
    "/usr/lib/x86_64-linux-gnu/pkcs11/libtpm2_pkcs11.so",
    "/usr/lib/aarch64-linux-gnu/pkcs11/libtpm2_pkcs11.so",
    "/usr/lib/pkcs11/libtpm2_pkcs11.so",
    "/usr/local/lib/libtpm2_pkcs11.so",
)
TOOLS = ("swtpm", "tpm2-abrmd", "dbus-daemon", "tpm2_ptool", "tpm2_getcap")
START_TIMEOUT = 10.0
STOP_TIMEOUT = 5.0


def find_tpm2_pkcs11() -> str:
    for path in TPM2_PKCS11_MODULES:
        if Path(path).exists():
            return path
    raise HarnessError("tpm2-pkcs11 is not installed (libtpm2_pkcs11.so not found)")


def _reserve_port_pair() -> tuple[socket.socket, socket.socket]:
    """Two TCP ports in a row, kept for swtpm (tcp_proxy.reserve): it takes
    its control channel on port + 1."""
    for _ in range(100):
        first = reserve()
        try:
            return first, reserve(first.getsockname()[1] + 1)
        except (OSError, OverflowError):  # pragma: no cover - the next port is rarely taken, or past the last
            first.close()
    raise HarnessError("no free pair of TCP ports for swtpm")  # pragma: no cover


def _listens(port: int) -> bool:
    """Whether a server on this computer accepts connections on the port."""
    try:
        connect(("127.0.0.1", port), timeout=1).close()
    except OSError:
        return False
    return True


class TpmToken(SoftToken):
    """A tpm2-pkcs11 token on its own software TPM, for one test. Use it as a
    context manager, or call close(): that stops the TPM and its helpers."""

    _generate_options = {"decrypt": True}

    def __init__(
        self, journal: Journal, workdir: str | Path, *, label: str = "device", name: str = "token",
        module: str | None = None,
    ):  # fmt: skip
        Channel.__init__(self, journal, name)  # not SoftToken's: no SoftHSM2 here
        missing = [tool for tool in TOOLS if shutil.which(tool) is None]
        if missing:
            raise HarnessError(f"TpmToken needs {', '.join(missing)}: see tiny_test_harness/tpm.py")
        self.workdir = Path(workdir)
        """The folder that holds all of the token's files, and the TPM's state in
        `tpm-state`."""
        self.module = module or find_tpm2_pkcs11()
        """The path of the PKCS#11 library that a DUT loads."""
        self.label = label
        """The token's label, which PKCS#11 URIs call `token`."""
        self._processes: list[subprocess.Popen[bytes]] = []
        self._ports: tuple[socket.socket, ...] = ()
        state = self.workdir / "tpm-state"
        self.store = self.workdir / "store"
        """The folder of tpm2-pkcs11's database, which `env` points to."""
        state.mkdir(parents=True, exist_ok=True)
        self.store.mkdir(exist_ok=True)
        self._bus_address = ""
        self._tcti = ""
        so_pin = self._make_pins()
        try:
            self._ports = _reserve_port_pair()
            port = self._ports[0].getsockname()[1]
            self._spawn(
                ["swtpm", "socket", "--tpm2", "--tpmstate", f"dir={state}",
                 "--server", f"type=tcp,port={port},bindaddr=127.0.0.1",
                 "--ctrl", f"type=tcp,port={port + 1},bindaddr=127.0.0.1",
                 "--flags", "not-need-init,startup-clear"],
            )  # fmt: skip
            # tpm2-abrmd doesn't try again: it ends if swtpm doesn't listen yet.
            self._await(lambda: _listens(port) and _listens(port + 1), "the software TPM")
            bus = self.workdir / "bus"
            self._bus_address = f"unix:path={bus}"
            self._spawn(["dbus-daemon", "--session", "--nofork", f"--address={self._bus_address}"])
            self._await(bus.exists, "the D-Bus session bus")
            bus_name = f"com.intel.tss2.Tabrmd.t{secrets.token_hex(4)}"
            abrmd = ["tpm2-abrmd", "--session", f"--dbus-name={bus_name}", f"--tcti=swtpm:host=127.0.0.1,port={port}"]
            if os.geteuid() == 0:
                abrmd.append("--allow-root")
            self._spawn(abrmd, env={"DBUS_SESSION_BUS_ADDRESS": self._bus_address})
            self._tcti = f"tabrmd:bus_name={bus_name},bus_type=session"
            self._await(
                lambda: self._tool(["tpm2_getcap", "properties-fixed"], check=False) == 0, "the TPM, through tpm2-abrmd"
            )
            self._tool(["tpm2_ptool", "init", "--path", str(self.store)])
            self._tool(["tpm2_ptool", "addtoken", "--pid=1", f"--label={label}", f"--userpin={self.pin}",
                        f"--sopin={so_pin}", "--path", str(self.store)])  # fmt: skip
        except BaseException:
            self.close()
            raise
        journal.append(
            "lifecycle", "token.created", channel=name,
            attributes={"label": label, "module": Path(self.module).name, "tpm": "swtpm"},
        )  # fmt: skip

    def __enter__(self) -> TpmToken:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @property
    def env(self) -> dict[str, str]:
        """Environment variables that a process needs to find this token."""
        return {
            "TPM2_PKCS11_STORE": str(self.store),
            "TPM2_PKCS11_TCTI": self._tcti,
            "TPM2TOOLS_TCTI": self._tcti,
            "DBUS_SESSION_BUS_ADDRESS": self._bus_address,
        }

    def import_key(self, key_pem: bytes, object_label: str) -> Record:
        """Put a private key made outside the token into it, with its public
        key, as a factory would, through tpm2_ptool. Its CKA_ID is the SHA-1
        of its public key, as SoftToken's."""
        import hashlib

        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec, rsa

        key = serialization.load_pem_private_key(key_pem, password=None)
        if not isinstance(key, ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey):
            raise ValueError("the TPM token imports EC and RSA keys")
        spki = key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
        )
        key_file = self.workdir / f"import-{secrets.token_hex(4)}.pem"
        key_file.touch(mode=0o600)
        key_file.write_bytes(
            key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                              serialization.NoEncryption())
        )  # fmt: skip
        algorithm = "ecc" if isinstance(key, ec.EllipticCurvePrivateKey) else "rsa"
        try:
            self._tool(["tpm2_ptool", "import", f"--label={self.label}", f"--key-label={object_label}",
                        f"--id={hashlib.sha1(spki).hexdigest()}", f"--userpin={self.pin}",
                        f"--privkey={key_file}", f"--algorithm={algorithm}",
                        "--path", str(self.store)])  # fmt: skip
        finally:
            key_file.unlink()
        self._helper("protect", label=object_label)  # tpm2_ptool leaves it extractable
        return self.journal.append(
            "lifecycle", "token.key_imported", channel=self.name, direction="outbound",
            attributes={"label": object_label},
        )  # fmt: skip

    def close(self) -> None:
        """Stop the resource manager, the bus and the TPM. The token's store
        stays in `workdir`."""
        for process in reversed(self._processes):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=STOP_TIMEOUT)
                except subprocess.TimeoutExpired:  # pragma: no cover - each stops at SIGTERM
                    process.kill()
                    process.wait()
        self._processes.clear()
        for reserved in self._ports:
            reserved.close()
        self._ports = ()

    def _spawn(self, command: list[str], env: dict[str, str] | None = None) -> None:
        """Start a helper. Its output goes to a log file in `workdir`."""
        with open(self.workdir / f"{Path(command[0]).name}.log", "w") as log:
            self._processes.append(subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                env={**os.environ, **(env or {})},
            ))  # fmt: skip

    def _tool(self, command: list[str], *, check: bool = True) -> int:
        result = subprocess.run(
            command, env={**os.environ, **self.env}, capture_output=True, text=True, timeout=HELPER_TIMEOUT
        )
        if check and result.returncode != 0:
            raise HarnessError(f"{command[0]} {command[1]} failed: {result.stderr.strip()[-2000:]}")
        return result.returncode

    def _await(self, ready: Callable[[], Any], what: str) -> None:
        deadline = time.monotonic() + START_TIMEOUT
        while not ready():
            for process in self._processes:
                if process.poll() is not None:
                    args: Any = process.args  # the command list _spawn() gave
                    log = (self.workdir / f"{Path(args[0]).name}.log").read_text(errors="replace").strip()
                    raise HarnessError(
                        f"{args[0]} exited with code {process.returncode} before {what} was ready: {log[-2000:]}"
                    )
            if time.monotonic() > deadline:  # pragma: no cover - the stack starts in about a second
                raise HarnessError(f"{what} was not ready after {START_TIMEOUT:g} s")
            time.sleep(0.05)
