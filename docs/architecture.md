# High-level architecture

Status: the design from the concept phase, and most of it is built.
Sections 1 to 5 describe how the harness works. Section 5.1 covers the MQTT
proxy that was added later. Some of the plan was not built, or was built
differently:
- SQLite is the only database. PostgreSQL and SQLAlchemy (section 6, D-6)
  were not needed.
- Each record is committed at once, not saved in batches (D-2).
- A few parts of sections 3 to 7 were never built. Each says so where it stands.
- Serial logs are built on pyserial (D-12). Hardware control runs the
  bench's own tools, named in a `[dut]` file (DEV-4 to DEV-6).

Passages marked with a date or a "Status" are snapshots of that day: sizes
and test counts have grown since. Sections 8 to 10 are kept as the concept
phase's decisions, risks and plan.
[history.md](history.md) tells what happened to them. Where this document and
the code differ, the code is right. Terms and requirement IDs are defined in
[requirements.md](requirements.md).

## 1. Main ideas

1. **Everything goes into one journal.** All channels add records to the same
   ordered journal. Expectations read only from the journal, so every check
   relies on recorded evidence.
2. **Channels handle protocols, and the core handles records.** The core knows
   nothing about MQTT, HTTP or serial ports.
3. **Reuse existing tools where possible.** pytest runs the tests, and existing
   libraries and tools handle protocols, TLS, databases and flashing. The
   harness adds the journal, the expectations and the connections between them.
4. **Tests control everything.** The harness never answers the DUT on its own.
   Tests decide each response, and act as the other parts of the system, such as
   an application that writes files (CH-7).
5. **Every channel works the same way.** Tests wait for the next matching
   record and act on what the wait returns. Once you know one channel, you can
   use the others (CH-8).

## 2. Overview

```mermaid
flowchart LR
    DUT["DUT<br/>hardware or simulated"]

    subgraph Harness["Harness process"]
        subgraph Adapters["Channels and DUT control"]
            MQTT["MQTT channel"]
            HTTP["HTTP channel"]
            LOG["Log channel"]
            FILE["File channel"]
            CTRL["DUT adapter"]
        end
        J["Journal"]
        E["Expectations"]
        API["Test API"]
    end

    T["Tests<br/>run by pytest"]
    B["MQTT broker"]
    DB[("SQLite")]

    DUT <-->|"MQTT, optional TLS"| B
    MQTT <-->|"MQTT client"| B
    DUT <-->|"HTTP, optional TLS"| HTTP
    DUT -->|"serial or process output"| LOG
    DUT <-->|"shared directory"| FILE
    CTRL -->|"reset, power, flash"| DUT

    Adapters -->|records| J
    J --> E
    E -->|results| J
    J --> DB

    T --> API
    API -->|"check"| E
    API -->|"send, script, control"| Adapters
```

| Component | Responsibility |
|---|---|
| Test API | Gives tests access to channels, DUT control and expectations. A thin pytest plug-in manages the journal and stores each test's result. |
| Channels | Handle connections, protocols or files, decode data, carry out the test's actions and create records. |
| DUT adapter | Starts, resets, powers or flashes the DUT, often through an external tool, and reports what the DUT supports. Built: `Board`, which runs a configured command for each action, and `DutProcess` (`device.py`). |
| Journal | Gives each record its sequence number, commits it to the database, and keeps the current run's records in memory for the expectations. A storage error ends the run (REC-7). |
| Expectations | Evaluate conditions against the journal and explain failures. They do not access the network or database. |

Codecs, schemas and log contracts are separate components used by the channels.
Certificate generation is a shared service for the MQTT and HTTP channels.

## 3. Records

### Common fields

| Field | Purpose |
|---|---|
| `run_id`, `seq` | Identify the record and its position in the journal. |
| `test_id`, `dut_id` | The test and DUT it belongs to, if any. Built: `dut_id` is the DUT that `Journal.set_dut()` named when the record was made, one at a time (DEV-7). |
| `channel`, `connection_id` | Where it was observed, if applicable. |
| `kind` | `message`, `lifecycle` or `result`. |
| `type` | The specific type, such as `mqtt.publish`, `http.request`, `log.event` or `tls.handshake`. |
| `direction` | `inbound` or `outbound` for messages, otherwise empty. |
| `wall_time`, `mono_time` | Wall-clock time for people to read, and monotonic time for measuring durations within the run. |
| `attributes` | Structured fields specific to the type, such as an MQTT topic, HTTP status or log event name. |
| `body` | The original data, such as an MQTT payload or packet, an HTTP body or a file's content, if there is any. |
| `related_to` | A related record, such as the request for a response or the evidence for a result. |

The type-specific fields go in `attributes`, so a new channel does not need a
database change (CH-6). Decoding errors, protocol violations, truncation and
the labels of removed secrets are attributes too.

`body` holds what the protocol layer exposes. For an MQTT message received in
client mode, that is the payload as the broker delivered it, with its
properties among the attributes. The HTTP library exposes only the parsed
headers and the body, so the record does not claim to match the network traffic
byte for byte. `body` never contains encrypted TLS data. If that level of detail
is needed, a separate packet capture can be added.

### From message to database

1. The channel takes timestamps as soon as it observes the data. For outbound
   data, it does this once the data has been written to the socket or file.
2. It decodes the data. If that fails, it still creates a record containing the
   error.
3. Configured secrets are removed, and any size limit is applied.
4. The journal assigns the next `seq` and commits the record to the database.
5. Then it adds the record in memory, where expectations see it. So a test
   never acts on a record that isn't stored, and a slow database delays the
   protocol.

Test actions, such as sending a response or writing a file, are recorded once
they succeed. While an action runs, the journal accepts no other records, so
nothing that the action causes can appear before it. Actions must therefore be
quick. Sends have a time limit, so a client that stops reading cannot block the
journal for long. A large HTTP body, over 1 MiB, such as a firmware image, is
the exception (E-11): its response is recorded when its headers are sent,
the body follows without holding the journal, and `http.response_sent`
records the end. Its time limit applies to progress, not to the whole body,
so a slow but steady client may take as long as it needs.

Because secrets are removed in step 3, expectations cannot check them. If a
test must check a credential, the channel compares it before removal and
records only whether it matched.

If the database refuses a record, the run ends with an error (REC-7). A run is
marked complete only when its journal is closed without one.

The in-memory journal grows with the length of the run, and nothing is removed
from it before the end.

### How late a record's time can be

