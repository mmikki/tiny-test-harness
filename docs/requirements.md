# Requirements

Status: reviewed. The project owner accepted every requirement on
2026-12-06 (decision D-4 in `docs/history/productization.md`). The *Status* and
*Evidence* columns show what the latest release, 0.22.0, meets. Since the review, the owner
changed REC-10 on 2026-12-06: bodies over 1 MiB are shortened by default.

See [architecture.md](architecture.md) for how the harness is designed.

## 1. Purpose

The harness tests embedded applications from the outside. It communicates with
a device over the device's own protocols, observes its logs, and checks that
the two together show the expected behaviour. It keeps a record of everything
that happened so that failures can be investigated after the run.

Example: after a reset, the device logs `boot_complete`, connects over mutual
TLS, and publishes its status within 10 seconds. If the server drops the
connection, the device logs the reason and reconnects.

Checking this today usually means combining a broker, an HTTP stub, a serial
reader and custom glue code. The project's central assumption is that **one
recorded timeline, with one way to check it across all channels, is worth
having as a reusable tool**. Section 6 describes how existing tools were to
be evaluated first. The project instead built the harness and measured it
against tests written without it. Section 6 also explains why, and how the
harness relates to those tools.

### In scope

- Integration and system tests of one device under test (DUT), either real
  hardware or a simulated build.
- MQTT and HTTP, with and without TLS, device logs, and files that the DUT
  reads or writes.
- Recording, checking and querying the resulting traffic and test results.

### Out of scope

- Unit tests that run on the target.
- Load testing and formal protocol conformance certification.
- IP-level faults such as packet loss. Existing network tools can provide these.
- Lab management, such as reserving and sharing boards.
- A graphical user interface.
- Other protocols in the first version, such as CoAP or Bluetooth. CH-6 keeps
  the option open.
- Automatic responses. Tests decide every response (CH-7).
- An MQTT broker of our own. Mosquitto provides the broker's behaviour
  (MQTT-7). A recording proxy in front of it shows and controls every packet
  (MQTT-3, MQTT-6), and a scripted MQTT server may follow (MQTT-12).

## 2. Terms

| Term | Meaning |
|---|---|
| DUT | Device under test: firmware on hardware, a simulated build of it, or an application such as the PoC's uploader. Also called software under test (SWUT). |
| Channel | A configured path between the harness and the DUT, such as an MQTT endpoint, a serial log or a watched directory. |
| Message | An MQTT control packet, an HTTP request or response, one log entry, or a file change. |
| Lifecycle event | Something other than a message that affects a test, such as a connection, TLS handshake, reset or injected fault. |
| Record | A stored message, lifecycle event or check result. |
| Journal | The ordered sequence of records for a run. |
| Run | One execution of a set of tests. |
| Expectation | A check that matching records do, or do not, appear in the journal. |
| Log contract | A versioned definition of the structured log events that tests may rely on. |
| Test result | A test's outcome: passed, failed, inconclusive, error or skipped. |
| Client mode | The DUT and the harness are both clients of a standard MQTT broker. The harness sees the messages the DUT publishes. |
| Proxy mode | A recording MQTT proxy sits between the DUT and the broker. It ends TLS, records every MQTT packet, and lets the test hold, drop, replace, answer or inject packets. |

Directions are from the harness's point of view. **Inbound** is from the DUT to
the harness, and **outbound** is from the harness to the DUT. An outbound
record means that the data was written to the socket, file or other interface.
That is when it counts as sent.

A sent message does not prove that the DUT received it or acted on it. That can
only be seen from what the DUT does next, such as a response, a file change or a
structured log event. Making that behaviour observable is a testability question
for the product's design.

## 3. How to read the requirements

**Priority**

- **M** (must): needed for the first useful version.
- **S** (should): important, but can come later.
- **C** (could): only if there is a concrete need.

**Origin**

- **B**: stated in, or directly follows from, the original project brief.
- **P**: proposed while drafting, and accepted in the owner's review.
- **R**: decided by the project owner when reviewing the drafts, or added
  later at the owner's request.

The owner accepted every requirement and priority in the review of
2026-12-06, whatever its origin. IDs are permanent. If a requirement is
dropped, its ID is not reused.

**Status**, for release 0.22.0

- **done**: implemented, with the evidence given.
- **partial**: some of it is implemented. The cell says what is missing.
- **planned**: not implemented yet.
- **unmeasured**: a quality requirement that has not been measured yet.

**Evidence** names the harness's tests, in `tests/`, and the sample
gateway's scenarios (T1 to T35, `docs/reference-app.md`, section 6), whose
tests are in `tests/sensor_gateway/`.

## 4. Functional requirements

### 4.1 Devices

