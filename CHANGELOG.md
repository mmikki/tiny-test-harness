# Changelog

All notable changes are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Before 1.0, a
minor release may change the public API. Every such change is listed under
"Breaking". `docs/maintaining.md`, section 1, defines the public API.

## [Unreleased]

## [0.22.0] - 2026-12-28

A sequence diagram that says how it ended in a report's own words, for
tls-handshake-lab, and a software TPM that starts reliably on a busy computer.

### Added

- **How it ended, in a report's own words (RUN-8):** `sequence.render`'s `words`
  takes an `outcome`, shown in the page's header in place of "passed" or "failed".
  Its colour is still that of the model's `outcome`.

### Fixed

- `TpmToken` waits until its software TPM accepts connections before it starts
  `tpm2-abrmd`, which ends if it can't connect at once. On a busy computer a
  test could fail in its setup with "tpm2-abrmd exited with code 74".

### Changed

- When one of `TpmToken`'s programs ends before the token is ready, the error
  holds the end of what the program wrote.

## [0.21.1] - 2026-12-27

Fixes in how a board on a bench is started, flashed and powered, found while
preparing for the first trial on real boards. The guide's examples for a board
name the right chip, and start the firmware that they flashed.

### Fixed

- A board whose flash command has `{address}` says so when a test flashes
  without an address. The flashing tool used to get the text `{address}`.
- The first lines that a board logs after `dut.start()` are recorded. Its serial
  port was opened only after the start, which discards what has arrived. A port
  that is there already is now opened first.
- A board that a test leaves without power, such as by failing between
  `power_off()` and `power_on()`, gets it back when the test ends. The tests
  after it used to fail too.
- `dut.start()` runs a board's `power_on` command after the test has cut its
  power, with `power_off()` or with `stop()` if there is no `stop` command. It
  ran the `start` command, which often is a reset, and needs the power.

## [0.21.0] - 2026-12-27

What the harness promises, on the way to 1.0: its public names are listed,
described and in an API reference, and what only the harness uses is no longer
among them. Also payloads in other formats than JSON, a broker that a board can
reach, and a user guide that was followed from an empty folder.

### Breaking

- **Methods that only the harness calls** now start with `_`:
  `Request.abandon()`, `HttpServer.register()`, `Pacing.allowance()` and
  `passed()`, `matches()` of `Rule` and `Mutation`, and
  `LogContract.check_expected()`.
- **Attributes that only the harness uses** now start with `_`:
  - all those of `Pacing` and `Rule`;
  - those of `Mutation` except `records` and `seed`;
  - `Intercepted.decision`, `link`, `proxy` and `direction`;
  - `LogContract.source`, `others` and `sequence`;
  - `upstream` of `TcpProxy` and `MqttProxy`, `HttpServer.requests`,
    `Request.done`, `MqttClient.topics`, `TpmToken.bus_address` and `tcti`,
    and `DutProcess.ADAPTER_CAPABILITIES`.

### Changed

- **The public names are listed** in `__all__` of each public module, and only
  those are promised to stay (`docs/maintaining.md`, section 1). The other
  names still work, but may change in any release.
- **Every public name has a description** in the code, which editors and
  `help()` show, and so do attributes such as `HttpServer.port`. A test fails
  if a new one has none.

### Added

- **An API reference,** `docs/api-reference.md`: every public name with its
  signature and description, written from the source by
  `scripts/api_reference.py`. The lint check fails if it is out of date.
- **The sequence diagram is part of the public API:** `build`, `render`,
  `mermaid`, `test_source` and `WORDS` of `tiny_test_harness.reports.sequence`,
  the fields of the model that `build()` returns, and the command's arguments.
  The other reports stay experimental, also after 1.0.
- **`sequence.build()`** needs only the journal and the test: the run and the
  source folder have the command's defaults.
- **`Mosquitto(host=...)`:** the address that the broker listens on, so that a
  board on another network can reach it. It was always 127.0.0.1, and still is
  unless told. The user guide has the rest of a board's setup: the container,
  the serial port, the certificates and the device's settings.
- **A sequence page's `data` word:** a report can say in its own words what the
  table of data use counts.
- **`EventRule`** is public: what `LogContract.events` has for each event.
- **`DEFAULT_TIMEOUT`** can be imported from `tiny_test_harness`.
- **What a channel can do** (CH-2): `can_send` and `can_receive` on every kind
  of channel. `dut.log.write()` on a log that only receives, such as a
  process's, now says so instead of raising `AttributeError`.