A record's time is when the harness saw the data, not when the DUT sent it
(QUA-3). It is taken before the record is stored, so a slow database doesn't
change it. What comes before it depends on the channel. The numbers are the
median and the 99th percentile of 200 events on a laptop, on 2026-12-24, from
just before a program on the same computer sent the data, or just after it put
the file in place. A real network or a busy computer adds to them.

| Records | The time is when | Measured | What can make it later |
|---|---|---|---|
| Log of a process, `dut.stdout`, Mosquitto's log | the whole line has been read from the pipe | 0.3 ms, 0.3 ms | The program keeps its output in a buffer, as C's `printf` does when it writes to a pipe: flush after each line. |
| `dut.exited` | the process has ended and its output has been read to the end | not measured | A child process that still has the output open. |
| Log from a serial port | the line ending has been read | 0.4 ms, 0.5 ms without a real port | A USB adapter's buffer, a few milliseconds; the baud rate, about 1 ms per 10 characters at 115200. |
| `http.request` | the whole request has arrived, with its body | 0.6 ms, 0.8 ms | A large body, or a slow network. `tcp.accepted` and `tls.handshake` show when the connection was made. |
| `http.response` | the response has been written to the socket; over 1 MiB, only its headers | not measured | The DUT gets it later. For a large body, `http.response_sent` is the end. |
| `mqtt.publish`, received by `MqttClient` | the broker has passed the message on | 1.5 ms, 1.9 ms, with the proxy in between | The broker, and whatever is between it and the DUT. |
| `mqtt.packet`, in `MqttProxy` | the proxy has read the whole packet, from either side | 0.6 ms, 0.7 ms | For a packet to the DUT it is early instead: the packet is sent on after it. If a test holds the packet, `fault.mqtt_released` shows when it went on. |
| `tcp.connected`, in `TcpProxy` | the proxy has reached the server too | 0.2 ms, 0.8 ms | A server that is slow to accept. Other new connections wait meanwhile, for up to 5 s. |
| `tls.client_hello` and `tls.server_hello`, in `TcpProxy` | the message has been sent on | not measured | `hold()`: it is recorded only after `release()`. |
| `file.created`, `file.modified`, `file.deleted` | the directory is checked, every 10 ms (`poll_interval`) | 7 ms, 14 ms | A longer `poll_interval`, or a directory with many files. |

- **Now and then there is a longer pause:** one of the 200 HTTP requests took
  about 20 ms, in each of two measurements.
- **Compare times on one channel** where you can: its delay is then much the
  same on both sides. For a tight limit between two channels, allow for both
  delays.
- **`seq` is the order in which records were stored.** While the harness
  carries out a test's action, other records wait for it but keep their own
  times, so a record's time can be a little earlier than that of the one before
  it.

## 4. Expectations

Tests check the journal in two ways. Step-by-step waits are the main way,
because tests control each step (CH-7). Searches check a condition over a time
window.

### Step-by-step waits

Each channel offers `wait_for_...` calls, such as `wait_for_http_request()` or
`wait_for_change()`. A wait returns the next matching record after the
channel's position for that kind of wait, then moves the position to it.

- The time limit starts when the test calls the wait. Requirements on the DUT's
  speed are checked separately, by comparing the timestamps of records.
- A wait skips records that do not match, and will not return them later. Tests
  must therefore wait for things in the order they expect them. Skipped records
  stay in the journal, so searches can still find them.
- The MQTT client's `wait_for_publish()` keeps a position for each topic
  filter, because a device's topics are independent streams: waiting for
  telemetry must not skip the statuses that arrived before it (E-14).
- A wait returns an object for the record. It gives access to the record's
  fields and to any follow-up actions, such as `respond()` for an HTTP request.
- Failures that a test expects have their own waits, such as
  `wait_for_handshake_failure()`. If a test had to catch a failed wait instead,
  the journal would show a failed expectation in a test that passed.
- Each wait records its result, linked to the record it returned.
- A wait that runs out shows up to three records that came closest, and each
  field that differs, with both values (EXP-6). Close means nearly right: the
  same event with another value, a name or topic that is almost the same,
  another change to the same file. It also points out a record that matches but
  that an earlier wait returned or went past. If nothing came close, it says
  nothing about it.

```python
spool.write("001.json", SAMPLE)       # recorded once the file is in place
request = cloud.wait_for_http_request()
assert request.json() == SAMPLE
request.respond(202)
spool.wait_for_change("001.json", "deleted")
```

This simple rule is enough for the PoC. A production version needs more ways to
state what must happen. For example, a test may require the next record to
match without skipping anything, or limit how many matching records may occur
(EXP-9).

### Searches

Not built as a general search. What exists: `expect_sequence()` below, the
channels' `expect_no_...()` calls, which cover a time from when they are called,
and lists of past records, such as `log_events()` and `packets()`, for a test's
own `assert`. The rest of this section is the design.

A search has a **starting point**, a **condition** and a **time limit**. By default, the starting point is the start of the test, but it can be
any record, including a lifecycle event.

- Only records with a higher `seq` than the starting point are considered.
- The time limit is measured from the starting point's `mono_time`, not from
  when the test calls the expectation. A slow test can therefore neither miss
  an early message nor extend the limit by accident.
- "Expect a match" passes as soon as a matching record falls within the time
  window.
- "Expect no match" fails as soon as a matching record falls within the window.
  Otherwise, it can pass only after the window has ended.
- At the end of a window, the harness waits briefly for records that were
  observed in time but have not reached the journal yet. Each channel type
  defines how long this wait needs to be.
- If the channel stops working during the window, the result is a harness or
  environment error. Known gaps in a log are handled as described in LOG-7.

A DUT that disconnects is not a channel failure, because that may be the
behaviour being tested.

### Order across channels

`seq` is the order in which records entered the journal. It is not proof of the
order in which things happened inside the DUT. Serial buffering, for example,
can make a log entry arrive after a network message that the DUT sent later.

Checks across channels therefore compare `mono_time` and use a stated
tolerance. If the records are closer together than the tolerance, the result is
inconclusive.

Not built yet: `expect_sequence()` compares the order of arrival only (EXP-5).
The design is a `tolerance` in seconds, given by the test, for neighbouring
steps on different channels. A step that came after the one before by less than
that, or just before it by less, is inconclusive. The whole sequence is checked
first, and a step that fails counts before one that is unclear. There is to be
no default: in the sensor gateway's tour, 5 ms would make 81 of 86 good runs
inconclusive, because one step causes the next at once. The owner decided on
2026-12-23 to wait until a project needs it.

