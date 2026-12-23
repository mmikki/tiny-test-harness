# Reference application: sensor gateway

Status: all three stages are built (`examples/sensor_gateway/`, tests in
`tests/sensor_gateway/`). Results
are in [evaluation.md](history/evaluation.md).

## 1. Purpose

The sensor gateway is a sample IoT application for evaluating the harness in
realistic conditions. It uses x509 certificates, HTTPS, MQTT over TLS and
files, which is about the minimum for a production IoT application. It is not
production code. It is written in Python so that it is easy to read.

A test tool can look more useful than it is when the test scenarios are simple.
The gateway therefore includes behaviour that is hard to test:

- retries with random delays;
- state that must survive restarts;
- background messages mixed with the ones a test is waiting for;
- certificates that expire;
- actions that span several channels.

It also contains known bugs that can be switched on (section 7). This lets us
measure which bugs the tests actually catch.

## 2. Overview

```mermaid
flowchart LR
    SENSOR["Sensor process<br/>played by the test"] -->|"reading files"| SPOOL[("Spool directory")]
    SPOOL --> GW["Sensor gateway<br/>DUT"]
    GW <-->|"state files"| STATE[("State directory")]
    GW <-->|"HTTPS, mutual TLS"| PROV["Provisioning service<br/>harness HTTP server"]
    GW <-->|"HTTPS, mutual TLS"| UPD["Update server<br/>harness HTTP server"]
    GW <-->|"MQTT, mutual TLS"| BROKER["Mosquitto"]
    BROKER <-->|"MQTT"| CLOUD["Cloud application<br/>harness MQTT client"]
```

| Role | Played by |
|---|---|
| Sensor process | The test, through a file channel on the spool directory |
| Gateway | The DUT, started as a separate process |
| Provisioning service and update server | The test, through harness HTTP servers |
| MQTT broker | Mosquitto, started by the harness |
| Cloud application | The test, through the harness MQTT client |
| Certificate authority | The test. It signs the gateway's certificate requests. |

## 3. Configuration

The gateway reads a JSON file given with `--config`. Tests shorten all time
values so that scenarios run in seconds.

| Field | Meaning | Default |
|---|---|---|
| `device_id` | The gateway's identity, used in topics and certificates | Required |
| `spool_dir` | Where the sensor process leaves readings | Required |
| `state_dir` | Where the gateway keeps its own files (section 4) | Required |
| `ca_file` | Trusted CAs for the servers and the broker | Required |
| `factory_cert`, `factory_key` | The identity used only for enrollment | Required without a device certificate |
| `provisioning_url` | Base URL of the provisioning service | Required without a device certificate. Without it, the gateway never renews. |
| `batch_max_readings` | Maximum readings per published batch | 10 |
| `batch_interval` | Longest time a reading waits for a batch, in seconds | 5 |
| `status_interval` | How often the status is republished, in seconds | 30 |
| `backoff_base`, `backoff_max` | Limits for retry delays, in seconds | 1, 60 |
| `keepalive` | MQTT keep-alive, in seconds. The broker can override it in its CONNACK. | 30 |
| `connect_timeout` | Time limit for the TCP connection and TLS handshake to the broker, and for each acknowledgement the gateway waits for: CONNACK, SUBACK, a batch's PUBACK, and the offline status's PUBACK when stopping. In seconds. | 5 |
| `subscribe_attempts` | Command subscription attempts on one connection before reconnecting | 6 |
| `max_spool_files` | Readings kept while offline before the oldest are dropped | 1000 |
| `http_timeout` | Time limit for each HTTPS connection, TLS handshake and read, in seconds | 10 |
| `renew_fraction` | Renew when less than this fraction of the certificate's lifetime is left | 0.33 |
| `key_storage` | Where the private keys are kept: `file`, or `pkcs11` for a PKCS#11 token (see "Key storage") | `file` |
| `pkcs11_module`, `pkcs11_token`, `pkcs11_pin_file` | The PKCS#11 library, the token's label, and a file that holds the user PIN | Required with `pkcs11` |
| `pkcs11_provider`, `pkcs11_quirks` | The pkcs11-provider module for OpenSSL, if not found automatically, and its module quirks | Found automatically; none |