| ID | Pri | Origin | Requirement | Status | Evidence |
|---|---|---|---|---|---|
| DEV-1 | M | B | When the DUT is a client, the harness provides the endpoint it connects to. | done | `test_harness.py`, `test_mqtt.py`, `test_mqtt_proxy.py`; T1 to T35 |
| DEV-2 | S | B | When the DUT is a server, the harness connects to it as a client. | planned |  |
| DEV-3 | M | P | The DUT needs no harness-specific code. The endpoint address, credentials and trusted certificates are set through the product's normal configuration. Structured log checks need firmware that implements a log contract, but the other channels work without one. | done | The sample gateway is configured only through its own settings: T1 to T35 |
| DEV-4 | M | P | A test can run on hardware or a simulated DUT with only a configuration change. A test can declare the capabilities it needs, and is skipped with a reason if the DUT lacks them. | done | A `[dut]` table, named by `--tth-dut` or `TTH_DUT`, chooses a board or a process; the `dut` fixture and the `needs` marker: `test_device.py`. The lean-c-iot-client's firmware tests run on QEMU this way. Not yet run on a real board: `docs/maintaining.md`, section 5, has the trial. |
| DEV-5 | M | P | Tests can reset or restart the DUT through a replaceable adapter. Each action is recorded. | done | `Board` and `DutProcess` share the adapter methods, and each action is recorded: `test_device.py`, `test_channels.py`, T17 |
| DEV-6 | S | P | Adapters can also control power and flash firmware, using existing tools. | done | `Board` runs a configured command for each action, such as probe-rs or uhubctl, and records its output; a tool that fails is a harness error: `test_device.py` |
| DEV-7 | M | P | Every record from or about a DUT identifies that DUT. The first version needs to support only one DUT per test. | done | One DUT at a time: `Journal.set_dut()` names it, and every record appended meanwhile carries it as `dut_id`. A DUT built from a `[dut]` file sets it while it is in use: `test_harness.py`, `test_device.py` |

### 4.2 All channels

| ID | Pri | Origin | Requirement | Status | Evidence |
|---|---|---|---|---|---|
| CH-1 | M | B | Protocol messages and logs share common record fields and the same expectation behaviour. Protocol-specific fields are still available. | done | `test_harness.py`, `test_channels.py` |
| CH-2 | M | P | A channel declares whether it can send, receive or both. Trying to send on a receive-only channel gives a clear error. | done | `Channel.can_send` and `can_receive`, and an error from `write()` on a log that only receives: `test_channel_directions.py` |
| CH-3 | M | P | A record keeps the original message bytes, as far as the protocol layer exposes them, alongside any decoded form. Data that cannot be decoded is still recorded, along with the error. REC-9 and REC-10 define the exceptions. | done | Bytes are kept for MQTT packets in proxy mode, HTTP bodies and file contents. The libraries for HTTP and for MQTT in client mode give a valid request's fields, and a message's payload, not the bytes around them. What can't be decoded is recorded with its bytes: MQTT packets (`test_mqtt_codec.py`), HTTP requests and log lines (`test_capture.py`). A log line in JSON is kept as its fields. |
| CH-4 | M | B | Tests can send and check structured JSON payloads. Other formats, such as CBOR and Protocol Buffers, can be added as plug-ins. | done | JSON: `test_harness.py`, T8. Other formats through a `Codec` from the project: `test_codec.py`. |
| CH-5 | S | B | Payloads can be validated against a schema, starting with JSON Schema. Tests can deliberately send payloads that break the schema. | planned |  |
| CH-6 | S | P | A new channel type can be added without changing the core or the database schema. | done | The MQTT proxy and the PKCS#11 token were added without changing the core or the database schema. |
| CH-7 | M | R | Tests control every response and action of the harness. The harness never answers the DUT on its own. In MQTT client mode, the broker answers the DUT instead (MQTT-7). In proxy mode, the broker answers unless the test intercepts the packet (MQTT-6). | done | `test_harness.py`, `test_mqtt_proxy.py` |
| CH-8 | M | R | All channels work the same way. A test waits for the next matching record on a channel, and each test action is recorded before it takes effect. A wait returns an object that gives access to the record and to any follow-up actions, such as responding to a request. | done | `test_harness.py`, `test_channels.py` |

### 4.3 MQTT

The harness has two MQTT modes, and a test can use both at once.

- **Client mode** (MQTT-7): the DUT and the harness are both clients of a
  standard broker, Mosquitto. This is enough to check what the DUT
  publishes, and when.
- **Proxy mode** (MQTT-3, MQTT-6, MQTT-11): a recording proxy between the
  DUT and the broker shows how the DUT uses the protocol itself: its
  CONNECT, MQTT version, subscriptions, acknowledgements and keep-alives.
  The test can also change what the broker answers. A mature broker still
  provides sessions, retained messages and wills.

A **scripted server** (MQTT-12), where the test decides every answer and no
broker runs, is not needed yet. `docs/architecture.md`, section 5.1, says
when to revisit it.