Device timestamps can be used for diagnosis, but they are not
compared with harness time unless the clocks are known to be synchronised.

For the same reason, a log event should not normally be the starting point for
a network expectation. It is safer to use an earlier action for both, such as
the reset in the example below.

### Example search

This example shows the general idea. It isn't built.

```python
def test_reports_status_after_reset(dut, mqtt, log):
    # Recorded just before the reset, so even an immediate reaction is included.
    reset = dut.reset()

    log.expect(event="boot_complete", after=reset, within=10)
    connect = mqtt.expect(type="mqtt.connect", after=reset, within=15)
    assert connect.attributes["client_id"] == dut.id

    mqtt.expect(
        type="mqtt.publish",
        direction="inbound",
        topic=f"devices/{dut.id}/status",
        payload={"state": "ready"},
        after=connect,
        within=5,
    )
```

### Sequences, time limits and data budgets (PoC)

Two checks look across channels. Both record their results, so the sequence
diagram shows them.

**`expect_sequence(journal, steps)`** checks that records happened in a
given order.
- **Steps:** each step is a label and a record selector
  (`tiny_test_harness.selectors`). The performance report's `latencies.toml`
  uses the same keys.
- **Order:** each step matches the first record after the previous step's
  record. Records in between are allowed.
- **Time limits:** a step's `within` limits the time since the previous step.
  `total` limits the time from the start to the last step.
- **Starting point:** the start of the test function, or a record passed as
  `since`. The limits are measured between records' `mono_time`, as for
  searches.
- **Live or afterwards:** records already in the journal count, so the same
  check works while the steps happen and after they have happened.
- **What's recorded:** each matched step becomes a passed check on its
  record.

This covers part of EXP-9. Still missing: requiring that nothing comes
between two steps, and limiting how often something happens.

```python
expect_sequence(journal, [
    step("gateway starts", type="dut.started"),
    step("asks to enroll", type="http.request", target="/v1/enroll", within=2),
    step("reports online", type="mqtt.publish", topic="devices/+/status",
         body={"state": "online"}, within=2),
], name="installation", total=3)
```

**`expect_data_at_most(journal, *channels, total=, sent=, received=)`**
checks a data budget.
- **What's counted:** bytes on the wire, including TLS but not TCP/IP
  headers, on open and closed connections since each channel started.
  `sent` is from the device, `received` is to it.
- **The TCP proxy** counts the bytes it forwards.
- **The HTTP server** reads the kernel's counters (Linux `TCP_INFO`), because
  it ends TLS itself. Bytes it sends count once the client has acknowledged
  them.

The results of waits and searches are recorded automatically. Plain `assert`
statements are not, but the pytest plug-in stores each test's outcome and the
reason it did not pass (REC-14).

Tests use a synchronous API, which keeps them easy to read. Channels do their
work in the background, so they keep receiving data while a test is busy or
waiting.

## 5. Channels

### 5.1 MQTT

**Decided:** the first version uses client mode. The harness starts a Mosquitto
broker with a configuration that it generates, including ports, TLS
certificates and access rules. The DUT connects to the broker, and so does the
harness's own MQTT client.

- The harness subscribes to the topics a test watches, or to `#`. It records
  each message that the broker delivers, with its topic, payload, QoS, retain
  flag and properties.
- The harness connects to the broker with MQTT 5.0, whatever version the DUT
  uses. This lets it use *no local*, so that it does not receive its own
  messages, and *retain as published*, so that it sees the retain flag that the
  publisher set.
- The harness subscribes with QoS 2, so each record shows the QoS that the
  publisher used.
- A message is timestamped when the harness receives it, after the broker has
  forwarded it. With a local broker, this delay is small but not zero.
- **Settled in stage 1:** the harness's own publish is recorded when it is
  handed to paho-mqtt, because paho writes from its own thread. `publish()`
  then waits, outside the journal lock, until the broker has the message, and
  records `mqtt.publish_failed` if it does not. This deviates from D-11, which
  records an action only once it has succeeded.
- Tests can stop or restart the broker, for example to check that the DUT
  reconnects. The broker keeps sessions and retained messages across the
  restart, and the harness client keeps its session, so it misses nothing
  that the DUT publishes before the client has reconnected.
- Each test starts with a new or cleared broker, so that retained messages and
  sessions from earlier tests cannot affect it (MQTT-5).

```python
status = mqtt.wait_for_publish(topic="devices/42/status")
assert status.json() == {"state": "ready"}
mqtt.publish("devices/42/commands", {"cmd": "report"}, qos=1)
mqtt.publish("devices/42/commands", b"\x01", content_type="application/x-cbor", message_expiry=30)
```

**Other formats than JSON** (CH-4): a project gives a `Codec`, two functions
and a name, to the calls that send or read a payload. MQTT messages, proxy
packets, HTTP bodies, files and the steps of `expect_sequence()` take one. The
harness has no codecs of its own, no list of them, and doesn't choose one by
content type, so a test always says how it reads a payload. Records keep the
bytes, whatever the format.

```python
CBOR = Codec("CBOR", cbor2.dumps, cbor2.loads, content_type="application/cbor")
mqtt.publish("devices/42/commands", {"cmd": "report"}, codec=CBOR)
assert mqtt.wait_for_publish("devices/42/status").decode(CBOR) == {"state": "ready"}
```

Client mode cannot see the DUT's CONNECT packet, so its client ID, will and
keep-alive are not visible. Nor are its subscriptions, acknowledgements or TLS
handshakes. Mosquitto's own log records connections, disconnections, client IDs
and TLS errors, so the harness can read it as a log channel (MQTT-8). That fills
part of the gap without changing the broker.

#### Server mode (later)

Server mode is needed when a test must verify how the DUT uses the protocol, or
control the broker's answers. These are the options:

| Option | Advantages | Disadvantages |
|---|---|---|
| A. Standard broker, with the harness as another client | Simple, and uses mature tools. | This is client mode, not server mode. It sees only published messages, and gives little control over faults. |
| B. Python broker inside the harness | No separate broker, and may allow full control. | Depends on the broker's quality and on how much access it gives to its internals. |
| C. MQTT-aware recording proxy in front of a standard broker | Sees every packet and can inject faults, while a mature broker handles sessions, retained messages and wills. | Needs an MQTT packet parser and a separate broker process. The broker still answers the DUT, and the proxy must check client certificates itself. |
| D. Custom MQTT server controlled by each test | Full control, including deliberately invalid behaviour. | We would have to implement the broker rules in MQTT-5 ourselves. |

