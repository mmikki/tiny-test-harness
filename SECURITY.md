# Security

## Use in test environments only

The harness is a test tool. It deliberately does things that are unsafe
outside a test environment:

- **TLS interception:** it intercepts TLS, when a test uses the MQTT
  proxy that ends TLS.
- **Certificate authorities:** it creates them and issues certificates whose
  keys are not protected.
- **Fault injection:** it injects faults and invalid protocol data.

Never point it at production systems, real users' data or real credentials.
Journals record the traffic of a test. Secrets that the harness knows about
are removed, but treat journals as confidential.

## Reporting a vulnerability

Please report vulnerabilities privately, through GitHub's private
vulnerability reporting: the repository's **Security** tab, then **Report a
vulnerability**. Don't open a public issue.

Include what is affected, how to reproduce it, and what an attacker could
do with it.

This is a hobby project, maintained on a best-effort basis. Reports are
read and handled as time allows, without promised response times. Fixes go
into the next release.

## Supported versions

Only the latest release receives fixes.
