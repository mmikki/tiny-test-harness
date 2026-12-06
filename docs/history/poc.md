# Proof of concept

> **Archived.** A working document from the concept phase, kept as it was
> written. It describes the project at that time, not today: see
> [history.md](../history.md) for what happened next, and the
> [project map](../project-map.md) for the current documentation.

Status: working PoC for trying out the design. The code and API are not final,
and building it does not replace the [tool evaluation](../requirements.md#6-evaluating-existing-tools).

## What it does

The [example uploader](../../examples/telemetry_uploader/uploader.py) reads JSON
files that another application leaves in a spool directory, and sends each one
to a REST API. It deletes a file only after a 2xx response, and otherwise tries
again. It runs as a separate process and contains no harness code.

The tests play both the other application and the cloud, and control every
step:

```python
def test_uploads_file_and_deletes_it(http_server1, spool, uploader):
    uploader.start(url(http_server1))
    spool.write("001.json", SAMPLE)

    connection = http_server1.wait_for_connection()
    request = http_server1.wait_for_http_request()
    assert request.connection_id == connection.id
    assert request.json() == SAMPLE

    request.respond(202)
    spool.wait_for_change("001.json", "deleted")
```

The HTTP and file channels work the same way. A `wait_for_...` call returns the
next matching record on the channel. Test actions, such as `write()` and
`respond()`, are recorded before they take effect.

Everything is stored in SQLite: what the server and the file watcher observed,
the test's actions, the result of each wait, and each test's outcome. Each
record is committed before a wait can return it.

| Module | Purpose |
|---|---|
| [journal.py](../../src/tiny_test_harness/journal.py) | Stores records and test results in SQLite, and upgrades older databases. |
| [channel.py](../../src/tiny_test_harness/channel.py) | Provides the waiting logic that all channels share. |
| [http_server.py](../../src/tiny_test_harness/http_server.py) | Provides the HTTP server, with optional TLS. |
| [files.py](../../src/tiny_test_harness/files.py) | Watches and changes a directory. |
| [pytest_plugin.py](../../src/tiny_test_harness/pytest_plugin.py) | Creates one journal per pytest run, and stores each test's outcome. |
| [\_\_main\_\_.py](../../src/tiny_test_harness/__main__.py) | Shows a run's tests, outcomes and records. |

The [uploader tests](../../tests/test_telemetry_uploader.py) cover HTTP, HTTPS, an
untrusted server, an error response, a dropped connection, and sending two files
over one connection. The [harness tests](../../tests/test_harness.py) cover the
harness itself.

## Running it

This needs Python 3.11 or later. On Debian and Ubuntu, `venv` may need the
matching `python3-venv` package.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[test]'
.venv/bin/python -m pytest
.venv/bin/python -m tiny_test_harness                   # the latest run
.venv/bin/python -m tiny_test_harness --outcome failed  # only its failed tests
```

Records go to `harness.db` in the repository root, and each run is added to it.
To use another file, set `TTH_JOURNAL` when running the tests, and pass the same
path to the other commands. Older database versions are upgraded automatically.

A test's outcome is `passed`, `failed`, `error` or `skipped`. `error` means
that the test proved nothing about the DUT, because the harness failed or the
test's setup broke. Outcomes are classified by cause, not by when the problem
was detected. For example, a DUT crash noticed while cleaning up after a test
is a failure.

The database can also be queried directly:

```sql
SELECT test_id, message FROM tests WHERE outcome = 'failed';
```

## Findings

On 2026-12-03, the project owner decided the following:

- Tests control everything (F-1).
- Files become a channel (F-6).
- Test results are stored (F-8).
- A response counts as sent once it is written to the socket (F-5).
- The PoC keeps a simple rule for waits (F-11).
- MQTT starts in client mode, with a Mosquitto broker.

| ID | Finding | Status |
|---|---|---|
| F-1 | Step-by-step control makes tests easy to read, but the test must answer every request. A slow test can make the client time out. | **Decided:** tests control everything, with no automatic responses. |
| F-2 | Connections and requests need separate waits, because one connection can carry several requests. Each request identifies its connection. | Implemented, and described in the architecture. |
| F-3 | "Wait for the next one" needs a position in the journal. Moving that position forward does not remove records, so this fits EXP-4. | Implemented for all channels. |
| F-4 | A step-by-step wait needs a time limit that starts when it is called. A requirement on the DUT's speed must be measured between records. | The architecture now describes both. |
| F-5 | If a response were recorded after sending, the client's reaction could come first in the journal. | **Decided:** a response counts as sent once it is written to the socket. The journal accepts no other records during the write, so the order stays correct. Sends time out after 5 s. The same rule applies to file actions. |
| F-6 | Writing a telemetry file is what triggers the upload, so the timeline needs to show it. | **Decided** and implemented as a file channel. |
| F-7 | Failures that a test *expects* need their own calls. Otherwise, a passing test leaves a failed expectation in the journal. | Implemented for TLS handshakes. |
| F-8 | Without stored outcomes, the database alone cannot show whether a test passed. | **Decided** and implemented. Individual `assert` statements are still not stored, but the failure message is. |
| F-9 | Saving each record immediately is simpler than D-2 and loses less if the harness crashes. In one run of 5,000 records with 1 KiB bodies on one development computer, writes took a median of 0.04 ms, a 99th percentile of 0.07 ms and at most 8 ms. | Open. Test with sustained parallel traffic and slower disks. |
| F-10 | `h11` gives us control of the socket. It also enforces valid HTTP, so deliberately broken responses would have to bypass it. | Open, until work on HTTP-5 starts. |
| F-11 | Waits skip records that do not match. For example, waiting for `002.json` to be deleted before `001.json` would skip the deletion of `001.json`. | **Decided:** keep this simple rule in the PoC. A production version needs stricter checks, such as strict order and counts (EXP-9). |
| F-12 | pytest and the database can count a test differently. pytest reports a failure during cleanup as an error, in addition to the test's own result. The database classifies by cause, so a DUT crash found during cleanup is a failure. | Open. Treat the database as the authority, and explain the difference to users. |
| F-13 | `names()` reads the directory directly, and its result is not recorded. | Open. Either record such checks, or replace them with waits. |

F-9 measures journal writes only, so it does not show that QUA-1 or QUA-2 is
met. SQLite uses `synchronous=NORMAL` in WAL mode. Committed records should
survive a crash of the harness process, but a power failure or operating system
crash could lose the latest ones.

## Checks

- All 22 tests passed in each of 25 consecutive runs, on Linux with
  Python 3.14.
- Five bugs were added to a copy of the uploader, one at a time: deleting a file
  before the response, ignoring error responses, not verifying the server's
  certificate, opening a connection for each file, and exiting on error. The
  uploader tests caught all five. In the last case, the database recorded three
  failed tests, while pytest reported three failures and three errors (F-12).
- When the database was made unusable during a run, pytest exited with code 3
  (internal error), and the run was not marked as finished.
- A test upgrades a version 1 database and checks that its records are kept.
- When a client resets its connection, or stops reading over TCP or TLS, the
  response fails within the send time limit. The failure is recorded as
  `http.send_failed`. The first version of this check found that the time limit
  did not work with TLS, which would have frozen the harness.

These checks used a local process. They say nothing about real hardware or
networks, where timing will vary more.

## Known limits

- **Not included:** mutual TLS, schema validation, logs, MQTT, PostgreSQL,
  inconclusive results, and run and version details (REC-4).
- **Secrets are not removed (REC-9).** Use only test data without real
  credentials.
- **HTTP recording:** request headers and bodies are stored, but not the
  original bytes. A request is recorded and timestamped only once it is
  complete. If it is invalid, only the error is stored. Bodies are limited to
  16 MiB.
- **HTTP disconnects:** while a request is waiting for its response, the harness
  does not notice if the client disconnects. A successful send does not prove
  that the client received the response. Sends have a time limit of 5 s, and
  the journal accepts no other records while a send is in progress.
- **Files:** only local directories can be used. They are checked every 10 ms,
  and content is stored up to 1 MiB. Longer content is truncated and marked as
  such.
- **One process:** a run uses one journal in one pytest process, so pytest-xdist
  is not supported. All of a run's records stay in memory until the run ends.

## Next step: the sensor gateway

The uploader is too simple to show whether the harness is worth building. The
[sensor gateway](../reference-app.md) is a more realistic application with known
bugs that can be switched on. Its first stage is built, and the results are in
[evaluation.md](evaluation.md). Tests run in a Podman container
(`scripts/podman-test.sh`).