| ID | Pri | Origin | Requirement | Status | Evidence |
|---|---|---|---|---|---|
| MQTT-1 | M | B | Support MQTT 3.1.1 over TCP and TLS. | done | `test_mqtt.py`, `test_mqtt_proxy.py` (both versions) |
| MQTT-2 | S | P | Support MQTT 5.0 over TCP and TLS. | done | `test_mqtt_codec.py`, `test_mqtt_proxy.py`; the gateway uses 5.0: T22 |
| MQTT-3 | S | P | In proxy mode, record all control packets in both directions, not just published messages. This includes connection parameters, the will, subscriptions, acknowledgements and keep-alive packets. | done | `test_mqtt_proxy.py`; T22 |
| MQTT-4 | M | B | Send messages to the DUT with a chosen topic, payload, QoS and retain flag. The broker's normal delivery rules apply, so the packet the DUT receives may have a different QoS or retain flag. | done | `test_mqtt.py`; T8, T9 |
| MQTT-5 | M | P | Follow the MQTT rules for sessions, retained messages and wills, including across reconnects. Each test starts from a known broker state unless it asks to keep the existing state. | done | `test_mqtt.py`; T3 (broker restart), T5 (retained status and will) |
| MQTT-6 | S | P | In proxy mode, tests can refuse or drop a connection; delay, withhold or replace acknowledgements; answer a packet in place of the other side; and inject packets that either side could send, such as a DISCONNECT from the server. | done | `test_mqtt_proxy.py`, `test_proxy_edges.py`; T23 to T29, T33, T34 |
| MQTT-7 | M | R | In client mode, the harness starts a standard broker for the DUT and connects to it as a client. It records every message published on the topics that tests watch. Tests wait for published messages and check their topic, payload, QoS, retain flag and timing. | done | `test_mqtt.py`; T1 to T12 |
| MQTT-8 | S | P | In client mode, record the broker's log, so that connections, disconnections and TLS failures that the harness cannot see directly are still in the journal. | done | `test_mqtt.py`; T6 |
| MQTT-9 | S | R | Decode MQTT 3.1.1 and 5.0 permissively. A packet that breaks the protocol is recorded with a list of its violations, not rejected, and bytes that cannot be decoded are recorded as they are. | done | `test_mqtt_codec.py`, `test_codec_edges.py`, checked against paho-mqtt, Mosquitto and the independent codec mqtt5 |
| MQTT-10 | S | R | Tests can encode packets with any field values, including invalid flags, lengths and properties, to test how the DUT handles them. | done | `test_codec_edges.py`, `test_mqtt_proxy.py` |
| MQTT-11 | S | R | In proxy mode, TLS ends at the proxy. The proxy checks and records the DUT's client certificate, and connects to the broker with a certificate for the same identity, so the broker's access rules still apply. Passwords are never recorded. | done | `test_mqtt_proxy.py`; T22 |
| MQTT-12 | C | R | A scripted MQTT server, without a broker, where the test decides every answer. Needed for enhanced authentication, sessions whose state the test defines entirely, or running where Mosquitto isn't available. | planned | Not now: `docs/architecture.md`, section 5.1 |
| MQTT-13 | S | R | In client mode, tests can give the broker access rules, so the DUT is refused what a real server would refuse it, such as another device's topics. | done | `test_mqtt.py` |
| MQTT-14 | S | R | In client mode, tests can send the MQTT 5 message properties content type, payload format indicator, message expiry interval and user properties, and every recorded message, sent or received, carries the ones it has. | done | `test_mqtt.py` |
| MQTT-15 | S | R | In client mode, tests can change the broker's access rules while it runs; the new rules apply to clients already connected, from their next message on, without closing a connection. | done | `test_mqtt.py` |
| MQTT-16 | S | R | In proxy mode, tests can act as a hostile peer: mutate either side's packets at random as they pass, reproducibly from a seed, with each change recorded; and pass a side's bytes a few at a time, or stop them partway through a packet while the connection stays open. For the lean-c-iot-client's hostile-server tests. | done | `test_proxy_hostile.py` |

### 4.4 HTTP

| ID | Pri | Origin | Requirement | Status | Evidence |
|---|---|---|---|---|---|
| HTTP-1 | M | B, R | Provide an HTTP/1.1 server over TCP and TLS. The test decides how to handle each request, for example by responding or dropping the connection. Requests still unanswered when the test ends are recorded as unanswered, and their connections are closed. | done | `test_harness.py`, `test_http_edges.py`; T10, T13 |
| HTTP-2 | S | B | Send HTTP/1.1 requests to a server DUT, over TCP and TLS. | planned |  |
| HTTP-3 | M | P | Record the method, target, status, headers and body, and link each response to its request. | done | `test_harness.py`, `test_http_edges.py` |
| HTTP-4 | S | P | Support the transfers typically used for firmware downloads, including large bodies, chunked encoding and range requests. | done | Large bodies and range requests: T10, T11, and 100 MB downloads and uploads, also to a slow client: `test_large_transfers.py`. Chunked encoding, in both directions and cut short: `test_http_edges.py` |
| HTTP-5 | S | P | Tests can delay or truncate a response, or drop the connection. | done | Truncating with `cut_after` and dropping the connection: `test_http_edges.py`, T11. A test delays a response by waiting before it responds. |

### 4.5 TLS