- **Payload formats other than JSON** (CH-4): a `Codec`, made of a project's
  own functions for CBOR, Protocol Buffers or another format, given to
  `publish()`, `respond()`, `Directory.write()` and a sequence's `step()`, and
  to the new `decode()` of messages, packets, requests and file changes.
- **The commit from the environment:** `TTH_COMMIT` and `TTH_BRANCH` give a
  run its commit and branch where `.git` can't be read, such as in a container
  that has only a git worktree.

### Fixed

- **A run's branch and commit** are stored also when pytest runs in a git
  worktree, a submodule or a subfolder of the repository. They were `null`.
- **A process that exits by itself just as `DutProcess.close()` or `reset()`
  comes to stop it** is reported as the crash it is. It was a `RuntimeError`,
  "dut is not running", which hid the exit code.
- **The user guide's first suite** runs as written: it needed a file that the
  guide didn't mention. The guide also shows an HTTPS device behind a broken
  link, a contract that fits its example device, and a run in CI.

## [0.20.0] - 2026-12-26

Performance, measured and improved, and records that hold more of what
happened. Nothing is breaking, but a device may get its answers sooner than its
tests are used to.

### Added

- **arm64 is tested too:** CI runs the harness's tests and the sample
  applications on Linux arm64, for each pull request and every night. Nothing
  in the harness had to change.
- **Security checks:** CI looks for keys, tokens and passwords in the files and
  in every commit, and the nightly looks the Python packages up in PyPI's list
  of known vulnerabilities, in the newest versions and the oldest allowed.
- **The documents are tested:** their links, the files and tests they name,
  and the first suite of `docs/using-in-your-project.md`.
- **How late a record's time can be** is documented for every channel, with
  measured delays: `docs/architecture.md`, section 3.
- **A run stores what it used** (REC-4): the `[dut]` table, with only the names
  of the variables in its `env`, the versions of the packages the harness uses
  and of OpenSSL, and the SHA-256 and size of each image flashed. The database
  schema is the same.
- **Performance is measured:** `scripts/check.sh performance` sends 500 MQTT
  messages a second through the proxy and the broker, and then 500 HTTPS
  requests a second to the harness's server. It checks that none is lost
  (QUA-1) and that 99% of them are answered within 10 ms (QUA-2). Both hold for
  10 minutes on a laptop that does nothing else, with the fix below for the
  pauses of a long recording.
  `scripts/performance-compare.sh` measures the harness without and with a
  change, in turn, and `scripts/performance-reserved.sh` does so on processor
  cores that nothing else uses.

### Changed

- **The optional packages' oldest versions** are cryptography 50 and pytest
  9.0.3, as older ones have known vulnerabilities, and paho-mqtt 2.2, as the
  sample gateway's tests fail with 2.1. This applies to the `test` and
  `gateway` extras. Installing the harness itself doesn't ask for any of them.
- **A failed wait shows what came closest.** Its message names up to three
  records that nearly matched and each field that differs, such as
  `status: expected 200, got 503`, and says when a record did match but an
  earlier wait had returned it or gone past it. `expect_sequence()` does the
  same for the step that is missing.
- **What a run doesn't know is `null` in its metadata,** where it was left out:
  `harness_version`, `branch`, `commit`, `dut`, `dut_version` and `dut_config`.

### Fixed

- **A corrupt log line no longer stops the log.** If a decoder raised an error
  for a line, such as for a number with a wrong character, the harness read no
  more of that log and the run ended as a harness error. The line is now
  recorded with the error, as one that isn't an event, and the next one is
  read. So is JSON nested too deeply for Python 3.11 to read.
- **What can't be decoded keeps its bytes** (CH-3): `http.invalid_request` now
  holds what the client sent, and a plain text line that isn't UTF-8 its
  original bytes. An event from a decoder keeps the line it came from.
- **A device that reconnects as a test ends no longer fails the run.** If a
  test closed the MQTT proxy while it was setting a connection up, the harness
  took that for a fault of its own (`Bad file descriptor`), and every later
  test of the run failed.
- **`add_secret()` removes the secret from the run's metadata too.** The
  metadata is stored before a test can name its secrets, so one given in
  pytest's arguments stayed there. The database file can still keep traces of
  it: `docs/using-in-your-project.md`, section 6, says where a password goes.
- **The harness no longer adds up to 40 ms to an exchange.** Its servers,
  proxies and MQTT client, and its Mosquitto, let TCP hold a small packet back
  until an earlier one was acknowledged. On a laptop, an HTTPS answer on a new
  connection took 41 ms, and now takes 1.5 ms; an MQTT message through the
  proxy, 2.1 ms and now 0.6 ms. A device may now get answers sooner than its
  tests are used to.
