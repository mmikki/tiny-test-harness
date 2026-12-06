# Productization plan

> **Archived** at the 0.1.0 release. This plan led the project to its first
> release, and is kept as it was then. What is still in force (versions,
> coverage, release gates and the roadmap) is in
> [maintaining.md](../maintaining.md).

Status: decisions recorded 2026-12-05. The requirements review (D-4) finished on 2026-12-06.

The proof of concept has been evaluated with two sample applications. The
reviewers consider it close to being useful as a verification tool for a real
embedded project. This document lists what must be true before the first
release to `main`, and what follows after it.

Each measurement in this document is dated where it is given.

## Decisions

The project owner decided these on 2026-12-05. Each is explained in its
section.

| # | Decision | Outcome | Section |
|---|---|---|---|
| D-1 | Versioning, and what counts as the public API | **Decided:** SemVer 2.0.0. The API covers the Python API, the journal schema and record vocabulary, and the pytest plugin. Releases start at 0.1.0. | 1 |
| D-2 | Coverage target and gate | **Met:** 90% line and branch coverage for every module, from the harness's own tests. 98.5% on 2026-12-06 (`scripts/coverage.sh`). The gate runs in CI. | 2 |
| D-3 | Release gates | **Decided:** the checklist in section 3, run in CI | 3 |
| D-4 | Which proposed requirements to accept, change or drop | **Decided (2026-12-06):** the owner accepted every requirement. The MQTT requirements now describe proxy mode, and the new capabilities have requirements of their own. | 4 |
| D-5 | Licence | **Decided:** Apache-2.0 | 5 |
| D-6 | Copyright holder | **Decided:** the owner, as an individual, under their full name | 5 |
| D-7 | Product name | **Decided:** keep `tiny-test-harness`. The project is still small and focused. | 5 |
| D-8 | Public git history | **Decided:** `main` starts from one reviewed commit. The proof-of-concept history is kept under an archive tag, and summarised in `docs/history.md`. | 5 |
| D-9 | Scope of 1.0 | **Decided:** 1.0 waits until a hardware reference device is chosen and the harness is validated on it. The hardware work (serial logs, the DUT adapter) waits for that device. Until then, releases are 0.x.y. | 6 |
| D-10 | The owner's open questions | **Answered** in section 6. The only open point is the choice of the hardware reference device. | 6 |

## 1. Versioning

**Use Semantic Versioning 2.0.0** (`MAJOR.MINOR.PATCH`). The version in
`pyproject.toml` is the single source. The pytest plugin already records it
in every run's metadata as `harness_version`. Each release is a git tag
`vX.Y.Z`, with an entry in `CHANGELOG.md` in the "Keep a Changelog" format.

### What the public API is

SemVer only means something once it's clear what is covered.

| Covered | Examples | Notes |
|---|---|---|
| Python API | Names exported from `tiny_test_harness`, and the documented modules `mqtt`, `mqtt_proxy`, `mqtt_codec`, `pkcs11`, `pki`, `checks`, `selectors`, `traffic` and `tls_hello` | Names starting with `_` are private. |
| Journal schema and record vocabulary | Schema version (3 today), record types such as `mqtt.packet`, and their attribute names | Other tools and reports query these. Adding types or attributes is a minor change. Renaming or removing them is a breaking change. Upgrades migrate existing databases (REC-12). |
| pytest plugin | Fixture names, command-line options, and the environment variables `TTH_JOURNAL` and `TTH_LABEL` | |
| Command-line tools | `python -m tiny_test_harness`, and the report commands' arguments | The reports are marked **experimental** until 1.0. Their arguments may still change in a minor release. |

**Not covered:**
- the HTML layout of the reports;
- the sample applications in `examples/`, which version themselves (the gateway is at 1.0.0);
- the test suite's fixtures;
- the contents of the test container.

### Before and after 1.0

- **0.x:** a minor release may break the API, but every break is listed
  under "Breaking" in the changelog. Patch releases only fix bugs.
- **1.0:** made when the public API above is frozen and documented, and the
  scope in section 6 is met.
- **After 1.0:** breaking changes only in a major release. A deprecated name
  keeps working, with a `DeprecationWarning`, until the next major release.

### Release steps

1. **Version:** update the version in `pyproject.toml`, and move the
   changelog's "Unreleased" entries under the new version.