| ID | Pri | Origin | Requirement | Status | Evidence |
|---|---|---|---|---|---|
| TLS-1 | M | B | Support TLS 1.2 and 1.3 for MQTT and HTTP. | done | T21: TLS 1.3 servers, and a server limited to TLS 1.2 |
| TLS-2 | M | P | Support mutual TLS, where the client also presents a certificate. | done | `test_harness.py` (`test_client_certificate_is_recorded`), `test_mqtt_proxy.py` |
| TLS-3 | M | P | Use supplied certificates or generate test ones. Generated server certificates can be valid, expired, not yet valid, issued for the wrong host, or signed by an untrusted CA. | done | Server certificates from `trustme`: valid ones throughout, and untrusted, wrong-host, expired and not-yet-valid ones in T6. Device certificates that expire during a test: T15. |
| TLS-4 | M | P | Record the result of each handshake. On success, include the TLS version and cipher suite, plus the requested server name (SNI) and peer certificate if available. On failure, include the error seen by the harness. | done | `test_harness.py`, `test_tls_hello.py`; T21 |
| TLS-5 | S | P | Tests can restrict the TLS versions and cipher suites on offer. | done | Tests give the servers their own TLS settings: T21 |
| TLS-6 | C | P | Support pre-shared keys (PSK). | planned |  |
| TLS-7 | S | R | Record what each TLS client offers in its ClientHello: versions, cipher suites, groups, signature algorithms, server name and ALPN. Where the harness forwards the handshake, also record what the server chose in its ServerHello. | done | `test_tls_hello.py`; T21 |
| TLS-8 | S | R | Tests can keep the DUT's private keys in a PKCS#11 token. The harness sets up a software token, imports keys into it, and records the token's objects, so a test can check that a key was generated in the token and cannot be extracted. | done | `test_pkcs11.py`, `test_tls_pkcs11_edges.py`; T30, T31 |
| TLS-9 | S | R | Tests can give the DUT an IEEE 802.1AR IDevID: a certificate with the device's serial number in the subject, its HardwareModuleName in subjectAltName and no expiry, from a manufacturer's root and intermediate CA, with the key types 802.1AR allows. The records of a client certificate show the serial number and HardwareModuleName. | done | `test_pki.py`; `docs/device-identity.md` |
| TLS-10 | S | P | Tests can set up the DUT's token as a factory leaves it: a key pair generated in the token, never extractable, an IDevID issued for it (TLS-9), and the IDevID and its CA certificates below the root stored in the token as certificate objects, the IDevID with the key's CKA_ID. Each step is recorded. | done | `test_pkcs11.py`, with SoftHSM2 and with tpm2-pkcs11 on a software TPM (`test_tpm.py`); `docs/device-identity.md` |
| TLS-11 | S | R | Tests can revoke a certificate: the CA makes a signed list of revoked certificates (CRL), and the broker uses it, and takes a new one while it runs. A list that the broker can't read fails the test instead of letting everyone in. For the lean-c-iot-client's tests of a device whose identity was revoked. | done | `test_revocation.py`; `docs/architecture.md`, section 5.4 |

When a DUT rejects a certificate, the harness may see only a generic TLS alert
or a closed connection. A test that checks the *reason* for the rejection
usually needs a log event from the DUT as well. Tests that depend on
certificate dates also need the DUT's clock to be in a known state.

In MQTT client mode, the DUT's TLS handshakes are with the broker, so the
harness sees them only through the broker's log (MQTT-8). A TCP proxy in
front of the broker records the ClientHello and the ServerHello (TLS-7),
and in proxy mode the handshake itself ends at the harness (MQTT-11).

### 4.6 Logs

Logs use the same recording and checking as other messages, but they provide
weaker evidence. They are one-way and can be lost or delayed, and logging can
change the DUT's timing. A log also shows what the firmware *reported*, which
may differ from what it did. Where possible, tests should check behaviour
through the protocol and use logs for internal state that cannot be seen any
other way.

| ID | Pri | Origin | Requirement | Status | Evidence |
|---|---|---|---|---|---|
| LOG-1 | M | P | Receive logs from a serial port and from the output of a simulated DUT process. | done | The output of a DUT process: `test_channels.py`. A serial port, a device or a URL such as QEMU's `socket://`, which is opened again after the port goes away: `test_serial_log.py` |
| LOG-2 | S | P | Other log sources, such as RTT, UDP syslog or an MQTT topic, can be added as plug-ins. | planned |  |
| LOG-3 | M | B | Support structured log events with a stable event name or ID, severity, source module and typed fields. A device timestamp and sequence number are optional. | done | JSON events with a name and typed fields: `test_channels.py`, T1 to T35. A log contract gives each event its levels, its fields' types and, in `envelope`, the fields that every event has, such as a source module: `test_log_contract.py` |
| LOG-4 | M | B | A log contract defines each event and its fields. It is machine-readable, versioned, and usable without the harness. | done | `contract.py`, a TOML file, checked without a test by `python -m tiny_test_harness.check_log`: `test_log_contract.py`. The gateway's: `examples/sensor_gateway/log-events.toml` |
| LOG-5 | M | B | Check structured logs against the contract. Contract violations are reported separately from decoding errors. Whether violations fail the test is configurable. | done | `contract=` for `DutProcess` and `SerialLog`, or in the `[dut]` file. Violations are `log.violation` records, apart from `log.invalid`, and fail the test unless `violations="record"`: `test_log_contract.py`; every sensor gateway test |
| LOG-6 | M | P | Bootloader output, plain text, partial lines and corrupt data are recorded without stopping log capture. The decoder recovers at the next valid entry. | done | Lines that aren't events, or that the decoder fails on, are recorded as `log.invalid`, and capture continues: `test_capture.py`. They fail the test, or with `plain_lines=True` are recorded as plain text and don't: `test_channels.py`. A serial line cut short, by a reset, a lost port or a missing line ending, is recorded as partial: `test_serial_log.py` |
| LOG-7 | S | P | If logs have sequence numbers, detect gaps. If a gap could hide a matching log event, a check that the event did *not* occur is inconclusive and does not pass. | done | Missing numbers, with `sequence` in the log contract: `test_log_contract.py`. A lost serial port: `test_serial_log.py` |
| LOG-8 | S | P | Framing and decoding can be replaced independently, so that binary log formats can be supported. | partial | Decoding: a `decoder` turns each line into an event, for `DutProcess` and `SerialLog`, and a `[dut]` file can name one: `test_serial_log.py`, `test_device.py`. Framing is always by lines. |
| LOG-9 | S | R | A structured log event can say it is a message sent to, or received from, a named peer (`to`, `from`, and optionally `message`), and the sequence diagram draws it as an arrow between the two; a message both sides log is drawn once. For two programs under test that talk to each other, such as tls-handshake-lab's client and server. | done | `test_report_edges.py` |
| LOG-10 | S | R | A structured log event can explain itself to the reader: its `about` field, a text or an object with a `text` and `links`, is shown as text in the sequence diagram's panel. Only https addresses become links. For tls-handshake-lab, whose diagrams teach TLS. | done | `test_report_edges.py` |