## 4. State directory

```text
state/
  identity/
    device.key        private key, mode 0600
    device.crt        certificate chain from the provisioning service
    mqtt.json         broker host and port from the provisioning service
    previous/         the identity before the last renewal
  config.json         settings installed by a bundle
  dropped.json        number of readings dropped while offline
  pending_batch.json  the batch sent but not yet acknowledged
  commands.json       results of the last 100 commands, by request ID
  downloads/          partial downloads (*.part)
  firmware/           installed firmware bundles
```

Every file in the state directory is written to a temporary file and then
renamed, so a crash never leaves a partly written file. The exception is a
partial download, `downloads/<sha256>.part`, which grows as data arrives so
that a later attempt can resume it.

## 5. Behaviour

The gateway is built in three stages. Each stage is useful on its own and comes
with its tests and known bugs.

### Stage 1: Telemetry

In stage 1, the test provides the device certificate in the state directory.

**Readings.** The sensor process writes one reading per `*.json` file in the
spool directory, for example:

```json
{"sensor": "temp1", "time": "2026-12-03T10:15:00Z", "value": 21.5}
```

The gateway reads files in name order. An invalid file is moved to
`spool/rejected/`, and the gateway logs `reading_rejected`.

**Batches.** The gateway publishes up to `batch_max_readings` readings at a
time, or whatever has arrived within `batch_interval`. Each batch goes to
`devices/{id}/telemetry` with QoS 1:

```json
{"batch_id": "9f2c41d07a6b3e85", "readings": [...]}
```

`batch_id` is derived from the names of the files in the batch. Files are
deleted only after the broker acknowledges the batch.

Before sending a batch, the gateway stores its ID and files in
`pending_batch.json`. If the acknowledgement does not arrive, for example
because the connection is lost, the gateway sends exactly that batch again
first, with the same ID, even if more readings have arrived. If the
connection stays open but the PUBACK does not arrive within
`connect_timeout`, the gateway disconnects with reason code `0x04`, so the
broker publishes its will, and connects again: MQTT sends a message again
only on a new connection. The cloud can
then recognise the duplicate. If some of the batch's files have been dropped
meanwhile, the content has changed, so the batch gets a new ID.

**Offline.** If the broker cannot be reached, readings stay in the spool
directory. If there are more than `max_spool_files`, the oldest are deleted.
The gateway adds them to the dropped count and logs `readings_dropped`.

**Status.** When connected, and every `status_interval`, the gateway publishes a
retained message to `devices/{id}/status` with QoS 1:

```json
{"state": "online", "version": "1.0.0", "dropped": 0, "certificate_expires": "2027-01-01T00:00:00Z", "commands": "available"}
```

`commands` is `available` once the broker has granted the command
subscription, and `unavailable` while it is refused (stage 2). The first status
on a connection waits for the first SUBACK, so it is never sent before the
gateway knows.

Its will is a retained `{"state": "offline"}` on the same topic, so the broker
publishes that if the gateway disappears. When it stops cleanly, on SIGTERM, it
publishes the same message itself before disconnecting. It waits at most
`connect_timeout` for that message's PUBACK.

**Reconnecting.** After a failed connection, the gateway waits a random time
between 0 and `min(backoff_max, backoff_base * 2^attempt)` seconds. `attempt`
goes back to 0 after a successful connection. Each failure is logged with its
reason and delay.

### Stage 2: Commands and downloads

**Command subscription.** After the broker accepts the connection, the
gateway subscribes to `devices/{id}/commands` with QoS 1, and waits up to
`connect_timeout` seconds for the SUBACK. A subscription is never assumed to
have worked: if it fails, the broker discards every command, because nothing
subscribes to the topic.

