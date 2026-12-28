# tiny-test-harness

Test embedded applications from the outside. The harness talks to a device
over the device's own protocols, watches its logs and files, records
everything in one timeline, and checks the device's behaviour across all of
them. When a test fails, the recorded timeline shows what happened. When it
passes, the reports show what was tested.

**Status:** 0.22.0. The API may still change before 1.0
(semantic versioning, see `CHANGELOG.md`). Linux is the supported platform,
tested on x86-64 and arm64.
This is a hobby project, maintained on a best-effort basis.

## What it does

- **HTTP and HTTPS:** a server that the test controls step by step. The test
  answers each request, or cuts it short, or drops the connection.
- **MQTT:**
  - a Mosquitto broker and a client that records every message;
  - an MQTT-aware proxy that records every packet in both directions and
    lists protocol violations;
  - holding, dropping, replacing, answering or injecting single packets.
- **TLS:**
  - test certificate authorities, which can also revoke a certificate;
  - client certificate checks;
  - recording the versions, cipher suites and groups that a device offers
    and agrees.
- **Network faults:** a TCP proxy that refuses, holds or drops connections,
  and counts the bytes a device uses.
- **PKCS#11 tokens:** a SoftHSM2 token for the device's keys, or a token on
  a software TPM, and checks that a key was generated in the token and can
  never leave it.
- **Device processes:** start, stop and kill the device; check its
  structured log events, also against a log contract; detect crashes.
- **Boards and QEMU:** flash, reset and power a board with your bench's own
  tools, and read its log from a serial port. A configuration file chooses the
  board, so the same tests run on a simulated device.
- **Directories:** watch the files that a device reads and writes, and act
  as another application.
- **Checks:**
  - waits on any channel;
  - order and timing across channels;
  - data budgets;
  - an inconclusive result, when the evidence doesn't settle it.
- **Recording:** an SQLite journal of every message, connection, handshake
  and check. Secrets and private keys are removed before storing.
- **Reports:**
  - sequence diagrams of a test, in HTML or Mermaid;
  - experimental: time spent waiting, declared latencies, stability across
    runs, and coverage of the device's log events.

## Quick start

You need [Podman](https://podman.io/docs/installation). Everything else runs
in a container that the scripts build.

```sh
git clone https://github.com/mmikki/tiny-test-harness.git
cd tiny-test-harness
scripts/podman-test.sh          # build the test container and run every test
scripts/sequence-diagram.sh     # draw the sample gateway's tour as a sequence diagram
scripts/check.sh                # the same quality checks as CI, with a summary
```

Then open `.reports/tour.html` in a browser.
`docs/sequence-diagrams.md` explains how to read it.

New here? [docs/project-map.md](docs/project-map.md) shows the repository as
an annotated tree, and suggests an order for learning it.

## A first test

```python
import sys

from tiny_test_harness import DutProcess, HttpServer

# A tiny "device": it reports its status over HTTP, then logs that it did.
DEVICE = """
import json, sys, urllib.request
request = urllib.request.Request(sys.argv[1] + "/v1/status", data=b'{"state": "ready"}',
                                 headers={"Content-Type": "application/json"})
urllib.request.urlopen(request)
print(json.dumps({"event": "reported"}), file=sys.stderr, flush=True)
"""


def test_device_reports_its_status(journal):
    with HttpServer(journal, name="cloud") as cloud:
        url = f"http://127.0.0.1:{cloud.port}"
        with DutProcess(journal, [sys.executable, "-c", DEVICE, url], name="device") as device:
            device.start()
            request = cloud.wait_for_http_request()
            assert (request.method, request.target) == ("POST", "/v1/status")
            assert request.json() == {"state": "ready"}
            request.respond(204)
            device.wait_for_log("reported")
            device.wait_for_exit(code=0)
```

This test is in the suite as `tests/test_readme_example.py`:

```sh
scripts/podman-test.sh tests/test_readme_example.py
```

To test your own application, follow
[docs/using-in-your-project.md](docs/using-in-your-project.md).

The pytest plugin records every run in `harness.db`. To see the latest run's
tests and records:

```sh
podman run --rm -v "$PWD:/work:Z" localhost/tiny-test-harness-test:py3.13 python -m tiny_test_harness
```

## How it relates to other tools

Board tools such as labgrid and pytest-embedded flash a board, control its
power and read its serial console. Proxies such as mitmproxy, and HTTP stubs
such as WireMock, show or fake the traffic. This harness plays the network
peers of one device, lets the test decide each of their answers, and checks
the device's behaviour in one timeline with its logs and files. It
complements the board tools: it runs the usual flashing and power tools by
command, but doesn't manage a lab. It has been used with QEMU, but not yet with
a real board.
[docs/requirements.md](docs/requirements.md#6-evaluating-existing-tools),
section 6, compares it with each of these tools.

## Sample applications

Two sample applications show how the harness is used. Each has a test suite
and injectable bugs that the tests must catch.

- **`examples/sensor_gateway`:** an IoT gateway. It enrolls with a factory
  certificate, sends telemetry over MQTT with mutual TLS, runs commands,
  downloads bundles over HTTPS, and renews its certificate. Its keys can be
  kept in a PKCS#11 token. The specification is `docs/reference-app.md`, and
  the tests are `tests/sensor_gateway/`.
- **`examples/telemetry_uploader`:** a smaller application that uploads files
  over HTTPS.

## Used by

[lean-c-iot-client](https://github.com/mmikki/lean-c-iot-client), an MQTT
client in C for IoT devices, runs its system tests on the harness: its
reference application against Mosquitto, with the device's identity in a
SoftHSM2 token. It is a real project's suite, beside the sample
applications.

Two of its related projects use the harness too:
[lean-iot-gateway](https://github.com/mmikki/lean-iot-gateway), an MQTT server,
puts the MQTT proxy between itself and a real MQTT library, to have every
packet judged by someone else, and
[tls-handshake-lab](https://github.com/mmikki/tls-handshake-lab) draws its
sequence diagrams with it. The harness doesn't depend on any of them.

## Documentation

- [docs/project-map.md](docs/project-map.md): a map of the repository, and
  where to start.
- [docs/using-in-your-project.md](docs/using-in-your-project.md): set up
  the harness in your own repository, and write a first suite.
- [docs/api-reference.md](docs/api-reference.md): every public name, with its
  signature and description.
- [docs/sequence-diagrams.md](docs/sequence-diagrams.md): sequence diagrams,
  for architects and product people as well as testers.
- [docs/device-identity.md](docs/device-identity.md): certificates that a
  device gets at the factory, and how to test and revoke them.
- [docs/architecture.md](docs/architecture.md): how the harness is built, and
  why.
- [docs/requirements.md](docs/requirements.md): the requirements.
- [docs/reference-app.md](docs/reference-app.md): the sample gateway's
  specification, test scenarios and injected bugs.
- [docs/maintaining.md](docs/maintaining.md): versions, release gates,
  making a release, and the roadmap.
- [docs/history.md](docs/history.md): how the project got here.

## Licence

Apache License 2.0. Copyright 2026 Mikko-Ville Määttä. See `LICENSE` and
`NOTICE`.