Only events in the contract are a stable interface for tests. Other log text
may change at any time and is recorded for diagnosis.

### 4.7 Files

Applications often exchange data with other applications through files. The
harness treats a directory like any other channel. Tests act as the other
application, and the harness records what happens to the files.

| ID | Pri | Origin | Requirement | Status | Evidence |
|---|---|---|---|---|---|
| FILE-1 | M | R | Watch directories, and record each matching file that is created, modified or deleted, with its content at that time. REC-10 limits the size. | done | `test_harness.py`, `test_channels.py`; T1, T10 |
| FILE-2 | M | R | Tests can create, replace and delete files as another application would, including by writing a temporary file and renaming it. Each action is recorded before it takes effect. | done | `test_harness.py`; T1 to T4 |
| FILE-3 | M | P | The time to detect a change is documented. A change that is undone before the next check may be missed, such as a file that is created and then deleted. | done | The module documentation of `tiny_test_harness.files`; `test_channels.py` |
| FILE-4 | S | P | Watch and change files on a DUT that runs on separate hardware, for example over SSH. | planned |  |

The harness cannot tell who changed a file, so it records the effects of the
tests' own actions as well.

### 4.8 Expectations

| ID | Pri | Origin | Requirement | Status | Evidence |
|---|---|---|---|---|---|
| EXP-1 | M | B | Wait up to a time limit for a record that matches given fields or a custom condition. Conditions can use values from earlier records, such as a request ID. | done | `test_harness.py`, `test_channels.py` |
| EXP-2 | M | P | Check that no matching record appears during a time window. | done | `test_channels.py`, `test_mqtt_proxy.py`; T6 |
| EXP-3 | M | P | Every expectation has a defined starting point in the journal, so a message that arrives before the test starts waiting is not missed. By default, this is the start of the test. | done | `test_harness.py` (`test_finds_events_that_happened_before_the_wait`) |
| EXP-4 | M | P | Matching a record does not remove it or hide it from other expectations. | done | `test_harness.py` |
| EXP-5 | S | P | Check the order of records within or across channels. Checks across channels use a stated timing tolerance. If the records are too close together to establish their order, the result is inconclusive. | partial | Order across channels: EXP-10. No timing tolerance yet: designed in `docs/architecture.md`, and waiting for a project that needs it. |
| EXP-6 | M | P | A failed expectation shows what was expected, the time window, the closest non-matching records and the surrounding timeline. | done | A failure shows what was expected, the time limit and the latest records: `test_harness.py` (`test_timeout_shows_the_timeline`). A wait for particular events, lines, files, topics or packets, and a sequence, also show the closest records and how they differ: `test_closest_records.py` |
| EXP-7 | M | R | A test can wait for the next matching record on a channel (CH-8). The time limit of such a wait starts when the test calls it. | done | `test_harness.py` |
| EXP-8 | M | P | Failures that a test expects, such as a failed TLS handshake, have their own waits. A test never needs to catch a failed expectation in order to pass. | done | `test_harness.py`, for example `wait_for_handshake_failure()`; T6, T21 |
| EXP-9 | S | R | Tests can require that the next record on a channel matches without skipping any, and can check how many matching records occurred during a period. | partial | Counting changes and packets: `test_channels.py`, `test_mqtt_proxy.py`. No general "next without skipping" wait. |
| EXP-10 | S | R | Check that records happen in a given order, each within a time limit of the one before, and all within a total time limit. A failure shows how far the sequence got. | done | `test_checks.py`; the tour |
| EXP-11 | S | R | Check that the data on a connection, in each direction, stays within a stated budget. | done | `test_channels.py`, `test_channel_edges.py`; the tour |

An inconclusive result does not pass the test. It is reported separately from a
failed expectation (see RUN-4).

The first version uses one simple rule: a wait returns the next matching record
and skips the others (EXP-7). Sometimes a test wants exactly that, and ignores
other messages on purpose. At other times, it must check that nothing else
happened, or how many times something happened. A production version needs
much more attention to what tests can verify (EXP-2, EXP-9).

### 4.9 Recording and storage

