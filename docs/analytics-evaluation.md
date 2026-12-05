# Evaluation: analytics prototypes

Status: prototypes built and tried on real journals, 2026-12-05. Decisions and
follow-up work are in section 8.

This document compares four report prototypes built on the journal database,
so that one or two can be chosen for further development. The questions they
had to answer come from `docs/evaluation.md`, section 7, and from three ideas:
flexible visual reports, sequence diagrams for architects and product people,
and time-delta reports for testability and performance.

## 1. What was built

All four are in `src/tiny_test_harness/reports/`. Each writes one
self-contained HTML page with no server and no JavaScript libraries, so a page
can be attached to a ticket.

| Prototype | Command | Input | Code |
|---|---|---|---|
| Sequence diagram | `python -m tiny_test_harness.reports.sequence DB TEST [--format mermaid]` | one test in one journal | 634 lines of Python, 377 of HTML and JS |
| Timing profile | `python -m tiny_test_harness.reports.timing JOURNALS` | clean runs | 361 |
| Stability | `python -m tiny_test_harness.reports.stability JOURNALS` | all runs | 194 |
| Coverage map | `python -m tiny_test_harness.reports.coverage JOURNALS --events-from SRC` | clean runs | 168 |

They share about 330 lines: loading many journals (`_dataset.py`, `_db.py`) and
the page shell (`_page.py`). `tests/test_reports.py` is a smoke test on a
hand-made journal.

One harness change was needed: the pytest plugin now writes
`test.call_started` and `test.call_finished` records around the test function.
Without them, no report can tell the test's own actions from its fixtures'.
The whole suite passes with the change (59 tests).

## 2. The data

`scripts/bug_matrix.py` produced 43 runs of the sensor gateway suite: 15 with
no bug, and 2 for each of the 14 injected bugs. There were 860 test results in
all.

- **Size.** About 1,570 records and 2.6 MB per run, so 102 MB for all 43 runs.
- **Speed.** Generating the three multi-run reports from all of it took about
  3 seconds.
- **Run metadata.** Runs carry no metadata. Each run's label (the bug, or "no
  bug") was taken from its journal's file name.

## 3. Findings

### 3.1 Sequence diagram

The T16 page shows the rollback in 17 rows:
1. Startup and the first status message.
2. A gap of 3.5 s.
3. `POST /v1/renew`, made with the old certificate, which the page names by its serial number.
4. A `200 OK` reply carrying a certificate from "Untrusted device CA".
5. The `renewed` event, followed by a reconnect.
6. The TLS handshake, which the broker rejects.
7. `renewal_rolled_back`, then a reconnect that the broker accepts.

Each recorded check is drawn on the record it was based on, and clicking a row
shows that record's attributes and body. Setup, teardown, connection details
and broker logs are hidden until asked for.

What it showed:

- **Checks drawn on their evidence work.** But T16 has 5 recorded checks and
  3 plain asserts, and the asserts can't be drawn. The page lists the test's
  code with those asserts marked "not recorded", so the reader knows what the
  diagram can't show.
- **Decoding message bodies makes the diagram readable.** "Certificate gw-001
  from Untrusted device CA, valid 1 h" explains the rejection. A byte count
  wouldn't.
- **The Mermaid export works,** so a diagram can be placed in Markdown
  documentation and rendered by GitHub.

Limits:
- The page uses heuristics:
  - Which channel is the DUT.
  - Which proxy fronts which broker.
  - That MQTT messages came from the DUT.
  - How Mosquitto's log lines read.

  Each is right for this suite. A product with two devices, or a different
  broker, needs the roles declared rather than guessed.
- No architect or product person has seen the page yet. Its value to them
  hasn't been shown.

### 3.2 Timing profile

