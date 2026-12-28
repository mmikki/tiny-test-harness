# Maintaining

How the project is versioned, what a release needs, how to make one, and
what comes next. `CONTRIBUTING.md` covers day-to-day changes. The decisions
behind this page are in the archived
[productization plan](history/productization.md).

## 1. Versions and the public API

The project uses **Semantic Versioning 2.0.0** (`MAJOR.MINOR.PATCH`). The
version in `pyproject.toml` is the single source. The pytest plugin records
it in every run's metadata as `harness_version`. Each release is a git tag
`vX.Y.Z` on `main`, with an entry in `CHANGELOG.md`.

SemVer only means something once it's clear what is covered:

| Covered | Examples | Notes |
|---|---|---|
| Python API | The names in `__all__` of `tiny_test_harness`, and of its modules `mqtt`, `mqtt_proxy`, `mqtt_codec`, `pkcs11`, `pki`, `checks`, `traffic`, `tls_hello`, `logs`, `contract`, `serial_log`, `device`, `tpm` and `reports.sequence`; and the keys of a record selector (`selectors`) | Their methods and attributes too, except those starting with `_`. An attribute named like an argument of the constructor holds what was given there, unless its description says otherwise. It is for reading: changing it isn't supported. Any other name may change in any release. The model that `reports.sequence.build()` returns is covered as its description says. |
| Journal schema and record vocabulary | The schema version (4 today), record types such as `mqtt.packet`, and their attribute names | Other tools and the reports query these. Adding types or attributes is a minor change. Renaming or removing them is a breaking change. Upgrades migrate existing databases (REC-12). |
| pytest plugin | Fixture names, command-line options, and the environment variables `TTH_JOURNAL`, `TTH_LABEL`, `TTH_DUT`, `TTH_COMMIT` and `TTH_BRANCH` | |
| Command-line tools | `python -m tiny_test_harness`, `python -m tiny_test_harness.check_log`, and the arguments of the sequence diagram's command, `python -m tiny_test_harness.reports.sequence` | The other reports (`timing`, `performance`, `stability` and `coverage`) are **experimental**, also after 1.0, until a project needs them: they may change, or go, in a minor release. |

**Not covered:**
- the HTML layout of the reports;
- the sample applications in `examples/`, which version themselves (the
  gateway is at 1.0.0);
- the test suite's fixtures;
- the contents of the test container.

**Before and after 1.0:**
- **0.x:** a minor release may break the API, but every break is listed
  under "Breaking" in the changelog. Patch releases only fix bugs.
- **1.0:** made when the public API is frozen and documented, and the
  scope in section 5 is met.
- **After 1.0:** breaking changes only in a major release. A deprecated name
  keeps working, with a `DeprecationWarning`, until the next major release.

## 2. Coverage

Every module must keep at least **90% line and branch coverage** from the
harness's own tests in `tests/`, and so must the total. `CONTRIBUTING.md`
says how to write tests that get there without chasing numbers.

- **What counts:** only the harness's own tests. The sample applications'
  suites are integration evidence (section 3), so they are left out:
  `tests/sensor_gateway`, `tests/comparison` and
  `tests/test_telemetry_uploader.py`. Coverage also follows subprocesses, so
  the PKCS#11 helper and the plugin's `pytester` runs count.
- **How it's checked:** `scripts/coverage.sh` runs the harness tests with
  coverage in the test container. `scripts/check_coverage.py` then fails if
  the total or any module is below 90%. A module that can't reach the target
  for a reason in its design goes into the checker's `EXCEPTIONS` list, with
  that reason and its own floor. The list is empty.
- **Where it stands:** 98.7% on 2026-12-24. The lowest modules are
  `mqtt_proxy.py` and `serial_log.py`, at 96%.
- **Why the gate stays at 90%:** a higher gate would push the next race or
  operating system failure towards a test that patches internals. Practice
  holds the line instead.

**Left uncovered on purpose** (55 lines and 44 branches on 2026-12-24):
- **Races at close time,** such as a socket closed or a request arriving
  while a server shuts down, and TLS write back-pressure in the MQTT proxy.
- **Operating system failures,** such as a file deleted during a scan, or a
  broker that ignores SIGTERM.

A test for these would have to patch internals to force the timing, which
tests the patch more than the code. Where the behaviour matters, a test
makes the race certain instead, for example REC-7: every background failure
fails the run.

## 3. Release gates

A release needs every gate below that is in CI, nightly or done by hand to
be green.

**Where they run:**
- **CI** (`.github/workflows/ci.yml`) runs on every pull request and every
  push to `main`.
