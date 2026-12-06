"""A certificate authority that tests control, for devices that enroll.

Tests play the CA: they check a device's certificate request (CSR) and sign
it, with a lifetime that can be as short as a few seconds. The CA's own key
stays in memory and is never written to a file or the journal.

Needs the `cryptography` package.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from .journal import ExpectationFailed


@dataclass(frozen=True)
class Issued:
    """A certificate chain, and the private key if the CA created it."""

    chain_pem: bytes
    key_pem: bytes | None = None

    @property
    def certificate(self) -> x509.Certificate:
        return x509.load_pem_x509_certificate(self.chain_pem)


class CertificateAuthority:
    def __init__(self, name: str):
        self.name = name
        self._key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
        now = datetime.now(UTC)
        self.certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(subject)
            .public_key(self._key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
            .add_extension(
                x509.KeyUsage(
                    digital_signature=False,
                    content_commitment=False,
                    key_encipherment=False,
                    data_encipherment=False,
                    key_agreement=False,
                    key_cert_sign=True,
                    crl_sign=True,
                    encipher_only=False,
                    decipher_only=False,
                ),
                critical=True,
            )  # fmt: skip
            .add_extension(
                x509.SubjectKeyIdentifier.from_public_key(self._key.public_key()),
                critical=False,
            )
            .sign(self._key, hashes.SHA256())
        )
        self.cert_pem = self.certificate.public_bytes(serialization.Encoding.PEM)

    def issue(self, common_name: str, *, valid_for: timedelta = timedelta(days=1)) -> Issued:
        """Create a key and a client certificate for it."""
        key = ec.generate_private_key(ec.SECP256R1())
        chain = self._sign(
            x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)]),
            key.public_key(),
            valid_for,
        )
        key_pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        return Issued(chain, key_pem)

    def sign_csr(self, csr_pem: bytes, *, valid_for: timedelta) -> Issued:
        """Sign a certificate request as it is. Raises ExpectationFailed if
        the request is not a valid, correctly signed CSR."""
        csr = load_csr(csr_pem)
        return Issued(self._sign(csr.subject, csr.public_key(), valid_for))

    def _sign(self, subject: x509.Name, public_key, valid_for: timedelta) -> bytes:
        # Whole seconds, because certificates store no fractions: the
        # certificate is then valid from now, not from up to 1 s later.
        now = datetime.now(UTC).replace(microsecond=0)
        certificate = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(self.certificate.subject)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(now)
            .not_valid_after(now + valid_for)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CLIENT_AUTH]), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key()),
                critical=False,
            )
            .sign(self._key, hashes.SHA256())
        )
        return certificate.public_bytes(serialization.Encoding.PEM) + self.cert_pem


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
    values = name.get_attributes_for_oid(NameOID.COMMON_NAME)
    return str(values[0].value) if values else None