- **Many HTTP requests in one test no longer slow the harness down.** Each
  `wait_for_http_request()` looked through all the earlier requests for
  unanswered ones, so an answer came later and later: on a laptop, by about
  2 ms after 16,000 requests. It now looks only at those still unanswered.
- **The harness closes the files it opens.** It left the output pipes of a
  program and of Mosquitto open after they had ended, and `python -m
  tiny_test_harness` and the sequence diagram left the journal open. Python
  closed them later, with a `ResourceWarning`, which fails a project's tests
  if it treats warnings as errors.
- **A long recording no longer makes the harness pause.** Python's garbage
  collector looked through every record of the run again and again, and
  stopped the harness meanwhile, for 0.05 s at 50,000 records and 0.9 s at
  800,000, so a device got a late answer. The journal now has it set aside
  what is in use, when the journal is opened and every 2,000 records after,
  until it is closed. In runs of 10 minutes with 500 MQTT messages a second, 99%
  of the exchanges now take at most 8 ms instead of 557 ms, and the slowest
  49 ms instead of 1.3 s. Opening a journal takes about 10 ms longer.
- **The reports count a run without a label as a clean one.** They took the
  journal's file name, `harness` by default, for the name of an injected bug.
  So for a project that injects none, the stability report said that a bug was
  missed, and the timing, performance and coverage reports left every run out.
  A run now has a bug only if `TTH_LABEL`, or `bugs` in its metadata, names
  one. The stability report leaves out its parts about bugs when there are none.

## [0.19.1] - 2026-12-24

Fixes for two rare port problems, and clearer sequence diagrams.

### Changed

- **The sequence diagram shows a change of the broker's rules**, made with
  `Mosquitto.reload()`: the new access rules, and the serial numbers of the
  certificates revoked. They explain why the broker refuses a device from then
  on, and were only in the broker and process logs before.

### Fixed

- **The sequence diagram of a test without a device** has two ends for every
  arrow. What the device would send or get was drawn past the diagram's left
  edge, and left out of the Mermaid version. An "other side" now stands in the
  device's place, and a harness client's messages end at the broker.