Option C is the likely starting point. If tests must control every answer from
the broker, option D becomes more attractive. Before choosing, a short
prototype should handle MQTT 3.1.1 over mutual TLS, packets that arrive split
or combined, and a delayed acknowledgement.

#### Decision proposal (2026-12-05)

The demo reviewers asked to see inside MQTT: CONNECT, the MQTT version,
subscriptions, and unhappy cases (`docs/history/analytics-evaluation.md`, section 9).

**The split.**
- **The packet layer is small.** It has 15 packet types,
  variable-length integers and length-prefixed strings, plus 27 property
  types and reason codes in 5.0.
- **A broker's behaviour is large.** Sessions, QoS 1 and 2 redelivery,
  retained messages, wills, wildcard matching, shared subscriptions, flow
  control and routing between clients.
- **A test server is not a broker.** It serves one DUT, and the test decides
  every answer, as with the HTTP server. So it needs the packet layer and a
  scripted API, but none of the broker's behaviour. Mosquitto stays the
  reference for broker behaviour and for plain messaging tests.

**Existing codecs** (checked 2026-12-05):
- **mqtt5** (BSD, Rust core, 0.8) and **mqttproto** support MQTT 5.0 only,
  and validate what they read.
- **Eclipse paho.mqtt.testing** covers 3.1.1 and 5.0 and includes a test
  broker. It has no releases, and its packet code hasn't been reviewed for
  this use.

None of them offers what a test harness needs most:
- **both versions,** because embedded devices often still use 3.1.1;
- **permissive decoding,** which records a protocol violation instead of
  rejecting the packet;
- **deliberately invalid encoding,** for unhappy-path tests.

**Proposed steps.** Each step is useful on its own.

1. **A codec of our own** for 3.1.1 and 5.0, in
   `tiny_test_harness.mqtt_codec`.
   - It decodes permissively and lists violations.
   - It encodes any fields, including invalid ones.
   - It's checked against traffic from paho-mqtt and Mosquitto, so a codec
     bug doesn't blame the DUT. (2–4 days.)

   **Status: first version done** (about 590 lines, 11 tests).
   - **Packets:** all 15 types in both versions, with every 5.0 property and
     reason code names.
   - **Framing:** bytes that arrive split or combined.
   - **Violations it lists,** such as:
     - wrong reserved flags;
     - QoS 3;
     - wildcards in topic names;
     - invalid UTF-8;
     - properties in the wrong packet, or repeated;
     - 3.1.1-only rules;
     - non-minimal lengths;
     - packets that end early.
   - **Encoding:** any fields, with overrides for flags, body and length.
   - **How it's checked:**
     - Real paho-mqtt and Mosquitto exchanges, in 3.1.1 and 5.0, decode with
       no violations. They cover CONNECT with a will, subscriptions, QoS 0,
       1 and 2 in both directions, unsubscribe and disconnect.
     - The independent codec mqtt5, a test-only dependency, reads our packets
       and we read its packets, with the same fields.
   - **Not done yet:** decoding enhanced authentication beyond the AUTH
     packet itself, and limits such as maximum packet size. Those belong to
     the proxy and server steps.
2. **Option C as a TLS-ending recording proxy** in front of Mosquitto, used
   only when a test asks for it.
   - **What it records:** every packet in both directions, which answers
     MQTT-3.
   - **Faults it can inject:** dropping or delaying acknowledgements, failing
     a subscription, refusing a connection. This answers part of MQTT-6.
   - **Mutual TLS** then ends at the proxy, so the proxy must check client
     certificates itself. Tests of the broker's own certificate checks, such
     as T16, keep the plain byte proxy.
   - **Pinning:** a DUT that pins the broker's certificate needs the direct
     path. (3–5 days.)
   **Status: first version done.**
   - **Code:** `tiny_test_harness.mqtt_proxy.MqttProxy`, with tests against
     paho-mqtt and Mosquitto.
   - **Event loop:** one thread per connection with non-blocking sockets,
     because a TLS socket is not safe to read and write from two threads.
   - **Waits and checks:** `wait_for_packet()`, `packets()` and
     `expect_no_packet()`.
   - **Interception:** `intercept(type, sender=, where=, count=)` holds
     matching packets. Each one is then forwarded, dropped, replaced, or
     answered by the test in place of the other side.
   - **Ordering:** holding a packet holds the later packets in its
     direction, as TCP would.
   - **Passwords** are never recorded.
   - **A hostile peer** (MQTT-16): `mutate()` changes packets as they pass,
     with mutators that flip bits, cut or lengthen a body, break the
     remaining length, repeat or drop a packet. Each change is drawn from
     a seed and the packet's index, so `Mutation.replay()` repeats it, and
     the record keeps the bytes before and after. `pace()` trickles a
     side's bytes and `stall()` stops them, for timeouts that only a slow
     peer reaches. Both act on the send buffers, so a stalled side costs
     no CPU.
   - **Upstream identity:** the proxy connects upstream with a certificate
     that has the DUT's common name, so Mosquitto's
     `use_identity_as_username` still sees the device.
   - **In the gateway's tests:** `link` leads through the proxy when a test
     uses `mqtt_proxy`, so TCP faults and data counting still work in front
     of it.
   - **In the sequence diagram:** CONNECT, CONNACK, subscriptions and
     DISCONNECT appear by default; the other packets appear with "All MQTT
     packets".
   - **What it found:** two problems in the sample gateway, which 87 tests
     had missed. Both are now fixed. The original behaviours remain
     available as the injected bugs B-16 and B-17 in
     `docs/reference-app.md`.

3. **Option D as a scripted server, not a broker.** (4–6 days.)

   **Decision (2026-12-05): not now.** The proxy already expresses most
   unhappy cases. It can refuse a CONNACK, fake `session_present`, limit the
   client through CONNACK properties, redirect with `0x9C`, refuse, downgrade
   or lose a SUBACK, lose or delay acknowledgements, drop PINGRESP, and send
   malformed packets in place of real ones.

   The one gap was packets the server sends unprompted: a DISCONNECT, a
   duplicate PUBLISH, or more than the client allows. That gap is closed by
   `MqttProxy.inject()` and tests T27 to T29.

   **What still needs a scripted server:**
   - **Enhanced authentication:** AUTH exchanges, which the real broker would
     never take part in.
   - **Sessions whose state the test defines entirely,** such as QoS 2
     messages in flight on resume.
   - **Running without any broker binary.**

   **Revisit when any of these happens:**
   - a DUT uses enhanced authentication;
   - a DUT depends on persistent sessions with QoS 2 in flight;
   - tests must run where Mosquitto isn't available;
   - MQTT-SN or another variant is needed.

   **Why wait:** a scripted server would be a second MQTT server to
   maintain. Tests against it would show behaviour against our server, not
   a real broker.

