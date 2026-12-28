# See what the gateway does: sequence diagrams from tests

Every test run records what crossed the device's boundaries: the HTTP requests
it made, the MQTT messages it sent, the files it wrote, and its log events. A
sequence diagram draws one test's records in the order they happened, with
each check the test made marked on the message it checked.

The diagram shows what the device actually did in a test, not what a design
document says it should do. It's meant for architects and product people as
well as testers.

## Try it

You need [Podman](https://podman.io/docs/installation) and a copy of this
repository. Nothing else is installed on your machine; the tests run in a
container.

```sh
scripts/sequence-diagram.sh
```

The script runs in about 20 seconds; the first build of the container takes
longer. Then open `.reports/tour.html` in a browser.

### What you'll see

`tour` is one test that follows a gateway through its normal life, in seven
parts:

1. **First start.** The gateway has only its factory certificate. It creates
   a key and asks the provisioning service for a device certificate.
2. **Online.** It connects to the MQTT broker with the new certificate and
   publishes its status.
3. **Telemetry.** Readings appear as files. The gateway sends them in batches
   and deletes each file only after the broker acknowledges it.
4. **A command.** The cloud asks for diagnostics, and the gateway replies.
5. **A configuration update.** The cloud sends `install_bundle`. The gateway
   downloads the bundle over HTTPS, checks it and installs it.
6. **Renewal.** Before its certificate expires, the gateway gets a new one and
   reconnects. The tour uses a 12-second certificate, so this happens about
   8 seconds in.
7. **A clean stop.** The gateway announces that it is going offline.

The tour runs through the MQTT proxy, so the diagram shows the gateway's MQTT
session itself:
- **Connection:** CONNECT with the MQTT version, client ID, keep-alive and
  will, and the broker's CONNACK.
- **Subscription:** SUBSCRIBE, and the SUBACK with the granted QoS.
- **After renewal:** DISCONNECT, then the reconnect with the new certificate.

Tick "All MQTT packets" to see every PUBLISH and acknowledgement as well.

The tour also makes two checks that product people asked for:

- **Installation time.** After part 2, it checks that installation happened
  in order and quickly: start, enrollment request, certificate stored,
  broker connection, online. Each step must come within 1 or 2 seconds of the
  one before, and all of them within 3 seconds.
- **A data budget.** At the end, it checks that the whole tour used at most
  45 kB on the network. It uses about 36 kB.

### Reading the diagram

- **Columns** are the parties: the gateway (highlighted), the services it
  talks to, and the directories it reads and writes.
  In a test without a device, such as a test of a server, a column called
  "other side" stands in its place.
- **Blue arrows** are what the gateway did. **Orange dashed arrows** are what
  the test made the world do, such as a server's reply or a command.
  **Orange dashed boxes** are what it did to the device or a server, such as
  starting the gateway, or giving the broker other access rules or
  revocation lists.
  **Red** marks something rejected or failed.
- **Boxes on a column** are the gateway's own log events. They are the only
  view of its internal work. Only those the test checked are shown at
  first; tick "Device log events" to see them all.
- **Only what the test has is offered:** a checkbox that would show nothing,
  or a colour the diagram doesn't use, is left out (RUN-8). A project that
  draws something else than a device can give `sequence.render` its own
  `words` for them ([the API reference](api-reference.md#module-reportssequence)).
- **A log event that names a peer is an arrow,** not a box: one with a
  `to` field is a message its program sent to that peer, and one with
  `from` a message it received (LOG-9). Its `message` field, or else the
  event's name, labels the arrow. When both programs log the same
  message, the sender's event draws it; the receiver's, matched by
  `message` in order, is a box beside it, among the log events. Either
  may be recorded first, within a second. A peer
  that has no records of its own gets a column of its own. So two
  programs that talk to each other, such as a TLS client and server,
  draw their conversation from their own logs.
- **A log event can explain itself** (LOG-10): its `about` field, a text or
  `{"text": ..., "links": {title: address}}`, is shown at the top of the
  panel when you click the event. A blank line starts a new paragraph, and
  only https addresses become links.
- **A green tick** means the test checked that message. Hover over it to see
  what was expected.
- **An orange question mark** means that the check was inconclusive, such as
  one that nothing was logged, over lines that are missing from the log.
- **Time** runs down the left edge, from the start of the test. Long pauses
  show as a grey band, such as "7.00 s later" while the gateway waits for
  renewal.
- **Click any row** to see the full message: headers, body, and the
  certificate or request inside it. A JSON body is laid out, and so is a
  CBOR one, with the bytes as sent below it; a byte string that holds CBOR
  itself shows its value under `<<CBOR>>`. On wide screens, the record appears in a
  panel beside the diagram. Drag the line between them, or focus it and use
  the arrow keys, to make the panel wider. Double-click the line to go back
  to the default width. Your browser remembers the width you choose. In a
  narrower window, the panel is at the bottom edge and scrolls on its own.
- **The checkboxes** at the top show what's hidden by default: the test's
  setup and teardown, TCP and TLS connection details, the device's log
  events that the test didn't check, and the broker's log.

Below the diagram is the test's code. Lines marked "not recorded" are checks
written as plain `assert`s. They ran, but the diagram can't show them.

Two cards show more:

- **Data use.** Bytes on the wire per service, including TLS, and any data
  budgets the test checked, as a bar against the limit.
- **TLS: offered and agreed.** For each service, what the gateway offered:
  TLS versions, cipher suites, key exchange groups and signature algorithms.
  It also shows what the server chose. Notes mark legacy options, such as
  TLS 1.2 or CBC suites, and post-quantum key exchange. These come from the
  unencrypted start of each TLS handshake, so nothing is decrypted. The
  gateway follows a strict example policy: TLS 1.3, AES-256-GCM and hybrid
  post-quantum key exchange only.

## Draw it from your own program

The command draws a test as it is. To change what the diagram says, or to draw
something of your own, use its functions:

```python
from pathlib import Path
from tiny_test_harness.reports import sequence

model = sequence.build(Path("harness.db"), "answers_a_ping")
for step in model["steps"]:
    step["label"] = step["label"].replace("devices/gw/", "")
Path("ping.html").write_text(sequence.render(model, {"dut": "sent by the pump"}))
```

A report about something else than a test can say how it ended in its own
words: `words` takes an `outcome`, such as "not connected", in place of
"passed" or "failed". The colour is still that of the model's own `outcome`:
green for "passed", orange for "inconclusive", red for "failed".

[The API reference](api-reference.md#module-reportssequence) lists the model's
fields and the words that can be replaced.

## Other scenarios to look at

Give the script part of a test's name. The part must match only one test.

| Command | What happens |
|---|---|
| `scripts/sequence-diagram.sh t13` | First start, with a check of the key and certificate request. |
| `scripts/sequence-diagram.sh t14` | The provisioning service refuses, then fails, then succeeds. Shows the retry delays. |
| `scripts/sequence-diagram.sh t16` | The broker rejects a renewed certificate, and the gateway goes back to the old one. |
| `scripts/sequence-diagram.sh t20` | A renewal fails, and the gateway retries while staying connected. |
| `scripts/sequence-diagram.sh t11` | A download is cut off and resumed, and the server asks the gateway to wait. |
| `scripts/sequence-diagram.sh t22` | The gateway's MQTT session, packet by packet: CONNECT with its version, client ID, keep-alive and will, then the subscription and its acknowledgements. Tick "All MQTT packets" to see every PUBLISH and PUBACK. |
| `scripts/sequence-diagram.sh t23_refused_connection` | The test refuses the gateway's first MQTT connection by answering CONNECT itself. |
| `scripts/sequence-diagram.sh t25` | The command subscription is refused six times. The gateway retries with growing delays, then disconnects with its will and reconnects. |
| `scripts/sequence-diagram.sh t30` | With its keys in a PKCS#11 token: the gateway enrolls with a key generated in the token, and the test checks that the key can never leave it. |
| `scripts/sequence-diagram.sh offers_exactly` | The gateway's TLS offer is checked against its policy: TLS 1.3, one cipher suite, one group, modern signatures. |
| `scripts/sequence-diagram.sh without_tls_1_3` | A server that allows only TLS 1.2 is refused. |
| `scripts/sequence-diagram.sh t3_readings_survive_a_lost` | The network drops while a batch is in flight. Nothing is lost or sent twice. |

`docs/reference-app.md`, section 6, lists all scenarios.

## Putting a diagram in a document

The script also writes `.reports/<name>.mmd`. This is a Mermaid diagram of the
default view, which GitHub and many wikis draw from a code block:

````markdown
```mermaid
sequenceDiagram
    participant p0 as provisioning (HTTPS service)
    participant p1 as gateway (device under test)
    ...
```
````

## Limits

- The diagram shows what the test harness saw, at the device's edges.
  Messages are timed when the harness received or sent them, on one machine
  over loopback, so the times show the order of events and roughly how long
  each took. They aren't production performance figures.
- Some roles are inferred:
  - which process is the device;
  - that MQTT messages the cloud receives were published by the device;
  - what the broker's log lines mean.

  They're right for this gateway and Mosquitto. A system with several devices
  would need them declared.
- Steps that repeat with only a number changing, such as one per file, are
  folded into one row: "created r-001…012.json, 12 times". Click it to see
  the first one.
