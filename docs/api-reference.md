# API reference

Every public name of the harness, by topic. For how to use them together, start
with [the guide](using-in-your-project.md). What counts as public, and how long
it stays, is in [maintaining.md](maintaining.md#1-versions-and-the-public-api).

- **An argument of a constructor** can also be read as an attribute with the
  same name, where the class keeps it. Changing it isn't supported.
- **Codes** such as REC-9 name [requirements](requirements.md).

*Written by `scripts/api_reference.py` from the source. Don't edit it: change the
descriptions there, then run `scripts/check.sh fix`.*

- **The run and its records**
  - [journal](#module-journal): [`HarnessError`](#class-harnesserror), [`ExpectationFailed`](#class-expectationfailed), [`Inconclusive`](#class-inconclusive), [`Record`](#class-record), [`Journal`](#class-journal), [`format_timeline()`](#format_timeline)
  - [checks](#module-checks): [`Step`](#class-step), [`step()`](#step), [`expect_sequence()`](#expect_sequence)
  - [selectors](#module-selectors)
  - [traffic](#module-traffic): [`Traffic`](#class-traffic), [`expect_data_at_most()`](#expect_data_at_most)
- **The DUT**
  - [device](#module-device): [`Adapter`](#class-adapter), [`Board`](#class-board), [`Dut`](#class-dut), [`read_dut_config()`](#read_dut_config), [`load_dut()`](#load_dut)
  - [process](#module-process): [`Exit`](#class-exit), [`DutProcess`](#class-dutprocess)
  - [serial_log](#module-serial_log): [`SerialLog`](#class-seriallog)
  - [logs](#module-logs): [`Decoder`](#decoder), [`LogEvent`](#class-logevent), [`json_event()`](#json_event), [`LogChannel`](#class-logchannel)
  - [contract](#module-contract): [`EventRule`](#class-eventrule), [`LogContract`](#class-logcontract)
- **Servers and files**
  - [http_server](#module-http_server): [`HandshakeFailed`](#class-handshakefailed), [`Connection`](#class-connection), [`UnansweredRequestWarning`](#class-unansweredrequestwarning), [`Request`](#class-request), [`HttpServer`](#class-httpserver)
  - [mqtt](#module-mqtt): [`Mosquitto`](#class-mosquitto), [`Publish`](#class-publish), [`MqttClient`](#class-mqttclient)
  - [files](#module-files): [`FileChange`](#class-filechange), [`Directory`](#class-directory)
  - [channel](#module-channel): [`DEFAULT_TIMEOUT`](#default_timeout), [`Codec`](#class-codec), [`Channel`](#class-channel)
- **Faults and network traffic**
  - [tcp_proxy](#module-tcp_proxy): [`TcpProxy`](#class-tcpproxy)
  - [mqtt_proxy](#module-mqtt_proxy): [`Mutator`](#mutator), [`MqttPacket`](#class-mqttpacket), [`Intercepted`](#class-intercepted), [`flip_bits()`](#flip_bits), [`truncate()`](#truncate), [`insert_bytes()`](#insert_bytes), [`corrupt_length()`](#corrupt_length), [`repeat()`](#repeat), [`drop()`](#drop), [`any_of()`](#any_of), [`any_mutation`](#any_mutation), [`Mutation`](#class-mutation), [`Pacing`](#class-pacing), [`Rule`](#class-rule), [`MqttProxy`](#class-mqttproxy)
  - [mqtt_codec](#module-mqtt_codec): [`Packet`](#class-packet)
  - [tls_hello](#module-tls_hello): [`ClientHello`](#class-clienthello)
- **Certificates and keys**
  - [pki](#module-pki): [`NO_EXPIRY`](#no_expiry), [`Issued`](#class-issued), [`HardwareModuleName`](#class-hardwaremodulename), [`CertificateAuthority`](#class-certificateauthority), [`load_csr()`](#load_csr), [`common_name()`](#common_name), [`serial_number()`](#serial_number), [`hardware_module_name()`](#hardware_module_name)
  - [pkcs11](#module-pkcs11): [`uri_pem()`](#uri_pem), [`uri_from_pem()`](#uri_from_pem), [`uri_attribute()`](#uri_attribute), [`TokenObject`](#class-tokenobject), [`SoftToken`](#class-softtoken)
  - [tpm](#module-tpm): [`TpmToken`](#class-tpmtoken)
- **The pytest plugin and the command line**
  - [pytest_plugin](#module-pytest_plugin): [`run_journal`](#fixture-run_journal), [`journal`](#fixture-journal), [`dut`](#fixture-dut)
  - [check_log](#module-check_log)
- **Reports**
  - [reports.sequence](#module-reportssequence): [`test_source()`](#test_source), [`build()`](#build), [`WORDS`](#words), [`render()`](#render), [`mermaid()`](#mermaid)

## The run and its records

### Module journal

Ordered record of everything that happens in a run, stored in SQLite.

Each record is committed before anyone waiting on the journal can see it.

Secrets are removed before a record is stored or seen by tests (REC-9). PEM
private keys are always removed, and tests can name other secrets with
add_secret(), which also cleans what the run's metadata says already. Where
something was removed, the text says so, and the record's
`removed` attribute lists what. Secrets in other encodings, such as a key in
binary DER form or a password in base64, are not recognised.

#### class HarnessError

`from tiny_test_harness import HarnessError`

The harness or its environment failed, so the test proves nothing.

#### class ExpectationFailed

`from tiny_test_harness import ExpectationFailed`

The DUT did not do what the test expected.

#### class Inconclusive

`from tiny_test_harness import Inconclusive`

The evidence doesn't settle what the test asks, so it can't pass.

Not an ExpectationFailed: the DUT may have done nothing wrong. Tests can
raise it themselves.

#### class Record

`from tiny_test_harness import Record`

```python
Record(
    seq: int,
    kind: str,
    type: str,
    wall_time: float,
    mono_time: float,
    test_id: str | None = None,
    channel: str | None = None,
    connection_id: str | None = None,
    direction: str | None = None,
    attributes: dict[str, Any] = {},
    body: bytes | None = None,
    related_to: int | None = None,
    dut_id: str | None = None,
)
```

One thing that happened during a run, as the journal keeps it.

- `seq` is its place in the run, from 1. `kind` is "message", "lifecycle"
  or "result", and `type` says what it is, such as "http.request".
- `wall_time` is in seconds since 1970, for people to read. `mono_time` is
  from a clock that is never set, so measure durations with it.
- `test_id`, `channel`, `connection_id` and `dut_id` say where it belongs,
  or are None. `direction` is "inbound" to the harness or "outbound" from
  it, or None.
- `attributes` holds the details, which depend on the type, and `body` the
  payload, if there is one. Secrets have been removed from both.
- `related_to` is the `seq` of the record that this one is about.

#### class Journal

`from tiny_test_harness import Journal`

```python
Journal(path: str | Path)
```

The records of one run, in memory and in an SQLite database.

Channels add the records, and tests read them with `records()` and
`wait()`. Any thread may use it. The pytest plugin's `journal` fixture
provides one for the run. A database can hold several runs, and `run_id`
tells them apart.

Attributes:

- **`run_id`:** Tells this run from others in the same database.
- **`test_id`:** The test that runs now, or None between tests.
- **`dut_id`:** The DUT that records are about now, or None: see set_dut().
- **`metadata`:** What the run tested and where. Change it with set_metadata().
- **`path`:** The database's file.

##### Journal.last_seq

```python
last_seq: int
```

The `seq` of the latest record, or 0 if there is none yet.

##### Journal.add_secret()

```python
add_secret(value: str | bytes, label: str = 'secret') -> None
```

Remove `value` from all later records, wherever it appears, and
from the run's metadata, which is stored before a test can name its
secrets. Earlier records keep it.

##### Journal.append()

```python
append(kind: str, type: str, **fields: Any) -> Record
```

Store a record, then make it visible to waiting tests.

##### Journal.append_after()

```python
append_after(
    action: Callable[[], object],
    kind: str,
    type: str,
    **fields: Any,
) -> Record
```

Carry out an action, then record it if it succeeded.

No other record can be added while the action runs, so nothing that
the action causes can appear in the journal before it. The action must
therefore be quick, and must not wait for anything that needs the
journal. If it raises an exception, nothing is recorded.

##### Journal.set_metadata()

```python
set_metadata(**fields: Any) -> None
```

Describe the run, for reports: what it tested and where.

Fields merge with earlier ones. Values must be JSON. Secrets are
removed, as from records.

##### Journal.section()

```python
section(title: str) -> Record
```

Mark the start of a named part of a test, for reports to show.

##### Journal.set_dut()

```python
set_dut(dut_id: str | None) -> None
```

Name the DUT that the following records are from or about, such
as its serial number, until it is set to None (DEV-7). Every record
appended meanwhile carries it as `dut_id`, unless it names its own.

One DUT at a time: naming another while one is set is a HarnessError.
DUT adapters that the configuration builds set it themselves
(device.py).

##### Journal.start_test()

```python
start_test(test_id: str) -> None
```

Store that a test started, and link the following records to it.

##### Journal.finish_test()

```python
finish_test(outcome: str, message: str | None = None) -> None
```

Store the outcome of the current test.

##### Journal.fail()

```python
fail(error: BaseException) -> None
```

Report a background failure. The first one makes the run invalid.

##### Journal.check()

```python
check() -> None
```

Raise HarnessError if anything has failed in the background.

##### Journal.records()

```python
records(after: int = 0) -> list[Record]
```

Return the records with a higher seq than `after`.

##### Journal.wait()

```python
wait(match: Callable[[Record], bool], *, after: int, timeout: float) -> Record | None
```

Return the first match after seq `after`, or None on timeout.

Matching does not remove the record. The timeout starts at this call.

##### Journal.close()

```python
close() -> None
```

Close the database. The run is marked finished only if nothing failed.

#### format_timeline()

`from tiny_test_harness import format_timeline`

```python
format_timeline(records: list[Record]) -> str
```

The records as text, one line each, as failures show them. Times are
in seconds from the first of `records`, and long bodies are cut.

### Module checks

Checks over the journal: that records happened in order, and in time.

    expect_sequence(journal, [
        step("enrollment request", type="http.request", target="/v1/enroll"),
        step("certificate issued", type="http.response", status=200, within=1),
        step("online", type="mqtt.publish", topic="devices/+/status",
             body={"state": "online"}, within=2),
    ], name="installation", total=5)

Each step is a record selector (see selectors.py) with a label. A body
is read as JSON, or with the step's `codec` in another format. The steps
must match records in this order: each step matches the first record after
the previous step's record. Records in between are allowed. With `within`,
a step must come within that many seconds of the previous step, or of the
start for the first step. With `total`, the last step must come within that
many seconds of the start.

The start is `since` (a record), or else the start of the test function.
Records that are already in the journal count, so a sequence can be checked
while it happens or after it. Each matched step is recorded as a passed check
on its record, so the sequence diagram ticks it.

#### class Step

`from tiny_test_harness import Step`

```python
Step(
    label: str,
    selector: dict[str, Any] = {},
    within: float | None = None,
    codec: Codec | None = None,
)
```

One step of a sequence, as step() makes it, which also checks the
selector. `within` is in seconds.

#### step()

`from tiny_test_harness import step`

```python
step(
    label: str,
    *,
    within: float | None = None,
    codec: Codec | None = None,
    **selector: Any,
) -> Step
```

A step of a sequence: a label, a record selector, and an optional time
limit. `codec` reads the selector's `body` in another format than JSON.

#### expect_sequence()

`from tiny_test_harness import expect_sequence`

```python
expect_sequence(
    journal: Journal,
    steps: list[Step],
    *,
    name: str = 'sequence',
    since: Record | None = None,
    total: float | None = None,
    timeout: float = 5.0,
) -> list[Record]
```

Wait until the steps have happened in order, within their limits.

Steps without `within` wait up to `timeout` seconds each, measured from
when the wait for that step begins. Returns the matched records.

### Module selectors

Record selectors: small dictionaries that describe which records to match.

Used by expect_sequence() in tests, and by the performance report's
latencies.toml. Keys:

    type, channel, direction   exact values
    topic                      an MQTT filter, with + and #
    event, status              a log event's name, an HTTP status
    target, name               shell patterns for an HTTP target, a file name
    body                       a dictionary of body fields and their values, in
                               JSON, or in the format of a step's codec

### Module traffic

Data use: how many bytes the device sent and received over the network.

Channels that carry the device's network traffic (TcpProxy, HttpServer)
count the bytes on the wire, including TLS overhead, but not TCP/IP headers.
`sent` is from the device to the server, `received` from the server to the
device.

expect_data_at_most() turns a data budget into a check:

    expect_data_at_most(journal, link, update_server, total=60_000)

#### class Traffic

`from tiny_test_harness import Traffic`

```python
Traffic(sent: int = 0, received: int = 0)
```

Bytes that the device sent and received, with TLS overhead but without
TCP/IP headers. Two of them can be added.

##### Traffic.total

```python
total: int
```

The bytes in both directions together.

#### expect_data_at_most()

`from tiny_test_harness import expect_data_at_most`

```python
expect_data_at_most(
    journal: Journal,
    *channels: Metered,
    total: int | None = None,
    sent: int | None = None,
    received: int | None = None,
) -> Traffic
```

Fail if the device used more data on `channels` than allowed.

Counts every byte since each channel started, on open and closed
connections. Give at least one limit, in bytes. Returns the traffic, so
the test can check it further.

## The DUT

### Module device

A DUT behind a replaceable adapter: a board or a simulated one (DEV-4 to DEV-6).

A test controls the DUT through the same methods whatever it runs on:

    dut.flash("build/firmware.elf")
    dut.start()
    dut.log.wait_for_log("net.up")
    dut.power_off()
    dut.power_on()

Two adapters provide them:
- `Board` runs the bench's own tools for each action, such as openocd or
  probe-rs to flash and reset, and uhubctl to switch a USB port's power. Each
  action is recorded as `device.<action>` before its command runs, then as
  `device.<action>_done` with its exit code, duration and output, or as
  `device.<action>_failed`. A tool that fails, or does not finish within its
  time limit, raises HarnessError: the bench failed, so the test proves
  nothing. `device.flash` holds the image's SHA-256 and size.
- `DutProcess` runs the DUT as a local process, such as the application
  built for the host or QEMU. Power off kills it, as power loss would, and
  power on starts it again.

Which adapter a run uses is configuration, not code (`load_dut`): a `[dut]`
table in a TOML file, named by `--tth-dut` or the `TTH_DUT` environment
variable. The pytest plugin then provides a `dut` fixture, and skips a test
marked `@pytest.mark.needs("power")` with a reason when the DUT lacks a
capability it needs.

Capabilities are what the configuration declares, plus what the adapter can
do: `flash`, `reset` and `power` for a board with those commands, and
`reset` and `power` for a process, with `flash` if its command has
`{firmware}` or it has `load` arguments.

A log that isn't JSON, such as a compact form that the firmware writes to
save space, is read by a decoder that the table names, `decoder =
"tools/log.py:decode"` or `"package.module:decode"` (LOG-8). It decodes
whichever channel carries the log. `contract = "log-events.toml"` checks the
events against a log contract (contract.py).

#### class Adapter

`from tiny_test_harness import Adapter`

What a test can do to a DUT, whatever it runs on.

##### Adapter.capabilities

```python
capabilities: frozenset[str]
```

What the DUT can do, such as `flash`, `reset` and `power`.

##### Adapter.start()

```python
start() -> Record
```

Start the DUT, and return the record of it.

##### Adapter.stop()

```python
stop() -> Any
```

Stop the DUT.

##### Adapter.reset()

```python
reset() -> Any
```

Restart the DUT, with its power on.

##### Adapter.power_off()

```python
power_off() -> Any
```

Cut the DUT's power, without a warning to it.

##### Adapter.power_on()

```python
power_on() -> Any
```

Give the DUT its power back.

##### Adapter.flash()

```python
flash(firmware: str | Path, address: int | None = None) -> Any
```

Write an image to the DUT: the firmware, or data at an address.

##### Adapter.close()

```python
close() -> None
```

Release what the adapter holds, at the end of the test.

#### class Board

`from tiny_test_harness import Board`

```python
Board(
    journal: Journal,
    commands: Mapping[str, Sequence[str | Path]],
    *,
    name: str = 'board',
    capabilities: Iterable[str] = (),
    timeout: float = 120.0,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
)
```

A DUT on a bench, controlled by running a command for each action.

`commands` maps an action to its command, a list of arguments. In the
flash command, `{firmware}` stands for the image's path, and `{address}`
for where it goes, in hex, for an image flashed at an address. `start` runs the
`start` command, or else `power_on`, or else `reset`; `stop` runs the
`stop` command, or else `power_off`. While the test has the power off,
`start` runs `power_on`, and so does closing the board, so that the next
test has one.

It is a [`Channel`](#class-channel), and has what that has.

`can_send` is False, `can_receive` is False.

##### Board.capabilities

```python
capabilities: frozenset[str]
```

What the board can do: `flash` and `reset` with those commands,
`power` with both power commands, and what it was declared to have.

##### Board.flash()

```python
flash(firmware: str | Path, address: int | None = None) -> Record
```

Write an image to the board: the firmware, or data at an address.

##### Board.reset()

```python
reset() -> Record
```

Run the `reset` command. Returns when the command has finished: wait
for a log event to know that the firmware runs.

##### Board.power_off()

```python
power_off() -> Record
```

Run the `power_off` command, which cuts the board's power.

##### Board.power_on()

```python
power_on() -> Record
```

Run the `power_on` command. Returns when the command has finished:
wait for a log event to know that the firmware runs.

##### Board.start()

```python
start() -> Record
```

Run the `start` command, or else `power_on`, or else `reset`. After
`power_off`, which `stop` may have run, it is `power_on` that starts the
board: the other two often need its power, as a debug probe's reset does.

##### Board.stop()

```python
stop() -> Record
```

Run the `stop` command, or else `power_off`, which gives the firmware
no warning.

##### Board.close()

```python
close() -> None
```

Give the board its power back with the `power_on` command, if there is
one and `power_off` was the last of the two to run. A test that failed
with the power off would otherwise fail the tests after it.

##### Board.run()

```python
run(
    action: str,
    *,
    firmware: str | Path | None = None,
    address: int | None = None,
) -> Record
```

Run an action's command and record it. Returns the `_done` record.

#### class Dut

`from tiny_test_harness import Dut`

```python
Dut(
    adapter: Adapter,
    serial: SerialLog | None = None,
    open_timeout: float = 5.0,
    id: str | None = None,
)
```

The configured DUT: its adapter, and the serial port its log comes on,
if it has one.

Attributes:

- **`id`:** What records name the DUT by (Journal.set_dut): set from when the
  DUT is built until it is closed. None: the adapter's name.

##### Dut.name

```python
name: str
```

The adapter's name, which is also its channel's in the records.

##### Dut.capabilities

```python
capabilities: frozenset[str]
```

What the adapter can do, and `serial` if there is a serial port. A
test marked `needs` is skipped if one it names is missing.

##### Dut.log

```python
log: LogChannel
```

Where the DUT's log arrives: its serial port, or a process's stderr.

##### Dut.start()

```python
start() -> Record
```

Start the DUT, with its serial port open. A port that is there already
is opened first, so that the DUT's first lines are not lost. If the DUT was
running, what it logs until the start restarts it is recorded too. A port
that appears only once the DUT runs, such as a simulated DUT's, is opened
after the start, and that is retried for `open_timeout` seconds.

##### Dut.stop()

```python
stop() -> Any
```

Stop the DUT. A process is asked to stop, and can clean up. A board
runs its `stop` command, or else loses its power. The serial port
stays open.

##### Dut.reset()

```python
reset() -> Any
```

Restart the DUT. A board runs its `reset` command. A process is
stopped with stop(), so unlike a board it can clean up first.

##### Dut.power_off()

```python
power_off() -> Any
```

Cut the DUT's power, without a warning to it. A process is killed,
with all that it started, and must be running. What it wrote to a file
is kept, though a board may lose what it had not yet stored.

##### Dut.power_on()

```python
power_on() -> Any
```

Give the DUT its power back. A process is started, and must not be
running. Doesn't wait until the DUT is ready, or open its serial port:
start() does the latter.

##### Dut.flash()

```python
flash(firmware: str | Path, address: int | None = None) -> Any
```

Write an image to the DUT: the firmware, or data at an address. A
board is written now. A process gets the image at its next start.

##### Dut.close()

```python
close() -> None
```

Close the adapter, then the serial port. A board that the test left
without power gets it back. Raises the first problem
either reports, after closing both; an inconclusive result only if
there is no other.

#### read_dut_config()

`from tiny_test_harness import read_dut_config`

```python
read_dut_config(path: str | Path) -> dict[str, Any]
```

The `[dut]` table of a TOML file, with `base` set to the file's folder,
which relative paths in it are read from.

#### load_dut()

`from tiny_test_harness import load_dut`

```python
load_dut(journal: Journal, config: Mapping[str, Any]) -> Dut
```

Build the DUT that a `[dut]` table describes. Nothing starts yet.

    [dut]
    kind = "board"                    # or "process"
    name = "nucleo"                   # optional: its channel's name
    id = "SN-0001"                    # optional: names it in records (default: name)
    capabilities = ["ethernet"]       # what the adapter can't know

    [dut.commands]                    # board: one command per action
    flash = ["probe-rs", "download", "--chip", "STM32C5A3ZGT6", "{firmware}"]
    reset = ["probe-rs", "reset", "--chip", "STM32C5A3ZGT6"]
    start = ["probe-rs", "reset", "--chip", "STM32C5A3ZGT6"]

    [dut.serial]                      # optional: where its log comes
    port = "/dev/ttyACM0"
    baudrate = 115200

A process has `command` instead of `commands`, and optional `env` and
`load` (process.py: flashing a process). With
`[dut.serial]`, its stderr is not read as a log. These apply to
whichever channel carries the log (logs.py):

    decoder = "tools/log.py:decode"   # load_decoder
    plain_lines = true                # lines that aren't events don't fail
    contract = "log-events.toml"      # read from the table's folder
    violations = "record"             # default: "fail"

### Module process

A DUT that runs as a local process, and its structured log.

The process writes one JSON object per line to stderr. Each line becomes a
`log.event` record. A line that is not a JSON object with an "event" field is
recorded as `log.invalid`, and fails the test when the process is closed. So
does an event that breaks the `contract`, if one is given (logs.py). Lines on
stdout are recorded as `dut.stdout`.

An application that also logs plain text to stderr can be started with
`plain_lines=True`. Its JSON events are still `log.event` records, and its
other lines become `log.text` records, which wait_for_line() and log_lines()
check, without failing the test. A `decoder` reads a log that isn't JSON
(logs.py).

The process runs in a session of its own. stop() asks the process itself,
which may be a wrapper that stops what it started; kill() kills its whole
process group, as power loss would, so that a child, such as QEMU under a
wrapper script, does not outlive it and hold its output open.

Each exit is recorded as `dut.exited`, after every line the process wrote.
An exit that the test did not cause, with stop() or kill(), fails the test
when the process is closed.

A DutProcess is also a DUT adapter (device.py): reset() restarts it,
power_off() kills it as power loss would, and power_on() starts it.
flash() chooses the images it starts with, as flashing does for a board:
the image for `{firmware}` in the command, or, with an address, an image
that the `load` arguments add, such as QEMU's
`-device loader,file={firmware},addr={address}`. Images stay for later
starts, as they would in flash. `dut.flashed` holds the image's SHA-256 and
size, as two builds can have the same path.

#### class Exit

`from tiny_test_harness import Exit`

```python
Exit(record: Record)
```

One end of the DUT's process. `record` is its journal entry.

##### Exit.code

```python
code: int
```

The exit code, or minus the signal number, as in subprocess.

##### Exit.expected

```python
expected: bool
```

Whether the test caused it, with stop() or kill(). An exit that
wait_for_exit() awaited with a `code` is not marked here.

#### class DutProcess

`from tiny_test_harness import DutProcess`

```python
DutProcess(
    journal: Journal,
    command: Sequence[str | Path],
    *,
    name: str = 'dut',
    env: dict[str, str] | None = None,
    cwd: str | Path | None = None,
    log_contract: bool = True,
    decoder: Decoder | None = None,
    capabilities: Iterable[str] = (),
    load: Sequence[str] = (),
    plain_lines: bool = False,
    contract: LogContract | str | Path | None = None,
    violations: str = 'fail',
)
```

Starts, stops and kills a DUT process, and records what it writes.

It is a [`LogChannel`](#class-logchannel), and has what that has.

`can_send` is False, `can_receive` is True.

##### DutProcess.running

```python
running: bool
```

Whether the process runs now.

##### DutProcess.capabilities

```python
capabilities: frozenset[str]
```

What the process can do as a DUT adapter, and what it was declared to have.

##### DutProcess.reset()

```python
reset() -> Record
```

Stop the process if it runs, then start it again.

##### DutProcess.power_off()

```python
power_off() -> Exit
```

Kill the process, as power loss would.

##### DutProcess.power_on()

```python
power_on() -> Record
```

Start the process, as start() does.

##### DutProcess.flash()

```python
flash(firmware: str | Path, address: int | None = None) -> Record
```

Choose an image for the next start: the firmware, or with an
address, an image the `load` arguments place there.

##### DutProcess.start()

```python
start() -> Record
```

Start the process, with the images that flash() chose. Doesn't wait
until the DUT is ready: wait for a log event for that.

##### DutProcess.stop()

```python
stop(timeout: float = 5.0) -> Exit
```

Ask the process to stop with SIGTERM, and wait until it has.

##### DutProcess.kill()

```python
kill(timeout: float = 5.0) -> Exit
```

Kill the process and its process group with SIGKILL, as a crash or
power loss would.

##### DutProcess.wait_for_exit()

```python
wait_for_exit(timeout: float = 5.0, code: int | None = None) -> Exit
```

Wait until the current run of the process ends.

With `code`, the process is expected to exit by itself with that code,
for example after an invalid configuration. The exit then fails the
test if the code differs, and does not count as a crash on close().

##### DutProcess.close()

```python
close() -> None
```

Stop the process if it runs. Fail if it crashed, or its log broke its
rules. Inconclusive if a gap in the log puts a passed check in doubt.

### Module serial_log

A DUT's log from a serial port (LOG-1).

    with SerialLog(journal, "/dev/ttyACM0", baudrate=115200) as console:
        console.wait_for_log("net.up")

The port is anything pyserial opens: a device such as `/dev/ttyACM0`, or a
URL such as `socket://localhost:4321`, which is how QEMU offers a board's
UART (`-serial tcp::4321,server=on,wait=off`). pyserial is an optional
dependency: `pip install tiny-test-harness[serial]`.

Lines are classified as a DUT process's are (logs.py): `log.event`,
`log.invalid` or `log.text`, a `decoder` reads a log that isn't JSON, and a
`contract` checks the events.
A line is recorded when its line ending is read, and its time is that
moment. Serial adds its own delays before then: USB serial adapters buffer
data for a few milliseconds, and a slow baud rate takes about 1 ms per 10
characters at 115200 baud.

What a serial line does differently from a process's stderr:
- **Line endings:** `\n`, `\r\n` and `\r` all end a line, as devices use
  each of them. Empty lines are skipped.
- **Partial lines:** a line still unfinished when the port closes or goes
  away, or still without a line ending after `max_line` bytes, is recorded
  with `partial: true`, and reading goes on (LOG-6).
- **The port going away:** a USB adapter disappears while its board is
  power-cycled. With `reopen=True`, the default, that is recorded as
  `serial.lost`, and the channel opens the port again as soon as it is
  back (`serial.reopened`). With `reopen=False`, reading stops.

`write()` sends bytes to the DUT, such as a command on its console, and
records them as `serial.written`.

#### class SerialLog

`from tiny_test_harness import SerialLog`

```python
SerialLog(
    journal: Journal,
    port: str,
    *,
    name: str = 'serial',
    baudrate: int = 115200,
    log_contract: bool = True,
    decoder: Decoder | None = None,
    reopen: bool = True,
    max_line: int = 4096,
    plain_lines: bool = False,
    contract: LogContract | str | Path | None = None,
    violations: str = 'fail',
)
```

Records the lines a DUT writes to a serial port.

It is a [`LogChannel`](#class-logchannel), and has what that has.

`can_send` is True, `can_receive` is True.

Attributes:

- **`port`:** The serial port, such as "/dev/ttyACM0", or a pyserial URL.

##### SerialLog.is_open

```python
is_open: bool
```

Whether the port is being read. Stays true while the harness waits for
a lost port to return.

##### SerialLog.open()

```python
open() -> Record
```

Open the port and start recording what arrives on it.

##### SerialLog.write()

```python
write(data: bytes) -> Record
```

Send bytes to the DUT, such as a line on its console.

##### SerialLog.close()

```python
close() -> None
```

Stop reading and close the port. Fail if the log broke its rules, or
Inconclusive if a gap in it puts a passed check in doubt (logs.py).

### Module logs

A DUT's log, line by line, whatever carries it: a process's stderr or a
serial port (LOG-1).

Each line is classified the same way for every source:
- A JSON object with an "event" field is a `log.event` record.
- With a decoder, the decoder turns the line into such an object first,
  for logs that aren't JSON, such as a compact binary-to-text format
  (LOG-8). It returns None for a line that isn't an event.
- Other lines are `log.invalid` records, which fail the test when the
  channel is closed; or, with `plain_lines=True`, `log.text` records, which
  wait_for_line() and log_lines() check, without failing the test.
- A line that the decoder raises an error for, as a corrupt one may make it,
  is one of those other lines. Its record says what the `error` was, and the
  next line is read as usual (LOG-6).

The original line is kept as the record's body (CH-3) wherever the attributes
don't hold all of it: for `log.invalid`, for an event from a decoder, and for
plain text with bytes that aren't UTF-8.

With a `contract` (contract.py), each event is also checked against it
(LOG-5). An event that breaks it is recorded all the same, so waits find it,
and a `log.violation` record that says what is wrong follows, related to it.
Violations fail the test when the channel is closed, apart from
`log.invalid` lines; with `violations="record"` they are only recorded. A
wait or a check that names an event or a field that the contract doesn't
have raises HarnessError at once.

A log can have gaps (LOG-7): the serial port was lost for a while, or the
contract says which field numbers the events (`sequence`), and numbers are
missing. Those are `log.gap` records, related to the event after the gap. A gap
alone changes nothing, but expect_no_log() over one is Inconclusive, as the
event may have been in it. A gap shows only at the next line, so close() looks
again at the checks that have passed.

#### Decoder

`from tiny_test_harness.logs import Decoder`

```python
Decoder = Callable[[bytes], 'dict[str, Any] | None']
```

Turns one log line, without its line ending, into an event: a dict with
an "event" field. Returns None for a line that isn't an event. An error that it
raises counts as that too, and is recorded.

#### class LogEvent

`from tiny_test_harness import LogEvent`

```python
LogEvent(record: Record)
```

One line of the DUT's structured log. `record` is its journal entry.

##### LogEvent.event

```python
event: str
```

The event's name, such as "net.up".

##### LogEvent.fields

```python
fields: dict[str, Any]
```

All of the event's fields, with its name as `event`.

##### LogEvent.get()

```python
get(key: str, default: Any = None) -> Any
```

Return the field `key`, or `default` if the event has none.

#### json_event()

`from tiny_test_harness.logs import json_event`

```python
json_event(line: bytes) -> dict[str, Any] | None
```

The default decoder: a line that is a JSON object with an "event" field.

#### class LogChannel

`from tiny_test_harness.logs import LogChannel`

```python
LogChannel(
    journal: Journal,
    name: str,
    *,
    log_contract: bool = True,
    decoder: Decoder | None = None,
    plain_lines: bool = False,
    contract: LogContract | str | Path | None = None,
    violations: str = 'fail',
)
```

A channel that records a DUT's log lines, and the checks on them.

It is a [`Channel`](#class-channel), and has what that has.

`can_send` is False, `can_receive` is True.

Attributes:

- **`log_contract`:** Deprecated, goes in 1.0: the opposite of `plain_lines`.
- **`contract`:** The contract that the log is checked against, or None.

##### LogChannel.close()

```python
close() -> None
```

Stop recording, and check the log. Each kind of channel has its own.

##### LogChannel.write()

```python
write(data: bytes) -> Record
```

Send bytes to the DUT, on a channel that can: see `can_send`.

##### LogChannel.wait_for_log()

```python
wait_for_log(event: str | None = None, timeout: float = 5.0, **fields: Any) -> LogEvent
```

Return the next log event with this name and these field values.

Like other waits, this skips events that do not match.

##### LogChannel.wait_for_line()

```python
wait_for_line(containing: str, timeout: float = 5.0) -> Record
```

Return the next plain-text log line that contains this text.

Plain-text lines are recorded only with plain_lines=True. Like other
waits, this skips lines that do not match.

##### LogChannel.log_lines()

```python
log_lines(containing: str = '') -> list[Record]
```

Return the plain-text log lines so far that contain this text, without waiting.

##### LogChannel.log_events()

```python
log_events(event: str | None = None) -> list[LogEvent]
```

Return all log events with this name so far, without waiting.

##### LogChannel.expect_no_log()

```python
expect_no_log(event: str, duration: float) -> None
```

Fail if this event is logged before `duration` seconds have passed.

Events that are already logged and not yet returned by wait_for_log()
also count. Inconclusive if the log has a known gap in that time, here
or, if the gap shows only later, when the channel is closed.

### Module contract

A log contract: which events a device logs, and each one's fields (LOG-4).

The contract is a TOML file, kept with the device's source:

    [contract]
    name = "sensor-gateway"
    version = 1
    envelope = ["time", "seq"] # fields that every event has
    others = ["app.*"]         # events outside this contract: not checked
    sequence = "seq"           # the envelope's field that numbers the events

    [fields]                   # one type for each field name
    time = "string"
    seq = "integer"
    attempt = "integer"
    delay = "number"
    state = "conn_state"       # a value list, below

    [values]
    conn_state = ["idle", "connecting", "connected"]

    [events.connect_failed]
    doc = "A connection attempt failed."
    level = "warning"          # or a list; left out, the level isn't checked
    fields = ["attempt", "delay"]
    optional = ["state"]

Types are string, integer, number, boolean, list and object, or the name of
a value list. An event may also have `types`, which override [fields] for
that event, and an `id`, the number that stands for it in a compact log.

It describes what events mean, not how they are written (D-7), so the same
contract serves a JSON log and a compact one that a decoder reads. An event
that a device had to cut short, and that says so with `truncated: true`, may
lack fields.

`sequence` is for a device that numbers the events it logs, one by one from 0
or 1 at each start. It must count an event before it can lose it. SequenceCheck
then finds the lines that are missing (LOG-7).

`python -m tiny_test_harness.check_log` checks a saved log against a
contract, without a test. logs.py checks one while a test runs (LOG-5).

#### class EventRule

`from tiny_test_harness.contract import EventRule`

```python
EventRule(
    name: str,
    required: tuple[str, ...],
    optional: tuple[str, ...],
    types: Mapping[str, str],
    levels: tuple[str, ...] = (),
    id: int | None = None,
    doc: str = '',
)
```

What the contract says about one event: the fields that it always has
and those that it may have, the levels it is logged at (any, if empty),
its number and its description.

Attributes:

- **`types`:** The type of each of its fields, as in `LogContract.fields`.

#### class LogContract

`from tiny_test_harness import LogContract`

```python
LogContract(document: Mapping[str, Any], source: str = 'log contract')
```

A log contract, read from a file with load(), or from its tables.

Attributes:

- **`name`:** The contract's name, from its file.
- **`version`:** The contract's version, an integer.
- **`values`:** The value lists by name: the values that each allows.
- **`fields`:** The type of each field: a name such as "integer", or a value list's.
  An event may give a field another type: see EventRule.
- **`events`:** The events by name, for example to compare with those that the
  firmware's source logs.

##### LogContract.load()

```python
LogContract.load(path: str | Path) -> LogContract
```

Read a contract. Raises HarnessError if the file can't be read, or
isn't a valid contract.

##### LogContract.covers()

```python
covers(event: str) -> bool
```

Whether the event is this contract's to check: not one of `others`.

##### LogContract.problems()

```python
problems(event: Mapping[str, Any]) -> list[str]
```

What in a decoded event breaks the contract. Empty if nothing does.

## Servers and files

### Module http_server

HTTP/1.1 server, with optional TLS, that a test controls step by step.

Background threads accept connections and read requests, and add both to the
journal. Tests wait for the records and decide how to answer each request.

#### class HandshakeFailed

`from tiny_test_harness import HandshakeFailed`

A client connected, but the TLS handshake failed.

It is a [`ExpectationFailed`](#class-expectationfailed), and has what that has.

#### class Connection

`from tiny_test_harness import Connection`

```python
Connection(record: Record)
```

A connection that is ready for HTTP. `record` is its journal entry.

##### Connection.id

```python
id: str
```

The connection's name, which its records have as `connection_id`.

##### Connection.tls_version

```python
tls_version: str | None
```

The TLS version agreed, such as "TLSv1.3", or None without TLS.

##### Connection.cipher

```python
cipher: str | None
```

The cipher suite agreed, by OpenSSL's name, or None without TLS.

##### Connection.server_name

```python
server_name: str | None
```

The server name requested by the client (SNI).

##### Connection.peer_certificate

```python
peer_certificate: dict[str, Any] | None
```

The client's certificate, if it sent one (see describe_certificate).

#### class UnansweredRequestWarning

`from tiny_test_harness import UnansweredRequestWarning`

A test waits for a new request while one it received is unanswered.

#### class Request

`from tiny_test_harness import Request`

```python
Request(peer: _Peer, record: Record, body: bytes)
```

A received request. The client waits until the test answers it.

Attributes:

- **`record`:** The request's journal entry.

##### Request.connection_id

```python
connection_id: str
```

The name of the connection that the request came on.

##### Request.method

```python
method: str
```

The method, such as "GET".

##### Request.target

```python
target: str
```

The target as the client sent it: the path, with any query.

##### Request.body

```python
body: bytes
```

The whole body, even if the journal keeps only its start.

##### Request.peer_certificate

```python
peer_certificate: dict[str, Any] | None
```

The certificate that the client sent on this request's connection.

##### Request.header()

```python
header(name: str) -> str | None
```

Return the first header with this name, ignoring case.

##### Request.json()

```python
json() -> Any
```

The body read as JSON. Fails the test if it isn't JSON.

##### Request.decode()

```python
decode(codec: Codec) -> Any
```

The body in another format than JSON.

##### Request.respond()

```python
respond(
    status: int,
    *,
    json_body: Any = None,
    body: bytes | Any = b'',
    headers: dict[str, str] | None = None,
    cut_after: int | None = None,
    codec: Codec | None = None,
) -> Record
```

Send a response and return its record.

The body is bytes. With `codec`, it is any value, sent in the codec's
format and with its content type, unless `headers` has one.

With `cut_after`, only that many bytes of the body are sent, and then
the connection is dropped, as if the network failed. The headers still
announce the whole body.

##### Request.drop_connection()

```python
drop_connection() -> Record
```

Close the connection without sending a response.

##### Request.leave_unanswered()

```python
leave_unanswered() -> None
```

Leave this request unanswered on purpose, for example to test the
client's time limit. The connection stays open and silent, and later
waits for requests don't warn about it.

##### Request.pending

```python
pending: bool
```

Whether the test still owes this request an answer.

#### class HttpServer

`from tiny_test_harness import HttpServer`

```python
HttpServer(
    journal: Journal,
    *,
    name: str = 'http',
    host: str = '127.0.0.1',
    port: int = 0,
    ssl_context: ssl.SSLContext | None = None,
    max_body_bytes: int = 1024 * 1024 * 1024,
    body_record_limit: int | None = 1024 * 1024,
)
```

Create one per endpoint. It starts listening immediately.

To use HTTPS, pass a server-side `ssl_context`. The harness sets that
context's SNI callback so it can record the requested server name.

Request bodies up to `max_body_bytes` are accepted (1 GiB by default).
The journal keeps a body over `body_record_limit` bytes as its first
64 KiB, with its length and SHA-256; None keeps every body in full. The
test always gets the whole body from `request.body`.

It is a [`Channel`](#class-channel), and has what that has.

`can_send` is True, `can_receive` is True.

Attributes:

- **`host`, `port`:** Where it listens. With `port=0`, `port` is the free one it was given.

##### HttpServer.wait_for_connection()

```python
wait_for_connection(timeout: float = 5.0) -> Connection
```

Return the next connection that is ready for HTTP.

With TLS, this means after the handshake. If the next attempt fails its
handshake, HandshakeFailed is raised straight away.

##### HttpServer.wait_for_handshake_failure()

```python
wait_for_handshake_failure(timeout: float = 5.0) -> Record
```

Check that the next connection attempt fails its TLS handshake.

If the handshake succeeds, ExpectationFailed is raised straight away.

##### HttpServer.wait_for_client_hello()

```python
wait_for_client_hello(timeout: float = 5.0) -> ClientHello
```

Return the next TLS ClientHello: what the client offered.

##### HttpServer.wait_for_http_request()

```python
wait_for_http_request(timeout: float = 5.0) -> Request
```

Return the next complete request received on any connection.

This does not depend on wait_for_connection(), because one connection
can carry several requests. An invalid or incomplete request raises
ExpectationFailed.

Waiting while a request that an earlier wait returned is unanswered
warns with UnansweredRequestWarning: its client is probably waiting
for that answer, not sending a new request. Answer it first, or call
its leave_unanswered() if the silence is the point of the test.

##### HttpServer.traffic()

```python
traffic() -> Traffic
```

Bytes on the wire since the server started, on open and closed
connections, including TLS. `sent` is what clients sent.

Counted by the kernel (Linux TCP_INFO). Bytes sent to a client count
once the client has acknowledged them, which on the loopback
interface takes well under a millisecond.

##### HttpServer.close()

```python
close() -> None
```

Stop the server, and record any requests that were never answered.

### Module mqtt

MQTT in client mode: a Mosquitto broker that the harness controls, and an
MQTT client that plays the cloud application.

The broker's log is recorded line by line as `log.text` on the broker's
channel, so tests and timelines can see what the broker saw, such as TLS
failures from the DUT.

The client uses MQTT 5. It subscribes with "no local", so it does not receive
its own messages, and with "retain as published", so a message's retain flag
shows whether the publisher set it.

#### class Mosquitto

`from tiny_test_harness.mqtt import Mosquitto`

```python
Mosquitto(
    journal: Journal,
    workdir: str | Path,
    *,
    certfile: str | Path,
    keyfile: str | Path,
    cafile: str | Path,
    name: str = 'broker',
    host: str = '127.0.0.1',
    port: int = 0,
    persistence: bool = True,
    acl: Sequence[str] | None = None,
    revocation_lists: Sequence[bytes] | None = None,
    executable: str = 'mosquitto-test',
)
```

A Mosquitto broker with one TLS listener that requires client certificates.

Clients are identified by their certificate's common name. With
`persistence`, sessions and retained messages survive a restart.

With `acl`, the broker grants topics as a real server's access rules
would: the lines of a Mosquitto ACL file (`acl_file` in
mosquitto.conf(5)), such as `pattern readwrite devices/%u/#`, where
`%u` is the client's user name, its certificate's common name. A
client then may use only what the lines grant it, the harness's own
clients too. Without `acl`, every client may use every topic.

With `revocation_lists`, the broker refuses a client whose certificate
is on one of them. They are PEM, such as
`pki.CertificateAuthority.revocation_list()` makes, one from **each** CA
that issues certificates to clients, though it has revoked none: without
its CA's list a client is refused, also the harness's own. Only the
client's own certificate is checked, not its CA's.

It listens on `host`, an IPv4 address of this computer: by default only
for programs on this computer. A board needs the address of the network
that it is on, or "0.0.0.0" for all of them. The broker's certificate
must name the address or host name that each client uses.

It is a [`Channel`](#class-channel), and has what that has.

`can_send` is False, `can_receive` is True.

Attributes:

- **`workdir`:** The folder that holds the broker's files, and what it stores.
- **`config_file`:** The broker's configuration, as the harness wrote it.
- **`acl_file`:** The access rules, or None if the broker was created without `acl`.
- **`revocation_file`:** The revocation lists, or None if it was created without them.

##### Mosquitto.running

```python
running: bool
```

Whether the broker's process runs.

##### Mosquitto.start()

```python
start(timeout: float = 5.0) -> Record
```

Start the broker, and return once it accepts connections.

##### Mosquitto.stop()

```python
stop() -> Record
```

Stop the broker cleanly, so it saves its persistent state.

The request is recorded first. Waiting happens outside the journal
lock, because the broker's last log lines still need to be recorded.

##### Mosquitto.restart()

```python
restart() -> Record
```

Stop the broker cleanly, then start it on the same port. It keeps its
sessions and retained messages, unless `persistence` is false.

##### Mosquitto.reload()

```python
reload(
    acl: Sequence[str] | None = None,
    timeout: float = 5.0,
    *,
    revocation_lists: Sequence[bytes] | None = None,
) -> Record
```

Make the running broker read its configuration again, as SIGHUP
does, and return once it has, without closing a connection.

With `acl`, these lines replace the ACL file first: the new rules
apply from each client's next message on, as a real server's rules
changed while devices are connected (MQTT-15). The broker must have
been created with `acl` for that.

With `revocation_lists`, these replace all the lists, if the broker
was created with some. They apply to each client's next connection:
one that is open stays open. Mosquitto lets everyone in if it can't
read the lists again, so that is a HarnessError here.

##### Mosquitto.log_lines()

```python
log_lines(containing: str = '') -> list[Record]
```

The broker's log lines so far that contain this text, without waiting.

##### Mosquitto.wait_for_log()

```python
wait_for_log(containing: str, timeout: float = 5.0) -> Record
```

Return the next broker log line that contains this text.

##### Mosquitto.close()

```python
close() -> None
```

Stop the broker if it runs, and give its port back.

#### class Publish

`from tiny_test_harness.mqtt import Publish`

```python
Publish(record: Record)
```

A message that the client received. `record` is its journal entry.

##### Publish.topic

```python
topic: str
```

The topic it was published on.

##### Publish.qos

```python
qos: int
```

The quality of service it arrived with: 0, 1 or 2.

##### Publish.retain

```python
retain: bool
```

The retain flag as the sender set it, also on a message that arrives
as it is published. So it doesn't tell a kept message from a new one.

##### Publish.payload

```python
payload: bytes
```

The payload, with secrets removed. Empty if the message had none.

##### Publish.content_type

```python
content_type: str | None
```

The MQTT 5 content type, or None if the message has none.

##### Publish.payload_format

```python
payload_format: int | None
```

The MQTT 5 payload format indicator (0 bytes, 1 UTF-8), or None.

##### Publish.message_expiry

```python
message_expiry: int | None
```

The seconds left of the message's expiry interval when the broker
sent it, or None if the message does not expire.

##### Publish.user_properties

```python
user_properties: list[tuple[str, str]]
```

The MQTT 5 user properties, in order. Empty if there are none.

##### Publish.json()

```python
json() -> Any
```

The payload read as JSON. Fails the test if it isn't JSON.

##### Publish.decode()

```python
decode(codec: Codec) -> Any
```

The payload in another format than JSON.

#### class MqttClient

`from tiny_test_harness.mqtt import MqttClient`

```python
MqttClient(
    journal: Journal,
    host: str,
    port: int,
    *,
    name: str = 'cloud',
    subscribe: Iterable[str] = ('#',),
    ssl_context: ssl.SSLContext | None = None,
    client_id: str | None = None,
    timeout: float = 5.0,
)
```

An MQTT 5 client that records every message it receives.

The client keeps its session in the broker between connections, so with a
persistent broker it misses nothing while the broker restarts.

It is a [`Channel`](#class-channel), and has what that has.

`can_send` is True, `can_receive` is True.

##### MqttClient.publish()

```python
publish(
    topic: str,
    payload: bytes | str | Any,
    *,
    qos: int = 1,
    retain: bool = False,
    content_type: str | None = None,
    payload_format: int | None = None,
    message_expiry: int | None = None,
    user_properties: Sequence[tuple[str, str]] = (),
    codec: Codec | None = None,
) -> Record
```

Publish a message, and wait until the broker has it.

A payload that is not bytes or text is sent as JSON. With `codec`, any
payload is sent in its format. The content type is still sent only
when given, as it changes what the DUT receives.

The MQTT 5 properties are sent only when given, and are recorded in
the same attributes as a received message's.

The message is recorded when it is handed to the MQTT library, before
it is written to the socket. Waiting for the broker happens after the
record, so that the journal is free for any reaction.

##### MqttClient.wait_for_publish()

```python
wait_for_publish(topic: str = '#', timeout: float = 5.0) -> Publish
```

Return the next received message whose topic matches the filter `topic`.

Each topic filter has its own position: this returns the first
matching message after the one that the last wait with the same
filter returned. Waiting on one topic never skips messages on another,
so a test can follow a device's status and its telemetry separately.

##### MqttClient.expect_no_publish()

```python
expect_no_publish(topic: str = '#', *, duration: float) -> None
```

Fail if a message on `topic` arrives within `duration` seconds.

Messages that arrived after the latest one any wait_for_publish() has
returned also count, whatever its topic filter.

##### MqttClient.close()

```python
close() -> None
```

Disconnect from the broker. Later messages are not received.

### Module files

A directory that tests change and watch, as another application would.

Tests act through write() and delete(). Each action is recorded once it has
succeeded, and its effect is recorded right after it, as an observed change.
So a file that the test writes is always seen to appear, even if the DUT
deletes it before the next check.

A background thread checks the directory and records each file that appears,
changes or disappears. Checks are periodic, so a change that the DUT makes and
undoes before the next check, such as a file that exists only briefly, may be
missed. One check can also see some of the DUT's changes but not others, so
the order of observed changes can differ from the order in which the DUT made
them. Use wait_for_changes() to wait for several changes in any order.

#### class FileChange

`from tiny_test_harness import FileChange`

```python
FileChange(record: Record)
```

A change that the watcher observed. `record` is its journal entry.

##### FileChange.name

```python
name: str
```

The file's name, without its folder.

##### FileChange.change

```python
change: str
```

What happened: "created", "modified" or "deleted".

##### FileChange.content

```python
content: bytes | None
```

The content when the change was observed. None for a deleted file.

##### FileChange.json()

```python
json() -> Any
```

The content read as JSON. Fails the test if it isn't JSON, or if no
content was recorded.

##### FileChange.decode()

```python
decode(codec: Codec) -> Any
```

The content in another format than JSON.

#### class Directory

`from tiny_test_harness import Directory`

```python
Directory(
    journal: Journal,
    path: str | Path,
    *,
    name: str = 'files',
    pattern: str = '*',
    poll_interval: float = 0.01,
)
```

Watches files in `path` whose names match `pattern`.

As in a shell, names that start with a dot are ignored unless the pattern
also starts with one. write() uses such a name for its temporary file.

It is a [`Channel`](#class-channel), and has what that has.

`can_send` is True, `can_receive` is True.

Attributes:

- **`path`:** The folder it watches.

##### Directory.write()

```python
write(
    name: str,
    data: bytes | str | Any,
    *,
    atomic: bool = True,
    codec: Codec | None = None,
) -> Record
```

Write a file. Data that is not bytes or text is written as JSON.
With `codec`, any data is written in its format.

If `atomic` is true, the content goes to a temporary file that is then
renamed, so a reader never sees part of it.

##### Directory.delete()

```python
delete(name: str) -> Record
```

Delete a file, which must exist.

##### Directory.names()

```python
names() -> list[str]
```

Return the names of the matching files that exist now.

##### Directory.wait_for_changes()

```python
wait_for_changes(
    names: Iterable[str],
    change: str,
    timeout: float = 5.0,
) -> list[FileChange]
```

Wait until each named file has changed in this way, in any order.

The time limit applies to the whole wait. Returns the changes in the
order of `names`.

##### Directory.wait_for_change()

```python
wait_for_change(
    name: str | None = None,
    change: str | None = None,
    timeout: float = 5.0,
) -> FileChange
```

Return the next observed change that matches `name` and `change`.

`change` is "created", "modified" or "deleted". Leave out either
argument to accept any value. Like other waits, this skips changes
that do not match, so wait for changes in the order you expect them.

##### Directory.expect_no_change()

```python
expect_no_change(
    name: str | None = None,
    change: str | None = None,
    *,
    duration: float,
) -> None
```

Fail if a matching change is observed within `duration` seconds.

Changes already observed, but not yet returned by wait_for_change(),
also count.

##### Directory.close()

```python
close() -> None
```

Stop watching, after recording any changes not yet observed.

### Module channel

Behaviour shared by all channels.

#### DEFAULT_TIMEOUT

`from tiny_test_harness import DEFAULT_TIMEOUT`

```python
DEFAULT_TIMEOUT = 5.0
```

How many seconds a wait lasts, unless the test gives its own `timeout`.

#### class Codec

`from tiny_test_harness import Codec`

```python
Codec(
    name: str,
    encode: Callable[[Any], bytes],
    decode: Callable[[bytes], Any],
    content_type: str | None = None,
)
```

A payload format other than JSON, such as CBOR, given to the calls that
send or read a payload (CH-4):

    CBOR = Codec("CBOR", cbor2.dumps, cbor2.loads, content_type="application/cbor")

`encode` turns a value into bytes, and `decode` bytes into a value, or
raises any exception if it can't. For the body of a sequence's step,
`decode` must return a dictionary. HTTP answers get `content_type`,
unless the test sets another.

The journal keeps the bytes, with secrets replaced by a marker of another
length. In a binary format, a received MQTT message or a file that held
a secret may therefore not decode.

#### class Channel

`from tiny_test_harness import Channel`

```python
Channel(journal: Journal, name: str)
```

Base class for anything the harness serves, watches or controls.

Each kind of wait has its own position in the journal. A wait returns the
first matching record after that position, then moves the position to it.
Records that the wait skips stay in the journal, but this kind of wait will
not return them later. Waits never remove records.

Each kind of channel says what a test can do with it (CH-2): `can_send`
data to the DUT, and `can_receive` what comes from it. Sending on one that
only receives raises RuntimeError.

Attributes:

- **`journal`:** Where the channel's records go.
- **`name`:** The channel's name, which its records have as `channel`.

## Faults and network traffic

### Module tcp_proxy

A TCP proxy between the DUT and a server, for injecting network faults.

The proxy forwards bytes without changing them, so TLS still runs end to end
between the DUT and the server. It records each connection attempt, so tests
can see how often and when the DUT tries to connect, without relying on the
DUT's logs. It also records the unencrypted TLS ClientHello and ServerHello
(tls_hello.py), so tests can check which TLS versions and cipher suites the
DUT offers and agrees to.

Tests can:

- refuse new connections (the proxy accepts and closes them at once);
- hold the bytes going in one or both directions, for example to stop a
  server's acknowledgements from reaching the DUT;
- drop all open connections, discarding any held bytes.

#### class TcpProxy

`from tiny_test_harness import TcpProxy`

```python
TcpProxy(
    journal: Journal,
    upstream_host: str,
    upstream_port: int,
    *,
    name: str = 'link',
    host: str = '127.0.0.1',
    port: int = 0,
)
```

A TCP proxy to the server at `upstream_host` and `upstream_port`, which
can refuse, hold and drop connections.

It listens from when it is created until close(). Point the DUT at its
`host` and `port`: with `port=0` it chooses a free one.

It is a [`Channel`](#class-channel), and has what that has.

`can_send` is False, `can_receive` is True.

Attributes:

- **`host`, `port`:** Where it listens. With `port=0`, `port` is the free one it was given.

##### TcpProxy.refuse_connections()

```python
refuse_connections() -> Record
```

Close new connections as soon as they are accepted.

##### TcpProxy.accept_connections()

```python
accept_connections() -> Record
```

Forward new connections again, after refuse_connections().

##### TcpProxy.hold()

```python
hold(direction: str = 'both') -> Record
```

Stop forwarding bytes in `direction`: to_client, to_server or both.

Held bytes are forwarded on release(), or discarded by
drop_connections(). The hold also applies to new connections.

##### TcpProxy.release()

```python
release() -> Record
```

Forward held bytes, and stop holding.

##### TcpProxy.drop_connections()

```python
drop_connections() -> Record
```

Close all open connections. Held bytes are discarded.

##### TcpProxy.wait_for_connection()

```python
wait_for_connection(timeout: float = 5.0) -> Record
```

Return the next connection that was forwarded to the server.

##### TcpProxy.wait_for_attempt()

```python
wait_for_attempt(timeout: float = 5.0) -> Record
```

Return the next connection attempt, whether forwarded or refused.

##### TcpProxy.wait_for_client_hello()

```python
wait_for_client_hello(timeout: float = 5.0) -> ClientHello
```

Return the next TLS ClientHello: what the DUT offered.

##### TcpProxy.wait_for_server_hello()

```python
wait_for_server_hello(timeout: float = 5.0) -> Record
```

Return the next TLS ServerHello: the version and cipher suite agreed.

##### TcpProxy.attempts()

```python
attempts() -> list[Record]
```

Return all connection attempts so far, without waiting.

##### TcpProxy.traffic()

```python
traffic() -> Traffic
```

Bytes forwarded since the proxy started, on open and closed connections.

##### TcpProxy.close()

```python
close() -> None
```

Close all connections, and stop listening.

### Module mqtt_proxy

An MQTT-aware proxy between the DUT and a broker: it ends TLS, records
every MQTT packet in both directions, and lets tests hold, drop, replace or
answer single packets.

    DUT --TLS--> MqttProxy --TLS--> Mosquitto

The broker still does all broker work: sessions, retained messages, wills
and routing. The proxy only sees and changes packets (docs/architecture.md,
section 5.1, step 2).

TLS. The proxy is a man in the middle, so it works only because the harness
controls the CA that the DUT trusts.
- `server_context` is the proxy's server side, with the certificate the DUT
  sees. If it requires client certificates, the proxy checks the DUT's
  certificate. The broker can no longer do that check itself.
- `upstream_context` is the proxy's client side towards the broker. It can be
  a function that takes the DUT's certificate (see describe_certificate) and
  returns a context, for example with a certificate that has the DUT's common
  name, so a broker that uses certificate names as user names still sees the
  DUT's identity.
- Without contexts, the proxy speaks plain TCP on that side.

Records:
- `mqtt.packet` for each packet: `inbound` from the DUT, `outbound` to it.
  The attributes hold the packet type, its fields, its violations of the
  specification (mqtt_codec.py) and its size. A PUBLISH payload is the body.
  Passwords are never recorded.
- `fault.mqtt_held`, then `fault.mqtt_released`, `fault.mqtt_dropped`,
  `fault.mqtt_replaced` or `fault.mqtt_answered`, for packets a test
  intercepts. `fault.mqtt_injected` for a packet a test sends unprompted.
  Packets that a test sends are `mqtt.packet` records with `injected` set.

Holding a packet also holds every later packet in the same direction,
because MQTT runs over one ordered stream. The other direction keeps
flowing.

A hostile peer (MQTT-16):
- `mutate(mutator, sender=, type=, seed=)` changes packets as they pass,
  with a mutator such as `flip_bits` or `any_mutation`. Each change is drawn
  from the seed and the packet's index, so `Mutation.replay()` gives the
  same bytes again. Each is recorded as `fault.mqtt_mutated`, with the
  bytes before and after.
- `pace(sender, chunk=, interval=)` passes a direction's bytes on a few at
  a time, and `stall(sender, after=)` stops them after so many bytes,
  holding the connection open. `fault.mqtt_paced` and `fault.mqtt_stalled`
  record them, `fault.mqtt_resumed` their end.

#### Mutator

`from tiny_test_harness.mqtt_proxy import Mutator`

```python
Mutator = Callable[[bytes, random.Random], 'bytes | None']
```

Changes a packet for MqttProxy.mutate(): takes its bytes and a random
source, and returns the bytes to send instead, or None to send nothing. It
must draw from that source only, so that a seed gives the same bytes again.

#### class MqttPacket

`from tiny_test_harness.mqtt_proxy import MqttPacket`

```python
MqttPacket(record: Record)
```

A recorded packet. `record` is its journal entry.

##### MqttPacket.type

```python
type: str
```

The packet's type, such as "CONNECT" or "PUBLISH".

##### MqttPacket.sender

```python
sender: str
```

Who sent it: "client" (the DUT) or "server" (the broker).

##### MqttPacket.fields

```python
fields: dict[str, Any]
```

The packet's fields, as JSON values. A PUBLISH packet's payload is
not among them: see `payload`.

##### MqttPacket.violations

```python
violations: list[str]
```

What in the packet breaks the MQTT specification, one text each. Empty
if nothing does.

##### MqttPacket.payload

```python
payload: bytes
```

A PUBLISH packet's payload, with secrets removed. Empty for other types.

##### MqttPacket.decode()

```python
decode(codec: Codec) -> Any
```

A PUBLISH packet's payload in the codec's format.

#### class Intercepted

`from tiny_test_harness.mqtt_proxy import Intercepted`

```python
Intercepted(
    proxy: MqttProxy,
    link: _Link,
    direction: str,
    packet: Packet,
    record: Record,
)
```

A packet the proxy holds until the test decides what happens to it.

Attributes:

- **`packet`:** The packet as received. For replace(), make a new one.
- **`record`:** The packet's journal entry, `mqtt.packet`.

##### Intercepted.fields

```python
fields: dict[str, Any]
```

The packet's fields as received, with a PUBLISH packet's payload.

##### Intercepted.forward()

```python
forward() -> Record
```

Send the packet on, as received.

##### Intercepted.drop()

```python
drop() -> Record
```

Never send the packet.

##### Intercepted.replace()

```python
replace(packet: Packet) -> Record
```

Send `packet` on instead.

##### Intercepted.answer()

```python
answer(packet: Packet) -> Record
```

Send `packet` back to the sender, and don't send this one on. For
example, answer a CONNECT with a refusing CONNACK.

#### flip_bits()

`from tiny_test_harness.mqtt_proxy import flip_bits`

```python
flip_bits(data: bytes, rng: random.Random) -> bytes
```

Flip one to four bits of the body, or of the flags if there is none.

#### truncate()

`from tiny_test_harness.mqtt_proxy import truncate`

```python
truncate(data: bytes, rng: random.Random) -> bytes
```

Cut the body short, with a remaining length that says so.

#### insert_bytes()

`from tiny_test_harness.mqtt_proxy import insert_bytes`

```python
insert_bytes(data: bytes, rng: random.Random) -> bytes
```

Insert one to sixteen random bytes into the body.

#### corrupt_length()

`from tiny_test_harness.mqtt_proxy import corrupt_length`

```python
corrupt_length(data: bytes, rng: random.Random) -> bytes
```

Give the body a wrong remaining length, so the stream's framing
breaks: too long, too short, the largest MQTT allows, or five bytes long,
which MQTT forbids.

#### repeat()

`from tiny_test_harness.mqtt_proxy import repeat`

```python
repeat(data: bytes, rng: random.Random) -> bytes
```

Send the packet twice.

#### drop()

`from tiny_test_harness.mqtt_proxy import drop`

```python
drop(data: bytes, rng: random.Random) -> None
```

Send nothing.

#### any_of()

`from tiny_test_harness.mqtt_proxy import any_of`

```python
any_of(*mutators: Mutator) -> Mutator
```

A mutator that picks one of `mutators` for each packet.

#### any_mutation

`from tiny_test_harness.mqtt_proxy import any_mutation`

```python
any_mutation = any_of(flip_bits, truncate, insert_bytes, corrupt_length, repeat)
```

Any of the mutators that send something, chosen for each packet.

#### class Mutation

`from tiny_test_harness.mqtt_proxy import Mutation`

```python
Mutation(
    proxy: MqttProxy,
    mutator: Mutator,
    type: str | None,
    sender: str,
    where: Any,
    count: int | None,
    rate: float,
    seed: int | str,
)
```

Packets to change as they pass. Returned by MqttProxy.mutate().

Attributes:

- **`records`:** The changes made so far, as `fault.mqtt_mutated` records.

##### Mutation.replay()

```python
replay(data: bytes, index: int) -> bytes | None
```

What this mutation sent, or would send, for the packet `data` at
`index`: the same bytes each time, for the same seed.

##### Mutation.cancel()

```python
cancel() -> None
```

Change no more packets.

#### class Pacing

`from tiny_test_harness.mqtt_proxy import Pacing`

```python
Pacing(
    proxy: MqttProxy,
    sender: str,
    chunk: int | None,
    interval: float,
    after: int | None,
)
```

A direction's bytes slowed or stopped. Returned by MqttProxy.pace() and
MqttProxy.stall(). It holds for every connection, until cancelled.

##### Pacing.cancel()

```python
cancel() -> None
```

Let the bytes flow freely again.

#### class Rule

`from tiny_test_harness.mqtt_proxy import Rule`

```python
Rule(proxy: MqttProxy, type: str, sender: str | None, where: Any, count: int)
```

Which packets to intercept. Returned by MqttProxy.intercept().

##### Rule.wait()

```python
wait(timeout: float = 5.0) -> Intercepted
```

Return the next packet this rule caught, waiting if needed.

##### Rule.cancel()

```python
cancel() -> None
```

Intercept no more packets. Those already caught stay held until the
test decides what happens to them.

#### class MqttProxy

`from tiny_test_harness.mqtt_proxy import MqttProxy`

```python
MqttProxy(
    journal: Journal,
    upstream_host: str,
    upstream_port: int,
    *,
    name: str = 'mqtt',
    server_context: ssl.SSLContext | None = None,
    upstream_context: ssl.SSLContext | Callable[[dict | None], ssl.SSLContext] | None = None,
    upstream_server_name: str | None = None,
    host: str = '127.0.0.1',
    port: int = 0,
)
```

An MQTT proxy to the broker at `upstream_host` and `upstream_port`,
which records every packet, and can hold, change and answer them.

It listens from when it is created until close(). Point the DUT at its
`host` and `port`: with `port=0` it chooses a free one. Without
`server_context` the DUT's side is plain TCP, and without
`upstream_context` the broker's side is.

It is a [`Channel`](#class-channel), and has what that has.

`can_send` is True, `can_receive` is True.

Attributes:

- **`host`, `port`:** Where it listens. With `port=0`, `port` is the free one it was given.

##### MqttProxy.wait_for_packet()

```python
wait_for_packet(
    type: str,
    *,
    sender: str | None = None,
    where: dict[str, Any] | None = None,
    timeout: float = 5.0,
) -> MqttPacket
```

Return the next packet of this type, from "client" (the DUT) or
"server" (the broker), whose fields match `where`.

##### MqttProxy.packets()

```python
packets(type: str | None = None, sender: str | None = None) -> list[MqttPacket]
```

All packets recorded so far, without waiting.

##### MqttProxy.expect_no_packet()

```python
expect_no_packet(type: str, *, sender: str | None = None, duration: float) -> None
```

Fail if such a packet arrives within `duration` seconds.

##### MqttProxy.intercept()

```python
intercept(
    type: str,
    *,
    sender: str | None = None,
    where: Any = None,
    count: int = 1,
) -> Rule
```

Hold the next `count` packets of this type until the test decides.

`where` is a dictionary of field values, or a function that takes a
mqtt_codec.Packet. Use rule.wait() to get each held packet.

##### MqttProxy.inject()

```python
inject(packet: Packet, *, to: str = 'client', connection: str | None = None) -> Record
```

Send a packet unprompted, to the client (the DUT) or the server.

It goes on the newest open connection, or on `connection` (its ID).
It queues behind any held packet in the same direction, as it would
in the stream. Returns the packet's record.

##### MqttProxy.mutate()

```python
mutate(
    mutator: Mutator = any_mutation,
    *,
    sender: str = 'server',
    type: str | None = None,
    where: Any = None,
    count: int | None = None,
    rate: float = 1.0,
    seed: int | str = 0,
) -> Mutation
```

Change the packets this sender sends, of this type or of any, as
they pass: each with probability `rate`, at most `count` of them.

`mutator` takes a packet's bytes and a random.Random, and returns the
bytes to send instead, or None to send nothing: one of this module's
mutators, or the test's own. The random source is drawn from `seed`
and the packet's index, so a run with the same seed and the same
packets sends the same bytes. A packet a test intercepts isn't
mutated.

##### MqttProxy.pace()

```python
pace(sender: str = 'server', *, chunk: int = 1, interval: float = 0.05) -> Pacing
```

Pass on this sender's bytes `chunk` at a time, one chunk each
`interval` seconds, on every connection, until cancelled.

##### MqttProxy.stall()

```python
stall(sender: str = 'server', *, after: int = 0) -> Pacing
```

Stop passing on this sender's bytes after `after` more of them on
each connection, keeping the connections open, until cancelled.
What the sender sends meanwhile waits in the proxy.

##### MqttProxy.drop_connections()

```python
drop_connections() -> Record
```

Close all open connections, on both sides.

##### MqttProxy.close()

```python
close() -> None
```

Close all connections, and stop listening.

### Module mqtt_codec

MQTT 3.1.1 and 5.0 packets: decoding and encoding, without any I/O.

A test harness needs a different codec from a client or a broker:

- Decoding is permissive. A packet that breaks the specification is still
  decoded as far as possible, and each problem is listed in its
  `violations`, so a test can check the DUT's protocol use instead of losing
  the packet. Only a broken frame (a remaining length that can't be read)
  stops a stream.
- Encoding takes any fields, including invalid ones, so tests can send
  packets that a correct peer would never send. `flags`, `body` and
  `remaining_length` override the encoded parts of a packet.

Fields use the specification's names in snake case. Properties (5.0) are a
dictionary from name to value. `user_property` and `subscription_identifier`
can repeat, so their values are lists.

    decoder = Decoder(Session())
    for packet in decoder.feed(data):
        print(packet.type, packet.fields, packet.violations)

    encode(Packet("CONNACK", {"session_present": False, "reason_code": 0}), version=5)

MQTT 3.1 (protocol level 3) is decoded as 3.1.1. Architecture decision:
docs/architecture.md, section 5.1.

#### class Packet

`from tiny_test_harness.mqtt_codec import Packet`

```python
Packet(
    type: str,
    fields: dict[str, Any] = {},
    flags: int | None = None,
    violations: list[str] = [],
    raw: bytes = b'',
    body: bytes | None = None,
    remaining_length: int | None = None,
)
```

One MQTT control packet.

When decoding, `flags` is the fixed header's low four bits as received,
`raw` is the whole packet, and `violations` lists what breaks the
specification. When encoding, `flags`, `body` and `remaining_length`
replace the parts the encoder would build from `fields`.

##### Packet.get()

```python
get(key: str, default: Any = None) -> Any
```

Return the field `key`, or `default` if the packet has none.

### Module tls_hello

Read the unencrypted start of a TLS handshake: ClientHello and ServerHello.

The ClientHello shows what a client is willing to use: TLS versions, cipher
suites, key exchange groups and signature algorithms, and the server name
(SNI). The ServerHello shows what was agreed. Both are sent in the clear,
also in TLS 1.3, so the harness can record them without decrypting anything:
the TCP proxy reads them as they pass, and the HTTP server peeks at the
ClientHello before its own TLS layer reads it.

Names follow the IANA registries. Unknown values are shown as hex, and GREASE
values (RFC 8701), which clients send to keep servers tolerant, are left out.

#### class ClientHello

`from tiny_test_harness.tls_hello import ClientHello`

```python
ClientHello(record: Record)
```

What a client offered. `record` is its tls.client_hello journal entry.

##### ClientHello.versions

```python
versions: list[str]
```

The TLS versions offered, in the client's order, such as "TLSv1.3".

##### ClientHello.ciphers

```python
ciphers: list[str]
```

The cipher suites offered, in the client's order, by their IANA names.

##### ClientHello.groups

```python
groups: list[str]
```

The key exchange groups offered, in the client's order.

##### ClientHello.signature_algorithms

```python
signature_algorithms: list[str]
```

The signature algorithms that the client accepts, in its order.

##### ClientHello.server_name

```python
server_name: str | None
```

The server name that the client asked for (SNI), or None.

##### ClientHello.alpn

```python
alpn: list[str]
```

The application protocols offered (ALPN). Empty if there are none.

## Certificates and keys

### Module pki

Certificate authorities that tests control: for devices that enroll, and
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

#### NO_EXPIRY

`from tiny_test_harness.pki import NO_EXPIRY`

```python
NO_EXPIRY = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC)
```

The notAfter of a certificate with no expiry: 99991231235959Z
(RFC 5280, section 4.1.2.5; IEEE 802.1AR).

#### class Issued

`from tiny_test_harness.pki import Issued`

```python
Issued(chain_pem: bytes, key_pem: bytes | None = None)
```

A certificate chain, and the private key if the CA created it.

The chain is the certificate, then the CA's certificates up to and
including the root.

##### Issued.certificate

```python
certificate: x509.Certificate
```

The certificate itself: the first one in the chain.

#### class HardwareModuleName

`from tiny_test_harness.pki import HardwareModuleName`

```python
HardwareModuleName(hw_type: str, hw_serial: bytes)
```

The HardwareModuleName of RFC 4108: the type of the device's hardware,
as an OID, and its serial number in that type.

##### HardwareModuleName.describe()

```python
describe() -> dict[str, str]
```

For the records: the serial as text if it is printable ASCII,
otherwise in hex as `hw_serial_hex`.

#### class CertificateAuthority

`from tiny_test_harness.pki import CertificateAuthority`

```python
CertificateAuthority(
    name: str,
    *,
    key_type: str = 'P-256',
    issuer: CertificateAuthority | None = None,
)
```

A root CA, or with `issuer`, an intermediate CA that `issuer` signs.

A manufacturer's PKI is usually a root and an intermediate that issues
the IDevIDs. The device sends its IDevID and the intermediate, and the
server trusts only the root:

    root = CertificateAuthority("Manufacturer Root CA")
    idevid_ca = CertificateAuthority("Manufacturer IDevID CA", issuer=root)
    idevid = idevid_ca.issue_idevid("SN-0001")

Attributes:

- **`name`:** The CA's common name.
- **`key_type`:** The type of the CA's key, such as "P-256".
- **`certificate`:** The CA's certificate, as a `cryptography` object.
- **`cert_pem`:** The CA's certificate as PEM: what a DUT trusts, if this is a root.
- **`chain_pem`:** The CA's certificate as PEM, then its issuers', up to the root.

##### CertificateAuthority.load()

```python
CertificateAuthority.load(cert_pem: bytes, key_pem: bytes) -> CertificateAuthority
```

A CA made elsewhere, from its certificate and its private key, such
as one of `trustme`:

    CertificateAuthority.load(ca.cert_pem.bytes(), ca.private_key_pem.bytes())

`cert_pem` can go on with its issuers' certificates up to the root,
for `chain_pem`. The key is one of KEY_TYPES, without a password.

##### CertificateAuthority.issue()

```python
issue(
    common_name: str,
    *,
    valid_for: timedelta = timedelta(days=1),
    key_type: str = 'P-256',
) -> Issued
```

Create a key and a client certificate for it.

##### CertificateAuthority.issue_idevid()

```python
issue_idevid(
    serial_number: str,
    *,
    public_key: Any = None,
    key_type: str = 'P-256',
    common_name: str | None = None,
    hw_type: str | None = '2.999.1',
    hw_serial: bytes | str | None = None,
    valid_for: timedelta | None = None,
) -> Issued
```

Issue an IEEE 802.1AR IDevID, as a manufacturer would.

- The subject has the device's `serial_number` as its serialNumber
  attribute, and a common name: `common_name`, or the serial number.
- subjectAltName holds the HardwareModuleName: `hw_type` and
  `hw_serial` (by default the serial number). `hw_type=None` leaves
  it out, as 802.1AR allows.
- notAfter is 99991231235959Z, no expiry, unless `valid_for` is
  given.

With `public_key`, the certificate is for that key, for example one
generated in the device's token, and `Issued.key_pem` is None.
Otherwise the CA creates a key of `key_type` (see KEY_TYPES).

##### CertificateAuthority.sign_csr()

```python
sign_csr(csr_pem: bytes, *, valid_for: timedelta) -> Issued
```

Sign a certificate request as it is. Raises ExpectationFailed if
the request is not a valid, correctly signed CSR.

##### CertificateAuthority.revocation_list()

```python
revocation_list(
    revoked: Iterable[Issued | x509.Certificate] = (),
    *,
    valid_for: timedelta = timedelta(days=1),
) -> bytes
```

This CA's signed list of the certificates it has revoked (a CRL),
as PEM.

`revoked` names all of them, each time: the CA remembers none, so a
certificate left out of the next list is valid again. Without any,
the list is empty, which a server that checks lists needs too. A
negative `valid_for` makes a list that has expired.

For `Mosquitto(revocation_lists=...)`, or a Python `ssl.SSLContext`
(docs/device-identity.md).

#### load_csr()

`from tiny_test_harness.pki import load_csr`

```python
load_csr(csr_pem: bytes) -> x509.CertificateSigningRequest
```

Parse a PEM certificate request and check its signature.

#### common_name()

`from tiny_test_harness.pki import common_name`

```python
common_name(name: x509.Name) -> str | None
```

The common name (CN) in a certificate's subject or issuer, or None.

#### serial_number()

`from tiny_test_harness.pki import serial_number`

```python
serial_number(name: x509.Name) -> str | None
```

The serialNumber attribute of a name, where an IDevID keeps the
device's serial number. Not the certificate's own serial number.

#### hardware_module_name()

`from tiny_test_harness.pki import hardware_module_name`

```python
hardware_module_name(certificate: x509.Certificate) -> HardwareModuleName | None
```

The first HardwareModuleName in the certificate's subjectAltName, or
None. Raises ValueError if it is not valid DER.

### Module pkcs11

PKCS#11 tokens in tests: a SoftHSM2 token for the DUT, and an inspector.

Devices often keep their private keys behind PKCS#11, which fronts a TPM,
OP-TEE or a secure element. In CI, SoftHSM2 stands in for that hardware:
the DUT uses the same PKCS#11 calls, and the harness can check what is in
the token without being able to read any key.

    token = SoftToken(journal, tmp_path / "token")
    token.import_key(key_pem, "factory")          # a key made outside, for setup
    key = token.expect_protected_key("gw-001-1")   # generated in the token, never extractable
    token.provision_idevid(idevid_ca, "SN-0001")  # as a factory leaves a device (TLS-10)

A device that uses OpenSSL 3 reaches token keys through pkcs11-provider. A
program that can only load key files, such as Python's ssl module, can load
a PEM file that holds just the key's PKCS#11 URI (uri_pem()).

The harness talks to the token from a short-lived subprocess. A PKCS#11
library reads its configuration once per process, and each test has its own
token. Records hold the objects' security attributes and public key
fingerprints, never key material. The PINs are journal secrets.

#### uri_pem()

`from tiny_test_harness.pkcs11 import uri_pem`

```python
uri_pem(uri: str) -> bytes
```

A PEM file that stands for a token key: SEQUENCE { VisibleString
description, UTF8String uri }. OpenSSL with pkcs11-provider loads it as
the key.

#### uri_from_pem()

`from tiny_test_harness.pkcs11 import uri_from_pem`

```python
uri_from_pem(pem: bytes) -> str | None
```

The PKCS#11 URI in a PEM file from uri_pem(), or None for other files.

#### uri_attribute()

`from tiny_test_harness.pkcs11 import uri_attribute`

```python
uri_attribute(uri: str, name: str) -> str | None
```

One attribute of a PKCS#11 URI, such as "object".

#### class TokenObject

`from tiny_test_harness.pkcs11 import TokenObject`

```python
TokenObject(attributes: dict[str, Any])
```

One object in a token: its class, label and security attributes.

##### TokenObject.kind

```python
kind: str
```

What it is: "private_key", "public_key", "certificate" or "data".

##### TokenObject.label

```python
label: str
```

Its label (CKA_LABEL), which PKCS#11 URIs call `object`.

##### TokenObject.get()

```python
get(key: str, default: Any = None) -> Any
```

Return the attribute `key`, or `default` if the object has none.

#### class SoftToken

`from tiny_test_harness.pkcs11 import SoftToken`

```python
SoftToken(
    journal: Journal,
    workdir: str | Path,
    *,
    label: str = 'device',
    name: str = 'token',
    module: str | None = None,
)
```

A SoftHSM2 token in its own directory, for one test.

It is a [`Channel`](#class-channel), and has what that has.

`can_send` is False, `can_receive` is True.

Attributes:

- **`workdir`:** The folder that holds all of the token's files.
- **`module`:** The path of the PKCS#11 library that a DUT loads.
- **`label`:** The token's label, which PKCS#11 URIs call `token`.
- **`config_file`:** SoftHSM2's configuration, which `env` points to.
- **`pin`:** The user PIN, new for each token. The journal removes it from records.
- **`pin_file`:** A file with the user PIN, for a DUT's configuration.

##### SoftToken.env

```python
env: dict[str, str]
```

Environment variables that a process needs to find this token.

##### SoftToken.uri()

```python
uri(object_label: str, type: str = 'private') -> str
```

The PKCS#11 URI of an object in this token, for a DUT's
configuration. `type` is "private", "public" or "cert". The PIN is
not in it: see `pin_file`. It doesn't check that the object exists.

##### SoftToken.import_key()

```python
import_key(key_pem: bytes, object_label: str) -> Record
```

Put a private key made outside the token into it, with its public
key, as a factory would. The key is marked sensitive and not
extractable, but the token knows it was not generated there.

##### SoftToken.generate_key()

```python
generate_key(
    object_label: str,
    key_type: str = 'P-256',
    *,
    object_id: bytes | None = None,
) -> Any
```

Generate a key pair in the token, as a device or a factory does:
the private key sensitive and never extractable. `key_type` is
"P-256", "P-384" or "RSA-2048" (pki.KEY_TYPES). The objects' CKA_ID is
`object_id`, or the SHA-1 of the public key. Returns the public key,
as a `cryptography` object, for issuing a certificate.

##### SoftToken.write_certificate()

```python
write_certificate(
    certificate: x509.Certificate | bytes,
    object_label: str,
    *,
    object_id: bytes | None = None,
) -> Record
```

Store a certificate in the token, as an X.509 certificate object
with its subject, issuer and serial number. `certificate` is a
`cryptography` certificate, or PEM or DER bytes.

##### SoftToken.provision_idevid()

```python
provision_idevid(
    ca: CertificateAuthority,
    serial_number: str,
    *,
    object_label: str = 'idevid',
    key_type: str = 'P-256',
    **issue: Any,
) -> Issued
```

Leave the token as a factory leaves a device (TLS-10): a key pair
generated in the token, an IDevID that `ca` issues for it, and the
IDevID and its CA certificates stored next to the key.

- The key and the IDevID are `object_label`, with the same CKA_ID,
  as PKCS#11 clients expect when they look for a key's certificate.
- The CA certificates up to, but not including, the root are
  `object_label-ca`, then `-ca-2` and so on: what the device sends
  with its IDevID. The root is left out, as a server must have it
  already.

Other keyword arguments go to `ca.issue_idevid()`, such as
`common_name`, `hw_type` or `valid_for`. Returns the issued chain,
without a private key.

##### SoftToken.objects()

```python
objects() -> list[TokenObject]
```

The token's objects now. Recorded as a token.objects record.

##### SoftToken.private_keys()

```python
private_keys() -> list[TokenObject]
```

The token's private keys now. Recorded as objects() is.

##### SoftToken.expect_protected_key()

```python
expect_protected_key(label: str) -> TokenObject
```

Check that the private key `label` was generated in the token and
could never leave it: sensitive and not extractable since its
creation, and local (CKA_LOCAL).

### Module tpm

A PKCS#11 token on a software TPM: a device's TPM 2.0 key store, in CI.

    with TpmToken(journal, tmp_path / "token") as token:
        token.provision_idevid(idevid_ca, "SN-0001")
        device = DutProcess(journal, command, env=token.env)

A TpmToken is a SoftToken (pkcs11.py) with a TPM below it: the same
methods generate keys, write certificates, provision an IDevID and inspect
what the token holds. Each token has its own stack, for one test:

    swtpm (TPM 2.0) <- tpm2-abrmd (resource manager) <- tpm2-pkcs11 <- the DUT
                       on a private D-Bus session bus

tpm2-abrmd stands in for the kernel's resource manager, /dev/tpmrm0 on a
device. Without one, the TPM's few object slots fill up, and only one
process can use the TPM at a time. A process finds the token through `env`.

What differs from SoftHSM2:
- **Keys can decrypt.** tpm2-pkcs11 creates every key able to encrypt and
  decrypt as well as sign, and refuses a template that says otherwise,
  with an error that names CKA_VERIFY rather than the attributes that
  differ. Keys are generated with CKA_ENCRYPT and CKA_DECRYPT, so a test
  can't check that a key only signs.
- **Importing a key goes through tpm2_ptool:** tpm2-pkcs11 refuses a
  private key through PKCS#11 (C_CreateObject). tpm2_ptool leaves the key
  extractable, so the harness then marks it unextractable, and, as with
  SoftHSM2, the token knows it was not generated there.
- **Starting takes about a second,** for the TPM, the bus, the resource
  manager and the token.

It needs swtpm, tpm2-abrmd, dbus-daemon, tpm2-pkcs11 with its tpm2_ptool,
and tpm2-tools; on Debian: swtpm tpm2-tools libtpm2-pkcs11-1
libtpm2-pkcs11-tools libtss2-tcti-swtpm0t64 tpm2-abrmd libtss2-tcti-tabrmd0
dbus-daemon.

#### class TpmToken

`from tiny_test_harness.tpm import TpmToken`

```python
TpmToken(
    journal: Journal,
    workdir: str | Path,
    *,
    label: str = 'device',
    name: str = 'token',
    module: str | None = None,
)
```

A tpm2-pkcs11 token on its own software TPM, for one test. Use it as a
context manager, or call close(): that stops the TPM and its helpers.

It is a [`SoftToken`](#class-softtoken), and has what that has.

Attributes:

- **`workdir`:** The folder that holds all of the token's files, and the TPM's state in
  `tpm-state`.
- **`module`:** The path of the PKCS#11 library that a DUT loads.
- **`label`:** The token's label, which PKCS#11 URIs call `token`.
- **`store`:** The folder of tpm2-pkcs11's database, which `env` points to.

##### TpmToken.env

```python
env: dict[str, str]
```

Environment variables that a process needs to find this token.

##### TpmToken.import_key()

```python
import_key(key_pem: bytes, object_label: str) -> Record
```

Put a private key made outside the token into it, with its public
key, as a factory would, through tpm2_ptool. Its CKA_ID is the SHA-1
of its public key, as SoftToken's.

##### TpmToken.close()

```python
close() -> None
```

Stop the resource manager, the bus and the TPM. The token's store
stays in `workdir`.

## The pytest plugin and the command line

### Module pytest_plugin

pytest support: one journal per pytest run, and test outcomes stored in it.

Enable it with `-p tiny_test_harness.pytest_plugin`, or in the root conftest.py
with `pytest_plugins = ["tiny_test_harness.pytest_plugin"]`. The journal is
harness.db in the pytest root directory, or the file named in TTH_JOURNAL.

The DUT is described by the `[dut]` table of the TOML file named by
`--tth-dut` or TTH_DUT (device.py). The `dut` fixture builds it, and a test
marked `@pytest.mark.needs("power", ...)` is skipped, with the reason, when
the DUT lacks one of those capabilities, or when no DUT is configured.

The run's metadata says what the run used (REC-4): run_metadata(), and the
`[dut]` table as `dut_config`, without the values in its `env`. What isn't
known is None.

A test that raises Inconclusive does not pass, and pytest shows and counts it
apart from failures (RUN-4). JUnit XML has no such outcome, so there it is a
failure, or an error if found in setup or cleanup, with the property
`tth_outcome` = `inconclusive`.

#### fixture run_journal

The run's journal, for fixtures of a wider scope than one test. A test
takes `journal`, which also checks the harness.

#### fixture journal

The run's journal. Fails the test with an error if the harness fails.

#### fixture dut

The DUT configured with --tth-dut or TTH_DUT, not yet started. It is
closed after the test, which fails the test if it broke its contract.

### Module check_log

Check a saved log against a log contract, without a test.

    python -m tiny_test_harness.check_log log-events.toml device.log
    picocom -b 115200 /dev/ttyUSB0 | python -m tiny_test_harness.check_log log-events.toml

Prints each problem with its line, and exits with code 1 if there were any,
or 2 if the contract itself, a log or the decoder can't be read. If the
contract says which field numbers the events (`sequence`), it also prints where
lines are missing. That breaks no contract, so it doesn't change the exit code.

## Reports

### Module reports.sequence

Draw one test as a sequence diagram, in a self-contained HTML page.

    python -m tiny_test_harness.reports.sequence harness.db t16 -o t16.html

Each record becomes a step: an arrow between participants, a note on one
participant, or an action the test took. Recorded checks (expect.passed,
expect.failed and expect.inconclusive) are drawn on the step they were based on.

The diagram shows what the harness saw. Its rules are heuristics:
  - The DUT is the channel with a dut.started record.
  - A TCP proxy whose upstream port is a broker's port is drawn as that broker.
  - MQTT messages that a harness client receives are drawn from the DUT, via
    the broker. The journal does not record who published them.
  - Broker log lines name the client. Names starting "harness-" are harness
    clients; any other name is the DUT.

#### test_source()

`from tiny_test_harness.reports.sequence import test_source`

```python
test_source(test_id: str, root: Path) -> dict[str, Any] | None
```

The source of the test with this ID, whose path starts at `root`, for a
model's `source`. None if the file or the function isn't there.

It has `path`, `first_line`, `lines`, and `asserts`: which of the lines
start a plain `assert`, counted from 0.

#### build()

`from tiny_test_harness.reports.sequence import build`

```python
build(
    db_path: Path,
    pattern: str,
    run_id: str | None = None,
    source_root: Path | None = None,
) -> dict[str, Any]
```

The model of one test's diagram, from a journal, for `render()` and
`mermaid()`.

`pattern` is part of the test's ID. The test's latest run is used, or its
latest in the run `run_id`. `source_root` is where the test IDs' paths start,
by default the current directory. If there is no such journal or test, or
several tests match, it raises SystemExit, which says why.

The model is made of dictionaries and lists that JSON can hold. A program
can change it before drawing it, or make its own with the same fields. New
fields may be added in a minor release. Which steps a journal gives, and
their wording, may change too.

- **The model:** `test`, `participants`, `steps`, `recorded_checks` (how
  many), `data_use`, `data_budgets`, `tls`, and `source` (what
  `test_source()` gives). What `data_budgets` and `tls` hold isn't promised;
  an empty list leaves them out of the page.
- **`test`:** `id`, `run_id`,
  `outcome` ("passed", "failed", "error", "inconclusive", "skipped" or
  "unfinished"),
  `message` (why it failed, or None),
  `started_at` (ISO 8601), `duration` (seconds, or None) and `records` (how
  many).
- **A participant,** a column of the diagram: `id`, `label`, `role`, `side`
  ("left", "dut", "other" or "right") and `first_seq` (its first record).
- **A step,** a row of the diagram:
  `seq` (its record's number),
  `t` (seconds from the start of the test function),
  `kind` ("arrow", "note", "action" or "marker"),
  `source`, `target` and `via` (participants' IDs, or None),
  `label`, `detail`,
  `style` ("dut", "stimulus", "rejected", "fault", "warn", "infra" or
  "section"),
  `reply` (whether an arrow is an answer),
  `phase` ("setup", "test" or "teardown"),
  `group` (the checkbox that shows it: "connections", "events", "logs" or
  "packets"; "" if it always shows),
  `checks`, `record`, and
  `about` (an explanation, or None: `text`, a list of paragraphs, and
  `links`, each with a `title` and a `url`).
- **A step's check:** `seq`, `passed`, `expected`, and where they apply
  `inconclusive` (True), `after_ms` (from the record to the check) and
  `step_ms` (from a sequence's previous step).
- **A step's record:** `seq`, `type`, `kind`, `channel`, `connection`,
  `direction`, `wall_time` (ISO 8601), `related_to`, `attributes`,
  `body_length`, `body_summary`, `body` (as text, perhaps cut short), and
  where several records share a step, `folded_records` (their numbers).
- **A participant's data use:** `participant`, `connections`, `sent` and
  `received` (bytes).

#### WORDS

`from tiny_test_harness.reports.sequence import WORDS`

```python
WORDS = {'setup', 'connections', 'events', 'logs', 'packets', 'dut', 'stimulus', 'rejected', 'infra', 'checked', 'outcome', 'duration', 'checks', 'select', 'data', 'notes'}
```

What a page can say in a report's own words (RUN-8), the keys of `render()`'s
`words`:

- **The checkboxes:** `setup`, `connections`, `events`, `logs` and `packets`.
- **The legend:** `dut`, `stimulus`, `rejected`, `infra` and `checked`.
- **How it ended,** in the header: `outcome`. Its colour is still that of the
  model's `outcome`.
- **Two facts of the header:** `duration` and `checks`.
- **The panel** while no step is selected: `select`.
- **What the table of data use counts:** `data`.
- **The notes** on reading the diagram: `notes`.

#### render()

`from tiny_test_harness.reports.sequence import render`

```python
render(model: dict[str, Any], words: dict[str, Any] | None = None) -> str
```

The model as a self-contained HTML page.

`words` replaces the page's own, by the names in `WORDS`, for a report about
something else than a device under test. An empty one leaves that item out.
`notes` is a list, one text for each. An unknown name is a ValueError. The
page's title comes from the test's ID.

#### mermaid()

`from tiny_test_harness.reports.sequence import mermaid`

```python
mermaid(model: dict[str, Any]) -> str
```

The model as a Mermaid sequence diagram, with what the page shows at
first: the test function, without the detail that has a checkbox.
