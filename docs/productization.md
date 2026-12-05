# Productization plan

Status: draft for the project owner's decisions, 2026-12-05.

The proof of concept has been evaluated with two sample applications. The
reviewers consider it close to being useful as a verification tool for a real
embedded project. This document lists what must be true before the first
release to `main`, and what follows after it.

The measurements in this document were taken on branch
`feature/stage-3-provisioning` at commit `b87bfb3`.

## Decisions needed

These block the first release. Each is explained in its section.

| # | Decision | Recommendation | Section |
|---|---|---|---|
| D-1 | Versioning scheme, and what counts as the public API | SemVer 2.0.0. The API covers the Python API, the journal schema and record vocabulary, and the pytest plugin. Releases start at 0.1.0. | 1 |
| D-2 | Coverage target and gate | 90% line and branch coverage of the harness from its own unit tests. No module below 80%. CI never lets the total drop. | 2 |
| D-3 | Release gates | The checklist in section 3, run in CI | 3 |
| D-4 | Which proposed requirements to accept, change or drop | A review session over the 54 proposed requirements, then status columns | 4 |
| D-5 | Licence | Apache-2.0 | 5 |
| D-6 | Copyright holder | Owner to confirm: an individual or an employer | 5 |
| D-7 | Product name | Keep `tiny-test-harness`, which is free on PyPI, or choose a name before the first public release | 5 |
| D-8 | Public git history | Keep the history, or start `main` from one squashed commit | 5 |
| D-9 | Scope of 1.0 | Include hardware DUT support (serial logs, DUT adapters) | 6 |
| D-10 | The owner's open questions before merging to `main` | To be listed by the owner | 6 |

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
4. **Publish:** publish to PyPI from CI with trusted publishing, if D-7
   includes PyPI.

## 2. Unit test coverage

### Measured today

Line and branch coverage of `src/tiny_test_harness`, measured with
coverage.py in the test container:

| | Harness unit tests only | Whole suite, including the sample apps |
|---|---|---|
| Total | **75%** | 79% |

The weakest modules, from the unit tests only:

| Module | Unit tests | Whole suite | Why |
|---|---|---|---|
| `mqtt.py` (Mosquitto, MQTT client) | 0% | 79% | Only the sample applications use it. It has no tests of its own. |
| `__main__.py` (journal summary CLI) | 0% | 0% | No tests |
| `reports/sequence.py` | 58% | 58% | Many record types are drawn but never tested |
| `pkcs11.py` | 61% | 61% | The token helper runs in a subprocess, which coverage doesn't measure yet. The real figure is higher. |
| `pytest_plugin.py` | 63% | 63% | Error paths and metadata edge cases |
| `reports/_dataset.py` | 65% | 65% | |

The strongest modules are `channel.py` (100%), `journal.py` (95%),
`checks.py` (94%) and `tcp_proxy.py` (93%).

### Target

- **What's measured:** only the harness's own tests under `tests/`. The
  sample-application suites are integration evidence (section 3), not unit
  tests, so they don't count towards the target.
- **The target:** 90% line and branch coverage overall for 1.0, and at
  least 80% for every module. Reports count as one group, at 80%.
- **The gate:** CI fails if the total falls below the current value. Each
  release raises the floor until it reaches 90%.
- **The first release (0.1.0):** at least 85%, with `mqtt.py`, `__main__.py`
  and `pytest_plugin.py` above 80%.

### Work needed

1. **Tests for `mqtt.py`:** broker start, stop and restart; TLS; client
   publish and subscribe; the will; failures. These reuse the plain broker
   fixture from the codec tests.
2. **Coverage of subprocesses** (`COVERAGE_PROCESS_START`), so that the
   PKCS#11 helper counts.
3. **Plugin tests with `pytester`:** metadata, journal location, and
   behaviour when storing fails (REC-7).
4. **Report tests:** a fixture journal with every record type, checked for
   each report's model.
5. **Property tests** with Hypothesis for the parsers that read untrusted
   input: `mqtt_codec` round trips, and the decoder never crashing on
   arbitrary bytes; `tls_hello` the same.
6. **Concurrency tests repeated in CI,** for the proxies and waits. These
   are the places where timing bugs would hide.

## 3. Quality actions for each release

The release gates. All of them run in CI, and a release needs all of them
green.

