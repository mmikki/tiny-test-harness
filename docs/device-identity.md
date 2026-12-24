# Device identity: IEEE 802.1AR IDevIDs

Many devices prove who they are with a certificate that the manufacturer
gave them at the factory. IEEE 802.1AR, "Secure Device Identity", standardises
that certificate: it calls it the **IDevID**, the initial device identifier.
This page explains what an IDevID is and how a server uses it to decide who a
device is and what it may do. It then shows how to test a device that has
one.

## 1. What an IDevID is

At the factory, each device gets:

- **A key pair, made inside the device's secure storage:** a secure element,
  a TPM or a trusted execution environment. The private key never leaves
  it. The device asks the storage to sign, usually through PKCS#11.
- **A certificate for that key, the IDevID,** issued by the manufacturer's
  CA. It names the device, and it stays valid for the device's whole life.

The manufacturer runs a small PKI: a root CA kept offline, and an
intermediate CA that issues the IDevIDs.

```
Manufacturer Root CA          trusted by the servers the device connects to
  └─ Manufacturer IDevID CA   sent by the device with its IDevID
       └─ IDevID              one per device, key in its secure storage
```

## 2. What is in an IDevID

An IDevID is an ordinary X.509 certificate. 802.1AR adds a few
conventions, so that any server can read the device's identity the same
way:

| Field | In an IDevID | Why |
|---|---|---|
| Subject `serialNumber` | The device's serial number, for example `SN-0001` | The identity a person can read: the number on the device's label. |
| subjectAltName `hardwareModuleName` | The hardware type, as an OID, and the serial number in that type (RFC 4108) | The identity a program can rely on: the OID says which product the serial number belongs to, so two products' serial numbers can't collide. |
| `notAfter` | `99991231235959Z`: no expiry | A device may sit in a warehouse for years, and its identity can't be renewed from the factory. Trust in it ends by revoking it, not by a date. |
| Key | ECDSA P-256 or P-384, or RSA-2048 | The key types 802.1AR-2018 allows. |
| Key usage | Digital signature only | The key signs TLS handshakes. It never issues certificates. |

A server that checks dates must accept the year 9999. RFC 5280 defines that
value as "no well-defined expiration date", and TLS libraries accept it, but
a device's own code that compares dates may not.

## 3. Authentication and authorisation

A server that receives a device's connection answers two questions.

**Authentication: is this really the device the certificate names?** In the
TLS handshake, the device sends its IDevID and the IDevID CA's certificate,
and signs the handshake with its private key. The server checks that:
- the chain leads to a root it trusts, the manufacturer's root, so the
  manufacturer issued the certificate;
- the signature is valid, so the device holds the key. Since the key can't
  leave the device's secure storage, a copy of the certificate alone is
  useless to anyone else.

The server needs to trust only the manufacturer's root, not every device.
A new device is trusted from its first connection, which is how cloud
services' just-in-time registration works.

**Authorisation: what may this device do?** Authentication gives the server
an identity it can trust. The server then maps that identity to
permissions, usually by one field of the certificate:
- **Mosquitto,** with `use_identity_as_username`, uses the common name as the
  user name, and its ACL file grants topics by user name, for example
  `pattern readwrite devices/%u/#`. Each device then reaches only its own
  topics. `Mosquitto(..., acl=[...])` gives the harness's broker such
  rules, and `broker.reload(acl=[...])` changes them while devices are
  connected, as a cloud does when it releases or holds a device.
- **Cloud IoT services** let policies refer to certificate fields, such as
  the subject's serial number, to grant each device its own resources.

So the identity fields matter beyond the handshake. A test should check that
the device presents the identity the server's rules expect.

**One identity for life has a cost:** anyone who sees the IDevID can
recognise the device wherever it connects. 802.1AR therefore expects the
device to get a second, local identity for everyday use, the LDevID, from
its owner. Many IoT devices use the IDevID directly, which is simpler, and
accept that cost.

## 4. Testing a device that has one

`tiny_test_harness.pki` plays the manufacturer:

```python
from tiny_test_harness.pki import CertificateAuthority

root = CertificateAuthority("Test Manufacturer Root CA")
idevid_ca = CertificateAuthority("Test Manufacturer IDevID CA", issuer=root)

issued = idevid_ca.issue_idevid("SN-0001")
issued.chain_pem    # the IDevID, the IDevID CA and the root, in PEM
issued.key_pem      # its private key: import it into the device's token
```

- **`key_type`** chooses `"P-256"` (the default), `"P-384"` or `"RSA-2048"`,
  for both CAs and IDevIDs. A P-384 CA signs with SHA-384.
- **`public_key`** issues the IDevID for a key that already exists, for
  example one generated in the device's token. `issued.key_pem` is then
  `None`.
- **`common_name`** sets the subject's common name. By default it is the
  serial number, so Mosquitto's user name is the serial number.
