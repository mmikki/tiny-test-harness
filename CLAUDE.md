# Working in tiny-test-harness

The rules every project shares are in dev-process's
`docs/agent-rules.md`, imported here from a clone beside this one
(`git clone https://github.com/mmikki/dev-process ../dev-process` if it
is missing):

@../dev-process/docs/agent-rules.md

How a change and a release go in this project: docs/maintaining.md,
sections 3 and 4; CONTRIBUTING.md for the checks.

## This repository

- **Its checks:** `scripts/check.sh` (what CI runs), `scripts/check.sh
  quick` while working, `scripts/check.sh release` before a release.
- **The DCO:** the agent doesn't sign off; the owner's approval of its
  pull request is the certification (CONTRIBUTING.md).
