"""Certificate authorities that tests control: for devices that enroll, and
for devices with an IEEE 802.1AR IDevID.

Tests play the CA: they check a device's certificate request (CSR) and sign
it, with a lifetime that can be as short as a few seconds. Or they play the
manufacturer, and give a device its IDevID: a certificate with the device's
serial number, its HardwareModuleName and no expiry, for a key that may have
been generated in the device's token. `docs/device-identity.md` explains
IDevIDs. A CA can also revoke what it issued, with a signed list (a CRL).

A CA's own key stays in memory and is never written to a file or the
journal.

Needs the `cryptography` package.
"""

from __future__ import annotations

import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID, ObjectIdentifier

from .journal import ExpectationFailed

__all__ = [
    "NO_EXPIRY",
    "CertificateAuthority",
    "HardwareModuleName",
    "Issued",
    "common_name",
    "hardware_module_name",
    "load_csr",
    "serial_number",
]

#: id-on-hardwareModuleName (RFC 4108): the HardwareModuleName in an
#: IDevID's subjectAltName, as an otherName.
ID_ON_HARDWARE_MODULE_NAME = "1.3.6.1.5.5.7.8.4"

#: The hardware type that test IDevIDs get by default: an OID under 2.999,
#: the arc that ITU-T X.660 reserves for examples. A manufacturer would use
#: one under its own enterprise number.
TEST_HARDWARE_TYPE = "2.999.1"

#: The notAfter of a certificate with no expiry: 99991231235959Z
#: (RFC 5280, section 4.1.2.5; IEEE 802.1AR).
NO_EXPIRY = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)

#: The key types IEEE 802.1AR-2018 allows for IDevIDs. A CA signs with
#: SHA-384 if its own key is P-384, and with SHA-256 otherwise.
KEY_TYPES = ("P-256", "P-384", "RSA-2048")


def _generate_key(key_type: str) -> Any:
    if key_type == "P-256":
        return ec.generate_private_key(ec.SECP256R1())
    if key_type == "P-384":
        return ec.generate_private_key(ec.SECP384R1())
    if key_type == "RSA-2048":
        return rsa.generate_private_key(public_exponent=65537, key_size=2048)
    raise ValueError(f"unknown key type {key_type!r}: use one of {', '.join(KEY_TYPES)}")


def _key_type(key: Any) -> str:
    if isinstance(key, ec.EllipticCurvePrivateKey):
        found = {"secp256r1": "P-256", "secp384r1": "P-384"}.get(key.curve.name, key.curve.name)
    elif isinstance(key, rsa.RSAPrivateKey):
        found = f"RSA-{key.key_size}"
    else:
        found = type(key).__name__
    if found not in KEY_TYPES:
        raise ValueError(f"unknown key type {found!r}: use one of {', '.join(KEY_TYPES)}")
    return found


def _key_usage(*, signs_certificates: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not signs_certificates,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=signs_certificates,
        crl_sign=signs_certificates,
        encipher_only=False,
        decipher_only=False,
    )


@dataclass(frozen=True)
class Issued:
    """A certificate chain, and the private key if the CA created it.

    The chain is the certificate, then the CA's certificates up to and
    including the root."""

    chain_pem: bytes
    key_pem: bytes | None = None

    @property
    def certificate(self) -> x509.Certificate:
        """The certificate itself: the first one in the chain."""
        return x509.load_pem_x509_certificate(self.chain_pem)


@dataclass(frozen=True)
class HardwareModuleName:
    """The HardwareModuleName of RFC 4108: the type of the device's hardware,
    as an OID, and its serial number in that type."""

    hw_type: str
    hw_serial: bytes

    def describe(self) -> dict[str, str]:
        """For the records: the serial as text if it is printable ASCII,
        otherwise in hex as `hw_serial_hex`."""
        if self.hw_serial and all(0x20 <= b < 0x7F for b in self.hw_serial):
            return {"hw_type": self.hw_type, "hw_serial": self.hw_serial.decode("ascii")}
        return {"hw_type": self.hw_type, "hw_serial_hex": self.hw_serial.hex()}