- **`hw_type` and `hw_serial`** set the HardwareModuleName. By default they
  are `2.999.1`, an OID under the arc reserved for examples, and the serial
  number. `hw_type=None` leaves the HardwareModuleName out.
- **`valid_for`** gives the IDevID a lifetime instead of no expiry, to test
  what the device does when a certificate does expire.

Give the server only the root to trust, and the device the chain without
the root. A device that doesn't send its IDevID CA's certificate then fails
the handshake, as it would against a real cloud service.

**The records show the identity.** Every certificate the harness sees in a
handshake, through `HttpServer` or `MqttProxy`, is recorded with its
subject and validity. An IDevID's record also has `serial_number`, from
the subject, and `hardware_module_name`, with `hw_type` and `hw_serial`:

```python
request = server.wait_for_http_request()
assert request.peer_certificate["serial_number"] == "SN-0001"
assert request.peer_certificate["hardware_module_name"] == {"hw_type": "2.999.1", "hw_serial": "SN-0001"}
assert request.peer_certificate["not_after"] == "9999-12-31T23:59:59+00:00"
```

`hw_serial` is text when it is printable ASCII. Otherwise the record has
`hw_serial_hex`. Outside a handshake, `pki.serial_number()` and
`pki.hardware_module_name()` read the same fields from a certificate.

**A token as a factory leaves it** (TLS-10). A device that keeps its key
behind PKCS#11 finds its IDevID there too. `SoftToken.provision_idevid()`
sets the token up the way a factory does:

```python
from tiny_test_harness.pkcs11 import SoftToken

token = SoftToken(journal, tmp_path / "token")
issued = token.provision_idevid(idevid_ca, "SN-0001")   # key_type="P-384" or "RSA-2048" too
token.expect_protected_key("idevid")                     # generated in the token, never extractable
```

| Object | Label | CKA_ID |
|---|---|---|
| Private and public key, generated in the token | `idevid` | SHA-1 of the public key |
| The IDevID | `idevid` | the key's |
| The CA certificates below the root, issuer first | `idevid-ca`, then `idevid-ca-2` and so on | none |

The root is left out: a server must already have it. `object_label`
changes the labels, and other keyword arguments, such as `common_name`,
go to `issue_idevid()`. `issued.chain_pem` holds the whole chain, for the
server's side. `generate_key()` and `write_certificate()` do the steps one
at a time, for a layout of your own. Each step is recorded: the token's
records show the key's fingerprint and each certificate's subject, never
key material.

**Things worth testing in a device with an IDevID:**
- It connects with an IDevID that never expires, and with each key type it
  claims to support.
- It sends the IDevID CA's certificate, so a server that trusts only the
  root accepts it.
- It presents the identity the server's rules expect: the serial number,
  common name or HardwareModuleName in the records.
- Its private key was generated in its token and can't be read
  (`SoftToken.expect_protected_key()`, TLS-8).
- It never changes or deletes its IDevID, whatever the server does.

## 5. Revoking an identity

When a device's key is known to be stolen, its CA puts the certificate on a
signed list of revoked certificates (a CRL), and servers refuse it (TLS-11).
With the CAs of section 4, and the harness's own client's certificate from
`trustme`:

```python
idevid_ca = CertificateAuthority("Test Manufacturer IDevID CA", issuer=root)
device = idevid_ca.issue_idevid("SN-0001")
server_ca = CertificateAuthority.load(ca.cert_pem.bytes(), ca.private_key_pem.bytes())  # ca = trustme.CA()
ours = server_ca.revocation_list()

broker = Mosquitto(journal, files, certfile=..., keyfile=..., cafile=...,
                   revocation_lists=[idevid_ca.revocation_list(), ours])
broker.start()
...
broker.reload(revocation_lists=[idevid_ca.revocation_list([device]), ours])   # revoked
broker.reload(revocation_lists=[idevid_ca.revocation_list(), ours])           # let in again
```

- **Every CA that issued a client's certificate needs a list,** though it has
  revoked nobody. The broker refuses its clients otherwise, and says
  `unknown_ca`. A root that issued only other CAs doesn't need one.
- **Name everyone revoked each time.** The CA remembers nobody.
- **A connection that is open stays open.** The list applies to the device's
  next one: cut the connection, for example with `TcpProxy`.
- **An expired list shuts out every client of its CA,** with the alert
  `certificate_expired`. `revocation_list(valid_for=timedelta(hours=-1))`
  makes one, to test what the devices do.
- **With TLS 1.3 the device may see only a closed connection,** as it has
  finished its handshake before the server checks the certificate. Check the
  refusal on the server's side too.

`HttpServer` and `MqttProxy` take an `ssl.SSLContext`, which checks a list
from a file:

```python
(files / "revoked.pem").write_bytes(idevid_ca.revocation_list([device]))
context.load_verify_locations(files / "revoked.pem")
context.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF
```
