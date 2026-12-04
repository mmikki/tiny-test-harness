# Requirements

Status: draft for review. Requirements with origin **R** have been decided.
The others are proposals.

See [architecture.md](architecture.md) for a design that could meet these
requirements.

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
having as a reusable tool**. The evaluation in section 6 must test this
assumption before we build the harness.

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
- MQTT server mode, where the harness acts as the broker and can record and
  control every packet. The first version uses a standard broker (MQTT-7).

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
- **P**: proposed while drafting, and needs explicit review.
- **R**: decided by the project owner when reviewing the drafts.

All priorities are proposals, including those for requirements from the brief.
IDs are permanent. If a requirement is dropped, its ID is not reused.

## 4. Functional requirements

### 4.1 Devices

| ID | Pri | Origin | Requirement |
|---|---|---|---|
| DEV-1 | M | B | When the DUT is a client, the harness provides the endpoint it connects to. |
| DEV-2 | S | B | When the DUT is a server, the harness connects to it as a client. |
| DEV-3 | M | P | The DUT needs no harness-specific code. The endpoint address, credentials and trusted certificates are set through the product's normal configuration. Structured log checks need firmware that implements a log contract, but the other channels work without one. |
| DEV-4 | M | P | A test can run on hardware or a simulated DUT with only a configuration change. A test can declare the capabilities it needs, and is skipped with a reason if the DUT lacks them. |
| DEV-5 | M | P | Tests can reset or restart the DUT through a replaceable adapter. Each action is recorded. |
| DEV-6 | S | P | Adapters can also control power and flash firmware, using existing tools. |
| DEV-7 | M | P | Every record from or about a DUT identifies that DUT. The first version needs to support only one DUT per test. |

### 4.2 All channels

| ID | Pri | Origin | Requirement |
|---|---|---|---|
| CH-1 | M | B | Protocol messages and logs share common record fields and the same expectation behaviour. Protocol-specific fields are still available. |
| CH-2 | M | P | A channel declares whether it can send, receive or both. Trying to send on a receive-only channel gives a clear error. |
| CH-3 | M | P | A record keeps the original message bytes, as far as the protocol layer exposes them, alongside any decoded form. Data that cannot be decoded is still recorded, along with the error. REC-9 and REC-10 define the exceptions. |
| CH-4 | M | B | Tests can send and check structured JSON payloads. Other formats, such as CBOR and Protocol Buffers, can be added as plug-ins. |
| CH-5 | S | B | Payloads can be validated against a schema, starting with JSON Schema. Tests can deliberately send payloads that break the schema. |
| CH-6 | S | P | A new channel type can be added without changing the core or the database schema. |
| CH-7 | M | R | Tests control every response and action of the harness. The harness never answers the DUT on its own. In MQTT client mode, the broker answers the DUT instead (MQTT-7). |
| CH-8 | M | R | All channels work the same way. A test waits for the next matching record on a channel, and each test action is recorded before it takes effect. A wait returns an object that gives access to the record and to any follow-up actions, such as responding to a request. |

### 4.3 MQTT

The first version uses **client mode**. The DUT and the harness are both
clients of a standard broker, such as Mosquitto. This is enough to check what
the DUT publishes, and when. **Server mode**, where the harness acts as the
broker, is needed to verify how the DUT uses the protocol itself. It is out of
scope for now.

| ID | Pri | Origin | Requirement |
|---|---|---|---|
| MQTT-1 | M | B | Support MQTT 3.1.1 over TCP and TLS. |
| MQTT-2 | S | P | Support MQTT 5.0 over TCP and TLS. |
| MQTT-3 | S | P | In server mode, record all control packets in both directions, not just published messages. This includes connection parameters, the will, subscriptions, acknowledgements and keep-alive packets. |
| MQTT-4 | M | B | Send messages to the DUT with a chosen topic, payload, QoS and retain flag. The broker's normal delivery rules apply, so the packet the DUT receives may have a different QoS or retain flag. |
| MQTT-5 | M | P | Follow the MQTT rules for sessions, retained messages and wills, including across reconnects. Each test starts from a known broker state unless it asks to keep the existing state. |
| MQTT-6 | S | P | In server mode, tests can refuse or drop a connection, and delay or withhold acknowledgements. |
| MQTT-7 | M | R | In client mode, the harness starts a standard broker for the DUT and connects to it as a client. It records every message published on the topics that tests watch. Tests wait for published messages and check their topic, payload, QoS, retain flag and timing. |
| MQTT-8 | S | P | In client mode, record the broker's log, so that connections, disconnections and TLS failures that the harness cannot see directly are still in the journal. |

