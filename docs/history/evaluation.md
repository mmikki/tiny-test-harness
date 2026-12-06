# Evaluation: sensor gateway

> **Archived.** A working document from the concept phase, kept as it was
> written. It describes the project at that time, not today: see
> [history.md](../history.md) for what happened next, and the
> [project map](../project-map.md) for the current documentation.

Status: complete. Sections 1 to 5 cover stage 1, section 6 stage 2, and
section 8 stage 3. Section 9 is the final verdict that
[reference-app.md](../reference-app.md), section 8, asks for.

## 1. What was built

- **Gateway, stage 1** (`examples/sensor_gateway/gateway.py`, about 350
  lines): telemetry batches over MQTT with mutual TLS, offline buffering, the
  retained status and will, and backoff with jitter. Bugs B-1 to B-6 can be
  switched on.
- **New harness features:** Mosquitto started, stopped and restarted by the
  harness, with its log recorded; an MQTT 5 client; a DUT process channel with
  a structured log; a TCP proxy for network faults; waits for several changes
  in any order; and checks that something does not happen within a time.
- **Tests:** T1 to T7 with the harness (`tests/sensor_gateway/`, 9 tests), and
  T1 and T3 without it (`tests/comparison/`).
- **Measurement:** `scripts/bug_matrix.py` runs a suite once or more for each
  bug, and reads the outcomes from the harness's own database.

## 2. Results

### Bugs caught

Each bug was run 5 times with each suite.

| Bug | With the harness | Without it (T1, T3 only) |
|---|---|---|
| B-1 `no-hostname-check` | T6 (5/5) | Out of scope |
| B-2 `delete-before-ack` | T1, T3 (5/5) | T1 (5/5) |
| B-3 `random-batch-id` | T3 (5/5) | Not caught |
| B-4 `no-jitter` | T7 (5/5) | Out of scope |
| B-5 `unbounded-spool` | T4 (5/5) | Out of scope |
| B-6 `status-not-retained` | T5 (5/5) | Out of scope |
| No bug | No failures | No failures |

Only the expected tests failed, and no test failed without a bug.

The comparison suite misses B-3 because, without a proxy, it cannot make the
broker receive a batch while the gateway's acknowledgement is lost. It can
only stop or freeze the broker. Writing a proxy for the comparison suite would
close the gap, but that is the extra work the harness saves.

### Effort

Lines that are not blank or comments:

| | With the harness | Without it |
|---|---|---|
| T1 | 15 | 18 |
| T3 | 22 (lost link) + 10 (broker restart) | 17 (broker restart only) |
| Fixtures and helpers | 170 | 180 |
| Library | about 2,100 lines in the harness, written once | none |

Per test, the difference is small. The harness tests check more for the same
length: T3 tests a lost acknowledgement, and T1 needs no fixed sleeps. The
comparison suite needs `time.sleep(1.5)` in T1 and `time.sleep(0.5)` in T3,
where the harness uses `expect_no_change(duration=...)`, which fails as soon as
the unwanted change happens and records it.

### Diagnosis

For B-2, the comparison suite's failure is `AssertionError: assert False`.
The harness's failure names the unexpected change and prints the timeline:
which batch was sent, which files were deleted, and that no acknowledgement
came first.

Two harness failures (section 3, E-2 and E-3) were diagnosed from the stored
journal alone, with `python -m tiny_test_harness <journal> --outcome failed`,
without running the test again. This is the clearest benefit seen so far.

### Reliability

Each suite was run 50 times without bugs, one run at a time, in the container:

| Suite | Runs | Test runs | Failures |
|---|---|---|---|
| With the harness (9 tests, about 20 s) | 50 | 450 | 0 |
| Without it (2 tests, about 5 s) | 50 | 100 | 0 |

Neither suite failed randomly. The runs were on an otherwise idle machine. T7's
timing limits (a delay may be up to 0.25 s longer than logged) have not been
tried under heavy load.

Before E-2 and E-3 were fixed, the first matrix run (one run per bug, 7 runs)
had false failures in 2 runs: T4 in one, and T1 and T4 in the other.