class CertificateAuthority:
    """A root CA, or with `issuer`, an intermediate CA that `issuer` signs.

    A manufacturer's PKI is usually a root and an intermediate that issues
    the IDevIDs. The device sends its IDevID and the intermediate, and the
    server trusts only the root:

        root = CertificateAuthority("Manufacturer Root CA")
        idevid_ca = CertificateAuthority("Manufacturer IDevID CA", issuer=root)
        idevid = idevid_ca.issue_idevid("SN-0001")
    """

    certificate: x509.Certificate
    cert_pem: bytes
    #: This CA's certificate, then its issuers' up to the root.
    chain_pem: bytes

    def __init__(self, name: str, *, key_type: str = "P-256", issuer: CertificateAuthority | None = None):
        self.name = name
        """The CA's common name."""
        self.key_type = key_type
        """The type of the CA's key, such as "P-256"."""
        self._key = _generate_key(key_type)
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        signer = issuer or self
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(signer.certificate.subject if issuer else subject)
            .public_key(self._key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(datetime.now(UTC) - timedelta(days=1))
            .not_valid_after(datetime.now(UTC) + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .add_extension(_key_usage(signs_certificates=True), critical=True)
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(self._key.public_key()),
                critical=False,
            )
        )
        if issuer:
            builder = builder.add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer._key.public_key()),
                critical=False,
            )
        self.certificate = builder.sign(signer._key, signer._hash())
        """The CA's certificate, as a `cryptography` object."""
        self.cert_pem = self.certificate.public_bytes(serialization.Encoding.PEM)
        """The CA's certificate as PEM: what a DUT trusts, if this is a root."""
        self.chain_pem = self.cert_pem + (issuer.chain_pem if issuer else b"")
        """The CA's certificate as PEM, then its issuers', up to the root."""
        self._list_number = 0

    @classmethod
    def load(cls, cert_pem: bytes, key_pem: bytes) -> CertificateAuthority:
        """A CA made elsewhere, from its certificate and its private key, such
        as one of `trustme`:

            CertificateAuthority.load(ca.cert_pem.bytes(), ca.private_key_pem.bytes())

        `cert_pem` can go on with its issuers' certificates up to the root,
        for `chain_pem`. The key is one of KEY_TYPES, without a password."""
        ca = cls.__new__(cls)
        ca.certificate = x509.load_pem_x509_certificate(cert_pem)
        ca._key = serialization.load_pem_private_key(key_pem, password=None)
        if ca._key.public_key() != ca.certificate.public_key():
            raise ValueError("the private key is not the certificate's")
        ca.key_type = _key_type(ca._key)
        ca.name = common_name(ca.certificate.subject) or ca.certificate.subject.rfc4514_string()
        ca.cert_pem = ca.certificate.public_bytes(serialization.Encoding.PEM)
        ca.chain_pem = b"".join(
            c.public_bytes(serialization.Encoding.PEM) for c in x509.load_pem_x509_certificates(cert_pem)
        )
        ca._list_number = 0
        return ca

    def issue(self, common_name: str, *, valid_for: timedelta = timedelta(days=1), key_type: str = "P-256") -> Issued:
        """Create a key and a client certificate for it."""
        key = _generate_key(key_type)
        chain = self._sign(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]),
            key.public_key(),
            self._now() + valid_for,
        )
        return Issued(chain, _key_pem(key))

    def issue_idevid(
        self,
        serial_number: str,
        *,
        public_key: Any = None,
        key_type: str = "P-256",
        common_name: str | None = None,
        hw_type: str | None = TEST_HARDWARE_TYPE,
        hw_serial: bytes | str | None = None,
        valid_for: timedelta | None = None,
    ) -> Issued:
        """Issue an IEEE 802.1AR IDevID, as a manufacturer would.

        - The subject has the device's `serial_number` as its serialNumber
          attribute, and a common name: `common_name`, or the serial number.
        - subjectAltName holds the HardwareModuleName: `hw_type` and
          `hw_serial` (by default the serial number). `hw_type=None` leaves
          it out, as 802.1AR allows.
        - notAfter is 99991231235959Z, no expiry, unless `valid_for` is
          given.

        With `public_key`, the certificate is for that key, for example one
        generated in the device's token, and `Issued.key_pem` is None.
        Otherwise the CA creates a key of `key_type` (see KEY_TYPES)."""
        key = None if public_key is not None else _generate_key(key_type)
        subject = x509.Name(
            [
                x509.NameAttribute(NameOID.SERIAL_NUMBER, serial_number),
                x509.NameAttribute(NameOID.COMMON_NAME, common_name or serial_number),
            ]
        )
        extensions: list[tuple[x509.ExtensionType, bool]] = [(_key_usage(signs_certificates=False), True)]
        if hw_type is not None:
            if hw_serial is None:
                hw_serial = serial_number
            if isinstance(hw_serial, str):
                hw_serial = hw_serial.encode()
            name = HardwareModuleName(hw_type, hw_serial)
            other_name = x509.OtherName(ObjectIdentifier(ID_ON_HARDWARE_MODULE_NAME), encode_hardware_module_name(name))
            extensions.append((x509.SubjectAlternativeName([other_name]), False))
        not_after = NO_EXPIRY if valid_for is None else self._now() + valid_for
        chain = self._sign(subject, key.public_key() if key else public_key, not_after, extensions)
        return Issued(chain, _key_pem(key) if key else None)

    def sign_csr(self, csr_pem: bytes, *, valid_for: timedelta) -> Issued:
        """Sign a certificate request as it is. Raises ExpectationFailed if
        the request is not a valid, correctly signed CSR."""
        csr = load_csr(csr_pem)
        return Issued(self._sign(csr.subject, csr.public_key(), self._now() + valid_for))

    def revocation_list(
        self, revoked: Iterable[Issued | x509.Certificate] = (), *, valid_for: timedelta = timedelta(days=1)
    ) -> bytes:
        """This CA's signed list of the certificates it has revoked (a CRL),
        as PEM.

        `revoked` names all of them, each time: the CA remembers none, so a
        certificate left out of the next list is valid again. Without any,
        the list is empty, which a server that checks lists needs too. A
        negative `valid_for` makes a list that has expired.

        For `Mosquitto(revocation_lists=...)`, or a Python `ssl.SSLContext`
        (docs/device-identity.md)."""
        now = self._now()
        expires = now + valid_for
        # Higher than the last one's (RFC 5280, 5.2.3), also of a CA that
        # was loaded twice.
        self._list_number = max(self._list_number + 1, time.time_ns() // 1000)
        builder = (
            x509.CertificateRevocationListBuilder()
            .issuer_name(self.certificate.subject)
            .last_update(min(now, expires - timedelta(hours=1)))
            .next_update(expires)
            .add_extension(x509.CRLNumber(self._list_number), critical=False)
            .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()), critical=False)
        )
        certificates = [c.certificate if isinstance(c, Issued) else c for c in revoked]
        for certificate in dict.fromkeys(certificates):
            try:
                certificate.verify_directly_issued_by(self.certificate)
            except (ValueError, InvalidSignature) as error:
                raise ValueError(
                    f"{certificate.subject.rfc4514_string()} was not issued by {self.name}, so it can't revoke it"
                ) from error
            entry = x509.RevokedCertificateBuilder().serial_number(certificate.serial_number).revocation_date(now)
            builder = builder.add_revoked_certificate(entry.build())
        return builder.sign(self._key, self._hash()).public_bytes(serialization.Encoding.PEM)

    @staticmethod
    def _now() -> datetime:
        # Whole seconds, because certificates store no fractions: the
        # certificate is then valid from now, not from up to 1 s later.
        return datetime.now(UTC).replace(microsecond=0)

    def _hash(self) -> hashes.SHA256 | hashes.SHA384:
        return hashes.SHA384() if self.key_type == "P-384" else hashes.SHA256()

    def _sign(
        self,
        subject: x509.Name,
        public_key: Any,
        not_after: datetime,
        extensions: Sequence[tuple[x509.ExtensionType, bool]] = (),
    ) -> bytes:
        builder = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(self.certificate.subject)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(self._now())
            .not_valid_after(not_after)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()),
                critical=False,
            )
        )
        for extension, critical in extensions:
            builder = builder.add_extension(extension, critical=critical)
        certificate = builder.sign(self._key, self._hash())
        return certificate.public_bytes(serialization.Encoding.PEM) + self.chain_pem


