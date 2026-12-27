# Using it in your own project

This guide sets up the harness in another repository and writes a first
suite for your own application. It needs only
[Podman](https://podman.io/docs/installation). The harness's own tests run
the first suite, in section 4, with every change. The log contract in section 5
needs 0.17.0, and its `sequence` and `Inconclusive` (section 7) need 0.18.0.

If you haven't yet, run the [quick start](../README.md#quick-start) first:
seeing the sample gateway tested makes the steps below easier to follow.

Every name used here, with its arguments, is in the
[API reference](api-reference.md).

## 1. What your application needs

The harness tests a device **from the outside**, so your application needs
no code from it. It needs three things:

- **It runs where the tests run,** or its log reaches them. The harness
  starts a device that runs as a local process (`DutProcess`), and reads
  the log of a board, or of QEMU, from a serial port (`SerialLog`). It
  flashes, resets and powers a board with your bench's own tools (section 6).
- **Its endpoints and trust can be configured.** The test starts the servers
  your device talks to, on ports chosen at run time, with certificates from
  a test CA. Your device must take the broker's or server's address, and its
  CA file and client certificate, through its normal configuration: command
  line options, a configuration file or environment variables (DEV-3).
- **Its logs follow a contract, if you want to check them.** See section 5.

## 2. A test container

Put the harness, and the system tools your tests use, in a container. Here
is a `Containerfile` for a project whose device talks MQTT:

```dockerfile
FROM docker.io/library/python:3.13-slim

# git: pip installs the harness from GitHub. mosquitto: the harness starts
# its own brokers. The copy at another path avoids the AppArmor profile that
# Ubuntu hosts attach to /usr/sbin/mosquitto, which applies in containers too.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git mosquitto \
    && rm -rf /var/lib/apt/lists/* \
    && cp /usr/sbin/mosquitto /usr/local/bin/mosquitto-test

RUN pip install --no-cache-dir \
    "tiny-test-harness @ git+https://github.com/mmikki/tiny-test-harness@v0.20.0" \
    pytest paho-mqtt cryptography trustme

WORKDIR /work
CMD ["python", "-m", "pytest"]
```

The harness isn't on PyPI yet, so it's installed from its release tag.
Each channel needs some extra packages or tools:

| You use | Python packages | System tools |
|---|---|---|
| Any test | `pytest` | |
| HTTP or HTTPS servers (`HttpServer`) | `cryptography`, to describe client certificates | |
| MQTT (`Mosquitto`, `MqttClient`, `MqttProxy`) | `paho-mqtt` | `mosquitto`, copied to `mosquitto-test` |
| Test certificates | `trustme` for servers' certificates; `cryptography` for `tiny_test_harness.pki`, a CA that signs your device's certificate requests or issues its IDevID | |
| Keys in a PKCS#11 token (`SoftToken`) | `python-pkcs11`, `cryptography` | `softhsm2`, `pkcs11-provider`, `opensc` |
| Keys in a TPM's token (`TpmToken`) | `python-pkcs11`, `cryptography` | `swtpm`, `tpm2-tools`, `libtpm2-pkcs11-1`, `libtpm2-pkcs11-tools`, `libtss2-tcti-swtpm0t64`, `tpm2-abrmd`, `libtss2-tcti-tabrmd0`, `dbus-daemon` (Debian trixie) |
| TCP faults, files, logs | | |

**About `mosquitto-test`.** `Mosquitto` runs the executable
`mosquitto-test` by default. On Ubuntu hosts, AppArmor confines
`/usr/sbin/mosquitto`, also inside containers, to the packaged service's
paths. The broker then fails with "Unable to open config file", and the
harness's error adds a hint about AppArmor. The copy avoids the problem. Without AppArmor, you can
pass `executable="mosquitto"` instead.

## 3. The pytest plugin

The plugin gives each test a `journal` fixture, and records every run in
`harness.db`. pytest loads it by itself wherever the harness is installed,
so there is nothing to configure. (With 0.1.0, it needed
`addopts = -p tiny_test_harness.pytest_plugin` in the pytest configuration.
The line does no harm in later releases.)

## 4. A first suite

The example device below connects to its broker with mutual TLS, publishes
its status, and answers a `ping` command. Your own device takes its place.
The fixtures give each test a fresh CA, broker, cloud client and device:

```python
# tests/conftest.py
import ssl
import sys
from pathlib import Path

import pytest
import trustme

from tiny_test_harness import DutProcess
from tiny_test_harness.mqtt import Mosquitto, MqttClient

DEVICE = Path(__file__).parents[1] / "device.py"
DEVICE_ID = "dev-1"


@pytest.fixture(scope="session")
def ca():
    return trustme.CA()


@pytest.fixture
def broker(journal, ca, tmp_path):
    """A Mosquitto broker with TLS. It requires a client certificate, and
    uses its common name as the user name."""
    files = tmp_path / "broker"
    files.mkdir()
    server = ca.issue_cert("localhost")
    server.cert_chain_pems[0].write_to_path(files / "cert.pem")
    server.private_key_pem.write_to_path(files / "key.pem")
    ca.cert_pem.write_to_path(files / "ca.pem")
    with Mosquitto(journal, files, certfile=files / "cert.pem", keyfile=files / "key.pem",
                   cafile=files / "ca.pem") as broker:
        broker.start()
        yield broker


@pytest.fixture
def cloud(journal, broker, ca):
    """The cloud application, played by the test."""
    context = ssl.create_default_context()
    ca.configure_trust(context)
    ca.issue_cert("cloud", common_name="cloud").configure_cert(context)
    with MqttClient(journal, "localhost", broker.port, name="cloud", subscribe=["devices/#"],
                    ssl_context=context) as client:
        yield client


@pytest.fixture
def device(journal, broker, ca, tmp_path):
    """The device under test, with its own certificate, pointed at the broker
    through its normal command-line options."""
    identity = ca.issue_cert(DEVICE_ID, common_name=DEVICE_ID)
    identity.cert_chain_pems[0].write_to_path(tmp_path / "device.crt")
    identity.private_key_pem.write_to_path(tmp_path / "device.key")
    ca.cert_pem.write_to_path(tmp_path / "ca.pem")
    command = [sys.executable, DEVICE, "--id", DEVICE_ID, "--host", "localhost", "--port", broker.port,
               "--ca", tmp_path / "ca.pem", "--cert", tmp_path / "device.crt", "--key", tmp_path / "device.key"]
    with DutProcess(journal, command, name="device") as process:
        yield process
```

```python
# tests/test_device.py
from .conftest import DEVICE_ID

STATUS = f"devices/{DEVICE_ID}/status"


def test_device_comes_online_and_answers_a_ping(device, cloud):
    device.start()
    device.wait_for_log("connected")
    status = cloud.wait_for_publish(STATUS)
    assert status.json() == {"state": "online"} and status.retain

    cloud.publish(f"devices/{DEVICE_ID}/commands", {"id": "c-1", "command": "ping"})
    assert cloud.wait_for_publish(f"devices/{DEVICE_ID}/replies").json() == {"id": "c-1", "result": "pong"}
    device.wait_for_log("command_received", id="c-1")


def test_device_reports_offline_when_stopped_and_when_killed(device, cloud):
    device.start()
    assert cloud.wait_for_publish(STATUS).json() == {"state": "online"}
    device.stop()
    assert cloud.wait_for_publish(STATUS).json() == {"state": "offline"}  # it says so itself

    device.start()
    assert cloud.wait_for_publish(STATUS).json() == {"state": "online"}
    device.kill()
    assert cloud.wait_for_publish(STATUS).json() == {"state": "offline"}  # the broker's will
```

The example device, `device.py`, is a short paho-mqtt program. Any device
that takes those options works the same way:

<details>
<summary><code>device.py</code></summary>

```python
"""A small device: connects to its broker with mutual TLS, reports its
status, and answers a ping command. It logs one JSON object per line on
stderr."""

import argparse
import json
import signal
import sys
import threading

import paho.mqtt.client as mqtt


def log(event, **fields):
    print(json.dumps({"event": event, **fields}), file=sys.stderr, flush=True)


parser = argparse.ArgumentParser()
for option in ("--id", "--host", "--port", "--ca", "--cert", "--key"):
    parser.add_argument(option, required=True)
args = parser.parse_args()
topic = f"devices/{args.id}"

client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=args.id, protocol=mqtt.MQTTv5)
client.tls_set(ca_certs=args.ca, certfile=args.cert, keyfile=args.key)
client.will_set(f"{topic}/status", json.dumps({"state": "offline"}), qos=1, retain=True)


def on_connect(client, userdata, flags, reason, properties):
    log("connected", reason=str(reason))
    client.subscribe(f"{topic}/commands", qos=1)
    client.publish(f"{topic}/status", json.dumps({"state": "online"}), qos=1, retain=True)


def on_message(client, userdata, message):
    command = json.loads(message.payload)
    log("command_received", id=command["id"], command=command["command"])
    result = "pong" if command["command"] == "ping" else "unknown command"
    client.publish(f"{topic}/replies", json.dumps({"id": command["id"], "result": result}), qos=1)


client.on_connect, client.on_message = on_connect, on_message
stop = threading.Event()
signal.signal(signal.SIGTERM, lambda *_: stop.set())
client.connect(args.host, int(args.port), keepalive=10)
client.loop_start()
stop.wait()
client.publish(f"{topic}/status", json.dumps({"state": "offline"}), qos=1, retain=True).wait_for_publish(2)
client.disconnect()
client.loop_stop()
log("stopped")
```

</details>

With an HTTP device, the
pattern is the same: an `HttpServer` fixture in place of the broker, and the
test answers each request with `request.respond()`, as in
`tests/test_telemetry_uploader.py`. Answer each request before waiting for
the next one, because the client is usually still waiting for the answer.
The harness warns if you don't. `request.leave_unanswered()` says that the
silence is intended, for example to test a client's time limit.

**Run it:**

```sh
podman build -t my-device-tests -f Containerfile .
podman run --rm --init -v "$PWD:/work:Z" my-device-tests
```

Each run stores the branch and commit it tested. In a git worktree, the
container can't read them, as the repository is in another folder, so give
them:

```sh
podman run --rm --init -v "$PWD:/work:Z" \
    -e TTH_COMMIT="$(git rev-parse HEAD)" -e TTH_BRANCH="$(git branch --show-current)" \
    my-device-tests
```

## 5. Your application's logs

`DutProcess` reads your application's **stderr as its structured log**:
one JSON object per line, with an `"event"` field, and any other fields you
like:

```json
{"event": "command_received", "id": "c-1", "command": "ping"}
```

Each line becomes a `log.event` record, which `wait_for_log()`,
`expect_no_log()` and `log_events()` check. **Any other line on stderr
fails the test.** Output on stdout is free-form:
it's recorded, but not checked.

If your application logs plain text to stderr, start it with
`DutProcess(..., plain_lines=True)`. Lines that aren't JSON events are
then recorded as plain text, and don't fail the test. `wait_for_line()`
checks them:

```python
with DutProcess(journal, command, name="app", plain_lines=True) as app:
    app.start()
    app.wait_for_line("listening on port")
```

JSON events in the same stream still become events, so an application can
move to structured events one at a time.

### A log contract

The events and their fields are your **log contract**. Write it as a TOML
file, kept with the application's source, and the harness checks every
event against it:

```toml
# log-events.toml
[contract]
name = "my-device"
version = 1
envelope = ["time"]        # fields that every event has
others = ["app.*"]         # events outside this contract: not checked

[fields]                   # one type for each field name
time = "string"
id = "string"
command = "command"        # a value list, below

[values]
command = ["ping", "reboot"]

[events.command_received]
doc = "A command starts."
level = "info"             # or a list; left out, the level isn't checked
fields = ["id", "command"] # required; `optional` lists the others
```

```python
with DutProcess(journal, command, contract="log-events.toml") as device:
```

- **Types** are `string`, `integer`, `number`, `boolean`, `list` and
  `object`, or a list in `[values]`. An event's own `types` table overrides
  `[fields]`, and its `id` notes its number in a compact log.
- **An event that breaks the contract** is recorded, and your waits find it,
  but the test fails when the process is closed, with what is wrong: an
  event, a field or a value that isn't in the contract, a missing field, a
  wrong type or a wrong level. An event with `"truncated": true` may lack
  fields.
- **`violations="record"`** records them, as `log.violation`, without failing
  the test, such as for newer firmware with an older contract.
- **A mistyped name in a test** is an error at once: `wait_for_log()`,
  `expect_no_log()` and `log_events()` refuse an event, a field or a listed
  value that the contract doesn't have.

**If your device can lose log lines,** let it number its events, from 0 or 1 at
each start, and name the field in the contract:

```toml
envelope = ["time", "seq"]
sequence = "seq"           # an integer field of the envelope
```

The device must count an event before it can lose it. A jump in the numbers is
then recorded as a gap, `log.gap`, and so is a serial port that went away for a
while, without any numbers. An `expect_no_log()` over a gap is inconclusive
(section 7), because the event may have been in it. This can also show only
when the channel is closed. The harness can't do that for your own
`assert not device.log_events(...)`, so prefer `expect_no_log()`. It looks from
the last event that `wait_for_log()` returned, not from the start of the test.

`SerialLog` takes the same arguments, and a `[dut]` file (section 6) the
keys `contract`, `violations` and `plain_lines`. A saved log can be checked
without a test:

```sh
python -m tiny_test_harness.check_log log-events.toml device.log
```

With `sequence`, it also says where lines are missing, without failing for it.

The sample gateway's contract is `examples/sensor_gateway/log-events.toml`.
Tests should rely only on the events in the contract.

## 6. A board, or QEMU

A test that controls the device through the `dut` fixture runs on a board
or on a simulated one, chosen by a configuration file. Name the file with
`--tth-dut` or the `TTH_DUT` environment variable:

```toml
# bench.toml: a board on the bench
[dut]
kind = "board"
name = "nucleo"
capabilities = ["ethernet"]   # what the harness can't tell from the commands

[dut.commands]                # the tools you would run by hand
flash = ["probe-rs", "download", "--chip", "STM32C5A3ZGTx", "{firmware}"]
reset = ["probe-rs", "reset", "--chip", "STM32C5A3ZGTx"]
power_off = ["uhubctl", "-l", "1-1", "-p", "2", "-a", "off"]
power_on = ["uhubctl", "-l", "1-1", "-p", "2", "-a", "on"]

[dut.serial]
port = "/dev/ttyACM0"
baudrate = 115200
```

```toml
# qemu.toml: the same firmware on QEMU, its UART on a TCP port
[dut]
kind = "process"
command = ["qemu-system-arm", "-M", "mps2-an386", "-nographic",
           "-kernel", "{firmware}", "-serial", "tcp::4321,server=on,wait=off"]
load = ["-device", "loader,file={firmware},addr={address},force-raw=on"]
capabilities = ["ethernet"]

[dut.serial]
port = "socket://localhost:4321"
```

```python
import pytest

@pytest.mark.needs("power")
def test_comes_back_after_power_loss(dut):
    dut.flash("build/firmware.elf")
    dut.start()
    dut.log.wait_for_log("net.up")
    dut.power_off()
    dut.power_on()
    dut.log.wait_for_log("net.up")
```

`dut.flash(image, address=0x08100000)` writes data, such as the device's
settings, at an address: with `{address}` in a board's flash command, or
with the `load` arguments of a process, which add each image at each start.
On a process, flashing chooses what the next start runs.

Relative paths in a file are read from its folder. `dut.log` is the serial
port if one is configured, or else a process's stderr. A test can write
only to the serial port: `dut.log.can_send` says which one it is. A board's
capabilities include `flash`, `reset` and `power` when it has those
commands, and a process can always `reset` and `power` (a kill, then a
start). A test that needs a capability the DUT lacks is skipped, with the
reason, and so is a test that uses `dut` when no file is given.

**A log that isn't JSON,** such as a compact form that firmware writes to
save space, is read by a decoder the file names: a function that takes one
line, without its line ending, and returns the event as a dict, or None
for a line that isn't one. It reads whichever channel carries the log, the
serial port or the process's stderr:

```toml
[dut]
kind = "board"
decoder = "tools/log_decode.py:decode"   # or "package.module:decode"
plain_lines = true                       # the board's own lines aren't events
contract = "log-events.toml"             # optional: section 5

[dut.serial]
port = "/dev/ttyACM0"
```

```python
# tools/log_decode.py: "~I conn.state 3" becomes an event
def decode(line: bytes) -> dict | None:
    if not line.startswith(b"~I "):
        return None
    name, *values = line[3:].decode().split()
    return {"event": name, "values": [int(v) for v in values]}
```

A decoder that can't be loaded is a harness error when the DUT is built. One
that raises an error for a line, such as for `~I conn.state 3x`, doesn't stop
the log: the line counts as one that isn't an event, and its record says what
the error was. An event's record keeps the line it was decoded from.

While the DUT is in use, every record names it as `dut_id`: the file's
`id`, such as the device's serial number, or else its `name`. A suite that
starts its device itself names it with `journal.set_dut("SN-0001")`.

Each run stores the `[dut]` table, so a log from the wrong port or at the wrong
speed can be explained later. **Put a password in `[dut.env]`,** never in a
command or in pytest's arguments: of `env`, only the names are stored. Name it
with `run_journal.add_secret(...)` as well, so that it is removed if the device
or a tool prints it.

Each action is recorded with its command, duration and output, and flashing
also with the image's SHA-256 and size. A tool that
fails, or that runs longer than `timeout` (120 s by default), is a harness
error: the bench failed, so the test proves nothing.

## 7. When a test fails

The failure message names what was expected, the time limit, and the latest
records. If something came close, such as the right event with another value,
the message shows it and what differs. Each run is in `harness.db`, so you can
look again without running the test again:

```sh
podman run --rm -v "$PWD:/work:Z" my-device-tests python -m tiny_test_harness
podman run --rm -v "$PWD:/work:Z" my-device-tests \
    python -m tiny_test_harness.reports.sequence harness.db answers_a_ping -o ping.html
```

The second command draws the test as a sequence diagram (open `ping.html`
in a browser). `docs/sequence-diagrams.md` explains how to read it.

**If a time limit is tight,** note that a record's time is when the harness saw
the data, a little after the device sent it: usually less than 2 ms, but about
10 ms for files. `docs/architecture.md`, section 3, has a table for each channel.

**When the evidence doesn't settle it**, a test can say so instead of passing
or failing:

```python
from tiny_test_harness import Inconclusive

raise Inconclusive("the broker restarted during the measurement")
```

The test doesn't pass, and the run's exit status is that of a failure, but
pytest shows it as `INCONCLUSIVE`, with its own section and count, and the
journal stores that outcome. If the same test also fails, or the harness has
an error, that counts instead. JUnit XML has no such outcome: the test is a
failure there, or an error if it was found in setup or cleanup, with the
property `tth_outcome` = `inconclusive`.

## 8. Where next

| To test | Use | See |
|---|---|---|
| Lost or delayed connections, refusals, data use | `TcpProxy` between the device and its server | T3, T7, T32 in `tests/sensor_gateway/` |
| Single MQTT packets: lost acknowledgements, refusals, injected packets | `MqttProxy` in front of the broker | T23 to T29, T33, T34 |
| A hostile peer: packets mutated from a seed, bytes trickled or stalled | `MqttProxy.mutate()`, `pace()`, `stall()` | `tests/test_proxy_hostile.py` |
| Bad server certificates: untrusted, for the wrong host, expired, not yet valid | `trustme`, as below | T6 |
| HTTPS downloads, cut off and resumed, with client certificates | `HttpServer` with an `ssl_context` | T10 to T12, T35 |
| Large firmware downloads and diagnostics uploads, 100 MB or more, also to a slow device | `HttpServer` | `tests/test_large_transfers.py` |
| Enrollment with a CA that signs the device's requests | `tiny_test_harness.pki` | T13 to T16 |
| A device identity from the factory: an IEEE 802.1AR IDevID, also in a token as a factory leaves it | `tiny_test_harness.pki`, `SoftToken.provision_idevid()` | `docs/device-identity.md` |
| A device whose certificate is revoked | `CertificateAuthority.revocation_list()`, `Mosquitto(revocation_lists=...)` | `docs/device-identity.md` |
| Files the device reads and writes | `Directory` | T1, T10 |
| Keys in a PKCS#11 token | `tiny_test_harness.pkcs11` | T30, T31 |
| Payloads in CBOR, Protocol Buffers or another format | `Codec`, given to `publish()`, `decode()`, `respond()`, `write()` and `step()` | `docs/architecture.md`, section 5.1; `tests/test_codec.py` |
| Order and timing across channels, data budgets | `expect_sequence()`, `expect_data_at_most()` | the tour, `test_tour.py` |

`tests/sensor_gateway/conftest.py` sets up all of these for the sample
gateway. `docs/reference-app.md`, section 6, describes each scenario.

**Bad server certificates.** Give the broker or the `HttpServer` one of
these, and check that the device refuses it, and logs the right reason:

```python
now = datetime.now(UTC)
trustme.CA().issue_cert("localhost")                                # from a CA the device doesn't trust
ca.issue_cert("broker.example")                                     # for another host
ca.issue_cert("localhost", not_after=now - timedelta(days=1))       # expired
ca.issue_cert("localhost", not_before=now + timedelta(days=1))      # not yet valid
```

The test's own MQTT client must then accept the broker's bad certificate:
set `check_hostname = False` and `verify_mode = ssl.CERT_NONE` in its
`ssl_context`.