2. **Gates:** all release gates in section 3 pass in CI.
3. **Tag:** merge to `main`, tag `vX.Y.Z`, and create a GitHub release from
   the changelog entry.
4. **Publish:** not for 0.1.0. Distribution, PyPI included, is decided in
   0.3.0 (section 6 and the milestones).

## 2. Unit test coverage

### Result (2026-12-05)

The target is met: every module is at 90% or more, so no exceptions are
needed.

| | Before | After |
|---|---|---|
| Harness tests | 78 | 169 |
| Line and branch coverage | 75% (76.1% with subprocesses measured) | **97.4%** |
| Lowest module | 0% (`mqtt.py`, `__main__.py`) | 93.5% (`mqtt.py`, `mqtt_proxy.py`) |
| Modules below 90% | 20 | 0 |

**What counts.** Only the harness's own tests count. The sample
applications' suites are integration evidence (section 3), so they are left
out: `tests/sensor_gateway`, `tests/comparison` and
`tests/test_telemetry_uploader.py`. Coverage also follows subprocesses, so
the PKCS#11 helper and the plugin's `pytester` runs count.

**How to run it.** `scripts/coverage.sh` runs the harness tests with
coverage in the test container. `scripts/check_coverage.py` then fails if the
total or any module is below 90%. A module that can't reach the target for a
reason in its design goes into the checker's `EXCEPTIONS` list, with that
reason and its own floor. The list is empty. The configuration is in
`pyproject.toml` (`[tool.coverage.*]`).

**What the new tests cover**, by area:
- **`mqtt.py`:** a TLS broker with client certificates, messages between
  clients, a broker restart with reconnects, a failed start, failed
  connections, a broker that never answers, publishing while it's down, and
  callback failures.
- **Channels:** wrong arguments, races made certain (a file deleted before
  the harness reads it), and processes that ignore SIGTERM.
- **Background failures:** every background thread that records something
  has a test in which storing fails. The run must then fail (REC-7).
- **The HTTP server:** request details, cut and dropped responses,
  `100 Continue`, keep-alive, oversized and reset requests, platforms without
  `TCP_INFO`, and running without `cryptography`.
- **The MQTT codec:** every violation it reports. Property tests with
  Hypothesis: decoding arbitrary bytes, in any split, never crashes, and
  generated PUBLISH packets round-trip in both versions.
- **The MQTT proxy:** rules, timeouts, injection errors, connections dropped
  while a packet is held, unreadable streams passed through, and failures on
  either side.
- **The TLS hello parser:** wrong, oversized, truncated and minimal hellos,
  ALPN, and peeking at a hello that arrives in parts.
- **PKCS#11:** missing software, failed token creation, a failing helper,
  and objects that aren't EC keys.
- **The reports:** a gallery journal with every record type the sequence
  diagram draws, a set of runs for the multi-run reports, and every report's
  command line.

**What the work found:**
- **A bug in the MQTT proxy.** If the test had already taken a held packet
  from its rule when the connection was dropped, the packet wasn't marked
  dropped. The test could then still "forward" it. Held packets now belong
  to their connection.
- **Unreachable code.** A branch in the MQTT encoder could never run,
  because `encode()` rejects unknown packet types first. It was removed.
- **Two test isolation mistakes,** found by repeated runs. A test that
  searched the whole run's journal could match another test's records, and
  a test relied on broker state that a restart doesn't guarantee. Tests now
  search from their own start.

The new tests passed six repeated runs, and the full suite (218 tests)
passed twice.

### Second pass (2026-12-06): 98.5%

Every uncovered line and branch was looked at, and sorted three ways.

**1. Behaviour without a unit test: now tested.** These were real gaps,
mostly covered only by the sample gateway's suite:
- the MQTT proxy connecting to a TLS broker with the device's own
  identity (MQTT-11), with a 1 MiB message through both TLS links;
- a harness client that the broker refuses, and a message the broker never
  acknowledges;
- TLS handshake failures, from a client that distrusts the server and from
  plain HTTP on a TLS port;
- a ClientHello split across TLS records, and a hello that never completes;
- a file the test rewrites, replaced or changed in place, which a DUT
  holding the file open can tell apart;
- `expect_sequence()` without pytest, the journal's `section()`, and its
  errors for misuse;
- how the sequence report labels MQTT packets.