### 5.2 HTTP

When the DUT is a client, the harness runs an HTTP server, and the test handles
each request itself (CH-7). The test waits for a connection or a request, then
responds or drops the connection. One connection can carry several requests, so
connections and requests have separate waits, and each request identifies its
connection.

Responses carry the standard reason phrase for their status, as real servers
do, because DUTs may log or compare it.

A response counts as sent once it has been written to the socket, and is
recorded then. While the harness writes it, the journal accepts no other
records, so the client's reaction cannot appear before the response. If sending
fails or takes longer than the time limit, that is recorded instead, linked to
the request, and the connection is closed. Whether the DUT received and acted
on the response can only be seen from what it does next.

When a test ends, requests that it has not answered are recorded as unanswered,
and their connections are closed.

Not built yet: when the DUT is a server, the harness is to send requests with an
HTTP client (HTTP-2). Both roles are to use the same record types.

The server library must let us truncate a response or drop its connection
(HTTP-5). The PoC uses `h11`, which leaves the sockets under our control.
`respond(..., cut_after=n)` sends the headers for the whole body but only its
first `n` bytes, then drops the connection; the response record notes where it
was cut. Deliberately invalid responses would need a way to bypass `h11`.

### 5.3 Logs

Log handling has four separate steps:

```text
source -> framing -> decoding -> contract check
serial    lines      JSON        event and field rules
```

The source, framing and decoder can each be replaced. For example, a binary log
format could use a different framing and decoder while keeping the same
contract. Data that cannot be framed or decoded is recorded in its original
form, and the decoder tries to recover at the next valid entry.

One possible event, shown here as a line of JSON:

```json
{"v":1,"seq":42,"ts_ms":10342,"level":"info","module":"net","event":"mqtt_connected","fields":{"attempt":2}}
```

The log contract is a TOML file (`contract.py`), kept with the DUT's source. It
defines `mqtt_connected`, with its level, and requires `attempt` to be an
integer. The choices behind it, decided by the owner on 2026-12-23:

- **TOML, not JSON Schema:** it needs no new dependency, can be read and
  reviewed as it is, and says what a schema can't, such as an event's meaning
  and its number.
- **One type for each field name,** with exceptions for single events, as
  firmware usually has one key for each field.
- **What the contract doesn't have is a violation,** also a new field. The
  firmware and its contract come from the same source tree, so a difference
  means that one of them is wrong. `violations="record"` is for the others.
- **A violation doesn't hide the event.** It is a record of its own,
  `log.violation`, related to the `log.event`, so waits still find the event.
- **Lines that aren't events are a separate matter** (`plain_lines`): boards
  print text of their own, and their events can still have a contract.

**Gaps** (LOG-7). `seq` counts the device's log entries, so that lost ones
show. The contract names the field (`sequence`). It is separate from the
journal's `seq`. A `log.gap` record marks missing numbers, and a lost serial
port is a gap too. The rules, decided by the owner on 2026-12-23:

- **A gap alone changes no result.** Only a check that an event was *not*
  logged is inconclusive, if the gap is in the time it covers.
- **An awaited event that never came is a failure,** also with a gap, which
  the message then mentions. A board that dies often takes its serial port with
  it, and "inconclusive" would make a real fault look like bad luck.
- **A gap can show late,** as a missing number is noticed only at the next
  line. The channel therefore looks again at its passed checks when it closes.
- **A number that isn't higher than the one before is a new start,** from 0 or
  1: after a reset, or when the counter wraps. The first number seen is where
  counting begins, as the harness may have started to listen late.
- **What can't be seen:** lines lost at the end of a log or just before a
  reset, and a test's own `assert` on `log_events()`.

Not built yet: `v`, which identifies the contract version.

JSON is easy to start with, but it may use too much bandwidth, memory or flash
on small devices. The contract therefore describes the *meaning* of events and
does not require JSON. It should also be possible to generate firmware code
from the contract later, so the two stay in step.

### 5.4 TLS

TLS is set up in the same way for MQTT and HTTP. A shared service loads
certificates or creates a test CA and the certificate types listed in TLS-3.
Private keys are kept outside the database, with restricted file permissions.

Each connection attempt gets a `connection_id` *before* the TLS handshake. This
lets failed handshakes be recorded and checked even though no MQTT or HTTP
message was received.

TLS is Python's `ssl` module. What it supports depends on the Python version and
the OpenSSL build. PSK isn't supported yet (TLS-6).

In the PoC, the HTTP server records each client certificate with its
handshake: subject, common name, issuer, serial number, validity and SHA-256
fingerprint. Tests read it from the connection or the request. For devices
that enroll, `tiny_test_harness.pki.CertificateAuthority` issues certificates
and signs CSRs, with lifetimes as short as a few seconds. Its key stays in
memory. It also plays a manufacturer: a root and an intermediate CA that
issue IEEE 802.1AR IDevIDs (TLS-9, `docs/device-identity.md`). The record of
a client certificate then also holds the device's serial number and
HardwareModuleName. `cryptography` keeps an otherName's value as DER, so
`pki` encodes and parses the HardwareModuleName's few DER elements itself.

**Handshake contents.** A ClientHello and ServerHello are sent unencrypted,
also in TLS 1.3, so the harness reads them without decrypting anything
(`tiny_test_harness.tls_hello`).
- **The TCP proxy** reads both as they pass.
- **The HTTP server** peeks at the ClientHello before its TLS layer reads it.
- **Records:** `tls.client_hello` holds the offered versions, cipher suites,
  groups, key shares, signature algorithms, SNI and ALPN, with IANA names.
  `tls.server_hello` holds the agreed version, cipher suite and group.
- **Waits:** `wait_for_client_hello()` returns a `ClientHello`, so a test
  can turn a security policy into checks (T21 in `docs/reference-app.md`).

The certificates inside the handshake are encrypted in TLS 1.3, and so is
all MQTT traffic. Seeing MQTT packets needs a proxy that ends TLS, or the
harness acting as the broker (`docs/history/analytics-evaluation.md`, section 9).