- **The nightly workflow** (`nightly.yml`) runs the slow gates, and the
  dependency check. On GitHub's runners the bug matrix, the slowest, takes
  about 12 minutes.
- **Locally,** `scripts/check.sh` runs any or all of them, under the same
  step names, in the same test container. `scripts/check.sh release` runs
  every gate, in about 35 minutes, 20 of them the performance measurements:
  the steps that don't depend on each other run at the same time.

**What the gates take** (#37), on the 8-core machine they were measured
on, in seconds:

| Step | 0.11.0, one at a time | 2026-12-20, independent steps together |
|---|---:|---:|
| lint, types | 14 | 2 |
| unit, Python 3.11, 3.12 and 3.13 | 288 | 110–122 each |
| samples, key files and PKCS#11 | 279 | 136 and 172 |
| package | 16 | 24 |
| bugs | 486 | 488 |
| stability | 212 | 214 |
| **Wall time** | **1,295** | **874** |

The bug matrix is now more than half of a release's time. It is kept
whole: running only the tests declared to catch each bug would no longer
show that no undeclared test fails, and fewer stability runs would see
fewer flakes, so neither was adopted. For a release, the nightly workflow
started on the release branch runs bugs and stability as jobs of their own,
in about 13 minutes on GitHub's runners, and nobody's machine waits on it
(section 4). The summary of `scripts/check.sh` gives each step's time, so
a release's run shows where the time goes.

**When a change is about performance,** one run before it and one after
don't show what it does: runs of the same code differ by chance. Compare the
two versions instead, with the change in a working copy of its own:

```sh
sudo scripts/performance-reserved.sh ../COPY-WITH-THE-CHANGE
```

- It runs each version five times for 10 minutes, in turn, which takes
  about 1 hour 50 minutes. The version without the change is the copy that
  the script is started from. Both must have the same `main`, so that only
  the change differs.
- It keeps every other program off half of the processor cores, and turns
  turbo off. That needs root, and is put back at the end. Memory and the
  last cache stay shared, so do it when the computer has nothing else to do.
- The rules it judges by are at the top of `scripts/performance_compare.py`.
  They are set before the runs: don't change them to fit a result.
- `3 10` after the copy's name makes three runs of 10 seconds each. That
  shows that everything works, but is too short to judge a change.
- It measures MQTT. For HTTP, say so last: `5 600 http`.

Without `sudo`, `scripts/performance-compare.sh` makes the same comparison
on processors that it shares with everything else.

| Gate | What | Where |
|---|---|---|
| Lint and format | ruff check and ruff format (`[tool.ruff]` in `pyproject.toml`), and `docs/api-reference.md` is what `scripts/api_reference.py` makes of the source | CI |
| Types | mypy on `src/` (`[tool.mypy]`) | CI |
| Unit tests and coverage | Section 2, on Python 3.11, 3.12 and 3.13 | CI: `scripts/coverage.sh` |
| Sample application suites | The sensor gateway with key files and with keys in a PKCS#11 token, the comparison tests, and the telemetry uploader | CI: `scripts/podman-test.sh` |
| Package | Build the sdist and wheel, install the wheel into a clean environment, and run a test that uses the plugin | CI: `scripts/check-package.sh` |
| Bug matrix | Every injected bug is caught by the tests declared to catch it, no undeclared test fails, and no clean run fails | Nightly: `scripts/check.sh bugs`. The expectations are in `tests/sensor_gateway/bugs.toml`. |
| Stability | The whole suite five times, in parallel, with no failure | Nightly: `scripts/check.sh stability` |
| Documentation | Follow the README's quick start from a fresh clone (QUA-5: a first test within 15 minutes), and look at the reports from a run | By hand. CI runs the README's example (`tests/test_readme_example.py`) and the suites of `docs/using-in-your-project.md`, and checks the documents' links and the files and tests they name (`tests/test_documents.py`). |
| Release notes | A changelog entry, with any breaking changes listed | By hand |
| Platforms | Linux x86-64 and arm64 | CI: the gates above run on x86-64. On arm64, the harness tests on Python 3.13 and the sample applications with keys in a token run for each pull request, and the stability runs nightly. The bug matrix runs there on demand: `gh workflow run nightly.yml --ref BRANCH -f bugs_on_arm64=true`. |
| Performance | QUA-1 and QUA-2: 500 messages of 1 KiB per second for 10 minutes, with no loss, and at most 10 ms added at p99 | By hand, on a computer that does nothing else: `scripts/check.sh performance` with `PERFORMANCE_SECONDS=600`, or a minute without it. It says when other programs made it say nothing. It measures MQTT, then HTTP. |
| Security | No key, token or password in the files or in any commit (gitleaks); no known vulnerability in the Python packages (`pip-audit`); and the REC-9 tests, that secrets aren't recorded | Secrets and REC-9: CI. Dependencies: nightly, as a vulnerability can be published any day. |

**On GitHub,** `main` is protected by a ruleset: a pull request, approved
by the owner after its last push, with the CI checks passing; squash merges
only; no force push, no deletion, and no one may bypass it. Since
2026-12-19 changes are made by an AI agent under its own account,
mmikki-agent, and approved by the owner, so the review requirement works
with one maintainer (dev-process's
[release-process.md](https://github.com/mmikki/dev-process/blob/main/docs/release-process.md),
evidence-based approval, holds the process, shared with
lean-c-iot-client).

**The watcher,** `.github/workflows/settings.yml`, compares the
repository's settings and rulesets with `.github/settings-expected.json`
every hour, and opens an issue that mentions the owner when they differ,
or when it can't compare them; it closes the issue when they match
again. The comparison is dev-process's action `settings/compare`, pinned
to a commit; its
[README](https://github.com/mmikki/dev-process/blob/main/settings/README.md)
says what it checks and what it can't, such as a ruleset's bypass list,
which the owner checks on GitHub after each change to a ruleset. To
change a setting on purpose: change it on GitHub, then the file to
match, in a pull request, which runs the comparison too.

**The evidence pack,** `.github/workflows/evidence.yml`, computes for
each pull request what it changes, by area, its intent, its checks, the
gates it makes weaker or stronger, and its flags, and keeps it as one comment and the status `evidence`, which
fails on a missing `Intent:` or a flag the description's
`## Explanation` doesn't name. The areas, their markers, what CI
can't test, and the gate log's rules (a test removed or skipped, the
coverage floor lowered, a suppression added, a check removed) are in
`.github/evidence.toml`, with what section 1 calls the public API: the
pack compares it before and after each change, and a breaking change
without a "Breaking" entry in the changelog's Unreleased section fails
`evidence`. A change to the process (`.github/`, `scripts/` and the other
process paths) that weakens a gate, or breaks the API with its entry,
merges only once the owner's approval names those flags in its comment:
`ack G3, C2`. A review runs the pack again. It is dev-process's action
`evidence/compute`, pinned to a commit; its
[README](https://github.com/mmikki/dev-process/blob/main/evidence/README.md)
says what the description holds. A workflow without permissions,
`evidence-trigger.yml`, runs at each push and edit of the description;
when it or CI completes, the evidence workflow runs on `workflow_run`,
as main has it, never as the pull request has it, so a change to it
takes effect once merged.

Dependabot keeps the workflows' actions up to date
(`.github/dependabot.yml`), and alerts on vulnerable dependencies. Secret
scanning with push protection, and private vulnerability reporting, are on.
GitHub's scanning looks for the tokens of known services. The `secrets` step
also finds private keys, and it runs locally, before anything is pushed.

**When the nightly's `dependencies` job fails,** a vulnerability was published
for a package that the tests or the harness use. It looks up the newest
versions, in the test container, and the oldest that `pyproject.toml` allows:
- **The newest is affected:** a rebuilt test container gets the fixed version,
  once there is one.
- **The oldest is affected:** raise it in `pyproject.toml`, and run the tests
  with it. For h11, the one package that installing the harness brings along,
  also make a release.

The oldest versions of the optional packages, such as pytest and cryptography,
bind only those who install the harness's extras. A project that installs these
packages itself, for example from Debian, chooses its own versions.

## 4. Making a release

1. **Branch:** work on a branch, and open a pull request to `main`. Its CI
   must pass. Its description begins with `Intent:`; the agent turns on
   auto-merge and requests the owner's review, and keeps at most three
   pull requests open at a time.
2. **Version:** in the pull request, set the version in `pyproject.toml`,
   and move the changelog's "Unreleased" entries under the new version and
   today's date.
3. **Gates:** the nightly workflow passes on the release branch, started
   with `gh workflow run nightly.yml --ref BRANCH` so nobody's machine waits
   on it, or `scripts/check.sh release` passes locally. CI has run the
   other gates on the pull request. Do the documentation gate by hand.
4. **Approval:** the owner approves the pull request; GitHub merges it
   with a squash merge (auto-merge), so `main` keeps one commit per change.
5. **Tag and publish the release notes,** once it is merged:

   ```sh
   git switch main && git pull
   git tag -a vX.Y.Z -m "tiny-test-harness X.Y.Z" && git push origin vX.Y.Z
   gh release create vX.Y.Z --title "X.Y.Z" --notes "<the changelog entry>"
   ```

6. **Package:** not on PyPI yet. Section 5 says what has to happen first.

## 5. Roadmap

| Milestone | Contents |
|---|---|
| **0.1.0** | The first release. Released 2026-12-06. |
| **0.2.0** | Ready for a first trial with a real application: separate wait positions for MQTT topics (E-14), the pytest plugin loading by itself, plain-text logs, clearer Mosquitto errors, and the guide to using the harness in your own project. Released 2026-12-06. |
| **0.3.0** | Large HTTP bodies, such as 100 MB firmware downloads and diagnostics uploads, sent without holding the journal (E-11), and a warning for a request left unanswered by mistake (E-16). Released 2026-12-06. |
| **0.4.0** | Device identities as a factory gives them: IEEE 802.1AR IDevIDs (TLS-9), and a PKCS#11 token set up with one (TLS-10), for the lean-c-iot-client's tests. Released 2026-12-08. |
| **Not scheduled: standard fixtures** | Fixtures from the pytest plugin: broker, MQTT client, MQTT proxy, TCP proxy, HTTP servers, CA and PKCS#11 token, with the sensor gateway's fixtures rewritten on top of them to prove they work. Planned for 0.4.0 until 2026-12-08, when the owner held them back: which fixtures, their scopes and options need a design first, from what the projects using the harness need. |
| **0.5.0** | Access rules for the broker (MQTT-13), for the lean-c-iot-client's registration tests. Released 2026-12-08. |
| **0.6.0** | A board, or QEMU, as the DUT: serial logs (LOG-1, on pyserial: `docs/architecture.md`, D-12) and log decoders (LOG-8), and DUT adapters that flash, reset and power it with the bench's own tools, chosen by a `[dut]` file (DEV-4 to DEV-6). For the lean-c-iot-client's firmware tests, on QEMU now and on its reference boards later. Released 2026-12-10. |
| **0.7.0** | A device's TPM 2.0 key store, in CI: `TpmToken`, a PKCS#11 token on a software TPM (swtpm, tpm2-abrmd and tpm2-pkcs11), with every `SoftToken` method, for the lean-c-iot-client's Raspberry Pi. Released 2026-12-10. |
| **0.8.0** | Records name their DUT (DEV-7, REC-2): `Journal.set_dut()`, and a DUT from a `[dut]` file names itself while in use. Released 2026-12-10. |
| **0.9.0** | A decoder named in the `[dut]` file (LOG-8), so a board whose firmware writes a compact log is read on its serial port directly, for the lean-c-iot-client's NUCLEO-C5A3ZG. Released 2026-12-11. |
| **0.10.0** | MQTT 5 message properties in client mode (MQTT-14): `MqttClient.publish()` sends content type, payload format, message expiry and user properties, and every message records the ones it has, for the lean-c-iot-client's forwarder (its FWD-13). Released 2026-12-12. |
| **0.10.1** | The proxies keep a client's last bytes when a write to it fails, found by the lean-c-iot-client's system tests in CI. Released 2026-12-19. |
| **0.11.0** | Changing the broker's access rules while it runs (MQTT-15): `Mosquitto.reload()`, for the lean-c-iot-client's authorization tests, which sent SIGHUP themselves. Released 2026-12-20. |
| **0.12.0** | A sequence diagram that opens on the messages, with the device's log events behind a checkbox, and CBOR bodies decoded, for the lean-c-iot-client's tour; the independent gates run at the same time, and the evidence pack compares the public API. Released 2026-12-22. |
| **0.13.0** | The MQTT proxy as a hostile peer (MQTT-16): packets mutated from a seed, and bytes trickled or stalled, for the lean-c-iot-client's hostile-server tests. Released 2026-12-22. |
| **0.14.0** | Two programs under test that talk to each other: the sequence diagram draws the messages in their own logs as arrows between them (LOG-9), for tls-handshake-lab's client and server. Released 2026-12-22. |
| **0.15.0** | Log events that explain themselves in the sequence diagram, with links (LOG-10), for tls-handshake-lab, whose diagrams teach TLS. Released 2026-12-22. |
| **0.16.0** | A sequence diagram that offers and explains only what its test has, in a report's own words (RUN-8), for tls-handshake-lab. Released 2026-12-22. |
| **0.16.1** | Reports that load nothing from the internet, and a sequence diagram whose details stay in view in a narrow window. Released 2026-12-22. |
| **0.17.0** | Log contracts (LOG-4, LOG-5): a TOML file says which events a device logs, and every event is checked against it, in a test or in a saved log. Also how to test a device against bad server certificates (TLS-3). Released 2026-12-23. |
| **0.18.0** | Inconclusive results (RUN-4): a test can say that its evidence doesn't settle the question, and a check that nothing was logged does so over a gap in the log (LOG-7). Also a fix for proxies that connected to themselves. Released 2026-12-23. |
| **0.19.0** | Revoked certificates (TLS-11): a test's CA makes the list of the certificates it has revoked, and the broker refuses the devices on it, for the lean-c-iot-client's test of a revoked device. Released 2026-12-24. |
| **0.19.1** | Fixes: a broker and a software TPM keep their ports, a connection that reaches only itself is no server, and the sequence diagram shows a change of the broker's rules, and both ends of every arrow in a test without a device. Released 2026-12-24. |
| **0.20.0** | Performance, measured for MQTT and HTTP (QUA-1, QUA-2), with fixes for what the measurements found: answers up to 40 ms late, and pauses in a long recording. A failed wait shows what came closest (EXP-6), a run stores its configuration (REC-4), and what can't be decoded is kept and doesn't stop a log (CH-3, LOG-6). arm64 is tested, and there is a security gate. Released 2026-12-26. |
| **0.21.0** | The public API: its names are listed, described and in an API reference, what only the harness uses is internal, and the sequence diagram's functions are promised. Also payloads in other formats than JSON (CH-4), what each channel can do (CH-2), a broker that a board can reach, and a user guide whose examples run as written. Released 2026-12-27. |
| **0.21.1** | Fixes for boards, before the trial on hardware: the first log lines after a start are recorded, a board that a test leaves without power gets it back, and flashing without a needed address is an error. Released 2026-12-27. |
| **0.22.0** | A sequence diagram that says how it ended in a report's own words (RUN-8), for tls-handshake-lab, and a software TPM that starts reliably on a busy computer. Released 2026-12-28. |
| **Later 0.x** | What the trial on hardware shows. |
| **Hardware, when the boards arrive** | The trial below. PyPI and a published test container are looked at again after it (the decision below). A TPM's token is checked in software (`TpmToken`: swtpm and tpm2-pkcs11). |
| **1.0.0** | A frozen public API, with an API reference and a user guide, validated on the reference devices, and every accepted "must" requirement done. |

**The trial on hardware.** The reference devices are the lean-c-iot-client's:
a NUCLEO-C5A3ZG, and a Raspberry Pi 5 with a TPM 2.0 module (its
[requirements](https://github.com/mmikki/lean-c-iot-client/blob/main/docs/requirements.md),
section 7). It has two parts, as neither shows what the other does:

1. **The harness's own support for boards,** on the Nucleo as a `kind = "board"`:
   the board test of `docs/using-in-your-project.md`, section 6, and with it
   flashing at an address, a reset, the first line of the log after it, a power
   cycle through `uhubctl`, the serial port that goes away and comes back, a
   decoder, and a broker that the board reaches (`host=`). Nothing else uses
   `Board` and `SerialLog` with real hardware.
2. **A project's real test suite for a few weeks:** the lean-c-iot-client's
   firmware tests on the Nucleo, and its system tests on the Pi with its TPM.
   These run the Nucleo as a process, through a program of that project's own
   that flashes it and reads its log, as the tests need an exit code.

**To do about the checks:**
- Make the secrets job and the two arm64 jobs required for a merge, after a
  week of passes (about 2026-12-31).
- Close issue #48, on the nightly's stability, after a week without a failure.
  The last was on 2026-12-27, by two tests that are fixed (#109), so about
  2027-01-03.

**"Must" requirements:** none is only partly done since 2026-12-26
([requirements.md](requirements.md) says what each has).

**Standing decisions** (2026-12-05):
- **Platform:** Linux.
- **Storage:** SQLite. PostgreSQL (REC-6) is not planned.
- **Maintenance:** a hobby project, maintained on a best-effort basis.
- **Hardware:** the reference devices are chosen (the trial, above).
- **Distribution** (2026-12-26): not on PyPI yet, and no published test
  container. Projects install a release from its tag, and build the container
  from the `Containerfile`. The harness hasn't been used with real hardware,
  few projects use it, and what the hardware teaches may change the API, while
  a version published on PyPI can't be taken back and used again. This is
  looked at again when all three hold:
  1. A project's real test suite has run on a real board for a few weeks, with
     flashing, power cycles and serial logs.
  2. Two or three releases in a row have needed no breaking change.
  3. Someone other than the owner has followed the guide to a first test.