- **Granted,** with any QoS: the gateway logs `subscribed`, with the granted
  QoS and the attempt number. The status says `"commands": "available"`.
- **Refused or lost:** the SUBACK has a reason code of `0x80` or more, or
  doesn't arrive in time. The gateway logs `subscription_failed` as a
  warning, with the reason, the attempt number and the delay. It stays
  connected and keeps sending telemetry, and its status says
  `"commands": "unavailable"`. It subscribes again after a delay computed as
  for reconnecting: a random time between 0 and
  `min(backoff_max, backoff_base * 2^attempt)`.
- **After `subscribe_attempts` failures on one connection:** the last
  failure is logged as an error, with `"action": "reconnect"`. The gateway
  then disconnects with reason code `0x04` (Disconnect with Will Message), so
  the broker publishes the offline will, and connects again as after a lost
  connection. The count starts again on each connection.

This combines two strategies. Staying connected keeps telemetry flowing
through a temporary refusal. Reconnecting after repeated failures recovers
from broker state that only a new session clears.

A command looks like this:

```json
{"request_id": "c-1001", "command": "install_bundle", "args": {...}}
```

Replies go to `devices/{id}/responses` with QoS 1, and repeat the request ID:

```json
{"request_id": "c-1001", "status": "done", "detail": "..."}
```

`status` is `accepted`, `done` or `failed`. `get_diagnostics` adds a
`diagnostics` object to its reply.

| Command | Arguments | Effect |
|---|---|---|
| `set_batch_interval` | `{"seconds": 2}` | Changes the interval, and keeps it in `config.json`. |
| `get_diagnostics` | `{}` | Replies with the spool size, the dropped count, the certificate's expiry time and the uptime. |
| `install_bundle` | `{"url", "sha256", "size", "target"}` | Downloads and installs a bundle, as described below. `target` is `config` or `firmware`. |

If a request ID has been seen before, the command is not run again. The gateway
sends the stored result instead, and logs `command_repeated`. Unknown commands
fail. A message that is not a valid command has no request ID to reply to, so
the gateway only logs `command_invalid`.

Replies are published once. If one is lost with the connection, the cloud can
repeat the request to get the stored result. A command that was `accepted` but
not finished when the gateway stopped is stored as `failed`, with the detail
`interrupted by a restart`, when it starts again.

`config.json` may contain only these settings: `batch_max_readings`,
`batch_interval`, `status_interval` and `max_spool_files`. Each must be a
positive number. If `config.json` is invalid when the gateway starts, it logs
`config_invalid` and exits with code 2.

**Installing a bundle.**

1. The gateway replies `accepted`.
2. It downloads the URL over HTTPS, using mutual TLS with its device
   certificate, into `downloads/<sha256>.part`. If a partial download exists,
   it asks only for the missing part with a `Range` header. It accepts either
   `206` (append) or `200` (start again). A `206` for another range discards
   the partial download. Any other `4xx` fails the command.
3. On `429`, it waits for the time in `Retry-After`. On `5xx` or a broken
   connection, it retries with backoff. Every request counts as an attempt,
   and the command fails after five. The partial download is kept, so a
   later command for the same bundle continues it.
4. It checks the size and SHA-256 hash. If they do not match, it deletes the
   download and replies `failed`.
5. A `config` bundle must be a valid `config.json` (see above). It replaces
   `config.json` and takes effect immediately. A `firmware` bundle is stored as
   `firmware/<sha256>.bin`.
6. The gateway replies `done`.

### Stage 3: Provisioning and renewal

**Enrollment.** If the gateway has no device certificate when it starts, it:

1. creates an EC P-256 key with mode 0600, and a certificate request (CSR) whose
   common name is the device ID;
2. sends the CSR to `{provisioning_url}/v1/enroll` as `application/pkcs10`,
   using mutual TLS with the factory certificate;
3. receives `{"certificate": "<PEM chain>", "mqtt": {"host": ..., "port": ...}}`;
4. checks that the certificate matches its key and device ID, stores it, and
   connects to the broker.

