# Contributing

Thank you for your interest. Please know before you start: this is a hobby
project, maintained on a best-effort basis. There is no release schedule,
and replies to issues and pull requests may take a while.

## Running the tests

Everything runs in a container, so nothing needs to be installed on your
computer except [Podman](https://podman.io/docs/installation). The test
container has Python, Mosquitto, SoftHSM2 and the other tools the tests need.

```sh
scripts/podman-test.sh                       # all tests
scripts/podman-test.sh tests/test_mqtt.py    # some of them; arguments go to pytest
scripts/coverage.sh                          # the harness's coverage, with the 90% gate
GATEWAY_KEY_STORAGE=pkcs11 scripts/podman-test.sh tests/sensor_gateway   # keys in a token
PYTHON=3.11 scripts/podman-test.sh           # another Python version (3.11 to 3.13)
scripts/check-package.sh                     # build the package, install it, run a smoke test
```

**Style and types.** The code is formatted and linted with ruff, and type
checked with mypy. The configuration is in `pyproject.toml`, and CI checks
both:

```sh
podman run --rm -v "$PWD:/work:Z" localhost/tiny-test-harness-test:py3.13 \
    sh -c "ruff format src tests examples scripts && ruff check src tests examples scripts && mypy"
```

**Coverage.** A change to the harness must keep every module at 90% line and
branch coverage or more, from the harness's own tests in `tests/`. The
sample applications' suites don't count towards it.

**The sample applications** have injectable bugs (`GATEWAY_BUGS`), and
`scripts/bug_matrix.py` checks that the tests catch each one. A change to
the gateway or its tests should keep that true.

## Pull requests

- **Keep each pull request to one change**, with tests, and update the
  documentation it affects.
- **Describe what changed and why.** For a behaviour change, also describe
  how you checked it.
- **Sign off every commit** under the
  [Developer Certificate of Origin](https://developercertificate.org/):
  `git commit -s` adds the `Signed-off-by` line. By signing off, you
  certify that you wrote the change, or otherwise have the right to submit
  it under the project's licence (Apache-2.0).

## AI-assisted contributions

AI-assisted contributions are welcome, on the same terms as any other:
- **You are responsible for every line.** Review and understand it, run the
  tests, and be ready to explain it.
- **Say so in the pull request,** and keep any co-author lines in the
  commits.

## Reporting problems

Report bugs and ideas as GitHub issues. Report security problems privately,
as `SECURITY.md` describes, not in public issues.