- **72% of the clean suite's time is waiting.** That's time inside test
  functions with nothing recorded for 0.2 s or more: 30.6 s of 42.6 s.
  - **Gateway startup:** 357 ms median from process start to the first
    connection, in all 20 tests, which is 7.1 s per suite run. Making the
    gateway start faster would shorten every test.
  - **Renewal timer:** T15 and T16 each wait 3.3 s for renewal to begin.
    This could be cut with a configurable renewal threshold, or a way to
    trigger renewal from a test.
  - **Test sleeps:** some waits are the test's own pauses, such as T1
    holding the link for 1 s. The report can't tell these from waiting on the
    device.
- **Setup and teardown take 12% of the time.**
- **The reaction-time chart works, but it's noisy.** Pairing each stimulus with
  the device's *next* action gives about 100 rows, and some pairs are
  coincidental. To measure product performance, the latencies that matter
  should be declared, for example "command to reply" or "HTTP 503 to retry",
  rather than guessed.
- **The traffic table shows things no test checks.** In T6, each rejected TLS
  attempt costs 15 to 26 kB. A firmware download is 1.0 MB. For a device on a
  cellular link, these numbers matter.

### 3.3 Stability

- **The page confirms the earlier results.** There were 0 failures in 300
  clean test results, and all 14 bugs were caught in 2 of 2 runs, each by the
  expected tests.
- **Failures group cleanly.** The 19 groups match the (test, bug) pairs one to
  one. Each group shows the command that draws its first failing run, which
  connects this page to the sequence diagram.
- **The duration table flags T7** (60% spread), whose retry delays vary by
  design.
- **This is the page the T14 investigation (E-16) needed.** It took a one-off
  script then. This page shows which tests fail, under which labels, and with
  which message, in one place.

### 3.4 Coverage map

- **It found real gaps in the tests.** Of the 23 log events in `gateway.py`,
  4 never appeared in any clean run:
  - `renewal_failed`: no test makes the provisioning service fail a renewal.
    T15 and T16 cover only success and an untrusted certificate.
  - `command_invalid`: no test sends a malformed command.
  - `config_invalid`: no test starts the gateway with bad settings.
  - `internal_error`: no test reaches it, which may be correct.

  These gaps weren't noticed during stages 1 to 3.
- **The stimulus matrix covers 21 kinds** of what the tests did, and shows
  which tests use them:
  - faults such as a dropped connection, a hold or a kill
  - HTTP statuses: 200, 206, 403, 429 and 503
  - commands
  - restarts

  For example, HTTP 503 is used only by T14, and only during enrollment.
- **"Seen" isn't "checked".** An event can appear in a test that never looks
  at it. Joining coverage with recorded checks would close this gap, but it
  needs checks to be recorded with their evidence, which only waits and
  expectations do today.

## 4. Comparison

| | Sequence | Timing | Stability | Coverage |
|---|---|---|---|---|
| New information found here | How T16 actually unfolds, readable without the test code | 72% waiting; startup costs 7 s per run; renewal waits | None new; confirms earlier results in one page | 4 untested device events; which faults each test uses |
| Main audience | Architects, product people, testers debugging | Testers (testability), developers (performance) | Testers, CI | Test leads, product people |
| Built on heuristics | Many (roles, publisher, broker log) | Some (waiting, reaction pairing) | Few (labels from file names) | Few (event names from source) |
| Work to make it a product | Medium-high: declared roles, more channel types, checks as records | Medium: declared latency pairs, separating test sleeps | Low: run metadata, CI output | Low: event catalogue from the log contract, joining with checks |
| Needs run metadata | No | Yes | Yes | Yes |

## 5. Groundwork that every direction needs

1. **Run metadata.** The device version, git commit, configuration and host,
   stored with each run. Three of the four prototypes had to read labels from
   file names.
2. **Checks as records with evidence.** Plain asserts are invisible. A small
   `check()` helper, or a pytest assertion hook combined with a convention,
   would make "what was verified" visible in diagrams and in coverage.
3. **Declared channel roles.** "This channel is the DUT; this proxy fronts the
   broker; messages on this topic come from the DUT." That would replace most
   of the sequence diagram's guessing.
4. **Phase markers.** Done in this round.

## 6. Recommendation