### 4.4 HTTP

| ID | Pri | Origin | Requirement |
|---|---|---|---|
| HTTP-1 | M | B, R | Provide an HTTP/1.1 server over TCP and TLS. The test decides how to handle each request, for example by responding or dropping the connection. Requests still unanswered when the test ends are recorded as unanswered, and their connections are closed. |
| HTTP-2 | S | B | Send HTTP/1.1 requests to a server DUT, over TCP and TLS. |
| HTTP-3 | M | P | Record the method, target, status, headers and body, and link each response to its request. |
| HTTP-4 | S | P | Support the transfers typically used for firmware downloads, including large bodies, chunked encoding and range requests. |
| HTTP-5 | S | P | Tests can delay or truncate a response, or drop the connection. |

### 4.5 TLS

| ID | Pri | Origin | Requirement |
|---|---|---|---|
| TLS-1 | M | B | Support TLS 1.2 and 1.3 for MQTT and HTTP. |
| TLS-2 | M | P | Support mutual TLS, where the client also presents a certificate. |
| TLS-3 | M | P | Use supplied certificates or generate test ones. Generated server certificates can be valid, expired, not yet valid, issued for the wrong host, or signed by an untrusted CA. |
| TLS-4 | M | P | Record the result of each handshake. On success, include the TLS version and cipher suite, plus the requested server name (SNI) and peer certificate if available. On failure, include the error seen by the harness. |
| TLS-5 | S | P | Tests can restrict the TLS versions and cipher suites on offer. |
| TLS-6 | C | P | Support pre-shared keys (PSK). |

When a DUT rejects a certificate, the harness may see only a generic TLS alert
or a closed connection. A test that checks the *reason* for the rejection
usually needs a log event from the DUT as well. Tests that depend on
certificate dates also need the DUT's clock to be in a known state.

In MQTT client mode, the DUT's TLS handshakes are with the broker, so the
harness sees them only through the broker's log (MQTT-8).

### 4.6 Logs

Logs use the same recording and checking as other messages, but they provide
weaker evidence. They are one-way and can be lost or delayed, and logging can
change the DUT's timing. A log also shows what the firmware *reported*, which
may differ from what it did. Where possible, tests should check behaviour
through the protocol and use logs for internal state that cannot be seen any
other way.

| ID | Pri | Origin | Requirement |
|---|---|---|---|
| LOG-1 | M | P | Receive logs from a serial port and from the output of a simulated DUT process. |
| LOG-2 | S | P | Other log sources, such as RTT, UDP syslog or an MQTT topic, can be added as plug-ins. |
| LOG-3 | M | B | Support structured log events with a stable event name or ID, severity, source module and typed fields. A device timestamp and sequence number are optional. |
| LOG-4 | M | B | A log contract defines each event and its fields. It is machine-readable, versioned, and usable without the harness. |
| LOG-5 | M | B | Check structured logs against the contract. Contract violations are reported separately from decoding errors. Whether violations fail the test is configurable. |
| LOG-6 | M | P | Bootloader output, plain text, partial lines and corrupt data are recorded without stopping log capture. The decoder recovers at the next valid entry. |
| LOG-7 | S | P | If logs have sequence numbers, detect gaps. If a gap could hide a matching log event, a check that the event did *not* occur is inconclusive and does not pass. |
| LOG-8 | S | P | Framing and decoding can be replaced independently, so that binary log formats can be supported. |