## 3. Findings

**E-1. The harness tests found a real bug in the gateway.** Before any bug was
switched on, T3 failed: after reconnecting, the gateway re-batched the
unacknowledged readings with new ones, so the resent readings got a new batch
ID, and the cloud could not recognise the duplicates. This is the kind of bug
B-3 was meant to imitate, but it came from a reasonable implementation. The
gateway now stores the unacknowledged batch and sends it again unchanged. The
comparison suite would not have found it.

**E-2. The file watcher missed files that the test itself wrote.** T4 writes 8
files, and the gateway dropped the 3 oldest within 4 ms, before the watcher's
next check. The watcher never saw them, so the test waited for deletions that
were never recorded. Fixed: the effect of the test's own `write()` and
`delete()` is now recorded right after the action. Files that the DUT creates
and deletes between two checks can still be missed (inotify would help).

**E-3. Waits in a fixed order were fragile.** A directory check that runs while
the gateway deletes files sees some deletions but not others, so the observed
order is random. Waiting for each deletion in turn then skipped one and timed
out. Fixed with `wait_for_changes(names, change)`, which accepts any order.
This is the first concrete need for the richer expectations of EXP-9.

**E-4. `append_after` is easy to misuse.** `Mosquitto.stop()` first waited for
the broker to exit inside `append_after`, which holds the journal lock while
the broker's log reader needs it to record the last lines: a deadlock. The rule
is documented, but it was still broken. Stopping now records the request,
then waits outside the lock. A future version could detect the misuse, for
example by timing out and failing loudly.

**E-5. Testability needed a new log event.** To check "files are deleted only
after the acknowledgement", the test must know that the gateway has sent a
batch. With the proxy holding acknowledgements, the cloud's receipt shows this,
but `batch_sent` was added to the log contract anyway. `mqtt_disconnected` was
also added. Both are in the specification. This supports the earlier view that
testability is a design question for the DUT.

**E-6. The fault proxy was the most valuable new feature.** It made the hardest
scenarios (T1's held acknowledgements, T3's lost acknowledgement, T7's retry
timing) deterministic, and it measures the DUT's actual retry delays rather
than trusting its log. It was not in the original requirements.

**E-7. Recording the harness's own MQTT publishes deviates from D-11.** paho
writes from its own thread, so a publish is recorded when it is handed to the
library, then confirmed or recorded as `mqtt.publish_failed`. Stage 1 did not
need harness publishes; stage 2's commands will test this.

**E-8. Environment problems.**
- Ubuntu's AppArmor profile for `/usr/sbin/mosquitto` also applies inside
  containers, and stopped test brokers from reading their own files. The
  image runs a copy at another path.
- Without `--init`, pytest ran as PID 1 and ignored SIGTERM, so runs that
  hung could not be stopped from outside.

## 4. Caveats

- One author wrote the gateway, its bugs and both test suites, knowing which
  bug each test should catch. Catching 6 of 6 known bugs therefore shows that
  the scenarios can be expressed, not that the tests would find unknown bugs.
  E-1 is the only evidence about unknown bugs.
- The comparison suite was written to be competent but without a proxy. A
  team without the harness might write a proxy, or might not test lost
  acknowledgements at all.
- B-4 and B-9 were expected to be hard to catch. B-4 was caught reliably, but
  only because the proxy measured delays and T7 uses a statistical check
  (failure chance below 10⁻⁹ per run). B-9 is in stage 2.

## 5. The decision rule so far

The proposed rule is to continue if the harness catches at least as many bugs
as the comparison tests, with less test code or clearer failures, and if its
gaps can be fixed without redesigning it.

- **Bugs:** 2 of 2 in the shared scope, against 1 of 2.
- **Code and clarity:** similar length per test, and clearly better failures.
- **Gaps:** E-2 to E-4 were fixed within the existing design.

Stage 1 meets the rule. Stage 2 is a harder test: HTTP downloads answered by
the test while MQTT messages keep arriving, and large responses that hold the
journal lock while they are sent.

## 6. Stage 2: commands and downloads

### What was built