**Secrets (REC-9).** The journal removes secrets before a record is stored or
seen by a test. PEM private keys are always removed. Tests name other secrets,
such as tokens, with `journal.add_secret(value, label)`. The removed text is
replaced with `[removed: <label>]`, and the record's `removed` attribute lists
the labels. The run's metadata is stored before the first test, so
`add_secret()` cleans it too, but not the records that came earlier. Keys in
binary DER form, and secrets in other encodings such as
base64, are not recognised.

#### Revoked certificates (TLS-11)

Designed and built on 2026-12-24, for the lean-c-iot-client.

**The need.** A server must refuse a certificate whose key is known to be
stolen, although it hasn't expired. The CA says so in a signed list of
revoked certificates, a CRL. The lean-c-iot-client wants to test that its
device, once revoked, is refused by a real broker, waits its long delay, and
connects again once the list lets it in.

**What Mosquitto does,** measured with 2.0.21 and OpenSSL 3.5, with TLS 1.2
and 1.3:

| The lists that the broker has | A revoked device | Other devices |
|---|---|---|
| One from each CA that issued a client's certificate | Refused: `certificate_revoked` | Accepted |
| None from the CA of some clients | | Those clients are refused, as `unknown_ca`. **The harness's own client too** |
| One that has expired | Refused | **All of that CA's refused,** as `certificate_expired`, though no certificate has expired |
| Two from the same CA, the second of them naming the device | **Accepted** | Accepted |
| One signed with another key | Refused, as `unknown_ca` | All of that CA's refused, as `unknown_ca` |
| One that revokes the intermediate CA | **Accepted:** only the device's own certificate is checked | Accepted |
| A new one, read after SIGHUP | Refused from its next connection. **One that is open stays open** | Accepted |
| A file that is missing or damaged at SIGHUP | **Accepted:** the broker logs an error and goes on without any list | Accepted |
| An empty file at the start | The broker doesn't start | |

The rows in bold would let a test pass, or fail, for the wrong reason. The
design makes them hard to run into.

**1. The CA makes a list,** in `pki`:

```python
crl = idevid_ca.revocation_list([device])       # Issued, or an x509.Certificate
nobody = idevid_ca.revocation_list()            # a CA with nothing revoked needs one too
late = idevid_ca.revocation_list(valid_for=timedelta(hours=-1))     # an expired list
```

- **The test names everyone revoked, each time.** The CA remembers nothing,
  so the test shows the whole truth (D-8), and a certificate can be let in
  again by leaving it out.
- **A certificate from another CA** raises `ValueError`: its serial number
  would mean nothing in this CA's list.
- **Each list has a higher number** than the CA's last one, as RFC 5280 asks.

**2. A CA made elsewhere** can make lists too:

```python
server_ca = CertificateAuthority.load(ca.cert_pem.bytes(), ca.private_key_pem.bytes())  # trustme's
```

It is needed at once: the harness's own MQTT client usually has a certificate
from `trustme`, and the broker refuses it without a list from that CA.

**3. The broker takes the lists:**

```python
broker = Mosquitto(journal, workdir, ..., revocation_lists=[idevid_ca.revocation_list(),
                                                            server_ca.revocation_list()])
broker.reload(revocation_lists=[idevid_ca.revocation_list([device]), server_ca.revocation_list()])
```

- **As with `acl`,** `reload()` can change the lists only if the broker was
  created with some.
- **Refused with `ValueError`:** no lists at all, two from the same CA, or
  something that isn't a list.
- **`reload()` fails with a `HarnessError`** if the broker's log says that it
  couldn't read the lists. Otherwise the broker would let everyone in, and a
  test that expects a device to be accepted would pass. Mosquitto says when
  it starts to reload, not when it has finished, so the harness makes a
  connection and waits until the broker logs it: by then any error is logged.
- **Recorded:** `broker.started` and `broker.reload_requested` show each
  list's CA, number, expiry and revoked serial numbers. The records of a
  client's certificate have its serial number already. The sequence diagram
  shows each change, as it does a change of the access rules.

**4. The HTTP server and the MQTT proxy need nothing new.** They take a
Python `ssl.SSLContext`, which checks a list that is loaded from a file, with
`verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF`. Tried, and it refuses a revoked
certificate. `docs/device-identity.md` has the recipe.

**Not included:**
- **Revoked intermediate CAs.** Mosquitto doesn't check them.
- **OCSP,** where the server asks the CA about each certificate. Mosquitto
  doesn't ask about its clients.
- **EMQX,** which the lean-c-iot-client also tests against. It is said to
  fetch lists over HTTP, from an address in each certificate, which isn't
  checked yet. Then `CertificateAuthority` would need an option for the
  address. A second step, if wanted.

**A risk to know about.** With TLS 1.3 a client thinks the handshake is done
before the server has checked its certificate. In the trials the client
sometimes saw only a reset connection, not the alert. A test should
therefore take the reason from the broker's side, and not require the alert
at the device.

**Tests:** `tests/test_revocation.py`, against a real Mosquitto. The rows of
the table about a wrong key, a revoked intermediate CA and an empty file were
tried by hand only: the harness makes no such lists.

### 5.5 Files

A file channel watches one directory. Tests also use it to act as the
application that shares files with the DUT.

- **Test actions:** `write()` and `delete()`. By default, `write()` writes a
  temporary file and renames it, so the DUT never sees part of a file. Each
  action is recorded once it has succeeded, before the watcher can record its
  effects.
- **Watching:** a background thread checks the directory every 10 ms. It records
  each matching file that is created, modified or deleted, with its content at
  that time. A file that is renamed over another one is recorded as a
  modification.
- **The tests' own actions:** the effect of `write()` or `delete()` is recorded
  right after the action, so a file that the test writes is always seen to
  exist, even if the DUT deletes it before the next check. Stage 1 needed this:
  the gateway dropped files within 4 ms of the test writing them.
- **Limits:** periodic checks can miss short-lived states that the DUT creates,
  such as a file that it creates and deletes between two checks. One check can
  also see some of the DUT's changes but not others, so observed changes may
  be in a different order from the DUT's actions. `wait_for_changes()` waits for
  several changes in any order.

Linux's inotify would detect changes sooner and miss fewer of them, but it is
Linux-only and does not work on every file system. Periodic checks would also
work for directories on a hardware DUT, for example over SSH (FILE-4).

### 5.6 DUT processes