After a `4xx` response, it logs `enrollment_rejected` and retries only every
`backoff_max` seconds. After a `5xx` response, a connection error or a reply it
cannot use, it logs `enrollment_failed` and retries with backoff. It uses the
same key and CSR for every attempt.

**Renewal.** When less than `renew_fraction` of the certificate's lifetime is
left, the gateway:

1. creates a new key and CSR;
2. sends the CSR to `{provisioning_url}/v1/renew`, using its current device
   certificate;
3. moves the old identity to `previous/`, stores the new one, and reconnects to
   the broker.

A failed renewal is logged as `renewal_failed` and retried with backoff,
while the gateway stays connected with its current certificate.

The broker counts as rejecting the new certificate if the first connection
attempt with it fails for any reason other than a refused TCP connection. The
gateway then restores the previous identity, logs `renewal_rolled_back`, and
connects with it. It tries to renew again after `backoff_max` seconds. Tests
use certificates that are valid for a few seconds, instead of changing the
clock.

### TLS policy

Every TLS connection the gateway makes, to the provisioning service, the
update server and the broker, follows one strict policy. It is an example of
what a security team could require:

| Setting | Allowed |
|---|---|
| Version | TLS 1.3 only |
| Cipher suite | `TLS_AES_256_GCM_SHA384` only (AES-256-GCM, as CNSA 2.0 requires) |
| Key exchange | `X25519MLKEM768` only: hybrid post-quantum key exchange |
| Signatures | `ecdsa_secp256r1_sha256`, `ecdsa_secp384r1_sha384`, `ed25519`, `rsa_pss_rsae_sha256`, `rsa_pss_rsae_sha384` |

A server that cannot meet the policy is refused, and the refusal is logged
like any other connection failure.

Python's `ssl` module can set only the minimum version, so the gateway sets
that in code. The rest of the policy is in an OpenSSL configuration file,
`examples/sensor_gateway/tls.cnf`, as an embedded Linux image would set it
for the whole system.

A server without post-quantum key exchange would also be refused. A real
policy might allow `x25519` as a fallback during a transition period.

### Key storage

The gateway keeps its private keys in files, or in a PKCS#11 token
(`key_storage`). A token is the usual way to protect device keys: PKCS#11 is
the standard interface in front of a TPM, OP-TEE or a secure element. Tests
use SoftHSM2, a software token, behind the same interface.

**With a token:**
- **New keys:** every key the gateway creates, at enrollment and at each
  renewal, is generated in the token, as an EC P-256 key that is sensitive
  and not extractable. The certificate request is signed in the token.
- **What's on disk:** `device.key` holds only the key's PKCS#11 URI, in the
  PEM format of OpenSSL's pkcs11-provider. No private key is ever written to
  disk. The factory key can be in the token too: `factory_key` is then such
  a URI file.
- **Using the keys:** every TLS connection reaches the token key through
  OpenSSL's pkcs11-provider. That covers the broker, the provisioning
  service and the update server.
- **Which keys are kept:** the current key, and the previous one for
  rollback (stage 3). When a renewal is stored, the key before the previous
  one is deleted from the token. When a new key is rejected or not used, it
  is deleted too.

### Time limits

A peer that accepts a connection and then says nothing must not stop the
gateway. Every wait has a limit:

| Wait | Limit | What happens then |
|---|---|---|
| TCP connection and TLS handshake to the broker | `connect_timeout` | The attempt fails; reconnect with backoff. |
| CONNACK | `connect_timeout` | The attempt fails; reconnect with backoff. |
| SUBACK | `connect_timeout` | The subscription failed (stage 2). |
| A batch's PUBACK | `connect_timeout` | Disconnect, and connect again (stage 1, "Batches"). |
| Any packet on an open connection | `keepalive`: a PINGREQ after `keepalive` seconds of silence, and the PINGRESP within `keepalive` more | The connection is lost; reconnect. |
| The offline status's PUBACK when stopping | `connect_timeout` | Disconnect and exit anyway. |
| Each HTTPS connection, TLS handshake and read | `http_timeout` | Enrollment, renewal or the download fails, and is retried as specified. |