**2. Dead code: removed, not tested.** Two exception handlers that could
never run (`MqttClient.publish()` and the sequence report's JSON preview), a
branch for bytes in JSON attributes, a redundant sleep, and a guard for a
broker that was never started.

**3. Left uncovered on purpose.** What remains (46 lines and 30 branches)
is almost all one of two kinds:
- **Races at close time,** such as a socket closed or a request arriving
  while a server shuts down, and TLS write back-pressure in the MQTT proxy.
- **Operating system failures,** such as a file deleted during a scan or a
  broker that ignores SIGTERM.

A test for these would have to patch internals to force the timing, which
tests the patch more than the code. Earlier passes did that where the
behaviour mattered (REC-7: every background failure fails the run).

**What it found.** A harness client that the broker refused failed with
"did not subscribe within 10 s". It now says that the broker refused the
connection, and why.

| | First pass | Second pass |
|---|---|---|
| Line and branch coverage | 97.4% | **98.5%** |
| Lowest module | 93.5% | 94.7% (`mqtt_proxy.py`) |
| Modules at 100% | 12 | 14 |
| Uncovered lines and branches | 77 and 59 | 46 and 30 |

**The gate stays at 90% (D-2).** A higher gate would hold today, but it
would push the next race or OS failure towards a test that patches
internals. The line is held by practice instead: the contributing guide asks
for new code near 100%, and says how to get there without the numbers game.

## 3. Quality actions for each release

The release gates. A release needs every gate that is in CI, nightly or by
hand to be green. The gates still to be built (performance, `pip-audit`
and the secrets scan, and arm64) are planned in the milestones.

**Where they run:**
- **CI** (`.github/workflows/ci.yml`) runs most of them on every pull request
  and every push to `main`.
- **The nightly workflow** (`nightly.yml`) runs the slow ones.
- **Locally,** `scripts/check.sh` runs any or all of them, under the same
  step names, in the same test container. `scripts/check.sh release` runs
  every gate.

| Gate | What | State |
|---|---|---|
| Lint and format | ruff check and ruff format (`[tool.ruff]` in `pyproject.toml`) | **In CI.** The code was formatted once, and the findings were fixed. Two exemptions, each with its reason in the configuration: the gateway's imports after its OpenSSL setup, and long HTML lines in the reports. |
| Types | mypy on `src/` (`[tool.mypy]`) | **In CI.** 73 errors fixed. Two were wrong annotations, `title_of()` and `table()`. One targeted ignore remains, for paho-mqtt's stubs. |
| Unit tests and coverage | Section 2: 90% for every module | **In CI**, on Python 3.11, 3.12 and 3.13: `scripts/coverage.sh` |
| Sample application suites | The sensor gateway, with key files and with keys in a PKCS#11 token; the comparison tests; the telemetry uploader | **In CI**, both key storage modes: `scripts/podman-test.sh` |
| Python versions | 3.11, 3.12 and 3.13, as `requires-python` promises | **In CI.** All pass. The Containerfile takes `--build-arg PYTHON=`, and the scripts take `PYTHON=`. |
| Package | Build the sdist and wheel, install the wheel into a clean environment, and run a test that uses the plugin | **In CI:** `scripts/check-package.sh` |
| Bug matrix | Every injected bug (22 today) is caught by the tests declared to catch it, no undeclared test fails, and no clean run fails | **Nightly in CI**, and locally with `scripts/check.sh bugs`. The expectations are machine-readable, in `tests/sensor_gateway/bugs.toml`. `tests/test_bug_catalogue.py` keeps the catalogue in step with the gateway, the tests and the specification's table. |
| Stability | The whole suite five times, in parallel, with no failure | **Nightly in CI**, and locally with `scripts/check.sh stability` |
| Platforms | Linux x86-64 and arm64 | Only x86-64 is tested. An arm64 runner can be added later. |
| Documentation | Follow the README's quick start in a clean container (QUA-5: a first test within 15 minutes), and check the reports from a run | By hand, before a release. The README's example is a test (`tests/test_readme_example.py`). |
| Performance | QUA-1 and QUA-2: 500 messages of 1 KiB per second for 10 minutes, with no loss, and at most 10 ms added at p99 | Never measured. Planned for 0.3.0. |
| Security | `pip-audit` on the dependencies, a secrets scan, and the REC-9 tests | REC-9 tests are in CI. pip-audit and the secrets scan are to be added. |
| Release notes | A changelog entry, and the breaking changes listed | `CHANGELOG.md` exists |

**What the CI work found.** `zip(..., strict=True)` showed that T7 measured
only 9 of the 10 retry delays it claimed to check. Its wait for "the attempt
after the last failure" returned the first attempt instead, and `zip()`
silently dropped the unmatched delay. T7 now waits for all 11 attempts and
checks every delay.

**Settings on GitHub**, for the owner, when `main` exists:
- **Branch protection:** require these checks, and disallow force pushes.
- **Security:** enable private vulnerability reporting, Dependabot alerts,
  and secret scanning with push protection.

## 4. Requirements review

**Done (2026-12-06).** The owner accepted every requirement. Since then,
`docs/requirements.md` has:
- **Status and Evidence columns.** For 0.1.0: 50 requirements done, 21
  partial, 15 planned and 3 quality requirements unmeasured.
- **The MQTT section rewritten for proxy mode.** MQTT-3 and MQTT-6 now
  describe the proxy, which meets them, and MQTT-9 to MQTT-12 are new: the
  permissive codec, invalid packets, TLS at the proxy, and a scripted
  server for later.
- **New requirements for the other new capabilities:** TLS-7 (ClientHello
  and ServerHello), TLS-8 (PKCS#11 tokens), EXP-10 (sequences), EXP-11
  (data budgets) and RUN-7 (reports). Run metadata was already REC-4.
- **The outdated answers fixed:** Q-3, Q-5, Q-10 and section 4.5.

Splitting the combined requirements, item 6 below, is left for later, so
that IDs don't change during the first release.

The findings of the review, as written before it:

`docs/requirements.md` has about 90 requirements in ten groups, with
priorities, origins and permanent IDs. That's a good base. It isn't ready to
serve as a product's requirements yet:

1. **Most requirements haven't been reviewed.** The document is still a
   "draft for review", and 54 requirements have origin **P**: proposed while
   drafting, never decided. **Action:** a review session that accepts,
   changes or drops each one (D-4).
2. **Nothing shows what's implemented.** **Action:** add two columns,
   *Status* (done, partial, planned or dropped) and *Evidence* (tests or
   documents), so a release can show which requirements it meets. Most
   decided requirements already have tests. They just aren't linked.
3. **Some "must" requirements that matter most for real embedded devices
   aren't implemented:**
   - **LOG-1:** logs from a serial port. Only the output of a local process
     is supported.
   - **DEV-4 and DEV-5:** running the same test on hardware or a simulated
     DUT, and resetting through a replaceable adapter. `DutProcess` only
     runs a local process.
   - **LOG-4 and LOG-5:** a machine-readable, versioned log contract, with
     events checked against it. Today, every stderr line only has to be
     valid JSON. The gateway's contract is a Markdown table.
   - **RUN-4, EXP-5 and LOG-7:** inconclusive results. The harness has no
     such outcome yet.
4. **Some answers are out of date.**
   - **Q-3 and Q-10** say that MQTT server mode is out of scope. The MQTT
     proxy now records every packet and lets tests control them, so MQTT-3
     and part of MQTT-6 are met.
   - **Q-5** says MQTT 5.0 isn't needed. The sample gateway uses it, and
     the codec supports it.
   - **Section 4.5** says that TLS with the broker is visible only through
     its log. The proxies now record the handshakes.
5. **New capabilities have no requirements.** Each needs one, or should be
   recorded as an extension:
   - PKCS#11 tokens: setup and inspection;
   - data budgets;
   - order and timing checks (part of EXP-5 and EXP-9);
   - TLS ClientHello and ServerHello recording;
   - run metadata;
   - the reports.
6. **Clarity.**
   - **Combined requirements:** a few requirements combine several,
     REC-1 for example. They are harder to test and to report on.
   - **Unmeasured numbers:** the figures in section 5 (QUA-1, QUA-2) are
     starting points that have never been measured.

   **Action:** split the combined requirements during the review, and
   measure the quality requirements (section 3).

## 5. Making it public on GitHub

### Licence (D-5)

**The recommendation is Apache-2.0.** Two reasons:
- **It grants patent rights explicitly,** which matters to companies that
  adopt a test tool.
- **It's compatible with every dependency.**

MIT is the simpler alternative, but without a patent grant. The licence is
declared in `pyproject.toml` as `license = "Apache-2.0"`, with a `LICENSE`
file. setuptools 77 or later, which the project already requires, supports
this form.

Dependency licences, checked in the test container:

| Package | Used for | Licence |
|---|---|---|
| h11 | Harness, runtime | MIT |
| paho-mqtt | MQTT client, optional | EPL-2.0 OR BSD-3-Clause |
| cryptography | Certificates, optional | Apache-2.0 OR BSD-3-Clause |
| trustme, pytest, python-pkcs11 | Tests | MIT, or MIT OR Apache-2.0 |
| mqtt5 | Tests only | BSD |
| Mosquitto, SoftHSM2, pkcs11-provider, OpenSC | Installed from Debian in the test container | EPL-2.0/EDL-1.0, BSD-2-Clause, Apache-2.0, LGPL-2.1 |

The container's packages aren't redistributed by the repository. If a test
image is published, for example to GHCR, it must include their licence
notices.

### Ownership (D-6)

**Decided:** the copyright holder is the owner, as an individual, under
their full name in `LICENSE` and the copyright notice. That means:
- **No CLA:** contributions are signed off under the Developer Certificate of
  Origin (DCO), with a `Signed-off-by` line in each commit.
- **Honest framing:** this is a hobby project. `SECURITY.md` and
  `CONTRIBUTING.md` say so: maintenance is best effort, there's no release
  schedule, and response times aren't promised.

### Repository contents

| Needed | State |
|---|---|
| `README.md`: purpose, a quick start against the sample gateway, and links | Done |
| `LICENSE` and `NOTICE` | Done |
| `CHANGELOG.md` | Done |
| `CONTRIBUTING.md`: how to run the tests in the container, style, DCO sign-off, and a policy for AI-assisted contributions | Done |
| `SECURITY.md`: how to report vulnerabilities privately. The harness runs TLS interceptors and creates CAs, so it must also say that it's for test environments only. | Done |
| `CODE_OF_CONDUCT.md`, issue and pull request templates, `CODEOWNERS` | **Left out for now** (owner, 2026-12-05). A code of conduct needs a private contact for reports. Reconsider if the project gains contributors. |
| A user guide and an API reference, separate from the design documents | Partly. `docs/project-map.md` is a map and a learning path, and `docs/sequence-diagrams.md` a guide to the diagrams. A user guide and an API reference are planned for 1.0. |

**Already checked:**
- **Commit identity:** every commit uses the GitHub noreply address.
- **Personal data:** no personal data is in the tracked files.
- **Journals and generated reports** are ignored by git.

### GitHub settings

- **Default branch:** `main`, which doesn't exist yet. Protect it with a
  ruleset: require the CI checks, and block force pushes and deletion. No
  required review: with one maintainer, it would block every merge, because
  GitHub doesn't let authors approve their own pull requests. Add it if the
  project gains maintainers.
- **Security:** Dependabot alerts and security updates, secret scanning
  with push protection, and private vulnerability reporting. The last two
  need the repository to be public. `.github/dependabot.yml` keeps the
  workflows' actions up to date.
- **Releases:** GitHub releases from tags. PyPI trusted publishing waits
  until distribution is decided (section 6).
- **Description:** the repository's description and topics.

### Name and history (D-7, D-8)

**The name is decided:** `tiny-test-harness` stays. It's free on PyPI, and
the project is still small and focused.

**The history is decided:** `main` starts from one reviewed commit. Nothing
is lost.
1. **Archive:** the final state of the development branch is tagged as
   `poc-archive` and pushed. The tag keeps every proof-of-concept commit,
   and it's safe to publish: every commit uses the noreply address, and no
   personal data is tracked. After the release, the feature branches are
   deleted.
2. **The first commit:** `main` starts from one commit with the 0.1.0
   content, credited the same way as today's commits.
3. **A readable summary:** `docs/history.md` covers the brief and the
   assumption the project tested, the stages and what each proved, the
   decisions that shaped the design, the findings from the sample apps, and
   the reviewers' feedback rounds.
4. **The working documents:** `poc.md`, `evaluation.md` and
   `analytics-evaluation.md` are in `docs/history/`. Their content is
   unchanged: only their links were updated, and a note at the top says
   they are archived. They are records of how the product came about, not
   user documentation. This plan follows them at the release, once 0.1.0 is
   done. Before it moves, its live parts move out: the coverage rules of
   section 2 and the release gates of section 3 are referred to from
   `CONTRIBUTING.md`, `scripts/coverage.sh`, `scripts/check_coverage.py` and
   the CI workflows.

## 6. Other open questions

**Product scope**
- **Hardware DUTs (D-9).** The reviewers' "real embedded application" needs
  two things that are missing: serial logs (LOG-1) and a DUT adapter for
  reset, power and flashing (DEV-4 to DEV-6). That's the largest gap
  between today and 1.0.
- **Ready-made fixtures, or examples?** Each project now writes its own
  `conftest.py`, like the gateway's 387 lines. The question is whether the
  plugin should provide standard fixtures, such as a broker, an MQTT proxy,
  a token and HTTP servers, so that a real project needs less code.
- **Real hardware validation before 1.0:** run against at least one real
  device, and against a TPM through swtpm and tpm2-pkcs11.

**Distribution**
- **PyPI:** a package with extras, for example `mqtt`, `pkcs11` and
  `reports`. The core needs only h11.
- **A test container:** publish one with Mosquitto, SoftHSM2 and
  pkcs11-provider, so projects don't have to assemble them.
- **Platforms:** Linux only (RUN-5)? Some features depend on it, such as
  `TCP_INFO` byte counts and the SoftHSM2 paths.

**Operation**
- **Shared databases:** do teams need PostgreSQL to share results (REC-6),
  or is SQLite per run enough for the first release?
- **Retention:** how long journals are kept (REC-13). Today, 43 runs take
  about 100 MB.
- **Maintenance:** who maintains the project, how often it's released, and
  what support users can expect.

### Answers (D-9, D-10)

The owner's answers, 2026-12-05:

- **Hardware:** the hardware work comes later, once a target device is
  chosen and the project is ready for it. That covers serial logs (LOG-1),
  the DUT adapter (DEV-4 to DEV-6) and validation on a real device.
  Development continues with 0.x.y releases until then. The only open point
  is the choice of that reference device.
- **Standard fixtures:** yes, the plugin will provide them, in 0.2.0. They
  shorten projects' own `conftest.py` files, and are a model for custom
  fixtures. The sensor gateway's fixtures will be rewritten on top of them,
  which proves they work.
- **Distribution:** decided later. To begin with, the repository provides
  the means to build the test container. **Linux is the supported
  platform.**
- **Storage:** SQLite is enough for the 0.x.y releases. PostgreSQL (REC-6)
  is not planned.
- **Maintenance:** a hobby project, maintained on a best-effort basis.
  Whether it needs a release plan depends on the interest it raises.
- **Milestones:** the proposed milestones were accepted, with the changes
  above.


## Milestones

Accepted by the owner on 2026-12-05.

| Milestone | Contents |
|---|---|
| **0.1.0, the first release to `main`** | **Requirements:** the review finished (D-4), with status columns, the outdated answers fixed and the new capabilities added. **Repository:** README (with how to build the test container), LICENSE, CHANGELOG, CONTRIBUTING and SECURITY. **CI:** lint, types, the unit tests with the coverage gate (90% per module, already met), and the sample suites. **History:** `docs/history.md`, the working documents moved to `docs/history/`, the `poc-archive` tag, and `main` started from one reviewed commit. Mark the reports experimental. Tag `v0.1.0`. |
| **0.2.0** | Standard fixtures from the pytest plugin: broker, MQTT client, MQTT proxy, TCP proxy, HTTP servers, CA and PKCS#11 token. The sensor gateway's fixtures rewritten on top of them. |
| **0.3.0 and later 0.x** | A machine-readable log contract (LOG-4 and LOG-5), inconclusive results, testing on more Python versions and arm64, and performance measurements (QUA-1, QUA-2). Distribution is decided here. |
| **Hardware, once the reference device is chosen** | Serial logs (LOG-1), the DUT adapter (DEV-4 to DEV-6), and validation on the reference device. A TPM through swtpm and tpm2-pkcs11. |
| **1.0.0** | A frozen public API with an API reference and a user guide, validated on the reference device, and all accepted "must" requirements done |