| Gate | What | Today |
|---|---|---|
| Lint and format | ruff, for lint and format | Not set up. The code already has `# fmt: skip` markers, but there's no configuration. |
| Types | mypy on `src/` | Not set up. The code has type hints throughout. |
| Unit tests and coverage | Section 2 | 78 tests, 75%, run by hand |
| Sample application suites | The telemetry uploader; the sensor gateway with key files and with keys in a PKCS#11 token; the comparison tests | All pass (121 tests, plus 40 in token mode), run by hand |
| Bug matrix | Every injected bug (18 today) is caught by the tests expected to catch it, and no clean run fails | `scripts/bug_matrix.py` runs it. The expected tests are in a Markdown table and compared by hand. They should become machine-readable and be checked automatically. |
| Stability | The whole suite five times in a row, with no failure | Done by hand for new tests. The stability report can show the result. |
| Python versions | 3.11, 3.12 and 3.13, as `requires-python` promises | Only 3.13 is tested |
| Platforms | Linux x86-64 and arm64. Arm boards are common in embedded labs. | Only x86-64 is tested |
| Package | Build the sdist and wheel, install them into a clean environment, and check that the plugin loads | Not done |
| Documentation | Follow the README's quick start in a clean container (QUA-5: a first test within 15 minutes). Draw the tour diagram and the reports from a run, and screenshot them. | No README yet |
| Performance | QUA-1 and QUA-2: 500 messages of 1 KiB per second for 10 minutes, with no loss, and at most 10 ms added at p99 | Never measured |
| Security | `pip-audit` on the dependencies, a secrets scan, and the REC-9 tests | REC-9 tests exist |
| Release notes | A changelog entry, and the breaking changes listed | No changelog yet |

**CI.** GitHub Actions runs the same container as `scripts/podman-test.sh`,
so the gates behave the same locally and in CI. Jobs:
- lint and types;
- unit tests with coverage;
- the sample suites;
- the bug matrix, on release branches and nightly, because it takes about
  half an hour: one run of about 90 s for each of the 18 bugs, plus clean
  runs;
- the Python and platform matrix.

## 4. Requirements review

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

Confirm who holds the copyright before choosing the licence: the
individual, or an employer if the work was done in employment. That decides
who can grant the licence. It also decides whether contributions need a CLA
or just a sign-off: the DCO, recommended for its simplicity.

### Repository contents

| Needed | State |
|---|---|
| `README.md`: purpose, a quick start against the sample gateway, and links | Missing |
| `LICENSE` | Missing |
| `CHANGELOG.md` | Missing |
| `CONTRIBUTING.md`: how to run the tests in the container, style, DCO sign-off, and a policy for AI-assisted contributions | Missing |
| `SECURITY.md`: how to report vulnerabilities privately. The harness runs TLS interceptors and creates CAs, so it must also say that it's for test environments only. | Missing |
| `CODE_OF_CONDUCT.md`, issue and pull request templates, `CODEOWNERS` | Missing |
| A user guide and an API reference, separate from the design documents | Missing. `architecture.md` and the evaluation documents are design records, not user documentation. |

**Already checked:**
- **Commit identity:** every commit uses the GitHub noreply address.
- **Personal data:** no personal data is in the tracked files.
- **Journals and generated reports** are ignored by git.

### GitHub settings

- **Default branch:** `main`, which doesn't exist yet. Protect it: require
  the CI gates and one review, and disallow force pushes.
- **Security:** Dependabot alerts and updates, secret scanning with push
  protection, and private vulnerability reporting.
- **Releases:** GitHub releases from tags, and PyPI trusted publishing from
  an Actions workflow (no stored token).
- **Description:** the repository's description and topics.

### Name and history (D-7, D-8)

**The name.** `tiny-test-harness` is free on PyPI. Before it's published:
- check for conflicts with other projects and trademarks;
- decide whether "tiny" still describes the product.

**The history.** The feature branches hold the whole proof-of-concept
history, including the evaluations and the AI co-author lines in the
commits. Either keep it, which is honest and useful as a design record, or
start `main` from one squashed commit and keep the branches as an archive.

## 6. Other open questions

**Product scope**
- **Hardware DUTs (D-9).** The reviewers' "real embedded application" needs
  two things that are missing: serial logs (LOG-1) and a DUT adapter for
  reset, power and flashing (DEV-4 to DEV-6). That's the largest gap
  between today and 1.0.
- **Ready-made fixtures, or examples?** Each project now writes its own
  `conftest.py`, like the gateway's 383 lines. The question is whether the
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

**Before merging to `main` (D-10)**
- The owner mentioned a few open points to settle before `main`. They
  should be listed here.

## Proposed milestones

| Milestone | Contents |
|---|---|
| **0.1.0, the first release to `main`** | **Decisions:** D-1 to D-8, and D-10. **Repository:** README, LICENSE, CHANGELOG, CONTRIBUTING and SECURITY. **CI:** lint, types, unit tests with coverage of at least 85%, and the sample suites. **Requirements:** status columns, the outdated answers fixed, and the new capabilities added. Mark the reports experimental. Tag `v0.1.0`. |
| **0.2 to 0.x** | Serial logs (LOG-1), a DUT adapter interface (DEV-5), a machine-readable log contract (LOG-4 and LOG-5), inconclusive results, coverage of 90%, the Python and arm64 matrix, performance measurements, and a published test container |
| **1.0.0** | A frozen public API with an API reference and a user guide, validated against a real device and a TPM, and all accepted "must" requirements done |