- **Gateway** (now about 790 lines): commands over MQTT, with results stored by
  request ID so a repeated command is not run again; bundle downloads over
  HTTPS with mutual TLS, in their own thread, with `Range` resume,
  `Retry-After` and backoff; and installation of config and firmware bundles.
  Bugs B-7 to B-11 can be switched on.
- **Harness:** one new feature, `respond(..., cut_after=n)`, which sends part
  of a body and then drops the connection (about 25 lines).
- **Tests:** T8 to T12 with the harness (`tests/sensor_gateway/test_commands.py`),
  and T10 without it (`tests/comparison/test_gateway_bundle_plain.py`).

### Bugs caught

Each bug was run 5 times with each suite.

| Bug | With the harness | Without it (T10 only) |
|---|---|---|
| B-7 `repeat-commands` | T9 (5/5) | Out of scope |
| B-8 `skip-hash-check` | T12 (5/5) | Out of scope |
| B-9 `non-atomic-install` | T10 (5/5) | T10 (5/5) |
| B-10 `ignore-retry-after` | T11 (5/5) | Out of scope |
| B-11 `restart-download` | T11 (5/5) | Out of scope |
| No bug | No failures | No failures |

Only the expected tests failed. The stage 1 tests still passed with every
stage 2 bug.

### Effort

| | With the harness | Without it |
|---|---|---|
| T10 | 19 lines | 26 lines |
| HTTPS server for bundles | 8 lines (fixture) | 21 lines |
| Command and bundle helpers | 21 lines, shared by T8 to T12 | inline in the test |

T8 to T12 are 16 to 24 lines each. The plain T10 serves a fixed response, so
it could not easily be extended to T11, which needs a 429, a cut-off response
and a `206`, each decided by the test.

### Reliability

Each suite, now with both stages, was run 50 times without bugs, one run at a
time, in the container:

| Suite | Runs | Test runs | Failures |
|---|---|---|---|
| With the harness (14 tests, about 30 s) | 50 | 700 | 0 |
| Without it (3 tests, about 7 s) | 50 | 150 | 0 |

As in stage 1, the machine was otherwise idle.

### Findings

**E-9. The tests found no unknown bug this time.** All stage 2 tests passed
on their first full run, and none found a bug in the gateway that was not
planted. E-1 is still the only evidence about unknown bugs.

**E-10. Answering HTTP requests while MQTT messages arrived was not a
problem.** Section 8 of the specification expected this to be awkward. Each
channel has its own waits, so a test can wait for a reply on MQTT, answer a
request on the update server, and wait again on MQTT, in the order the
scenario happens. Writing each download response by hand in the test was
also simple: T11 answers 429, then a response cut off after 400,000 bytes,
then a `206` for the rest.

**E-11. Large responses hold the journal only briefly on loopback.** The
response is recorded while it is written to the socket (D-11), so nothing else
can be recorded meanwhile. Measured from the stored journals, 400 kB and
650 kB responses held the journal for 0.7 to 2.7 ms. On a slow or held link,
it could be held up to the 5 s send limit, and every channel would stop
recording. This has not been seen, but stage 3 or a real device could hit it.

**E-12. B-9 was easy to catch, but not because of the harness.** It was
expected to be hard, because a partly written `config.json` exists only
briefly. T10 does not try to see that moment. It checks that the file was
replaced by another file (the watcher records this, from the inode), which
an atomic write always does and an in-place write never does. The plain T10
makes the same check with `os.stat`, and also catches B-9. The gain came from
choosing the right check, which either suite can make.

**E-13. Journal times work as measurements.** T11 checks `Retry-After` by
comparing the times of the 429 response and the next request in the journal.
Like the proxy in T7, this measures what the DUT did instead of trusting its
log.

**E-14. A wait on one MQTT topic skips messages on other topics.** All waits
of a kind share one position (architecture, section 4), so waiting for
a reply moves past any status messages that arrived before it. No test broke,
but the helpers were written with this in mind: `wait_until_online` skips
offline statuses, and `wait_for_reply` insists that the next reply is the
expected one. Separate positions per topic filter would remove the trap.