`http_timeout` applies to each read, not to a whole download, so a slow but
steady download is not cut off. Scenarios T32 to T35 check each limit with a
silent peer.

### Logs

The gateway writes one JSON object per line to stderr:

```json
{"time": "2026-12-03T10:15:00.123Z", "level": "info", "event": "batch_published", "batch_id": "9f2c41d07a6b3e85", "readings": 10}
```

| Event | When |
|---|---|
| `started`, `stopping` | The process starts or stops. |
| `reading_rejected`, `readings_dropped` | A reading is invalid or dropped. |
| `mqtt_connected`, `mqtt_connect_failed` | A connection attempt succeeds or fails. Failures include the reason, the attempt number and the next delay. |
| `mqtt_disconnected` | An open connection was lost or ended by the gateway. Includes the reason and the delay before reconnecting. |
| `subscribed`, `subscription_failed` | The broker granted the command subscription, or it was refused or its SUBACK was lost (stage 2). |
| `batch_sent` | A batch was handed to the MQTT client. Includes its ID and files. |
| `batch_published` | The broker acknowledged a batch. |
| `command_received`, `command_finished` | A command starts or ends. `command_finished` includes the status and detail. |
| `command_repeated`, `command_invalid` | A request ID was seen before, or a message is not a valid command. |
| `download_retry`, `bundle_installed` | A download is retried, or a bundle is installed. |
| `enrolled`, `enrollment_rejected`, `enrollment_failed` | Enrollment succeeds, is rejected, or fails in another way. |
| `renewal_started`, `renewed`, `renewal_failed`, `renewal_rolled_back` | A renewal attempt starts (with its attempt number), succeeds, fails, or is reversed. |
| `config_invalid` | The configuration cannot be used. The gateway exits with code 2. |
| `internal_error` | The gateway caught an error that is a bug in itself. |

`mqtt_disconnected` and `batch_sent` were added while writing the stage 1
tests, `command_repeated`, `command_invalid` and `internal_error` while
building stage 2, and `enrollment_failed` and `renewal_failed` in stage 3.
Without `batch_sent`, a test cannot tell whether the gateway has tried to
publish while the broker's acknowledgements are held back.

The gateway's log contract (LOG-4), `examples/sensor_gateway/log-events.toml`,
gives each event's level and fields, and every test checks the log against it.
Tests may rely on these events and their fields, but not on any other output.

## 6. Test scenarios