def _key_pem(key: Any) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def load_csr(csr_pem: bytes) -> x509.CertificateSigningRequest:
    """Parse a PEM certificate request and check its signature."""
    try:
        csr = x509.load_pem_x509_csr(csr_pem)
    except ValueError as error:
        raise ExpectationFailed(f"not a PEM certificate request: {error}") from error
    if not csr.is_signature_valid:
        raise ExpectationFailed("the certificate request's signature is not valid")
    return csr


def common_name(name: x509.Name) -> str | None:
    """The common name (CN) in a certificate's subject or issuer, or None."""
    values = name.get_attributes_for_oid(NameOID.COMMON_NAME)
    return str(values[0].value) if values else None


def serial_number(name: x509.Name) -> str | None:
    """The serialNumber attribute of a name, where an IDevID keeps the
    device's serial number. Not the certificate's own serial number."""
    values = name.get_attributes_for_oid(NameOID.SERIAL_NUMBER)
    return str(values[0].value) if values else None


def hardware_module_name(certificate: x509.Certificate) -> HardwareModuleName | None:
    """The first HardwareModuleName in the certificate's subjectAltName, or
    None. Raises ValueError if it is not valid DER."""
    try:
        names = certificate.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound:
        return None
    for other in names.get_values_for_type(x509.OtherName):
        if other.type_id.dotted_string == ID_ON_HARDWARE_MODULE_NAME:
            return decode_hardware_module_name(other.value)
    return None