**E-15. The timeline does not show request headers.** With B-11, the failure
`assert None == 'bytes=400000-'` and the timeline explain the bug, but the
missing `Range` header itself is not in the timeline.

**Not tested yet:** killing the gateway during a download (T17), and
credentials in the records (REC-9). The journal holds the downloaded bundles
in full, but no keys or tokens appear in stage 2.

### The decision rule after stage 2

- **Bugs:** 1 of 1 in the shared scope, the same as the comparison.
- **Code and clarity:** shorter T10, and a test server that can do what T11
  needs, which the plain server cannot without more work.
- **Gaps:** one small feature was needed (`cut_after`); E-11, E-14 and E-15
  are known, not fixed, and need no redesign.

Stage 2 meets the rule, by a smaller margin than stage 1: the harness's main
advantage here is control of each response, not catching more bugs.

## 7. Questions answered from the database by hand

These are the questions that needed a script or manual searching in stages 1
and 2. They are the requirements for later analysis tools.

| Question | How it was answered |
|---|---|
| Which tests fail for each bug, over N runs? | `scripts/bug_matrix.py` reads the `tests` table of one journal per run. |
| Why did a test fail? | `python -m tiny_test_harness <journal> --outcome failed`. Enough, except for request headers (E-15). |
| How long did large responses hold the journal (E-11)? | A one-off script compared the times of neighbouring records across 5 journals. |
| How long did the DUT wait before retrying (T7, T11, T14)? | Computed inside the tests from record times. |
| Why does T14 fail in some runs (E-16)? | A one-off script listed T14's failure messages from 75 journals, then the timeline of one. |

All the cross-run questions needed one journal per run and a separate script.
A tool that queries many journals together would have answered them directly.

Prototypes that answer these questions, and their evaluation, are in
`docs/history/analytics-evaluation.md`.

## 8. Stage 3: provisioning, renewal and recovery

### What was built

- **Gateway** (now about 1,030 lines): enrollment with a factory certificate,
  renewal before the certificate expires, and rollback if the broker rejects
  the new certificate. Bugs B-12 to B-14 can be switched on.
- **Harness:**
  - The HTTP server records each client certificate (TLS-2, TLS-4), about 40
    lines.
  - `tiny_test_harness.pki`: a CA that tests control, which issues
    certificates and signs CSRs, about 105 lines.
  - The journal removes PEM private keys, and secrets that tests name, before
    storing a record (REC-9), about 50 lines.
- **Tests:** T13 to T16 (`test_provisioning.py`), T17 as two tests, killing
  the gateway during a publish and during a download (`test_recovery.py`), and
  unit tests for REC-9 and TLS-2. After every gateway test, a fixture searches
  the stored records for any private key found in the test's files.

The specification asks for comparison tests only for T1, T3 and T10, so
stage 3 has none.

### Bugs caught

The whole suite (20 tests) was run 5 times for each of the 14 bugs.

| Bug | Caught by |
|---|---|
| B-12 `world-readable-key` | T13 (5/5) |
| B-13 `late-renewal` | T15, T16 (5/5) |
| B-14 `no-rollback` | T16 (5/5) |
| B-2 `delete-before-ack` | T1, T3, and now T17 (5/5) |
| B-7 `repeat-commands` | T9, and now T17 (5/5) |
| B-11 `restart-download` | T11, and now T17 (5/5) |
| Other stage 1 and 2 bugs | The same tests as before (5/5) |

T16 catches B-13 because a gateway that renews only after expiry never asks
for renewal within the test. T17 catches B-7 because the repeated request
starts the download again instead of returning the stored result.

In the same matrix, T14 failed in 10 of 75 runs, with and without bugs. This
was a mistake in the test, explained in E-16, and is fixed.

### Effort

| Test | Lines |
|---|---|
| T13 | 29 |
| T14 | 20 |
| T15 | 20 |
| T16 | 15 |
| T17, publishing | 12 |
| T17, downloading | 26 |

### Reliability

Each suite, with all three stages, was run 50 times without bugs, after the
fix for E-16:

| Suite | Runs | Test runs | Failures |
|---|---|---|---|
| With the harness (20 tests, about 50 s) | 50 | 1,000 | 0 |
| Without it (3 tests, about 7 s) | 50 | 150 | 0 |

The provisioning tests alone were also run 30 times after the fix, without
failures. As before, the machine was otherwise idle.

### Findings

**E-16. A flaky test was found by repetition and explained by the journal.**
T14 answers a 503, then should drop the connection of the retry. Instead, its
loop waited for a new request, so the retry stayed unanswered until the
gateway's 2 s timeout. The test then compared the wrong log event with the
wrong gap, which passed only when the random delays happened to fit. The
cause was found from the stored journals of the failed runs, without running
the test again. The harness could have prevented it: waiting for a new
request while an earlier one is still unanswered is almost always a mistake,
and could be reported.

**E-17. A natural test design records private keys, so REC-9 is needed.** T13
watches the identity directory to see the key and certificate appear. The
file watcher records file content, so without REC-9 the device key would be
in the database. With key removal turned off on purpose, T13 failed both of
its checks: the record has no `removed` attribute, and the after-test search
found the key. Keys in binary DER form, and secrets in other encodings, are
still not recognised.

**E-18. Recorded client certificates made identity checks one line each.**
T13 checks that enrollment used the factory certificate, and T15 that renewal
used the current device certificate, by its serial number.

**E-19. Requests from a killed DUT can reach the test after a restart.** In
T17, the killed gateway may already have sent its next download request. The
test skips requests recorded before the restart by comparing sequence
numbers. This works, but every test that kills a DUT during HTTP traffic has
to know to do it. Linking connections to the DUT run that made them would need
help from the operating system, so this stays a test-writing rule for now.

**E-20. Short-lived certificates replaced clock changes.** Certificates valid
for 6 seconds made T15 and T16 run in about 5 seconds each, with no fake
clock.

**E-21. The tests found no unknown bug in stage 3 either.** All stage 3 tests
passed on their first run, apart from the test mistake in E-16. E-1 remains
the only unknown gateway bug found.

## 9. Final verdict

**Continue developing the harness.** Across the three stages:

| Question | Answer |
|---|---|
| Bugs caught | All 14 known bugs, each in 5 of 5 runs, by the expected tests. Where both suites had a test (T1, T3, T10), the harness caught 3 of 3 bugs and the comparison 2 of 3. The harness tests also found one real gateway bug that nobody planted (E-1). |
| Effort | About the same number of lines per test, but the harness tests check more, such as lost acknowledgements, retry timing and cut-off downloads, which the comparison could not do without its own proxy or server. |
| Diagnosis | Consistently better. Three problems (E-2, E-3, E-16) were explained from stored journals without running anything again, and failures name what happened instead of `assert False`. |
| Reliability | 0 random failures in 1,000 test runs of the final suite. All three flaky cases seen along the way (E-2, E-3, E-16) were found by repeated runs and fixed. |
| Gaps | Each gap so far was fixed within the existing design, with small additions: waits in any order, checks that something does not happen, cut-off responses, client certificate recording and secret removal. |

The decision rule is met at every stage.

### What the evaluation does not show

- **Whether it finds unknown bugs.** One author wrote the gateway, its bugs
  and the tests. The 14 catches show that the scenarios can be expressed, and
  E-1 is the only evidence about bugs nobody knew of.
- **Whether others can use it.** Every test was written by the person who
  wrote the harness.
- **How it behaves under load or on real devices.** All runs were on an
  otherwise idle machine, over loopback.

### Recommended next steps, in order

1. **An independent trial.** Someone who did not write the harness writes
   tests for a real DUT, or for a gateway built by someone else. This
   addresses the largest caveat.
2. **Remove the traps found in this evaluation:** separate wait positions per
   MQTT topic filter (E-14), and a report when a test waits for a new request
   while an earlier one is unanswered (E-16).
3. **Send without holding the journal (E-11),** so that a slow client cannot
   stop all recording.
4. **Analysis across runs (section 7):** query many journals together, and
   show request headers in timelines (E-15).
