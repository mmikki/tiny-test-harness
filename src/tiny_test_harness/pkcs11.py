"""PKCS#11 tokens in tests: a SoftHSM2 token for the DUT, and an inspector.

Devices often keep their private keys behind PKCS#11, which fronts a TPM,
OP-TEE or a secure element. In CI, SoftHSM2 stands in for that hardware:
the DUT uses the same PKCS#11 calls, and the harness can check what is in
the token without being able to read any key.

    token = SoftToken(journal, tmp_path / "token")
    token.import_key(key_pem, "factory")          # a key made outside, for setup
    key = token.expect_protected_key("gw-001-1")   # generated in the token, never extractable

A device that uses OpenSSL 3 reaches token keys through pkcs11-provider. A
program that can only load key files, such as Python's ssl module, can load
a PEM file that holds just the key's PKCS#11 URI (uri_pem()).

The harness talks to the token from a short-lived subprocess. A PKCS#11
library reads its configuration once per process, and each test has its own
token. Records hold the objects' security attributes and public key
fingerprints, never key material. The PINs are journal secrets.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .channel import Channel
from .journal import ExpectationFailed, HarnessError, Journal, Record

SOFTHSM_MODULES = (
    "/usr/lib/softhsm/libsofthsm2.so",
    "/usr/lib/x86_64-linux-gnu/softhsm/libsofthsm2.so",
    "/usr/lib/aarch64-linux-gnu/softhsm/libsofthsm2.so",
    "/usr/local/lib/softhsm/libsofthsm2.so",
    "/opt/homebrew/lib/softhsm/libsofthsm2.so",
)
HELPER_TIMEOUT = 30.0
URI_DESCRIPTION = b"PKCS#11 Provider URI v1.0"


def find_provider() -> str:
    """The path of OpenSSL's pkcs11-provider module."""
    import glob

    patterns = (
        "/usr/lib/*/ossl-modules/pkcs11.so",
        "/usr/lib*/ossl-modules/pkcs11.so",
        "/usr/local/lib*/ossl-modules/pkcs11.so",
        "/opt/homebrew/lib/ossl-modules/pkcs11.dylib",
    )
    for pattern in patterns:
        found = glob.glob(pattern)
        if found:
            return found[0]
    raise HarnessError("pkcs11-provider is not installed (ossl-modules/pkcs11.so not found)")


def find_softhsm() -> str:
    for path in SOFTHSM_MODULES:
        if Path(path).exists():
            return path
    raise HarnessError("SoftHSM2 is not installed (libsofthsm2.so not found)")


# --- PKCS#11 URIs in PEM files (the pkcs11-provider format) -------------------


def _der(tag: int, body: bytes) -> bytes:
    n = len(body)
    if n < 128:
        return bytes([tag, n]) + body
    size = (n.bit_length() + 7) // 8
    return bytes([tag, 0x80 | size]) + n.to_bytes(size, "big") + body


def uri_pem(uri: str) -> bytes:
    """A PEM file that stands for a token key: SEQUENCE { VisibleString
    description, UTF8String uri }. OpenSSL with pkcs11-provider loads it as
    the key."""
    blob = _der(0x30, _der(0x1A, URI_DESCRIPTION) + _der(0x0C, uri.encode()))
    body = base64.encodebytes(blob).decode()
    return f"-----BEGIN PKCS#11 PROVIDER URI-----\n{body}-----END PKCS#11 PROVIDER URI-----\n".encode()


def uri_from_pem(pem: bytes) -> str | None:
    """The PKCS#11 URI in a PEM file from uri_pem(), or None for other files."""
    text = pem.decode("ascii", "replace")
    begin, end = "-----BEGIN PKCS#11 PROVIDER URI-----", "-----END PKCS#11 PROVIDER URI-----"
    if begin not in text or end not in text:
        return None
    blob = base64.b64decode(text.split(begin)[1].split(end)[0])
    marker = blob.rfind(b"pkcs11:")
    return blob[marker:].decode() if marker >= 0 else None


def uri_attribute(uri: str, name: str) -> str | None:
    """One attribute of a PKCS#11 URI, such as "object"."""
    path = uri.removeprefix("pkcs11:").split("?")[0]
    for part in path.split(";"):
        key, _, value = part.partition("=")
        if key == name:
            return value
    return None