| ID | Stage | Scenario | Channels |
|---|---|---|---|
| T1 | 1 | Readings are published in batches, and their files are deleted only after the broker's acknowledgement. | Files, MQTT |
| T2 | 1 | An invalid reading is rejected, and the others are still published. | Files, MQTT, logs |
| T3 | 1 | A batch's acknowledgement is lost with the connection, and more readings arrive while offline. Afterwards, every reading arrives, and any duplicate has the same batch ID. A second variant restarts the broker. | Files, MQTT, logs, network faults |
| T4 | 1 | When the spool limit is exceeded, the oldest readings are dropped and counted in the status. | Files, MQTT |
| T5 | 1 | The status is retained. The will publishes `offline` when the gateway is killed, and a clean stop publishes it too. | MQTT, DUT control |
| T6 | 1 | With a broker certificate that is untrusted, for the wrong host, expired or not yet valid, nothing is published, and the reason is logged. | MQTT, logs |
| T7 | 1 | Retry delays grow, stay within their limits and vary. The proxy measures the actual delays and compares them with the logged ones. | Logs, network faults |
| T8 | 2 | `set_batch_interval` and `get_diagnostics` reply with the same request ID and take effect. | MQTT |
| T9 | 2 | A repeated command is not run again. | MQTT, files |
| T10 | 2 | Installing a config bundle works from start to finish: command, HTTPS download, `config.json`, `done` reply, and the new setting in use. | MQTT, HTTP, files |
| T11 | 2 | An interrupted download resumes with `Range`, and `Retry-After` is respected. | HTTP, files |
| T12 | 2 | A hash mismatch makes the command fail, and nothing is installed. | MQTT, HTTP, files |
| T13 | 3 | First start: the CSR and key are correct, and MQTT then uses the new certificate. | HTTP, files, MQTT |
| T14 | 3 | Rejected enrollment and server errors are retried as specified. | HTTP, logs |
| T15 | 3 | A short-lived certificate is renewed before it expires. | HTTP, MQTT, files |
| T16 | 3 | If the broker rejects the new certificate, the previous identity is restored. | HTTP, MQTT, files, logs |
| T17 | 1–2 | After the gateway is killed during a publish or download and restarted, nothing is lost or duplicated. | All |
| T18 | 2 | A message that is not a valid command is logged as `command_invalid` and gets no reply, and the next valid command still works. | MQTT, logs |
| T19 | 2 | Invalid settings in `config.json` make the gateway log `config_invalid` and exit with code 2, without connecting. | Files, logs, DUT control |
| T20 | 3 | A failed renewal is logged and retried with backoff, while the gateway stays connected with its current certificate. | HTTP, logs, files |
| T21 | 3 | On HTTPS and MQTT, the gateway offers exactly its TLS policy (section 5), and the policy's version, cipher suite and group are agreed. It refuses a server that allows only TLS 1.2. Checked from the ClientHello and ServerHello. | HTTP, network |
| T22 | 3 | Seen in the MQTT packets: the gateway connects with MQTT 5.0, its device ID, the configured keep-alive, a clean start and a retained QoS 1 `offline` will. It subscribes to its commands with QoS 1, and publishes its status retained with QoS 1. No packet breaks the specification. | MQTT packets |
| T23 | 3 | When the broker refuses the connection (CONNACK "Not authorized", sent by the test), the gateway logs `mqtt_connect_failed` with the broker's reason, and connects again. | MQTT packets, logs |
| T24 | 2 | A refused command subscription is logged and retried on the same connection. Meanwhile, the status says commands are unavailable and telemetry still reaches the cloud. Once it is granted, the status says available and commands work. | MQTT packets, logs |
| T25 | 2 | After six failed subscription attempts, the last one is logged as an error. The gateway disconnects with reason code `0x04`, so the cloud sees the offline will, and then reconnects and subscribes. The retry delays are measured from the SUBSCRIBE packets and compared with the logged ones. | MQTT packets, logs |
| T26 | 2 | A lost SUBACK counts as a failure after `connect_timeout`, and the subscription is retried. | MQTT packets, logs |
| T27 | 1 | When the server disconnects the gateway with "Server shutting down" (`0x8B`, sent by the test), the gateway logs `mqtt_disconnected` with that reason and reconnects after a short delay. | MQTT packets, logs |
| T28 | 2 | A command delivered again with DUP set, as QoS 1 allows, is not run again: the gateway logs `command_repeated` and resends the stored result. | MQTT packets, logs |
| T29 | 1 | When the CONNACK sets a Server Keep Alive of 1 s, the gateway pings every second instead of every `keepalive` seconds. Measured from the PINGREQ packets. | MQTT packets |
| T30 | 3 | With keys in a token: at first start, the gateway generates its key in the token. The key is sensitive, never extractable and generated in the token (`CKA_LOCAL`). No private key is in any of the gateway's files. The CSR, the certificate and the token hold the same public key, and TLS works with it. | Token, HTTP, MQTT |
| T31 | 3 | With keys in a token: after a renewal, the token holds the new key and the previous one. After a renewal that is rolled back, the rejected key and the key before it are deleted. | Token, HTTP, MQTT, files |
| T32 | 1 | When the network goes silent without closing the connection, the gateway notices within twice `keepalive`, and each new attempt gives up after `connect_timeout` in the TLS handshake. Once the network is back, it goes online. A stop while the network is silent takes about `connect_timeout`, and the broker's will still tells the cloud. | Network faults, logs, DUT control |
| T33 | 1 | A CONNACK that never arrives fails the attempt after `connect_timeout`, and the gateway connects again. | MQTT packets, logs |
| T34 | 1 | A PUBACK that never arrives, on a connection that stays open, makes the gateway disconnect after `connect_timeout` with reason code `0x04` and send the same batch, with the same ID, on a new connection. | MQTT packets, logs, files |
| T35 | 2–3 | A provisioning service or update server that accepts the request and never answers: enrollment and the download each give up after `http_timeout`, retry, and succeed when answered. | HTTP, logs |
| Tour | – | Normal operation from first start to a clean stop: enrollment, online, telemetry, a command, a config bundle, renewal and stop. It also checks the installation sequence and its timing, and a data budget for the whole tour. Written to be drawn as a sequence diagram (`docs/sequence-diagrams.md`). | All |

