# Contributing

Thank you for your interest. Please know before you start: this is a hobby
project, maintained on a best-effort basis. There is no release schedule,
and replies to issues and pull requests may take a while.

New to the code? `docs/project-map.md` shows where everything is, and
suggests what to read first.

## Running the checks

Everything runs in a container, so nothing needs to be installed on your
computer except [Podman](https://podman.io/docs/installation). The test
container has Python, Mosquitto, SoftHSM2 and the other tools the checks
need.

`scripts/check.sh` runs the same checks as CI, and prints a summary:

```sh
scripts/check.sh            # what CI runs: lint, types, unit, samples, package, secrets (about 3 minutes)
scripts/check.sh quick      # lint, types and the harness tests (about a minute)
scripts/check.sh release    # CI on Python 3.11 to 3.13, plus the dependencies, the bug matrix, stability and performance (about 35 minutes)
scripts/check.sh fix        # format the code, apply safe lint fixes, and write docs/api-reference.md
scripts/check.sh lint unit  # any steps you name
scripts/check.sh --help     # every step and option
```

The steps that don't depend on each other run at the same time, each in
its own container. Each step's output is kept in `.check/<step>.log`, and
its journal in `.check/<step>.db`. A failing step shows the end of its log.
`VERBOSE=1` shows everything as it runs, one step at a time.

**If `secrets` finds something,** and it's a real secret: don't push it. If it's
already on GitHub, replace the secret first, as others may have it. If it
isn't a secret, such as a made-up key in a test, add its exact value to
`.gitleaks.toml`, with the reason.

**Single tests.** `scripts/podman-test.sh` passes its arguments to pytest:

```sh
scripts/podman-test.sh tests/test_mqtt.py -k restart
GATEWAY_KEY_STORAGE=pkcs11 scripts/podman-test.sh tests/sensor_gateway   # keys in a token
PYTHON=3.11 scripts/podman-test.sh tests/test_codec_edges.py             # another Python version
```

**Coverage.** A change to the harness must keep every module at 90% line and
branch coverage or more, from the harness's own tests in `tests/`. The
sample applications' suites don't count towards it. Most modules are near
100%, and new code should be too, in this way:
- **Test behaviour, not lines.** Name the test after what a user of the
  harness relies on, and assert on what they would see: records, outcomes,
  error messages.
- **Remove code that can't run,** rather than testing it.
- **Leave real races uncovered,** such as a socket closed during shutdown,
  unless the behaviour matters enough to make the race certain in a test.
  `docs/maintaining.md`, section 2, lists what is uncovered and why.

**Style and types.** ruff formats and lints the code, and mypy checks the
types of `src/`. The configuration is in `pyproject.toml`.

**Injected bugs.** The sample gateway has injectable bugs. Each one, and
the tests that must catch it, is declared in `tests/sensor_gateway/bugs.toml`,
and `tests/test_bug_catalogue.py` keeps that catalogue in step with the
gateway and its specification. A change that adds a bug, or changes which
tests catch one, updates the catalogue and the table in
`docs/reference-app.md`, section 7. `scripts/check.sh bugs` checks that
every bug is caught as declared. It runs nightly in CI, and takes about
8 minutes: it runs up to 6 suites at the same time (`JOBS` sets how many).

## Pull requests

- **Keep each pull request to one change**, with tests, and update the
  documentation it affects.
- **Begin the description with `Intent:`**: one line on what the change
  is for, and the issue or plan it comes from. Then describe what changed
  and why, and for a behaviour change, how you checked it. A comment, the
  evidence pack, then shows what the change touches, and the flags the
  owner will read. Its check, `evidence`, also wants the areas named
  (`Areas:`) and each flag explained (`## Explanation`); if you leave
  them out, the maintainers add them.
- **The owner approves it,** after its last push. Once approved and green,
  GitHub merges it as one squashed commit, with the pull request's title
  and description as its message.
- **Sign off every commit** under the
  [Developer Certificate of Origin](https://developercertificate.org/):
  `git commit -s` adds the `Signed-off-by` line. By signing off, you
  certify that you wrote the change, or otherwise have the right to submit
  it under the project's licence (Apache-2.0). The owner's own AI agent,
  mmikki-agent, doesn't sign off: an agent can't certify the DCO. The
  owner's approval of its pull request is the certification (decided by
  the owner on 2026-12-19).

## AI-assisted contributions

AI-assisted contributions are welcome, on the same terms as any other:
- **You are responsible for every line.** Review and understand it, run the
  tests, and be ready to explain it.
- **Say so in the pull request,** and keep any co-author lines in the
  commits.

## Reporting problems

Report bugs and ideas as GitHub issues. Report security problems privately,
as `SECURITY.md` describes, not in public issues.