1. **Take coverage and stability forward first.** They're cheap and generic,
   and coverage found real gaps on its first run. Stability is the CI view that
   section 7 asked for. Both need run metadata, so add that first.
2. **Test the sequence diagram with its audience before investing more.** It's
   the most visual and the most persuasive prototype, and also the one with the
   most guessing. Show the T16 page to an architect or product person, and ask
   what they would use it for and what's missing.
3. **Split timing in two.** Keep the time budget and the longest waits as a
   testability report; it's useful now. Rebuild product performance on declared
   latency pairs instead of guessed ones.
4. **Write the missing tests the coverage map found:** a failed renewal, a
   malformed command and invalid settings.

## 7. Open questions

- Who are the first readers of the sequence diagrams, and do they work from
  documents (where Mermaid fits) or from pages they can click through?
- Should reports run in CI on every run, or on demand over a collection of
  journals?
- Where should journals from many runs live? A directory of files worked at
  this scale (102 MB, 3 s). A shared store is a larger decision.

## 8. Decisions and follow-up (2026-12-05)

The recommendations in section 6 were accepted. This is what was done.

**Run metadata (groundwork for coverage and stability).**
- **Storage:** schema version 3 adds `runs.metadata`, a JSON object.
- **What the pytest plugin records:** the label (`TTH_LABEL`), branch, commit,
  host, Python and harness versions, and the pytest arguments.
- **What the sensor gateway's conftest adds:** the device, its version, and
  the injected bugs.
- **Labels:** `scripts/bug_matrix.py` labels each run with its bug, and the
  reports read labels from the metadata. They fall back to the file name only
  for older journals.
- **Where it's shown:** the stability report lists what each group of runs
  tested, and `python -m tiny_test_harness` prints the metadata.

**Sequence diagrams for architects and product people.**
- **A tour test:** `tests/sensor_gateway/test_tour.py` walks through normal
  operation in seven named parts. These are marked with the new
  `journal.section()`, which the diagram draws as headings.
- **One command:** `scripts/sequence-diagram.sh [test]` runs a test in the
  container and writes the HTML page and a Mermaid file in about 20 seconds.
  `docs/sequence-diagrams.md` explains how to run and read it, and is written
  for readers who don't write tests.
- **Folding:** steps that differ only by a number are folded into one row, so
  the tour's 12 spool files take 3 rows instead of 36.
- **What's next:** show the tour to an architect or product person.

**The timing report is split in two.**
- **`timing.py` measures testability:** the time budget per test, waits that
  recur across tests, and each test's longest wait. In the new dataset, 76% of
  the suite's 59 s is waiting. The two largest causes:
  - **Renewal timers:** 9.5 s per suite run, in T15, T16 and T20.
  - **Gateway start-up:** 8.5 s, in 21 tests.
- **`performance.py` measures declared latencies:** eight pairs of selectors
  in `tests/sensor_gateway/latencies.toml` replace the guessed pairs.
  Examples:
  - Start-up to online: median 398 ms.
  - Command to reply: median 82 ms.
  - A 503 to the retry: median 97 ms, backoff with jitter.

  The traffic table moved here, because traffic volume is a property of the
  product.

**The missing tests.** These are T18, T19 and T20 in
`docs/reference-app.md`, section 6. Coverage now reaches 22 of the gateway's
23 log events. The remaining one, `internal_error`, reports a bug in the
gateway, so correct behaviour never reaches it. Writing them changed the
harness in two ways:

- **`DutProcess.wait_for_exit(code=...)`.** T19 needs the gateway to exit by
  itself with code 2, which the harness used to report as a crash.
- **Reason phrases.** The HTTP server now sends standard reason phrases. T20
  found that the gateway logged a 503 as `"503 "`, because the harness had
  sent none.

**The new dataset:** 10 clean runs and 1 run per bug.
- **Clean runs:** no failures in 270 test results.
- **Bugs:** all 14 caught.
- **The new tests catch a bug too:** T20 and the tour both catch
  `late-renewal`, which T15 and T16 caught before.
- **Suite:** all 71 tests pass.
