# Finding your way around

This page is a map of the repository and a suggested order for learning it.
Start with the path for your goal:

- **To write tests for your own device,** follow "Learning to use the harness".
- **To change the harness itself,** follow it too, then "Learning the code".

Everything runs in a container. You need only
[Podman](https://podman.io/docs/installation).

## How the pieces fit together

```
  your test (pytest)
      │  starts the device, acts as its servers, waits and checks
      ▼
  channels ──────────────► the device under test (DUT)
  HttpServer, Mosquitto,     a process on this machine, or real hardware
  MqttProxy, TcpProxy,       reached over the network and a serial port
  Directory, DutProcess,
  Board, SerialLog...
      │  record everything they see and do
      ▼
  journal (SQLite) ───────► reports: sequence diagrams, timing, stability...
      ▲
      │  every wait and check reads from here
  checks
```

A test never asks a channel "what happened?" directly. It waits for a record
in the journal, so every check rests on recorded evidence. When a test fails,
the journal shows what happened around the failure.

## The repository

```
tiny-test-harness/
├── README.md                what it does, the quick start, a first test
├── CONTRIBUTING.md          running the checks, coverage, pull requests
├── CHANGELOG.md             what changed in each version
│
├── src/tiny_test_harness/   THE HARNESS: the package you install
│   ├── __init__.py          the main API: start reading here
│   ├── journal.py           the journal: records, waits, failures
│   ├── channel.py           what every channel has in common
│   ├── checks.py            order and timing across channels (expect_sequence)
│   ├── selectors.py         small dictionaries that pick records
│   ├── pytest_plugin.py     the `journal` fixture: one journal per run
│   ├── __main__.py          `python -m tiny_test_harness`: show the last run
│   │
│   │   channels: one file each
│   ├── http_server.py       HttpServer: answer each request yourself
│   ├── mqtt.py              Mosquitto broker and MqttClient (client mode)
│   ├── mqtt_proxy.py        MqttProxy: see and change every MQTT packet (proxy mode)
│   ├── mqtt_codec.py        MQTT packet encoding, used by the proxy
│   ├── tcp_proxy.py         TcpProxy: refuse, hold or drop connections
│   ├── process.py           DutProcess: start, stop and kill the device
│   ├── device.py            Board and the [dut] configuration: flash, reset, power
│   ├── serial_log.py        SerialLog: the log of a board, or QEMU, from a serial port
│   ├── logs.py              log lines as events: what DutProcess and SerialLog share
│   ├── contract.py          LogContract: which events a device logs, and their fields
│   ├── check_log.py         the command that checks a saved log against a contract
│   ├── files.py             Directory: watch and change the device's files
│   ├── pki.py               CertificateAuthority: certificates for tests, IDevIDs, revocation
│   ├── pkcs11.py            SoftToken: keys in a PKCS#11 token
│   ├── tpm.py               TpmToken: the same, on a software TPM
│   ├── tls_hello.py         what a device offers in its TLS handshake
│   ├── traffic.py           bytes sent and received (data budgets)
│   │
│   └── reports/             pages and diagrams from journals; all but sequence.py EXPERIMENTAL
│       ├── sequence.py      one test as a sequence diagram
│       ├── timing.py        where test time goes
│       ├── performance.py   declared latencies, and data use
│       ├── stability.py     flaky tests, and which test catches which bug
│       └── coverage.py      which log events and behaviour the tests saw
│
├── examples/                SAMPLE DEVICES that show the harness in use
│   ├── sensor_gateway/      an IoT gateway: MQTT, HTTPS, enrollment, renewal,
│   │                        keys in a token. Its specification is
│   │                        docs/reference-app.md
│   └── telemetry_uploader/  a small app that uploads files over HTTP(S)
│
├── tests/
│   ├── test_readme_example.py   the README's first test
│   ├── test_telemetry_uploader.py   the small sample's tests: a good first read
│   ├── test_documents.py    the documents' links and names, and the guide's suites
│   ├── sensor_gateway/      the gateway's tests: one per scenario, T1 to T35
│   │   ├── conftest.py      fixtures: broker, proxies, servers, the gateway
│   │   ├── helpers.py       readings, commands and waits shared by the tests
│   │   ├── test_tour.py     normal operation, from first start to stop
│   │   ├── test_*.py        scenarios grouped by area (telemetry, mqtt, ...)
│   │   ├── bugs.toml        the injected bugs, and which tests catch each one
│   │   └── latencies.toml   latencies for the performance report
│   ├── comparison/          two gateway tests written without the harness,
│   │                        to compare with
│   └── test_*.py            the harness's own tests, by module.
│                            *_edges.py files cover error paths
│
├── docs/
│   ├── project-map.md       this page
│   ├── using-in-your-project.md   the harness in your own repository
│   ├── api-reference.md     every public name; written by scripts/api_reference.py
│   ├── sequence-diagrams.md how to draw and read a sequence diagram
│   ├── device-identity.md   IEEE 802.1AR IDevIDs, and how to test a device with one
│   ├── reference-app.md     the sample gateway: specification, scenarios, bugs
│   ├── architecture.md      how the harness is built, and why
│   ├── requirements.md      what the harness must do, and how far it is
│   ├── maintaining.md       versions, release gates, releases, roadmap
│   ├── history.md           how the project got here
│   └── history/             working documents, from concept to 0.1.0
│
├── scripts/
│   ├── podman-test.sh       run tests in the container: any pytest arguments
│   ├── sequence-diagram.sh  run one gateway test and draw it
│   ├── check.sh             the quality checks, as in CI (see CONTRIBUTING)
│   ├── api_reference.py     writes docs/api-reference.md from the source
│   ├── bug_matrix.py        run the gateway tests once per injected bug
│   ├── scan-secrets.sh      no key, token or password in the files or the history
│   ├── audit-dependencies.sh     no known vulnerability in the Python packages
│   ├── performance.py       what the harness records without loss, and its delays
│   ├── performance-compare.sh    the same without and with a change, in turn
│   ├── performance_compare.py    judges those runs; used by performance-compare.sh
│   ├── performance-reserved.sh   the comparison on processor cores of its own (sudo)
│   └── coverage.sh, check_coverage.py, check-package.sh   used by check.sh
│
├── Containerfile            the test container: Python, Mosquitto, SoftHSM2, a software TPM
├── pyproject.toml           the package, and the ruff, mypy and pytest settings
├── .gitleaks.toml           what the secrets scan leaves out, and why
├── CLAUDE.md                the rules for the AI agent's sessions
└── .github/
    ├── workflows/           CI on pull requests and on main, the nightly
    │                        bug matrix, stability runs and dependency
    │                        check, the evidence pack on each pull request,
    │                        and the hourly settings watcher
    ├── evidence.toml        the areas the evidence pack sorts a change into
    ├── settings-expected.json   what the settings and rules on GitHub should be
    └── dependabot.yml       monthly updates of the workflows' actions
```

The evidence pack and the watcher are dev-process's tools
([mmikki/dev-process](https://github.com/mmikki/dev-process)), shared
with lean-c-iot-client; `docs/maintaining.md`, section 3, says how they
are used here.

These are written by runs, and are not in Git:

| Path | What it holds |
|---|---|
| `harness.db` | The journal of the last test run. Show it with `python -m tiny_test_harness`. |
| `.reports/` | Sequence diagrams from `scripts/sequence-diagram.sh`. |
| `.check/` | Each step's output from `scripts/check.sh`. |
| `.bug-matrix/` | Each run's journal from the bug matrix. |

## Learning to use the harness

Allow about an hour and a half for these steps.

1. **Run everything once** (10 minutes). Follow the README's quick start. The
   first container build takes the longest.

2. **Read the first test** (10 minutes). Read the README's "A first test" and
   run it. Then read `tests/test_telemetry_uploader.py`: a small device, and
   short tests of retries, TLS and a server that never answers.

3. **See a whole device at work** (15 minutes). Open `.reports/tour.html`
   next to `tests/sensor_gateway/test_tour.py`. Each heading in the diagram
   is a section of the test. `docs/sequence-diagrams.md` explains how to
   read it.

4. **Read the scenarios as a specification** (20 minutes). Skim sections 1
   to 3 of `docs/reference-app.md`, then the scenario table in section 6.
   Then read a few tests, each of which shows a different tool:

   | Test | File | Shows |
   |---|---|---|
   | T1 | `test_telemetry.py` | Files and MQTT together. Holding back acknowledgements with TcpProxy. |
   | T11 | `test_commands.py` | An HTTPS server that the test answers step by step: `429`, a cut connection, a resumed download. |
   | T26 | `test_mqtt.py` | Dropping one MQTT packet with MqttProxy, and measuring the time limit. |
   | T32 | `test_time_limits.py` | A network that goes silent, and the timeouts that must notice it. |
   | T21 | `test_connection.py` | Checking the TLS versions, cipher suites and groups a device offers. |
   | T30 | `test_pkcs11.py` | Checking that a key was generated in a token and can never leave it. |
   | Tour | `test_tour.py` | Order and timing across channels with `expect_sequence`, and a data budget. |

5. **Break the gateway and watch a test catch it** (10 minutes). Each injected
   bug in `tests/sensor_gateway/bugs.toml` names the tests that catch it.
   Switch one on and draw the failing test:

   ```sh
   GATEWAY_BUGS=no-puback-timeout scripts/sequence-diagram.sh t34
   ```

   The test fails. The end of `.reports/t34.html` shows the story: the batch
   is published, the test drops its PUBACK, and then nothing happens for 4 s,
   until the check that waited for a reconnect fails. Without the bug, the
   gateway reconnects after 2 s. Every test can be drawn this way, which is
   often the quickest way to see why a test fails.

6. **Write a test for your own device.** Follow
   `docs/using-in-your-project.md`: a test container, the plugin, fixtures
   for a CA, a broker and your device, and a first suite.

## Learning the code

1. **The ideas** (30 minutes). Read section 1 of `docs/architecture.md`, then
   skim the requirement IDs in `docs/requirements.md` as you need them. The
   code and tests mention them, for example `CH-7` or `REC-9`.
2. **The core.** Read `journal.py`, then `channel.py`. Every channel is
   built on these two.
3. **One simple channel.** Read `files.py` and its tests in
   `tests/test_channels.py`. The other channels follow the same pattern:
   record what happens, and offer waits that return records.
4. **The part you will change,** with its tests: `tests/test_<module>.py`,
   and `tests/test_<area>_edges.py` for its error paths.
5. **The checks.** `CONTRIBUTING.md` explains `scripts/check.sh quick`
   (about a minute) and the coverage rules.