Only events in the contract are a stable interface for tests. Other log text
may change at any time and is recorded for diagnosis.

### 4.7 Files

Applications often exchange data with other applications through files. The
harness treats a directory like any other channel. Tests act as the other
application, and the harness records what happens to the files.

| ID | Pri | Origin | Requirement |
|---|---|---|---|
| FILE-1 | M | R | Watch directories, and record each matching file that is created, modified or deleted, with its content at that time. REC-10 limits the size. |
| FILE-2 | M | R | Tests can create, replace and delete files as another application would, including by writing a temporary file and renaming it. Each action is recorded before it takes effect. |
| FILE-3 | M | P | The time to detect a change is documented. A change that is undone before the next check may be missed, such as a file that is created and then deleted. |
| FILE-4 | S | P | Watch and change files on a DUT that runs on separate hardware, for example over SSH. |

The harness cannot tell who changed a file, so it records the effects of the
tests' own actions as well.

### 4.8 Expectations

| ID | Pri | Origin | Requirement |
|---|---|---|---|
| EXP-1 | M | B | Wait up to a time limit for a record that matches given fields or a custom condition. Conditions can use values from earlier records, such as a request ID. |
| EXP-2 | M | P | Check that no matching record appears during a time window. |
| EXP-3 | M | P | Every expectation has a defined starting point in the journal, so a message that arrives before the test starts waiting is not missed. By default, this is the start of the test. |
| EXP-4 | M | P | Matching a record does not remove it or hide it from other expectations. |
| EXP-5 | S | P | Check the order of records within or across channels. Checks across channels use a stated timing tolerance. If the records are too close together to establish their order, the result is inconclusive. |
| EXP-6 | M | P | A failed expectation shows what was expected, the time window, the closest non-matching records and the surrounding timeline. |
| EXP-7 | M | R | A test can wait for the next matching record on a channel (CH-8). The time limit of such a wait starts when the test calls it. |
| EXP-8 | M | P | Failures that a test expects, such as a failed TLS handshake, have their own waits. A test never needs to catch a failed expectation in order to pass. |
| EXP-9 | S | R | Tests can require that the next record on a channel matches without skipping any, and can check how many matching records occurred during a period. |

An inconclusive result does not pass the test. It is reported separately from a
failed expectation (see RUN-4).

The first version uses one simple rule: a wait returns the next matching record
and skips the others (EXP-7). Sometimes a test wants exactly that, and ignores
other messages on purpose. At other times, it must check that nothing else
happened, or how many times something happened. A production version needs
much more attention to what tests can verify (EXP-2, EXP-9).

### 4.9 Recording and storage

| ID | Pri | Origin | Requirement |
|---|---|---|---|
| REC-1 | M | B, R | Store everything that happens on a configured channel, whether or not a test checks it. This includes every message, connection attempt, TLS handshake, file change and test action. REC-8 to REC-10 define the limits. |
| REC-2 | M | P | Each record has a sequence number unique within its run, a wall-clock time and a monotonic time. Where they apply, it also has a channel, direction, connection, DUT and test. |
| REC-3 | M | P | Also store lifecycle events and expectation results. Each result refers to the records it relied on. |
| REC-4 | M | P | Store what is needed to interpret a run: the firmware, harness and test versions, the log contract version if used, and the configuration without secrets. Unknown values are stored as unknown. |
| REC-5 | M | B | SQLite is the default database and needs no separate server. |
| REC-6 | S | B | PostgreSQL can be used without changing any tests. It supports several harness processes writing to one database at the same time. |
| REC-7 | M | P | If a record cannot be stored, the affected run ends with an error. It must never be reported as passed. |
| REC-8 | M | P | If the harness process crashes, it loses at most the last second of records. An unfinished run can be recognised as incomplete. |
| REC-9 | M | P | Remove configured secrets, such as passwords, tokens and authorization headers, before storage. This covers the original bytes, decoded data and error text. Records show where data was removed. Generated private keys are never stored in the database. |
| REC-10 | S | P | Bodies are stored in full by default. If a size limit is configured, a longer body is shortened and stored with its original size and hash, and is marked as truncated. If REC-9 applies to the body, the size and hash are calculated after secrets are removed. |
| REC-11 | S | P | Query records by run, test, channel, time and common fields, and export a run as JSON Lines. |
| REC-12 | M | P | The database schema is versioned. Upgrades preserve existing data, and an unsupported version gives a clear error. |
| REC-13 | S | P | Old runs can be deleted according to a retention policy. |
| REC-14 | M | R | Store each test's result: its outcome, start and end times, and why it did not pass. Results and records can be queried together, for example to list every failed test in a run with its records. A test that never finished can be recognised. |