T18 to T20 were added after the coverage report showed that no test triggered
`command_invalid`, `config_invalid` or `renewal_failed`
(`docs/history/analytics-evaluation.md`). T32 to T35 were added after a
review of every wait in the gateway found that none of the time limits was
tested, and that a lost PUBACK stopped telemetry for good while the
connection stayed open. `internal_error` is still untriggered: it reports a
bug in the gateway, so no correct test path should reach it.

## 7. Known bugs

Bugs are switched on with the environment variable `GATEWAY_BUGS`, as a
comma-separated list of names. Without it, the gateway is meant to be correct.
The Stage column says in which stage the bug was added: B-16 to B-22 were
added in stage 3 or later, although some concern earlier features.

| ID | Name | Effect | Stage | Caught by |
|---|---|---|---|---|
| B-1 | `no-hostname-check` | Does not check server host names, for HTTPS or MQTT. | 1 | T6 |
| B-2 | `delete-before-ack` | Deletes readings when publishing, before the acknowledgement. | 1 | T1, T3, T17, T34 |
| B-3 | `random-batch-id` | Gives a resent batch a new ID, so duplicates cannot be recognised. | 1 | T3, T34 |
| B-4 | `no-jitter` | Retries without random variation. | 1 | T7 |
| B-5 | `unbounded-spool` | Never drops readings. | 1 | T4 |
| B-6 | `status-not-retained` | Publishes the status without the retain flag. | 1 | T5, T22 |
| B-7 | `repeat-commands` | Runs repeated commands again. | 2 | T9, T17, T28 |
| B-8 | `skip-hash-check` | Installs bundles without checking the hash. | 2 | T12 |
| B-9 | `non-atomic-install` | Writes `config.json` in place. | 2 | T10 |
| B-10 | `ignore-retry-after` | Retries a `429` response immediately. | 2 | T11 |
| B-11 | `restart-download` | Ignores partial downloads. | 2 | T11, T17 |
| B-12 | `world-readable-key` | Creates private keys with mode 0644. | 3 | T13 |
| B-13 | `late-renewal` | Renews only after the certificate has expired. | 3 | T15, T16, T20, T31, the tour |
| B-14 | `no-rollback` | Keeps a certificate that the broker rejected. | 3 | T16, T31 |
| B-15 | `legacy-tls` | Ignores the TLS policy. It offers TLS 1.0 to 1.3, cipher suites without forward secrecy, and SHA-1 signatures. Every connection still works, because the servers choose TLS 1.3. | 3 | T21 only |
| B-16 | `ignore-suback` | Assumes that the command subscription worked, without reading the SUBACK. This is how the gateway first behaved. | 3 | T24, T25, T26 |
| B-17 | `lose-connack-reason` | Logs "connection closed before CONNACK" when the broker refuses the connection, instead of the broker's reason. This is how the gateway first behaved. | 3 | T23 |
| B-18 | `key-generated-outside` | With keys in a token: creates each key in memory and then puts it into the token. Everything works, but the key existed outside the token. | 3 | T30, T31 |
| B-19 | `no-connack-timeout` | Waits for the CONNACK without a time limit. | 3 | T33 |
| B-20 | `no-puback-timeout` | Waits for a batch's PUBACK without a time limit, so telemetry stops while the connection stays open. This is how the gateway first behaved. | 3 | T34 |
| B-21 | `no-http-timeout` | Makes HTTPS requests without a time limit. | 3 | T35 |
| B-22 | `no-stop-timeout` | When stopping, waits for the offline status's PUBACK without a time limit. | 3 | T32 |