| ID | Pri | Origin | Requirement | Status | Evidence |
|---|---|---|---|---|---|
| REC-1 | M | B, R | Store everything that happens on a configured channel, whether or not a test checks it. This includes every message, connection attempt, TLS handshake, file change and test action. REC-8 to REC-10 define the limits. | done | `test_harness.py`, `test_channels.py`, `test_mqtt_proxy.py` |
| REC-2 | M | P | Each record has a sequence number unique within its run, a wall-clock time and a monotonic time. Where they apply, it also has a channel, direction, connection, DUT and test. | done | Sequence number, both times, channel, direction, connection, DUT and test: `test_harness.py` |
| REC-3 | M | P | Also store lifecycle events and expectation results. Each result refers to the records it relied on. | done | `test_checks.py`, `test_harness.py` |
| REC-4 | M | P | Store what is needed to interpret a run: the firmware, harness and test versions, the log contract version if used, and the configuration without secrets. Unknown values are stored as unknown. | done | Versions of the harness, its packages and the log contracts, branch, commit, host, label, and `null` for what isn't known: `test_cli_and_plugin.py`, `test_log_contract.py`. The `[dut]` table without the values in its `env`, and the hash and size of each image flashed: `test_device.py`. The DUT's own version is what a conftest gives with `set_metadata()`. |
| REC-5 | M | B | SQLite is the default database and needs no separate server. | done | `test_harness.py` |
| REC-6 | S | B | PostgreSQL can be used without changing any tests. It supports several harness processes writing to one database at the same time. | planned | SQLite only in 0.x (D-10). |
| REC-7 | M | P | If a record cannot be stored, the affected run ends with an error. It must never be reported as passed. | done | `test_harness.py` (`test_storage_failure_is_reported_and_run_stays_incomplete`) |
| REC-8 | M | P | If the harness process crashes, it loses at most the last second of records. An unfinished run can be recognised as incomplete. | done | Each record is committed before a test can see it: `test_harness.py` (`test_records_are_in_the_database_when_a_wait_returns`). Unfinished runs show as incomplete: `test_cli_and_plugin.py` |
| REC-9 | M | P | Remove configured secrets, such as passwords, tokens and authorization headers, before storage. This covers the original bytes, decoded data and error text. Records show where data was removed. Generated private keys are never stored in the database. | done | `test_harness.py` (`test_private_keys_and_configured_secrets_are_not_stored`), `test_mqtt_proxy.py` (`test_a_password_is_never_recorded`) |
| REC-10 | S | P | Bodies up to a size limit, 1 MiB by default, are stored in full. A longer body is shortened and stored with its original size and hash, and is marked as truncated. The limit is configurable, and can be removed. If REC-9 applies to the body, the size and hash are calculated after secrets are removed. | partial | File contents: `test_channel_edges.py`. HTTP bodies, with `HttpServer(body_record_limit=...)`: `test_large_transfers.py`. The hash of an HTTP body is taken before secrets are removed. |
| REC-11 | S | P | Query records by run, test, channel, time and common fields, and export a run as JSON Lines. | partial | `python -m tiny_test_harness` shows a run's tests, outcomes and records: `test_cli_and_plugin.py`. No JSON Lines export. |
| REC-12 | M | P | The database schema is versioned. Upgrades preserve existing data, and an unsupported version gives a clear error. | done | `test_harness.py` (`test_upgrades_a_version_1_database`, `test_rejects_unknown_schema_version`) |
| REC-13 | S | P | Old runs can be deleted according to a retention policy. | planned |  |
| REC-14 | M | R | Store each test's result: its outcome, start and end times, and why it did not pass. Results and records can be queried together, for example to list every failed test in a run with its records. A test that never finished can be recognised. | done | `test_harness.py` (`test_plugin_stores_test_outcomes`), `test_cli_and_plugin.py` |

### 4.10 Running tests

| ID | Pri | Origin | Requirement | Status | Evidence |
|---|---|---|---|---|---|
| RUN-1 | M | B | Tests are written in Python. | done | Every test |
| RUN-2 | M | P | Work with pytest for finding tests, managing setup and reporting results. The core does not depend on pytest. | done | Only `pytest_plugin.py` imports pytest. |
| RUN-3 | M | P | Run unattended in CI and produce a JUnit XML report. | done | pytest's `--junitxml`; CI runs unattended (`.github/workflows/ci.yml`) |
| RUN-4 | M | P | Reports distinguish failed expectations, inconclusive results and harness or environment errors, such as a missing serial port. A failure is classified by its cause, not by when it is detected. For example, a DUT crash found while cleaning up after a test is a failure. | done | Failures and harness errors are separate, and a DUT crash found in cleanup is a failure: `test_harness.py` (`test_plugin_stores_test_outcomes`). Inconclusive results are their own outcome: `test_harness.py` (`test_an_inconclusive_test_does_not_pass_and_is_shown_apart_from_failures`) |
| RUN-5 | M | P | Run on Linux. Other operating systems can be considered later. | done | CI on Linux, x86-64 and arm64 |
| RUN-6 | S | P | Independent harness processes can run on one computer without conflicting over ports, broker state or DUTs. | partial | The bug matrix runs 6 suites at once (`scripts/bug_matrix.py --jobs`), each with its own brokers. A broker's port is kept from when it is chosen until `close()`: `test_mqtt.py`. Nothing stops two processes from using the same board. |
| RUN-7 | C | R | Make reports from journals, for people: sequence diagrams of a test's traffic, timing and latency, stability across runs, and which behaviour of the DUT the tests saw. They load nothing when opened, so they work offline and tell nobody. The sequence diagram is part of the public API; the others are experimental. | partial | All but the sequence diagram experimental: `test_reports.py`, `test_report_edges.py` |
| RUN-8 | C | R | The sequence diagram offers only the checkboxes, and explains only the colours, that its test uses. A project that draws something else than a device under test can put its own words in place of the page's, also for how it ended (`sequence.render`'s `words`). For tls-handshake-lab. | done | `test_report_edges.py` |