A DUT that runs as a local process is started, stopped (SIGTERM) and killed
(SIGKILL) through a process channel. Its stderr is the log source of section
5.3, framed as lines and decoded as JSON. Each line becomes a `log.event`
record, or `log.invalid` if it isn't an event or the decoder fails on it. Each exit is recorded after
the process's last log line, with its exit code and whether the test caused
it.

When the test ends, the channel fails the test if the process exited without
being asked to, or its log has lines that aren't events or events that break its contract. A Python traceback
is therefore reported as a failure with the traceback's lines.

Some DUTs are meant to exit by themselves, for example when their
configuration is invalid. A test says so with `wait_for_exit(code=2)`: the exit
then fails the test only if the code differs, does not count as a crash, and
is recorded as a check.

### 5.7 Network faults

A TCP proxy between the DUT and a server injects faults without changing
either of them. It forwards bytes unchanged, so TLS still runs end to end.
Tests can refuse new connections, hold the bytes in one direction, and drop
open connections.

The proxy also records:
- **every connection attempt,** so tests can measure the DUT's retry timing
  without relying on its logs;
- **the bytes each connection carried,** for data budgets;
- **the unencrypted TLS hellos** (section 5.4).

Holding the server's bytes to the DUT is how stage 1 tests "the broker has the
batch, but the DUT never heard so" deterministically. Stopping the broker can
only test that if a batch happens to be in flight at that moment.

### 5.8 PKCS#11 tokens

Devices often keep their keys behind PKCS#11, in front of a TPM, OP-TEE or a
secure element. On the network, nothing changes: servers see the same
client certificate. The harness is affected in two ways:

- **Setup:** keys for a test go into the token, not into files.
- **Verification:** a test can check that a key was generated in the token
  and can never leave it. With key files, the best available check is the
  file's mode.

**What the harness provides** (`tiny_test_harness.pkcs11`):
- **`SoftToken`:** a SoftHSM2 token per test, in its own directory. Its
  PINs are journal secrets.
- **`TpmToken`** (`tiny_test_harness.tpm`): a tpm2-pkcs11 token per test,
  on its own swtpm, behind tpm2-abrmd on a private D-Bus session bus, as
  a device's TPM 2.0 is behind the kernel's resource manager. It has every
  method below. tpm2-pkcs11 creates every key able to decrypt as well as
  sign, and refuses a sign-only template with an error that names
  CKA_VERIFY; and it imports keys only through tpm2_ptool, which leaves
  them extractable until the harness marks them otherwise.
- **`import_key()`:** puts a key into the token, for test setup.
- **`generate_key()` and `write_certificate()`:** generate a key pair in the
  token, and store a certificate there, as a device or a factory does.
- **`provision_idevid()`:** leaves the token as a factory leaves a device
  (TLS-10): a key generated in it, an IDevID issued for that key, and the
  IDevID and its CA certificates stored next to it.
- **`objects()`:** a recorded snapshot of the token's objects, with their
  security attributes and public key fingerprints, never key material.
- **`expect_protected_key()`:** checks `CKA_SENSITIVE`, `CKA_EXTRACTABLE`,
  `CKA_ALWAYS_SENSITIVE`, `CKA_NEVER_EXTRACTABLE` and `CKA_LOCAL`.

The harness reaches the token from a short-lived subprocess that uses
python-pkcs11. A PKCS#11 library reads its configuration once per process,
and each test has its own token.

**How the DUT reaches its keys.** A DUT that uses OpenSSL 3 does so through
pkcs11-provider. A program that can only load key files, such as Python's
`ssl` module and so the sample gateway, loads a PEM file that holds just the
key's URI. The signing in the TLS handshake then happens in the token.

**Two configuration details:**
- **SoftHSM2 quirks:** SoftHSM2 uses OpenSSL itself, so the provider needs
  the module quirks `no-deinit no-operation-state`.
- **Algorithm choice:** a default property query of `?provider=default`
  keeps all other algorithms out of the token.

**Real hardware.** tpm2-pkcs11 and OP-TEE's libckteec expose the same
interface. So the inspector works unchanged when the harness runs on the
same Linux host as the DUT, as `TpmToken` shows for tpm2-pkcs11.

For a remote embedded DUT, the harness can't reach the token. It then checks
what it can see from outside:
- the CSR's key matches the certificate;
- the TLS handshake uses that certificate;
- no private key appears in any file or record.

## 6. Storage

The journal (`journal.py`) writes to SQLite itself, and the reports read it.

| Table | Contents |
|---|---|
| `runs` | Each run's start and end times, and its metadata, a JSON object (below). A run without an end time didn't finish. |
| `tests` | Each test in a run, with its outcome, start and end times, and the reason it did not pass. A test without an outcome did not finish. The outcomes are passed, failed, inconclusive, error and skipped. If a test has several problems, an error counts first, then a failure, then an inconclusive result. |
| `records` | The journal, with one row per record. `(run_id, seq)` is unique. |

DUTs, channels and connections have no tables of their own: a record names its
DUT, channel and connection. The schema's version is SQLite's `user_version`,
and `journal.py` upgrades an older database when it opens it (REC-12).

Results and records can be queried together (REC-14):

```sql
-- Every failed test in a run, with its records
SELECT t.test_id, t.message, r.seq, r.type
FROM tests AS t JOIN records AS r USING (run_id, test_id)
WHERE t.run_id = ? AND t.outcome = 'failed'
ORDER BY r.seq;
```

One harness process writes to each database file, and parallel processes use
separate files. The files should be on a local disk, because SQLite locking can
be unreliable on network file systems. PostgreSQL, with SQLAlchemy and Alembic,
was the plan for several processes that write to one database (REC-6, D-6). It
isn't planned any more.

Expectations always use the in-memory journal, so the choice of database does
not affect how they work.

**What is stored for reports.** The reports in
`tiny_test_harness.reports` (see `docs/history/analytics-evaluation.md`) need three
things beyond the records of section 3:

- **Run metadata,** a JSON object in `runs.metadata` (schema version 3). The
  pytest plugin stores:
  - `host`, `python`, `harness_version`, `pytest_args`, and `packages` and
    `openssl`: the versions of the packages the harness uses, and of Python's
    OpenSSL;
  - `branch` and `commit`, read from the `.git` of pytest's root or of the
    nearest folder above it, also in a git worktree, so whether the tree had
    uncommitted changes is unknown. The environment variables `TTH_COMMIT` and
    `TTH_BRANCH` replace them, for a container that doesn't have the
    repository;
  - `label` from the `TTH_LABEL` environment variable, which names the bug
    injected into the device. The reports take a run without one for a clean
    run;
  - `dut_config`, the `[dut]` table, with only the names of the variables in
    its `env`, and `dut_file`, the file's path in the project (only its name
    if it is elsewhere), with `dut_kind` and `dut_capabilities`;
  - `log_contracts`, the version of each log contract used.

  A conftest adds the DUT's details with
  `run_journal.set_metadata(dut=..., dut_version=...)`. What isn't known is
  `null`: a package that isn't installed, a commit outside a git repository,
  a DUT whose version nobody gave (REC-4). Secrets are removed from metadata
  as from records.
- **The image flashed:** `device.flash` and `dut.flashed` hold its `sha256`
  and `size` beside its path, as two builds can have the same path. They are
  `null` if the file couldn't be read.
- **Test phases:** `test.call_started` and `test.call_finished` records around
  the test function, so that reports can tell the test's own actions from its
  fixtures'.
- **Sections:** `journal.section(title)` writes a `test.section` record, which
  a sequence diagram shows as a heading. Long tests, such as the tour in
  `tests/sensor_gateway/test_tour.py`, use it to name their parts.

## 7. Configuration and security

A `[dut]` file describes the DUT, its adapter and its log, so the same test can
use a different DUT (DEV-4). Everything else, such as the channels and their
certificates, is set up in Python, usually in fixtures. A run stores the table,
but not the values in its `env` (section 6). What is set up in Python is
known by the commit.

- The harness is for isolated test networks, not the public internet. A hardware
  DUT needs a network address it can reach, so that address is set explicitly.
  By default, services listen only on the local computer.
- Data from the DUT is untrusted. Parsers need size limits, and decoding errors
  must not stop the harness. Data that exceeds a parser's limit is recorded in
  shortened form with an error, and this is not treated as complete capture.
- Automatic removal covers only configured secrets and cannot recognise unknown
  ones. Databases and exports may therefore contain sensitive data and need
  suitable protection.
- A secret doesn't belong in pytest's arguments or in a `[dut]` command. Both
  are stored before a test can name the secret, and although `add_secret()`
  then removes it from the metadata, the database file can keep traces of the
  old text.

## 8. Design decisions

Decisions marked **decided** were made by the project owner. The others are
proposals until the evaluation is complete.

| ID | Proposal | Main reason | What could change it |
|---|---|---|---|
| D-1 | Use one journal as the basis for all expectations. | Gives every channel the same behaviour and ties results to evidence. | An existing tool already provides this. |
| D-2 | Keep active records in memory and save them in batches. **Built otherwise:** each record is committed at once. | Database delays do not affect the protocol. The trade-off is that a crash can lose up to one second of records. | Formal test evidence needs stronger guarantees (Q-6). |
| D-3 | **Decided:** start with MQTT client mode, using Mosquitto. | Checks what the DUT publishes, and when, with little code and a mature broker. | Tests need to verify how the DUT uses the MQTT protocol, which requires server mode. |
| D-4 | Use pytest, but keep the core independent of it. | Avoids writing a test runner without tying the core to one. | The evaluation favours another framework. |
| D-5 | Give tests a synchronous API, with channel work in the background. | Keeps tests simple without interrupting capture. | Tests need complex parallel actions. |
| D-6 | Use SQLAlchemy Core and Alembic. **Not used:** PostgreSQL isn't planned. | Supports both databases without object-relational mapping. | PostgreSQL is dropped from the plan. |
| D-7 | Keep log contracts independent of the log format. | Supports both JSON and compact binary logs. | An existing log format already provides a suitable contract. |
| D-8 | **Decided:** tests control every response and action. | Tests show every step the DUT takes, and nothing happens without the test (CH-7). | MQTT server mode, if tests must also control the broker's answers. |
| D-9 | **Decided:** store each test's result with its records. | One query finds the failed tests and their evidence (REC-14). | |
| D-10 | Give every channel the same pattern: step-by-step waits that return objects with follow-up actions. | Once you know one channel, you can use the others (CH-8). | A channel's protocol does not fit the pattern. |
| D-11 | **Decided:** record a test action once it succeeds, for example once a response is written to the socket. | Matches what "sent" means to a tester. Holding the journal during the action keeps causes before their effects. | Large transfers would hold the journal for too long. |
| D-12 | **Decided** by the owner on 2026-12-09: build the serial log and the DUT adapter (LOG-1, DEV-4 to DEV-6) on pyserial, not on labgrid or pytest-embedded. The adapter runs the usual tools by command, such as openocd, probe-rs and uhubctl. | Both tools read a console through pexpect, which would have to be wrapped in a thread to feed the journal anyway: more code than reading pyserial straight. labgrid brings grpcio, protobuf, pyudev and an LGPL-2.1 licence for drivers that are a few commands here; pytest-embedded's flashing and QEMU support are built for Espressif chips. | A lab that shares boards between many users: then a labgrid-backed adapter, as an optional extra. |

## 9. Main risks

| Risk | How to reduce it |
|---|---|
| We rebuild something that already exists. | Evaluate tools and combinations of tools before building. |
| Client mode misses MQTT problems that only show in the packets. | Read the broker's log (MQTT-8), and add server mode when a project needs it. |
| Tests depend too heavily on internal log messages. | Rely only on events in the contract, and prefer protocol checks. |
| Timing differences make tests unreliable. | Measure the delay on each channel, use tolerances and allow inconclusive results. |
| Supporting two databases adds work before it is needed. | Start with SQLite, but keep database code behind the storage interface. |
| Python's TLS support does not match what the devices need. | Test the required versions, cipher suites and certificates early. |

## 10. Suggested next steps

Each step can change or stop the plan.

1. **Agree on the requirements.** Start with Q-1, Q-2 and Q-4, then review the
   proposed **M** requirements.
2. **Evaluate existing tools.** Use the method and trial scenario in the
   requirements, then choose to adopt, combine, extend or build.
3. **Test the main risks, if they still apply.** Check TLS support on a
   representative device.
4. **Build a minimal version, if needed.** Extend the [PoC](history/poc.md), which
   already has the journal, SQLite, pytest support, HTTP and files. Add MQTT in
   client mode with Mosquitto, then process logs.
5. **Complete the first useful version.** Add the remaining **M** requirements,
   including serial logs and hardware control, then run the full trial
   scenario.
6. **Add the rest as needed.** This includes PostgreSQL, MQTT server mode,
   support for server DUTs and other **S** requirements.