B-12 concerns key files, so it applies only with `key_storage` `file`.

The whole gateway suite also runs with every key in a token:
`GATEWAY_KEY_STORAGE=pkcs11 scripts/podman-test.sh tests/sensor_gateway`.

B-4 and B-9 were expected to be hard to catch. Both are caught reliably:
- **B-4:** the proxy measures the actual retry delays.
- **B-9:** T10 checks that `config.json` was replaced by another file.

The evaluation explains both (`docs/history/evaluation.md`).

The "Caught by" column is measured. The same lists, machine-readable, are in
`tests/sensor_gateway/bugs.toml`. `scripts/check.sh bugs` checks that every
bug is still caught by exactly these tests.

## 8. Evaluation

**Done.** [evaluation.md](history/evaluation.md) answers these questions,
and its verdict was to continue with the harness. The questions are kept as
they were set before the evaluation:

1. **Bugs caught:** which known bugs do the tests catch, with and without the
   harness?
2. **Effort:** how much test code does each scenario need, with and without the
   harness?
3. **Diagnosis:** when a test catches a bug, do the failure message and timeline
   explain it without running the test again?
4. **Reliability:** how many runs fail randomly when each suite is run 50 times?
5. **Gaps:** which scenarios can the harness not express, or express only
   awkwardly?

For questions 1 to 4, T1, T3 and T10 are also written without the harness,
using pytest, paho-mqtt, Python's HTTP server and direct file checks.

These gaps are likely to show up:

- checking counts and duplicates (EXP-9);
- answering HTTP requests while MQTT messages keep arriving;
- large downloads that hold the journal while they are sent;
- private keys and credentials in the records (REC-9);
- killing and restarting the DUT.

**Proposed decision rule:** continue with the harness if it catches at least as
many bugs as the comparison tests, with less test code or failures that are
clearer, and if its gaps can be fixed without redesigning it.

## 9. Harness work for each stage

| Stage | New harness features |
|---|---|
| 1 | Built: MQTT channel in client mode (MQTT-7), with Mosquitto started, stopped and restarted by the harness, and its log recorded (MQTT-8). A DUT adapter that starts, stops and kills the gateway, with a log channel for its JSON lines (LOG-1, LOG-3). A TCP proxy for network faults between the gateway and the broker. Waits for several changes in any order, and checks that something does not happen. |
| 2 | Built: responses cut off after part of the body, followed by a dropped connection (`respond(..., cut_after=n)`). Serving each download request by hand was not awkward, so nothing else was needed. |
| 3 | Built: the HTTP server records each client certificate (TLS-2, TLS-4). A CA that tests control, which issues certificates and signs CSRs (`tiny_test_harness.pki`). Private keys and configured secrets are removed from records (REC-9). |

## 10. Environment

Tests run in a Podman container, so nothing is installed on the host. The
container has Python, Mosquitto, SoftHSM2, OpenSSL's pkcs11-provider and the
project's dependencies. The repository
is mounted into it, so code changes need no rebuild. The gateway runs as a
process inside the same container, and all servers use `localhost`.

```sh
scripts/podman-test.sh                       # run all tests
scripts/podman-test.sh tests/test_harness.py # run some of them
```

The gateway's code is in `examples/sensor_gateway/`, and its tests are in
`tests/sensor_gateway/`.
