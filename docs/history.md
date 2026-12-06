# History: from concept to the first release

This page summarises how tiny-test-harness came about: the question it set
out to answer, what each phase built and showed, and the decisions that
shaped it. It's the short version.

**Where the detail is:**
- **The full commit history** of the concept and proof-of-concept phase is
  kept under the git tag `poc-archive`.
- **The working documents** of that phase are in [history/](history/),
  unchanged apart from a note at the top of each.

## 1. The question

Testing an embedded application from the outside usually means gluing
together a broker, an HTTP stub, a log reader and custom scripts. The
project's central assumption was this:

> One recorded timeline, with one way to check it across all channels, is
> worth having as a reusable tool.

The [requirements](requirements.md) set out what such a tool must do, and
how to evaluate existing tools before building one. The
[architecture](architecture.md) set out a design that could meet them.

## 2. The phases

| Phase | What was built | What it showed | Record |
|---|---|---|---|
| Proof of concept | The journal, an HTTP server that the test controls step by step, a directory channel, and a small telemetry uploader to test | The design works end to end: tests control every response, and the journal explains failures | [poc.md](history/poc.md) |
| Evaluation, stage 1: telemetry | A sensor gateway with MQTT over mutual TLS. Mosquitto, an MQTT client, device processes, a TCP proxy for faults. Six injected bugs. A comparison suite written without the harness. | The harness caught 2 of 2 bugs in the shared scope, the comparison 1 of 2. Failures were clearer. It found a real bug nobody planted (section 4). | [evaluation.md](history/evaluation.md), sections 1–5 |
| Stage 2: commands and downloads | Commands over MQTT, bundle downloads over HTTPS with resume and `Retry-After`, five more bugs | The harness's main advantage was control of each response, more than catching more bugs | evaluation.md, section 6 |
| Stage 3: provisioning and recovery | Enrollment, renewal and rollback with a test CA, recovery after a kill, three more bugs | All 14 bugs caught in 5 of 5 runs each, and 0 random failures in 1,000 test runs. **Verdict: continue.** | evaluation.md, sections 8–9 |
| Analytics | Prototypes of sequence diagrams, a timing profile, a stability grid and a coverage map. Then run metadata, a guided tour test, and declared latencies. | The sequence diagram persuaded people who don't write tests. Coverage found three untested behaviours on its first run. | [analytics-evaluation.md](history/analytics-evaluation.md), sections 1–8 |
| First demo, four reviewers | Data budgets, order and timing checks, TLS handshake recording, a strict TLS policy, an MQTT codec, and an MQTT proxy that ends TLS | The proxy found two real problems in the gateway (section 4). A scripted MQTT server was judged unnecessary for now. | analytics-evaluation.md, section 9; [architecture.md](architecture.md), section 5.1 |
| Second demo | PKCS#11 tokens: SoftHSM2 in tests, and the gateway's keys in a token through OpenSSL's pkcs11-provider | The whole gateway suite passes with keys in a token. A dedicated check catches a key made outside the token, which every functional test misses. | analytics-evaluation.md, section 10 |
| Productization | Decisions on versioning, licence, name and scope. Coverage raised from 76% to 98.5%. The repository files, CI, and the requirements review. A test for every time limit in the sample apps. | Ready for the first release | [productization.md](history/productization.md) |

## 3. Decisions that shaped the design

- **The test controls every response (CH-7).** The harness never answers the
  device on its own. Tests are longer than with automatic stubs, but they
  can express lost acknowledgements, cut-off downloads and refused
  subscriptions. That turned out to be the harness's main advantage.
- **One journal, and every check is recorded.** Failures are explained from
  stored records, often without running the test again. Three flaky tests
  were diagnosed this way.
- **Waits return the next matching record (EXP-7).** The rule is simple, but
  it had a trap: waits of one kind shared a position, so waiting for one MQTT
  topic skipped earlier messages on another (E-14). After 0.1.0, each topic
  filter got its own position.
- **A real broker for broker behaviour, and a proxy for the protocol.**
  Mosquitto handles sessions, retained messages and routing. An MQTT-aware
  proxy sees and changes single packets. A scripted MQTT server waits for a
  need: architecture, section 5.1, lists when.
- **Keys in tokens are reached through OpenSSL.** The device does its token
  work through pkcs11-provider, so a program that can only load key files can
  still use a token key. The harness inspects tokens from a separate process.
- **Everything runs in a container.** Mosquitto, SoftHSM2 and the other tools
  never need to be installed on the developer's computer.
- **Only the harness's own tests count towards coverage.** The sample
  applications' suites are integration evidence, not unit tests.

## 4. What the tests found

**Injected bugs.** 22 bugs can be switched on in the sample gateway. Each is
caught by the tests expected to catch it. Some are caught only by a
dedicated check, because every connection still works: legacy TLS (B-15),
and a key generated outside the token (B-18).

**Bugs nobody planted:**
- **Re-batched readings (stage 1, E-1).** After reconnecting, the gateway
  re-batched unacknowledged readings with new ones, so the cloud couldn't
  recognise duplicates. The comparison suite wouldn't have found it.
- **The wrong refusal reason (first demo, T23).** When the broker refused a
  connection, the gateway logged "connection closed before CONNACK" instead
  of the broker's reason.
- **An unchecked subscription (first demo, T24).** The gateway never checked
  its SUBACK, so with its command subscription refused, it reported online
  but could never receive a command. This led to a specified retry and
  recovery strategy (T24 to T26).
- **A held packet that wasn't dropped (productization).** In the harness
  itself: when a connection was dropped, a packet that a test had already
  taken from its rule wasn't marked dropped.
- **A lost PUBACK stopped telemetry (productization, T34).** If the broker
  never acknowledged a batch on a connection that stayed open, the gateway
  waited for good. A review of every wait in the sample apps found it, and
  found that none of their time limits had a test (T32 to T35).
- **Two problems found by the first runs on GitHub (release).** In the
  harness itself: when a test's teardown closed the HTTPS server during a
  TLS handshake, the handshake failed with the wrong kind of error, which
  the harness took for a failure of its own and so failed every later test.
  And in the checks: the unit step ignored failing tests, because only the
  coverage check's result counted. Both are fixed, with tests.

## 5. Reviewer feedback

**The first demo.** The tour diagram was shown to an architect, a security
architect, a technical product manager and a test architect. They asked for:
- MQTT visibility;
- the TLS versions and ciphers a device accepts;
- data use and data budgets;
- time limits on installation steps;
- checks on message order.

All of these were built. Robot Framework support was considered and not
pursued: pytest fits the harness better.

**The second demo.** The reviewers felt the harness was close to serving as
a verification tool for a real project. The architect pointed out that
modern devices reach their keys through PKCS#11, which led to the token
support.

## 6. Carried forward

These were found during the evaluation, and are still open:

- **Existing tools for the hardware work.** The tools listed in
  [requirements.md](requirements.md), section 6, were never rated, because
  the harness grew into a different kind of tool. That section explains how
  each relates to it. labgrid and pytest-embedded do what the hardware work
  needs, serial consoles and board control, and should be compared as its
  base before anything is built.
- **An independent trial.** Every test so far was written by the person who
  built the harness. Whether others can use it, and whether it finds bugs
  nobody knew of, is untested.
- **E-16:** a report when a test waits for a new request while an earlier
  one is unanswered.
- **E-11:** sending large responses without holding the journal, so a slow
  client can't stop all recording.
- **Hardware:** serial logs, the DUT adapter, and validation on a reference
  device. These wait until that device is chosen ([maintaining.md](maintaining.md), section 5).