- **A broker keeps its port** (#48). `Mosquitto` chose a free port and let it
  go until the broker started, and again during a restart, so another program
  on the machine could take it, and the broker failed with "Address already in
  use". The port is now kept until `close()`. `TpmToken` keeps its TPM's two
  ports the same way. A test that itself listens on a stopped broker's port
  needs `SO_REUSEADDR`, which `socket.create_server()` sets.
- **A connection that reaches only itself** no longer counts as the server.
  When nothing listens on a local port, Linux can choose that same port for the
  client's end, and connects the two. `SerialLog` then took a simulated board
  that wasn't listening yet for a running one, and `TcpProxy` and `MqttProxy` an
  upstream that was down for one that was up. Rare, and only for a port
  in the system's range for clients, 32768 to 60999 by default.

## [0.19.0] - 2026-12-24

A test can revoke a device's certificate.

### Added

- **Revoked certificates** (TLS-11). `CertificateAuthority.revocation_list()`
  makes a CA's signed list of the certificates it has revoked (a CRL), and
  `Mosquitto(revocation_lists=[...])` refuses the clients on it.
  `reload(revocation_lists=[...])` changes the lists while the broker runs,
  and fails if the broker can't read them, as Mosquitto then lets everyone in.
  `CertificateAuthority.load()` takes a CA made elsewhere, such as `trustme`'s.

### Changed

- **A clearer message** when `expect_no_log()` is inconclusive over a gap in
  the log.

## [0.18.0] - 2026-12-23

A test can say that its evidence doesn't settle the question.

### Added

- **Inconclusive results** (RUN-4). A test whose evidence doesn't settle its
  question raises `Inconclusive`. It doesn't pass, but pytest, the journal and
  the stability report show it apart from failures and errors, and JUnit XML
  marks it with the property `tth_outcome`. Code that lists the journal's
  outcomes now meets one more: `inconclusive`.
- **Gaps in a device's log** (LOG-7). A log contract can name the field that
  numbers the events (`sequence`), and missing numbers are recorded as
  `log.gap`. `expect_no_log()` over such a gap, or over a time when the serial
  port was lost, is now inconclusive: until now it passed. A gap that shows
  only later is found when the channel is closed. The message of a failed
  `wait_for_log()` mentions a gap. `check_log` says where lines are missing.
  Harness 0.17.0 refuses a contract with `sequence`.

### Fixed

- **A proxy can no longer connect to itself.** `TcpProxy` and `MqttProxy`
  could be given, by chance, the free port that a test meant for their
  server, if the server wasn't running yet. A connection then went round
  until no thread could start, and the whole run failed. They now pick another
  port, and refuse with a `HarnessError` if a test gives them their server's
  own address and port. This was the nightly failure of 17 December (#48).

## [0.17.0] - 2026-12-23

A device's log events are checked against a log contract.

### Added

- **How to test a device against bad server certificates (TLS-3):** the
  guide, `docs/using-in-your-project.md`, shows how to make untrusted,
  wrong-host, expired and not-yet-valid ones with `trustme`. The sample
  suite's T6 now covers the last two, and checks that the gateway logs the
  right reason for each.
- **Log contracts (LOG-4, LOG-5):** a TOML file says which events a device
  logs, and each one's level, fields, types and values. With
  `contract="log-events.toml"`, `DutProcess` and `SerialLog` check every
  event against it, and so does a `[dut]` file with a `contract`. An event
  that breaks it is recorded as usual, a `log.violation` record says what is
  wrong, and the test fails, or doesn't with `violations="record"`. A test
  that names an event, a field or a listed value that the contract doesn't
  have is an error at once: before, `expect_no_log()` with a mistyped name
  passed. `docs/using-in-your-project.md`, section 5, describes it.
- **`python -m tiny_test_harness.check_log`** checks a saved log against a
  contract, without a test.
- **The sample gateway's log contract,** `examples/sensor_gateway/log-events.toml`,
  which all its tests check.

### Changed

- **`log_contract=False` is now `plain_lines=True`,** for `DutProcess`,
  `SerialLog` and the `[dut]` file, because it allows lines that aren't
  events, and says nothing of a contract. The old name works until 1.0, with
  a `DeprecationWarning`.
- **The failure for lines that aren't events** says so, "wrote N log lines
  that are not events", rather than that they break the contract.

## [0.16.1] - 2026-12-22

Reports load nothing from the internet, and work better in a narrow window.

### Fixed

- **The reports no longer load fonts from Google** (`fonts.googleapis.com`).
  Whoever opened a report told Google so, and a report opened offline looked
  different. They now use the reader's own fonts.
- **A step's details in the sequence diagram stay in view** in a window
  narrower than 1600 pixels. They were below the whole diagram, so a click
  seemed to do nothing. Now they are at the bottom edge of the window.

## [0.16.0] - 2026-12-22

The sequence diagram shows only what a test has, in a report's own words.

### Added

- **The sequence diagram in a report's own words (RUN-8):** `sequence.render`
  takes `words`, in place of the page's checkbox labels, legend, notes and
  a few others, for a report about something else than a device under test.
  For tls-handshake-lab.

### Changed

- **The sequence diagram's toolbar** offers only the checkboxes that would
  show something, and its legend explains only the colours and marks that
  the diagram uses.

### Fixed

- **A wide box in the sequence diagram's last column** is no longer cut off
  at the edge: the drawing is widened to fit it.

## [0.15.0] - 2026-12-22

The steps of a sequence diagram can explain themselves.

### Added

- **Log events that explain themselves (LOG-10):** in the sequence diagram,
  a structured log event's `about` field, a text or an object with a `text`
  and `links`, is shown as text in the panel. For tls-handshake-lab, whose
  diagrams teach TLS.

### Fixed

- **The sequence diagram's checkboxes** for records that a run doesn't have,
  such as "All MQTT packets", are hidden, as they were meant to be.

## [0.14.0] - 2026-12-22

The sequence diagram draws two programs talking to each other.

### Added

- **Messages between two programs, from their logs (LOG-9):** in the
  sequence diagram, a structured log event with a `to` or `from` field
  is an arrow between its program and that peer, labelled by its
  `message` field or its name. A message both sides log is drawn once,
  by the sender, whichever event was recorded first; the receiver's event
  is a note beside it, among the log events. A peer with no records of its own gets a column. For
  tls-handshake-lab's client and server, whose TLS messages are their
  own log events.

## [0.13.0] - 2026-12-22

The MQTT proxy can act as a hostile peer.

### Added

- **The MQTT proxy as a hostile peer (MQTT-16):**
  - `MqttProxy.mutate(mutator, sender=, type=, where=, count=, rate=, seed=)`
    changes a side's packets as they pass. The mutators are `flip_bits`,
    `truncate`, `insert_bytes`, `corrupt_length`, `repeat`, `drop`, and
    `any_mutation`, which picks one of the first five for each packet;
    `any_of()` makes other mixes, and a test may write its own.
  - Each change is drawn from the seed and the packet's index, so a run
    with the same seed sends the same bytes, and `Mutation.replay()` gives
    them for one packet. Each is recorded as `fault.mqtt_mutated`, with the
    bytes before and after (the first 4 KiB of each).
  - `MqttProxy.pace(sender, chunk=, interval=)` passes a side's bytes a few
    at a time, and `MqttProxy.stall(sender, after=)` stops them after so
    many bytes, with the connection open, until `cancel()`. They are
    recorded as `fault.mqtt_paced`, `fault.mqtt_stalled` and
    `fault.mqtt_resumed`, and the sequence diagram shows all of them.

## [0.12.0] - 2026-12-22

The sequence diagram opens on the messages and decodes CBOR, and a release's
gates take less time.

### Changed

- **The sequence diagram opens on the messages:** the device's log events
  are a group of their own, "Device log events", hidden at first like the
  broker's log. Those a test checked stay in view, as in every group, and
  the default Mermaid view leaves the rest out.
- **The sequence diagram decodes CBOR bodies:** a binary body that is one
  CBOR map or array is laid out as JSON is, summed up as "CBOR, k=v, …",
  with the bytes as sent below it. Byte strings show as `h'…'`, or, when
  they hold CBOR themselves, its value under `<<CBOR>>`. The decoder is the
  harness's own (`reports/_cbor.py`), bounded, and needs no new dependency.
- **`scripts/check.sh` runs the independent steps at the same time:** lint,
  types, package, the harness tests for each Python and the samples for each
  key store, each in its own container. CI's steps took 168 s instead of
  597 s, and a release's about 15 minutes instead of 21 (#37). The bug matrix,
  stability and fix still run alone. `PARALLEL=0` runs one step at a time.
  Each step's log is in `.check/<step>.log` and its journal in
  `.check/<step>.db`; coverage data is kept per Python in
  `.coverage-data/py<version>/`.
- **A release's slow gates can run on GitHub:** `docs/maintaining.md`,
  section 4, starts the nightly workflow on the release branch.
- **The evidence pack shows the gate log:** a test removed or skipped,
  the coverage floor lowered, a suppression added or a check removed is a
  red flag naming the file and line; a gate made stronger is listed in
  green. The rules are in `.github/evidence.toml`.
- **The evidence pack compares the public API:** names, signatures, record
  types, the plugin's options and fixtures, the command line's arguments
  and the journal's schema version, before and after each change. A
  breaking change without a "Breaking" entry here fails `evidence`.
- **A process change that weakens a gate needs the owner's `ack`:** the
  approval names the flags it accepts, `ack G3, C2`, or `evidence` stays
  red. A review runs the pack again.

### Fixed

- **A slow download's test fits a busy CI runner without missing more:**
  other records may wait up to 0.25 s instead of 0.1 s while a large
  response is sent (a runner took 0.111 s once), and the test's client
  pauses 0.4 s instead of 0.2 s, so a send that held the journal while the
  client paused would still exceed it (#48).
- **`scripts/check.sh stability` shows the limits on processes and threads,**
  and the most it used at once, so that a run that fails with "can't start
  new thread" shows what ran out (#48).
- **`SerialLog` keeps what a simulated board sends as it is connected:**
  pyserial discards what has arrived when it opens a `socket://` port, so a
  board that wrote at once, as QEMU's UART can, could lose its first lines
  on a busy machine, and a test waiting for them timed out (#48). A real
  serial port still starts empty.
- **The sample suite's T20 measures the renewal's delay alone:** it timed
  the 503 to the retried request, which includes making a new key and CSR;
  with keys in a PKCS#11 token on a busy CI runner that took 0.8 s, and the
  test failed (#43). The reference gateway now logs `renewal_started` at
  each attempt, and the test bounds the time from `renewal_failed` to it.
- **Coverage no longer warns of a malformed data file:** a harness test's
  fake device waited on stdin, which the harness sets to `/dev/null`, so it
  exited by itself, and the test's SIGTERM could cut coverage off while it
  wrote that process's data. The fake device now waits to be stopped (#37).
- **`scripts/check.sh release` runs the bug matrix again:** since the steps
  ran together, the step after them, `bugs`, ran `package` a second time in
  its place, because a function reused the main loop's variable, and the
  release still passed. Any step that runs alone after steps run together
  was affected; `ci` and a step on its own were not, nor was the nightly
  workflow. `docs/maintaining.md`, section 3, records what each gate takes
  (#37).

## [0.11.0] - 2026-12-20

Tests change the broker's access rules while it runs.

### Added

- **`Mosquitto.reload()`** (MQTT-15): the running broker reads its
  configuration again, as SIGHUP does, and the call returns once it has.
  With `acl=[...]`, the access rules change first, and apply to clients
  already connected from their next message on, as a cloud's do when it
  releases or holds a device. Recorded as `broker.reload_requested` and
  `broker.reloaded`. For the lean-c-iot-client's authorization tests,
  which sent SIGHUP themselves.
- **A watcher for the rules on GitHub:** `.github/workflows/settings.yml`
  compares the repository's settings and rulesets with
  `.github/settings-expected.json` every hour, and opens an issue for the
  owner when they differ (`docs/maintaining.md`, section 3), with
  dev-process's comparison, pinned to a commit. It changes nothing in the
  package.
- **The evidence pack** (`.github/workflows/evidence.yml` and
  `evidence-trigger.yml`, and the areas in `.github/evidence.toml`): for
  each pull request, one comment with what it changes, by area, its
  intent, checks and flags, and the required status `evidence`
  (`docs/maintaining.md`, section 3). It changes nothing in the package.
- **`CLAUDE.md`,** the rules for the agent's sessions: the ones shared
  with lean-c-iot-client, from dev-process, and this project's own.

## [0.10.1] - 2026-12-19

The proxies no longer lose a client's last bytes.

### Fixed

- **The proxies lost a client's last bytes** when the server was still
  sending to the client as it closed. Writing to the client failed, and
  `TcpProxy` and `MqttProxy` closed both sides at once, dropping what the
  client had sent but the proxy hadn't yet read, such as an MQTT
  DISCONNECT: the broker then published the client's will. A failed write
  now ends only its own direction; the other direction passes on what it
  still has, and closes the connection when it reaches the end. Found by
  lean-c-iot-client's system tests, which failed now and then in CI.

## [0.10.0] - 2026-12-12

Tests can send and check MQTT 5 message properties.

### Added

- **MQTT 5 message properties in client mode (MQTT-14).**
  `MqttClient.publish()` takes `content_type`, `payload_format`,
  `message_expiry` and `user_properties`, and a received `Publish` has
  the same names as properties (`None`, or an empty list, when the
  message has none). Both directions record them in the record's
  attributes, only when present, so records of messages without them are
  unchanged. A received message's `message_expiry` is what the broker had
  left when it sent the message.

## [0.9.0] - 2026-12-11

A board whose firmware writes a compact log can be read directly.

### Added

- **A decoder named in the `[dut]` file (LOG-8).** `decoder =
  "tools/log_decode.py:decode"`, with the file read from the table's
  folder, or `"package.module:decode"`, names the function that decodes
  the DUT's log, on whichever channel carries it: the serial port or a
  process's stderr. So a board whose firmware writes a compact log can be
  a `board` DUT, with its serial port read directly. A decoder that can't
  be loaded is a harness error when the DUT is built.

## [0.8.0] - 2026-12-10

Every record from or about the device under test names it.

### Added

- **Records name their DUT (DEV-7).** `journal.set_dut("SN-0001")` names
  the DUT that the following records are from or about, and each record
  carries it as `dut_id`, in a new column (schema version 4; older
  databases are upgraded when opened). A DUT built from a `[dut]` file,
  such as the `dut` fixture's, sets it until it is closed, by its `id`,
  or else its name. One DUT at a time: naming a second is a harness error.

## [0.7.0] - 2026-12-10

A device's TPM 2.0 key store, in CI: a PKCS#11 token on a software TPM.

### Added

- **A token on a software TPM.** `tiny_test_harness.tpm.TpmToken` is a
  `SoftToken` with tpm2-pkcs11 below it, on its own swtpm, behind
  tpm2-abrmd as a device's kernel resource manager would be: a device's
  TPM 2.0 key store, in CI. It has every `SoftToken` method, and
  `test_pkcs11.py` runs against both tokens. Its keys can decrypt as well
  as sign, which tpm2-pkcs11 requires, and it imports keys through
  tpm2_ptool. The test container installs what it needs. Moved here from
  the lean-c-iot-client's tests.

## [0.6.0] - 2026-12-10

A board, or QEMU, as the device under test: its log from a serial port, and
flashing, reset and power through the bench's own tools, chosen by a
configuration file.

### Added

- **Serial logs (LOG-1).** `SerialLog(journal, port)` records the lines a
  board writes to a serial port, such as `/dev/ttyACM0`, or QEMU's UART
  through a URL such as `socket://localhost:4321`. Its log checks are
  `DutProcess`'s: `wait_for_log()`, `wait_for_line()`, `log_events()` and
  `expect_no_log()`. Every common line ending ends a line, a line cut short
  is recorded as `partial`, and a port that goes away, as a USB adapter
  does while its board is power-cycled, is opened again when it is back.
  `write()` sends input to the board's console. It needs pyserial:
  `pip install tiny-test-harness[serial]`.
- **Log decoders (LOG-8).** `DutProcess` and `SerialLog` take a `decoder`
  that turns each line into an event, for logs that aren't JSON, such as a
  compact format decoded on the host.
- **DUT adapters (DEV-4 to DEV-6).** A test flashes, resets, starts, stops
  and powers the DUT through the same methods whether it is a board or a
  process. `Board` runs the bench's own tools for each action, such as
  openocd or probe-rs and uhubctl, and records each one with its output; a
  tool that fails is a harness error. `DutProcess` gains `reset()`,
  `power_off()` (a kill) and `power_on()`, and `flash()`, which chooses
  the images it starts with: `{firmware}` in its command, and images at an
  address through `load` arguments, such as QEMU's
  `-device loader,file={firmware},addr={address}`. `flash(image, address)`
  writes data such as settings to a board too. A `[dut]` table in a TOML file,
  named by `--tth-dut` or `TTH_DUT`, chooses the DUT, and the pytest plugin
  provides it as the `dut` fixture. `@pytest.mark.needs("power")` skips a
  test, with the reason, when the DUT lacks a capability.
- **A killed DUT process takes its children with it.** `DutProcess` runs
  in a session of its own, and `kill()` kills its whole process group, so
  a child, such as QEMU under a wrapper script, can't outlive it and hold
  its log open. `stop()` still signals only the process itself.

## [0.5.0] - 2026-12-08

Access rules for the broker, so a device is refused what a real server
would refuse it.

### Added

- **Access rules for the broker (MQTT-13).** `Mosquitto(..., acl=[...])`
  takes the lines of a Mosquitto ACL file, such as
  `pattern readwrite devices/%u/#`, so the DUT is refused what a real
  server would refuse it. With `use_identity_as_username`, `%u` is the
  client certificate's common name. The harness's own clients need lines
  of their own too. Without `acl`, every client may use every topic, as
  before.

## [0.4.0] - 2026-12-08

Device identities as a factory gives them: IEEE 802.1AR IDevIDs, and a
PKCS#11 token set up with one.

### Added

- **IEEE 802.1AR IDevIDs (TLS-9).** `CertificateAuthority.issue_idevid()`
  issues a device identity as a manufacturer would: the device's serial
  number in the subject, its HardwareModuleName in subjectAltName, and no
  expiry. It can issue for a key generated in the device's token.
  `CertificateAuthority(..., issuer=root)` makes an intermediate CA, and
  `key_type` chooses P-256, P-384 or RSA-2048. `docs/device-identity.md`
  explains IDevIDs, and how servers authenticate and authorise devices by
  them.
- **A token as a factory leaves it (TLS-10).**
  `SoftToken.provision_idevid()` generates a key pair in the token, has a
  CA issue an IDevID for it, and stores the IDevID, with the key's CKA_ID,
  and its CA certificates below the root in the token.
  `SoftToken.generate_key()` and `SoftToken.write_certificate()` do the
  steps one at a time. `objects()` now shows each certificate's subject,
  issuer and size, and RSA public keys' fingerprints.
- **Client certificate records show a device's identity.** A certificate
  with a subject serialNumber or a HardwareModuleName is recorded with
  `serial_number` and `hardware_module_name`.

### Changed

- **A root `CertificateAuthority` has no path length limit,** instead of 0,
  so it can sign intermediate CAs.

## [0.3.0] - 2026-12-06

Large firmware downloads and diagnostics uploads, and a warning for a
request left unanswered by mistake.

### Added

- **A warning for a request left unanswered by mistake (E-16).**
  `wait_for_http_request()` warns with `UnansweredRequestWarning` when an
  earlier request is still unanswered: its client is probably waiting for
  that answer, so such a test passes only by luck. `request.leave_unanswered()`
  says that the silence is intended, for example to test a client's time
  limit. A project can make the warning an error with pytest's
  `filterwarnings`, as this repository does.
- **Large HTTP bodies, such as 100 MB firmware images and diagnostics
  uploads (E-11).** A response body over 1 MiB is sent without holding the
  journal, so every channel keeps recording, and a new `http.response_sent`
  record marks its end. Its time limit applies to progress: a slow but
  steady client may take as long as it needs, and one that takes no data
  for 5 s fails the send. `HttpServer(body_record_limit=...)` sets how much
  of a body the journal keeps.

### Changed

- **Request bodies up to 1 GiB are accepted,** instead of 16 MB, and
  `HttpServer(max_body_bytes=...)` sets the limit.
- **The journal keeps a body over 1 MiB as its first 64 KiB,** marked
  `truncated`, with its length and SHA-256 in `body_bytes` and
  `body_sha256` (REC-10). `request.body` still
  returns the whole body. Use `body_record_limit=None` to keep every body.

## [0.2.0] - 2026-12-06

Ready for a first trial with a real application. `docs/using-in-your-project.md`
is new: it sets up the harness in another repository.

### Breaking

- **`MqttClient.wait_for_publish()` keeps a position for each topic
  filter.** A wait on one topic no longer skips messages on other topics,
  so a test can follow a device's status and its telemetry separately. A
  test that relied on the skipping can now get an earlier message on the
  other topic. `expect_no_publish()` still counts every message after the
  latest one returned, whatever its topic.

### Added

- **The pytest plugin loads by itself** wherever the harness is installed,
  through a `pytest11` entry point. A project no longer needs
  `-p tiny_test_harness.pytest_plugin`, and the line still works if it has
  one.
- **Applications that log plain text.** `DutProcess(log_contract=False)`
  records stderr lines that aren't JSON events as plain text, instead of
  failing the test. `wait_for_line()` and `log_lines()` check them, and JSON
  events in the same stream still work.

### Changed

- **Clearer errors when Mosquitto can't run.** A missing executable says
  how to install it, and a broker that can't read its configuration points
  to AppArmor, which confines `/usr/sbin/mosquitto` on Ubuntu, also inside
  containers.

### Fixed

- **The sequence report's Mermaid output** no longer crashes on a test that
  recorded nothing at the device's edges, such as one whose broker failed to
  start. It draws a note that says so.

## [0.1.0] - 2026-12-06

The first release.

### Added

- **Channels:**
  - an HTTP/HTTPS server that the test controls step by step;
  - a TCP proxy for network faults and data use;
  - a Mosquitto broker and an MQTT client;
  - an MQTT-aware proxy that ends TLS and records, holds, drops, replaces,
    answers and injects packets;
  - device processes with structured log checks;
  - directory watching;
  - SoftHSM2 PKCS#11 tokens with key protection checks.
- **An MQTT 3.1.1 and 5.0 codec** that decodes permissively, lists protocol
  violations, and can encode invalid packets.
- **TLS:**
  - test certificate authorities;
  - client certificate records;
  - ClientHello and ServerHello recording on proxies and servers.
- **Checks:**
  - waits on any channel;
  - `expect_sequence()` for order and timing;
  - `expect_data_at_most()` for data budgets.
- **Recording:**
  - an SQLite journal at schema version 3, with run metadata;
  - removal of secrets and private keys before storing.
- **The pytest plugin:** a journal per run, and test outcomes.
- **Reports**, experimental: sequence diagrams in HTML and Mermaid, timing,
  performance, stability, and log event coverage.
- **The sample applications** (a sensor gateway and a telemetry uploader),
  with their specifications, test suites and injectable bugs.

[Unreleased]: https://github.com/mmikki/tiny-test-harness/compare/v0.22.0...HEAD
[0.22.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.21.1...v0.22.0
[0.21.1]: https://github.com/mmikki/tiny-test-harness/compare/v0.21.0...v0.21.1
[0.21.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.20.0...v0.21.0
[0.20.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.19.1...v0.20.0
[0.19.1]: https://github.com/mmikki/tiny-test-harness/compare/v0.19.0...v0.19.1
[0.19.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.18.0...v0.19.0
[0.18.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.16.1...v0.17.0
[0.16.1]: https://github.com/mmikki/tiny-test-harness/compare/v0.16.0...v0.16.1
[0.16.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.10.1...v0.11.0
[0.10.1]: https://github.com/mmikki/tiny-test-harness/compare/v0.10.0...v0.10.1
[0.10.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.9.0...v0.10.0
[0.9.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.8.0...v0.9.0
[0.8.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.7.0...v0.8.0
[0.7.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/mmikki/tiny-test-harness/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/mmikki/tiny-test-harness/releases/tag/v0.1.0
