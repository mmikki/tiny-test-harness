# Evaluation: sensor gateway, stage 1

Status: stage 1 results. Stages 2 and 3 are not built yet, so this is not the
final verdict that [reference-app.md](reference-app.md), section 8, asks for.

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
