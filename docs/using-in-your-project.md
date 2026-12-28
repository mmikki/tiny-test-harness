# Using it in your own project

This guide sets up the harness in another repository and writes a first
suite for your own application. It needs only
[Podman](https://podman.io/docs/installation). The harness's own tests run
the suites in section 4, and the contract in section 5, with every change.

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
    "tiny-test-harness @ git+https://github.com/mmikki/tiny-test-harness@v0.22.0" \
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
| A board's or QEMU's log from a serial port (`SerialLog`) | `pyserial` | |
| A board (section 6) | | the tools that flash, reset and power it, such as `probe-rs` and `uhubctl` |
| TCP faults, files, a process's logs | | |

**About `mosquitto-test`.** `Mosquitto` runs the executable
`mosquitto-test` by default. On Ubuntu hosts, AppArmor confines
`/usr/sbin/mosquitto`, also inside containers, to the packaged service's
paths. The broker then fails with "Unable to open config file", and the
harness's error adds a hint about AppArmor. The copy avoids the problem. Without AppArmor, you can
pass `executable="mosquitto"` instead.

## 3. The pytest plugin

The plugin gives each test a `journal` fixture, and records every run in
`harness.db`. pytest loads it by itself wherever the harness is installed,
so there is nothing to configure.

`harness.db` is in pytest's root directory, or where the environment variable
`TTH_JOURNAL` says. Each run is added to it, so it grows: delete the file when
you no longer need the runs. Keep it out of git, with `harness.db*` in
`.gitignore`. It holds what the device sent and logged, so treat it as you
would the device's logs.

## 4. A first suite

The example device below connects to its broker with mutual TLS, publishes
its status, and answers a `ping` command. Your own device takes its place.
The fixtures give each test a fresh broker, cloud client and device, and all
of them certificates from one test CA. Put each file where its first line says,
beside the `Containerfile`:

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
STATUS = "devices/dev-1/status"


def test_device_comes_online_and_answers_a_ping(device, cloud):
    device.start()
    device.wait_for_log("connected")
    status = cloud.wait_for_publish(STATUS)
    assert status.json() == {"state": "online"} and status.retain

    cloud.publish("devices/dev-1/commands", {"id": "c-1", "command": "ping"})
    assert cloud.wait_for_publish("devices/dev-1/replies").json() == {"id": "c-1", "result": "pong"}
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
import time

import paho.mqtt.client as mqtt


def log(event, **fields):
    print(json.dumps({"time": time.time(), "event": event, **fields}), file=sys.stderr, flush=True)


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

**If your device doesn't use TLS,** or has no certificate of its own: `Mosquitto`
always uses TLS and requires a client certificate. Put an `MqttProxy` in front
of it, with an `upstream_context` that has a certificate, and point the device
at the proxy. Without a `server_context`, the device's side is plain TCP.

### An HTTPS device, and a lost link

With an HTTP device, the pattern is the same: an `HttpServer` takes the broker's
place, and the test answers each request. The device below downloads an update
over HTTPS with its own certificate, and tries again if that fails. A `TcpProxy`
between the two lets a test break the link:

```python
# tests/test_updates.py
import ssl
import sys
from pathlib import Path

import pytest

from tiny_test_harness import DutProcess, HttpServer, TcpProxy, expect_data_at_most, expect_sequence, step

UPDATER = Path(__file__).parents[1] / "updater.py"


@pytest.fixture
def server(journal, ca):
    """The update server, played by the test. It requires a client certificate."""
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    context.verify_mode = ssl.CERT_REQUIRED
    ca.configure_trust(context)
    ca.issue_cert("localhost").configure_cert(context)
    with HttpServer(journal, name="updates", ssl_context=context) as server:
        yield server


@pytest.fixture
def link(journal, server):
    """The network between the device and the server."""
    with TcpProxy(journal, "127.0.0.1", server.port, name="link") as link:
        yield link


@pytest.fixture
def updater(journal, link, ca, tmp_path):
    ca.cert_pem.write_to_path(tmp_path / "ca.pem")
    ca.issue_cert("dev-1", common_name="dev-1").private_key_and_cert_chain_pem.write_to_path(tmp_path / "device.pem")
    command = [sys.executable, UPDATER, f"https://localhost:{link.port}/v1/update",
               tmp_path / "ca.pem", tmp_path / "device.pem"]
    with DutProcess(journal, command, name="updater") as process:
        yield process


def test_update_is_downloaded_with_the_devices_certificate(updater, server):
    updater.start()
    request = server.wait_for_http_request()
    assert (request.method, request.target) == ("GET", "/v1/update")
    assert request.peer_certificate["common_name"] == "dev-1"
    request.respond(200, body=b"new firmware")
    updater.wait_for_log("downloaded", size=12)
    updater.wait_for_exit(code=0)


def test_download_is_tried_again_after_a_lost_link(journal, updater, server, link):
    link.refuse_connections()
    updater.start()
    updater.wait_for_log("download_failed")
    link.accept_connections()
    server.wait_for_http_request().respond(503)  # the server isn't ready yet
    server.wait_for_http_request().respond(200, body=b"new firmware")
    updater.wait_for_exit(code=0)

    expect_sequence(journal, [
        step("no network", type="tcp.refused"),
        step("the device notices", type="log.event", event="download_failed", within=3),
        step("it tries again", type="http.request", target="/v1/update", within=3),
        step("the server refuses", type="http.response", status=503),
        step("it has the update", type="log.event", event="downloaded", within=3),
    ], name="retry")
    expect_data_at_most(journal, link, total=20_000)
```

- **Order and time** can be checked across all channels, as `expect_sequence()`
  does here. A step matches the records of one type, and any of their fields.
  `python -m tiny_test_harness` lists a run's records (section 7).
- **Data use** counts every byte on the link, with TLS and failed attempts.
- **Answer each request before waiting for the next one,** because the client is
  usually still waiting for the answer. The harness warns if you don't.
  `request.leave_unanswered()` says that the silence is intended, for example to
  test a client's time limit.
- **Plain HTTP** needs no `ssl_context`.

<details>
<summary><code>updater.py</code></summary>

```python
"""A small device: downloads its update over HTTPS, and tries again if that
fails. It logs one JSON object per line on stderr."""

import json
import ssl
import sys
import time
import urllib.request

url, ca, certificate = sys.argv[1:]


def log(event, **fields):
    print(json.dumps({"event": event, **fields}), file=sys.stderr, flush=True)


context = ssl.create_default_context(cafile=ca)
context.load_cert_chain(certificate)
while True:
    try:
        with urllib.request.urlopen(url, context=context, timeout=5) as response:
            log("downloaded", size=len(response.read()))
        break
    except OSError as error:
        log("download_failed", error=str(error))
        time.sleep(0.5)
```

</details>

### In CI

The same two commands run the tests in CI. Keep `harness.db` also when they
fail, as it shows what happened. With GitHub Actions:

```yaml
# .github/workflows/device-tests.yml
on: [push, pull_request]
jobs:
  device-tests:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - run: podman build -t my-device-tests -f Containerfile .
      - run: >-
          podman run --rm --init -v "$PWD:/work:Z"
          -e TTH_COMMIT="$GITHUB_SHA" -e TTH_BRANCH="${GITHUB_HEAD_REF:-$GITHUB_REF_NAME}"
          my-device-tests
      - uses: actions/upload-artifact@v7
        if: always()
        with:
          name: harness-db
          path: harness.db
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
time = "number"
reason = "string"
id = "string"
command = "command"        # a value list, below

[values]
command = ["ping", "reboot"]

[events.connected]
doc = "The device is connected to its broker."
fields = ["reason"]        # required; `optional` lists the others

[events.command_received]
doc = "A command starts."
fields = ["id", "command"]

[events.stopped]
doc = "The device has disconnected, and ends."
```

This is the contract of the device in section 4. Its fixture then becomes:

```python
    with DutProcess(journal, command, name="device", contract="log-events.toml") as process:
```

A relative path is read from the folder where pytest runs.

- **Types** are `string`, `integer`, `number`, `boolean`, `list` and
  `object`, or a list in `[values]`. An event's own `types` table overrides
  `[fields]`, and its `id` notes its number in a compact log.
- **Levels:** if an event has `level = "info"`, or a list of levels, the `level`
  that the device logs with it is checked too.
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
flash = ["probe-rs", "download", "--chip", "STM32C5A3ZGT6", "{firmware}"]
reset = ["probe-rs", "reset", "--chip", "STM32C5A3ZGT6"]
start = ["probe-rs", "reset", "--chip", "STM32C5A3ZGT6"]   # without it, start() runs power_on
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

`dut.start()` runs the board's `start` command, or else `power_on`, or else
`reset`. A board on the bench usually has its power on already, and then
`power_on` does nothing: give it a `start` command that resets it, as above.
After `power_off()`, or `stop()` without a `stop` command, `start()` runs
`power_on` all the same. The serial port is opened first if it is there, so the
first lines are recorded.

A board that a test leaves without power gets it back when the test ends. If its
debug probe loses its power too, let the `power_on` command wait until the probe
is back, as the next test may flash the board at once.

### Setting up a board

*These steps have been tried with a simulated board, but not yet with a real
one.*

A device that runs as a process finds the servers on `localhost`. A board needs
four things more:

1. **The tools and `pyserial` in the test container** (section 2).
2. **The container gets the serial port, the USB devices and the network:**

   ```sh
   podman run --rm --init --network=host -v /dev:/dev --group-add keep-groups \
       -v "$PWD:/work:Z" -e TTH_DUT=bench.toml my-device-tests
   ```

   - `--network=host` lets the servers listen on this computer's own addresses.
     If it has a firewall, open the ports for the board.
   - `-v /dev:/dev` rather than `--device=/dev/ttyACM0`: the serial port goes
     away while the board has no power, and a new one comes with it.
     `/dev/serial/by-id/...` names one board's port, also with several connected.
     What the board logs before its port is back is lost, so after `power_on()`
     wait for something that it logs later, or for what it sends.
   - Your user needs access to them outside the container first: usually the group
     `dialout` for the serial port, and a udev rule for the debug probe and the
     USB hub. `keep-groups` takes your groups along, and needs the `crun` runtime.
3. **The servers listen where the board can reach them,** with `host=`, which
   `Mosquitto`, `HttpServer`, `TcpProxy` and `MqttProxy` have. The default,
   127.0.0.1, is only for programs on this computer. Give the server's
   certificate the same address, or the name that the board looks up. Use a
   network of its own for the bench: whoever is on it can reach the servers.
4. **The board learns the server's address, the CA and its own certificate.**
   The test's CA is new in each run, so they are written each time: at an address
   in flash, as below, or over the console with `dut.log.write()`. If the firmware
   has its CA built in, keep one test CA instead, and load it with
   `trustme.CA.from_pem()`. A fixed `port` can be built in too. Flash wears out,
   often after 10,000 erases of a page, and settings written for every test can
   reach that in months: RAM that the start-up code doesn't clear is another
   place for them.

This test does all of it. The settings are in JSON here: write them as your
firmware reads them.

```python
# tests/test_board.py
import json
import ssl

import pytest

from tiny_test_harness.mqtt import Mosquitto, MqttClient

BENCH = "192.168.50.1"  # this computer's address on the board's network
FIRMWARE, SETTINGS = 0x08000000, 0x080F0000  # where they are in the board's flash


@pytest.fixture
def bench_broker(journal, ca, tmp_path):
    server = ca.issue_cert(BENCH)
    server.cert_chain_pems[0].write_to_path(tmp_path / "cert.pem")
    server.private_key_pem.write_to_path(tmp_path / "key.pem")
    ca.cert_pem.write_to_path(tmp_path / "ca.pem")
    with Mosquitto(journal, tmp_path / "broker", certfile=tmp_path / "cert.pem", keyfile=tmp_path / "key.pem",
                   cafile=tmp_path / "ca.pem", host=BENCH, port=8883) as broker:
        broker.start()
        yield broker


@pytest.fixture
def bench_cloud(journal, bench_broker, ca):
    context = ssl.create_default_context()
    ca.configure_trust(context)
    ca.issue_cert("cloud", common_name="cloud").configure_cert(context)
    with MqttClient(journal, BENCH, bench_broker.port, subscribe=["devices/#"], ssl_context=context) as client:
        yield client


@pytest.fixture
def board(bench_broker, dut, ca, tmp_path):
    """The device under test, with the firmware and this run's settings. It
    names the broker first, so that the device is closed before the broker."""
    identity = ca.issue_cert("dev-1", common_name="dev-1")
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({
        "id": "dev-1", "host": BENCH, "port": bench_broker.port,
        "ca": ca.cert_pem.bytes().decode(),
        "cert": identity.cert_chain_pems[0].bytes().decode(),
        "key": identity.private_key_pem.bytes().decode(),
    }))
    dut.flash("build/firmware.bin", address=FIRMWARE)
    dut.flash(settings, address=SETTINGS)
    return dut


@pytest.mark.needs("flash", "power")
def test_board_comes_back_after_power_loss(board, bench_cloud):
    status = "devices/dev-1/status"
    board.start()
    board.log.wait_for_log("connected", timeout=30)
    assert bench_cloud.wait_for_publish(status).json() == {"state": "online"}
    board.power_off()
    # The broker notices once the board has been silent for 1.5 times its keep-alive.
    assert bench_cloud.wait_for_publish(status, timeout=60).json() == {"state": "offline"}
    board.power_on()
    assert bench_cloud.wait_for_publish(status, timeout=30).json() == {"state": "online"}
```

A board has one flash command for both images, so it needs `{address}`, and the
firmware its address too. `dut.flash()` without an address is then an error:

```toml
flash = ["probe-rs", "download", "--chip", "STM32C5A3ZGT6", "--binary-format", "bin",
         "--base-address", "{address}", "{firmware}"]
```

### More about the file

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