# --- The token ------------------------------------------------------------------


@dataclass(frozen=True)
class TokenObject:
    """One object in a token: its class, label and security attributes."""

    attributes: dict[str, Any]

    @property
    def kind(self) -> str:
        return self.attributes["class"]

    @property
    def label(self) -> str:
        return self.attributes["label"]

    def __getitem__(self, key: str) -> Any:
        return self.attributes[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self.attributes.get(key, default)


class SoftToken(Channel):
    """A SoftHSM2 token in its own directory, for one test."""

    def __init__(
        self, journal: Journal, workdir: str | Path, *, label: str = "device", name: str = "token",
        module: str | None = None,
    ):  # fmt: skip
        super().__init__(journal, name)
        self.workdir = Path(workdir)
        (self.workdir / "objects").mkdir(parents=True, exist_ok=True)
        self.module = module or find_softhsm()
        self.label = label
        self.config_file = self.workdir / "softhsm2.conf"
        self.config_file.write_text(
            f"directories.tokendir = {self.workdir / 'objects'}\nobjectstore.backend = file\nlog.level = ERROR\n"
        )
        self.pin = secrets.token_hex(8)
        so_pin = secrets.token_hex(8)
        journal.add_secret(self.pin, "token PIN")
        journal.add_secret(so_pin, "token SO PIN")
        self.pin_file = self.workdir / "pin"
        self.pin_file.write_text(self.pin)
        os.chmod(self.pin_file, 0o600)
        result = subprocess.run(
            ["softhsm2-util", "--init-token", "--free", "--label", label,
             "--pin", self.pin, "--so-pin", so_pin],
            env={**os.environ, **self.env}, capture_output=True, text=True, timeout=HELPER_TIMEOUT,
        )  # fmt: skip
        if result.returncode != 0:
            raise HarnessError(f"could not create the token: {result.stderr.strip()}")
        journal.append(
            "lifecycle", "token.created", channel=name,
            attributes={"label": label, "module": Path(self.module).name},
        )  # fmt: skip

    @property
    def env(self) -> dict[str, str]:
        """Environment variables that a process needs to find this token."""
        return {"SOFTHSM2_CONF": str(self.config_file)}

    def uri(self, object_label: str, type: str = "private") -> str:
        return f"pkcs11:token={self.label};object={object_label};type={type}"

    def import_key(self, key_pem: bytes, object_label: str) -> Record:
        """Put a private key made outside the token into it, with its public
        key, as a factory would. The key is marked sensitive and not
        extractable, but the token knows it was not generated there."""
        self._helper("import", key_pem=key_pem.decode(), label=object_label)
        return self.journal.append(
            "lifecycle", "token.key_imported", channel=self.name, direction="outbound",
            attributes={"label": object_label},
        )  # fmt: skip

    def objects(self) -> list[TokenObject]:
        """The token's objects now. Recorded as a token.objects record."""
        found = self._helper("list")
        self._last_snapshot = self.journal.append(
            "lifecycle", "token.objects", channel=self.name, attributes={"objects": found}
        )
        return [TokenObject(attributes) for attributes in found]

    def private_keys(self) -> list[TokenObject]:
        return [o for o in self.objects() if o.kind == "private_key"]

    def expect_protected_key(self, label: str) -> TokenObject:
        """Check that the private key `label` was generated in the token and
        could never leave it: sensitive and not extractable since its
        creation, and local (CKA_LOCAL)."""
        what = f"protected key {label} in the token"
        key = next((o for o in self.private_keys() if o.label == label), None)
        problems = []
        if key is None:
            problems.append("there is no such private key")
        else:
            checks = [
                (key["sensitive"], "it is not sensitive"),
                (not key["extractable"], "it is extractable"),
                (key["always_sensitive"], "it was not sensitive from its creation"),
                (key["never_extractable"], "it was extractable at some time"),
                (key["local"], "it was not generated in the token"),
            ]
            problems = [problem for ok, problem in checks if not ok]
        self._result(not problems, what, self._last_snapshot)
        if problems:
            raise ExpectationFailed(f"{self.name}: key {label}: " + "; ".join(problems))
        assert key is not None
        return key

    def _helper(self, command: str, **arguments: Any) -> Any:
        request = {"module": self.module, "token": self.label, "pin_file": str(self.pin_file), **arguments}
        result = subprocess.run(
            [sys.executable, "-m", "tiny_test_harness.pkcs11", command],
            input=json.dumps(request), env={**os.environ, **self.env},
            capture_output=True, text=True, timeout=HELPER_TIMEOUT,
        )  # fmt: skip
        if result.returncode != 0:
            raise HarnessError(f"token {command} failed: {result.stderr.strip()[-2000:]}")
        return json.loads(result.stdout)


# --- The subprocess side --------------------------------------------------------


def _list(session: Any) -> list[dict[str, Any]]:
    import hashlib

    from pkcs11 import Attribute, ObjectClass
    from pkcs11.util.ec import encode_ec_public_key

    def get(obj: Any, attribute: Any, default: Any = None) -> Any:
        try:
            return obj[attribute]
        except Exception:  # the token may not have the attribute, or refuse it
            return default

    public_keys = {}
    for key in session.get_objects({Attribute.CLASS: ObjectClass.PUBLIC_KEY}):
        try:
            spki = encode_ec_public_key(key)
        except Exception:
            continue
        public_keys[get(key, Attribute.LABEL)] = hashlib.sha256(spki).hexdigest()

    found = []
    for obj in session.get_objects():
        kind = get(obj, Attribute.CLASS)
        entry: dict[str, Any] = {
            "class": {
                ObjectClass.PRIVATE_KEY: "private_key",
                ObjectClass.PUBLIC_KEY: "public_key",
                ObjectClass.CERTIFICATE: "certificate",
                ObjectClass.DATA: "data",
            }.get(kind, str(kind)),  # fmt: skip
            "label": get(obj, Attribute.LABEL),
            "id": (get(obj, Attribute.ID) or b"").hex(),
        }
        if kind in (ObjectClass.PRIVATE_KEY, ObjectClass.PUBLIC_KEY):
            key_type = get(obj, Attribute.KEY_TYPE)
            entry["key_type"] = getattr(key_type, "name", str(key_type))
            entry["public_key_sha256"] = public_keys.get(entry["label"])
        if kind == ObjectClass.PRIVATE_KEY:
            for name, attribute in (
                ("sensitive", Attribute.SENSITIVE), ("extractable", Attribute.EXTRACTABLE),
                ("always_sensitive", Attribute.ALWAYS_SENSITIVE),
                ("never_extractable", Attribute.NEVER_EXTRACTABLE), ("local", Attribute.LOCAL),
                ("private", Attribute.PRIVATE),
            ):  # fmt: skip
                entry[name] = bool(get(obj, attribute, False))
        found.append(entry)
    return sorted(found, key=lambda e: (e["label"] or "", e["class"]))


def _import(session: Any, key_pem: str, label: str) -> None:
    import hashlib

    from cryptography.hazmat.primitives import serialization
    from pkcs11 import Attribute
    from pkcs11.util.ec import decode_ec_private_key, decode_ec_public_key

    key = serialization.load_pem_private_key(key_pem.encode(), password=None)
    private_der = key.private_bytes(
        serialization.Encoding.DER, serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )  # fmt: skip
    public_der = key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    key_id = hashlib.sha1(public_der).digest()
    private = decode_ec_private_key(private_der)
    private.update({Attribute.LABEL: label, Attribute.ID: key_id, Attribute.TOKEN: True,
                    Attribute.PRIVATE: True, Attribute.SENSITIVE: True, Attribute.EXTRACTABLE: False,
                    Attribute.SIGN: True})  # fmt: skip
    public = decode_ec_public_key(public_der)
    public.update({Attribute.LABEL: label, Attribute.ID: key_id, Attribute.TOKEN: True,
                   Attribute.VERIFY: True})  # fmt: skip
    session.create_object(private)
    session.create_object(public)


def _main() -> None:
    import pkcs11

    command = sys.argv[1]
    request = json.load(sys.stdin)
    lib = pkcs11.lib(request["module"])
    token = lib.get_token(token_label=request["token"])
    pin = Path(request["pin_file"]).read_text().strip()
    with token.open(rw=True, user_pin=pin) as session:
        if command == "list":
            print(json.dumps(_list(session)))
        elif command == "import":
            _import(session, request["key_pem"], request["label"])
            print("{}")
        else:
            raise SystemExit(f"unknown command {command!r}")


if __name__ == "__main__":
    _main()