# HardwareModuleName ::= SEQUENCE { hwType OBJECT IDENTIFIER,
#                                   hwSerialNum OCTET STRING }   (RFC 4108)
# The `cryptography` package keeps an otherName's value as DER, so these
# two functions encode and decode that much DER themselves.

_SEQUENCE, _OID, _OCTET_STRING = 0x30, 0x06, 0x04


def encode_hardware_module_name(name: HardwareModuleName) -> bytes:
    """The DER of a HardwareModuleName, as an otherName's value."""
    return _tlv(_SEQUENCE, _tlv(_OID, _encode_oid(name.hw_type)) + _tlv(_OCTET_STRING, name.hw_serial))


def decode_hardware_module_name(der: bytes) -> HardwareModuleName:
    """Parse the DER of a HardwareModuleName. Raises ValueError if it is
    not one."""
    tag, body, end = _read_tlv(der, 0)
    if tag != _SEQUENCE or end != len(der):
        raise ValueError("HardwareModuleName: expected one SEQUENCE")
    tag, oid, pos = _read_tlv(body, 0)
    if tag != _OID:
        raise ValueError("HardwareModuleName: hwType is not an OBJECT IDENTIFIER")
    tag, serial, pos = _read_tlv(body, pos)
    if tag != _OCTET_STRING or pos != len(body):
        raise ValueError("HardwareModuleName: hwSerialNum is not one OCTET STRING")
    return HardwareModuleName(_decode_oid(oid), serial)


def _tlv(tag: int, body: bytes) -> bytes:
    n = len(body)
    if n < 0x80:
        return bytes([tag, n]) + body
    length = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return bytes([tag, 0x80 | len(length)]) + length + body


def _read_tlv(data: bytes, pos: int) -> tuple[int, bytes, int]:
    if pos + 2 > len(data):
        raise ValueError("DER: truncated")
    tag, first = data[pos], data[pos + 1]
    pos += 2
    if first < 0x80:
        n = first
    else:
        count = first & 0x7F
        if count == 0 or count > 4 or pos + count > len(data):
            raise ValueError("DER: bad length")
        n = int.from_bytes(data[pos : pos + count], "big")
        pos += count
    if pos + n > len(data):
        raise ValueError("DER: truncated")
    return tag, data[pos : pos + n], pos + n


def _encode_oid(dotted: str) -> bytes:
    try:
        arcs = [int(part) for part in dotted.split(".")]
    except ValueError:
        raise ValueError(f"not an OID: {dotted!r}") from None
    if len(arcs) < 2 or arcs[0] > 2 or (arcs[0] < 2 and arcs[1] >= 40) or min(arcs) < 0:
        raise ValueError(f"not an OID: {dotted!r}")
    out = bytearray()
    for arc in [40 * arcs[0] + arcs[1], *arcs[2:]]:
        chunk = [arc & 0x7F]
        arc >>= 7
        while arc:
            chunk.append(0x80 | (arc & 0x7F))
            arc >>= 7
        out.extend(reversed(chunk))
    return bytes(out)


def _decode_oid(body: bytes) -> str:
    if not body or body[-1] & 0x80:
        raise ValueError("DER: bad OBJECT IDENTIFIER")
    arcs, value = [], 0
    for byte in body:
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            arcs.append(value)
            value = 0
    first = min(arcs[0] // 40, 2)
    return ".".join(str(arc) for arc in [first, arcs[0] - 40 * first, *arcs[1:]])