## 5. Quality requirements

The numbers below are starting points. We should replace them with
measurements from real devices before using them as acceptance criteria.

| ID | Pri | Origin | Requirement | Status | Evidence |
|---|---|---|---|---|---|
| QUA-1 | S | P | On a typical developer computer with SQLite, record 500 messages of 1 KiB per second for 10 minutes without losing any. | done | `scripts/check.sh performance`, before a release. On 2026-12-26, on four processors of a laptop with an Intel i5-1135G7, turbo off, five times: 300,000 MQTT messages through the proxy, the broker and the client, each recorded twice, and its acknowledgement: 900,032 records, none lost, changed or out of order. They took 1.5 GB of memory and a journal of 950 MB. |
| QUA-2 | S | P | At that rate, the harness adds no more than 10 ms to 99% of protocol exchanges, excluding delays requested by the test. | done | MQTT, in the same runs: 99% of the exchanges through the proxy took at most 7.9 ms, the broker's own time included (the median of the five runs: 6.8 to 11.6 ms, one of them over the limit). The slowest took 49 ms. Before the journal kept the garbage collector from old records, they took 557 ms and 1.3 s. HTTP, on the same laptop on 2026-12-26, all eight processors, turbo on, once: 99% of 300,000 POST requests over ten open TLS connections had their whole answer within 1.9 ms, and the slowest within 14 ms, with nothing lost. A minimal Python server alone took 0.8 ms. While other programs keep the computer busy, exchanges can take hundreds of milliseconds. |
| QUA-3 | M | P | Timestamps are taken as soon as the harness can observe the data, and never at database write time. Known delays, such as USB serial buffering, are documented for each channel type. | done | Each channel timestamps data when it reads it, and the journal adds both times before storing: `test_harness.py`. A slow database doesn't change them: `test_harness.py` (`test_a_slow_database_does_not_change_a_records_time`). Each channel type's delays, measured: `docs/architecture.md`, section 3. |
| QUA-4 | M | P | The harness can be tested automatically without hardware, using a simulated DUT. | done | Every test in CI, with the sample applications as DUTs |
| QUA-5 | S | P | A new user can run a first test against a simulated DUT within 15 minutes by following the documentation. | partial | The machine's part, measured from a fresh clone on 2026-12-06: the test image builds in 18 s without cache, and the README's first test then passes in 2 s. Downloading Podman's base image comes on top. A new user's own time, reading and following the steps, isn't measured yet: that needs someone new to the project. |

## 6. Evaluating existing tools

### Status (2026-12-06): not done as planned, and why

The rest of this section is the plan as written before the harness was
built. The candidates were never rated against the requirements. The
project built the harness, and measured it against tests written with plain
pytest, paho-mqtt and Python's HTTP server
([history/evaluation.md](history/evaluation.md)).

A rating now would mostly measure a difference in purpose. The harness
became a particular kind of tool: it plays the network peers of one device,
the test decides each of their answers, and everything goes into one
timeline that the checks read. The owner's search found no tool that does
this as a whole. The candidates do neighbouring jobs:

| Tool | What it is for | How it relates to the harness |
|---|---|---|
| pytest-embedded | Espressif's pytest plugins: flash a board, talk to its serial console, run on QEMU or Wokwi | **Complements it.** It brings a board up and reads its console, as the harness now does too (LOG-1, DEV-4 to DEV-6), with more tooling for Espressif chips. It doesn't play the device's servers. |
| labgrid | Board control: power, serial console, bootloader and shell, and sharing boards in a lab. Also a pytest plugin. | **Complements it,** for the same hardware gap. Lab management is out of scope here (section 1). |
| Zephyr Twister | Builds and runs Zephyr's test suites on boards and emulators | **Different scope:** mostly tests that run on the target, which are out of scope here (section 1). |
| mitmproxy | An interactive proxy for HTTP and HTTPS, with scripts that change traffic. Raw TCP since version 7. MQTT only through community scripts. | **Overlaps** with the TCP proxy and the HTTP server, but is built for a person inspecting traffic, not for a test that decides each answer and checks it in one timeline with the device's logs and files. |
| WireMock, pytest-httpserver | HTTP stubs, whose answers are set up before the requests arrive | **Overlap** with the HTTP server. The harness instead lets the test answer each request when it arrives (CH-7). |
| Eclipse Mosquitto, Eclipse Paho | An MQTT broker, and an MQTT client | **Used by** the harness. aMQTT, a Python broker, wasn't needed. |
| Robot Framework, OpenHTF | Test frameworks: keyword-driven tests, and hardware test phases with measurements | **Alternatives to pytest** as the test runner. pytest was kept ([history.md](history.md), section 5). |
| Wireshark and tshark, OpenTelemetry | Packet capture and analysis, and traces from instrumented software | **Different job:** they observe traffic or the device's own traces, but don't act as its peers or check its behaviour. |