### 4.10 Running tests

| ID | Pri | Origin | Requirement |
|---|---|---|---|
| RUN-1 | M | B | Tests are written in Python. |
| RUN-2 | M | P | Work with pytest for finding tests, managing setup and reporting results. The core does not depend on pytest. |
| RUN-3 | M | P | Run unattended in CI and produce a JUnit XML report. |
| RUN-4 | M | P | Reports distinguish failed expectations, inconclusive results and harness or environment errors, such as a missing serial port. A failure is classified by its cause, not by when it is detected. For example, a DUT crash found while cleaning up after a test is a failure. |
| RUN-5 | M | P | Run on Linux. Other operating systems can be considered later. |
| RUN-6 | S | P | Independent harness processes can run on one computer without conflicting over ports, broker state or DUTs. |

## 5. Quality requirements

The numbers below are starting points. We should replace them with
measurements from real devices before using them as acceptance criteria.

| ID | Pri | Origin | Requirement |
|---|---|---|---|
| QUA-1 | S | P | On a typical developer computer with SQLite, record 500 messages of 1 KiB per second for 10 minutes without losing any. |
| QUA-2 | S | P | At that rate, the harness adds no more than 10 ms to 99% of protocol exchanges, excluding delays requested by the test. |
| QUA-3 | M | P | Timestamps are taken as soon as the harness can observe the data, and never at database write time. Known delays, such as USB serial buffering, are documented for each channel type. |
| QUA-4 | M | P | The harness can be tested automatically without hardware, using a simulated DUT. |
| QUA-5 | S | P | A new user can run a first test against a simulated DUT within 15 minutes by following the documentation. |

## 6. Evaluating existing tools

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
| Q-3 | Is every MQTT packet needed, or only published messages? | MQTT-3 has the largest effect on the architecture. If published messages are enough, a standard broker and a subscriber may do. | **Answered:** published messages are enough at first, so the first version uses client mode. Server mode may follow when the protocol itself must be verified. |
| Q-4 | Can every DUT be pointed at a test server and given a test CA? | If not, the harness cannot be its TLS endpoint. | Yes. |
| Q-5 | Are MQTT 5.0 or PSK needed at the start? | Both affect the choice of libraries. | No. |
| Q-6 | Are the records for debugging only, or also formal test evidence? | Formal evidence may need audit trails, access control and tamper detection. | Debugging and regression analysis only. |
| Q-7 | Who will use the harness, and will several test stations share results? | Determines when PostgreSQL is needed. | One developer or a small team, starting with SQLite. |
| Q-8 | Will one test need several DUTs? | Affects configuration and the test API. | Not in the first version. |
| Q-9 | How do tests reach the files of a DUT that runs on separate hardware? | FILE-4 needs a remote way to watch and change files. | Not needed in the first version. A local or simulated DUT shares a directory with the harness. |
| Q-10 | Does test control (CH-7) also cover protocol mechanics, such as TLS handshakes, HTTP `100 Continue`, and MQTT keep-alives and acknowledgements? | If yes, the MQTT design changes (architecture section 5.1). | **Answered:** no. MQTT server mode is out of scope, so the broker handles the MQTT protocol mechanics. The HTTP server handles TLS handshakes and `100 Continue` automatically, and records them. |