**Where a comparison was still worth making:** when the hardware work
started, labgrid and pytest-embedded were compared as the base for serial
logs and the DUT adapter. The owner chose pyserial and our own adapter on
2026-12-09 (`docs/architecture.md`, D-12).

### The plan, as written before the harness was built

The evaluation covers combinations of tools as well as individual ones, since
it is unlikely that a single tool will cover every area.

### Method

1. Agree on the **M** requirements. Review the **P** ones carefully, because
   they could rule out a good alternative for no good reason.
2. Rate each candidate or combination against every **M** and **S**
   requirement: *built in*, *configuration*, *small extension*, *major work* or
   *not possible*. Give a source or test result for each rating.
3. Also compare licence, maintenance activity, documentation, operating effort
   and how hard it would be to switch away later.
4. Try the strongest candidates on the scenario below.
5. Choose one outcome: **adopt** a tool, **combine** existing tools, **extend**
   a tool, or **build** the missing parts.

Building should be the last resort. It is justified only if the other outcomes
leave an important gap that costs more to work around than to fill and
maintain.

### Trial scenario

The [sensor gateway](reference-app.md) provides a realistic DUT for this
scenario and more. Use it, and real hardware if available:

1. Reset the DUT and wait for its `boot_complete` log event.
2. Check that it publishes its status over MQTT with mutual TLS.
3. Send a command, then check that the response has the same request ID and
   that the matching log event appears.
4. Restart the broker, then check that the DUT reconnects and publishes again
   in time.
5. Have the DUT fetch its configuration over HTTPS, and check its request.
6. Present an untrusted server certificate on a new connection, then check that
   the DUT publishes nothing and logs the reason.
7. Leave a file for the DUT, then check that it is processed and deleted.
8. After the run, list the failed tests and retrieve the complete timeline from
   the database.

### Key requirements

These requirements are most likely to separate the candidates: **CH-1, CH-7,
CH-8, MQTT-7, TLS-3, LOG-3 to LOG-5, FILE-1, FILE-2, EXP-3, REC-1 and REC-14**. If existing tools already meet them
together with little glue code, there is a weak case for building a harness.

### Candidates

This is a starting list. None of these have been evaluated, and the list is not
complete.

| Area | Candidates |
|---|---|
| Embedded test frameworks | pytest-embedded, labgrid, Zephyr Twister |
| General test frameworks | pytest, Robot Framework, OpenHTF |
| MQTT | Eclipse Mosquitto, aMQTT, Eclipse Paho |
| HTTP and proxying | pytest-httpserver, WireMock, mitmproxy |
| Capture and analysis | Wireshark/tshark, OpenTelemetry |

## 7. Open questions

The working assumptions below apply until we have answers.

| ID | Question | Why it matters | Working assumption |
|---|---|---|---|
| Q-1 | Which devices, operating systems and connections should we support first? | Determines the DUT adapters and the trial setup. | One network-connected device with a serial log, plus a simulated build. |
| Q-2 | Can the firmware's log output be changed? | Decides whether log contracts are practical. | Yes, for firmware we control. Other firmware is tested without one. |
| Q-3 | Is every MQTT packet needed, or only published messages? | MQTT-3 has the largest effect on the architecture. If published messages are enough, a standard broker and a subscriber may do. | **Answered:** every packet is needed to verify how a DUT uses the protocol. Client mode covers published messages, and proxy mode records every packet in front of the same broker (MQTT-3). |
| Q-4 | Can every DUT be pointed at a test server and given a test CA? | If not, the harness cannot be its TLS endpoint. | Yes. |
| Q-5 | Are MQTT 5.0 or PSK needed at the start? | Both affect the choice of libraries. | **Answered:** MQTT 5.0, yes: the sample gateway uses it, and the harness supports it (MQTT-2). PSK, no (TLS-6). |
| Q-6 | Are the records for debugging only, or also formal test evidence? | Formal evidence may need audit trails, access control and tamper detection. | Debugging and regression analysis only. |
| Q-7 | Who will use the harness, and will several test stations share results? | Determines when PostgreSQL is needed. | One developer or a small team, starting with SQLite. |
| Q-8 | Will one test need several DUTs? | Affects configuration and the test API. | Not in the first version. |
| Q-9 | How do tests reach the files of a DUT that runs on separate hardware? | FILE-4 needs a remote way to watch and change files. | Not needed in the first version. A local or simulated DUT shares a directory with the harness. |
| Q-10 | Does test control (CH-7) also cover protocol mechanics, such as TLS handshakes, HTTP `100 Continue`, and MQTT keep-alives and acknowledgements? | If yes, the MQTT design changes (architecture section 5.1). | **Answered:** for MQTT, yes, in proxy mode: tests can hold, drop, replace or answer acknowledgements and keep-alives (MQTT-6). Otherwise the broker handles them. The HTTP server handles TLS handshakes and `100 Continue` automatically, and records them. |
