# Embeint HTF Station

An extensible Python runtime for Embeint Hardware Test Framework (HTF) stations. It subscribes to commands over MQTT, drives programmers and DUTs, and reports logs and results to a compatible HTF server.

The server and web UI are separate private deployments. This repository contains the station runtime, sample stations, and the public MQTT wire contract only.

## Install

For YAML-controlled web operator interactions, deployment order and restart
semantics, see the [operator protocol](protocol/operator-interactions.md).

```sh
uv add embeint-htf-station
```

For a development checkout:

```sh
uv sync --all-groups
uv run pytest
```

## Compatibility

The MQTT contract is versioned in [`protocol/asyncapi.yaml`](protocol/asyncapi.yaml). Station releases use semantic versioning and are tagged as `vX.Y.Z`.

- Patch releases do not change the wire contract.
- Minor releases may add backwards-compatible fields or messages.
- Major releases may require a compatible server upgrade.

Pin the station version in an HTF workspace with the `west.yml` manifest supplied by the private server repository. Application projects should depend on released package versions through `uv`/PyPI; use an editable dependency only while developing the runtime itself.

### Publishing a release

The package is published to PyPI from `vX.Y.Z` tags on the long-lived `release`
branch. The tag must match `project.version` in `pyproject.toml`, and its commit
must be reachable from `release`. CI runs on each release-branch push; the tag
workflow reruns checks before building a wheel and source distribution. Only
its separate publish job can request a PyPI identity token.

Before the first release, protect the `release` branch and `v*` tags, require CI
for branch changes, and configure the GitHub `pypi` environment with required
reviewers and deployment limited to `v*` tags. Add a PyPI Trusted Publisher
for owner `Embeint`, repository `embeint-htf-station`, workflow `publish.yml`,
and environment `pypi`. No long-lived PyPI API token is needed.

Create `release` from tested `main` once, then advance it with subsequent
changes from `main`. Update `project.version` for each release and apply any
release-only fixes there. Once release-branch CI passes, tag its tip and push
the tag. For the first release:

```sh
git switch -c release origin/main
git push -u origin release
git tag -a v0.2.0 -m v0.2.0
git push origin v0.2.0
```

Repeat with new versions and tags along the same branch. PyPI distributions
cannot be replaced under the same version. Pin station installations to an
exact version and upgrade deliberately. A GitHub Release can be created from
the published tag for release notes; creating it does not trigger PyPI upload.

## Layout

```
src/embeint_htf_station/
├── cli.py                    # Click entry points
├── config.py                 # Pydantic settings
├── messaging/                # MQTT client and batched logs
├── stages/                   # Reusable stage implementations
├── stations/                 # Station runtimes
└── contracts/                # Generated from protocol/asyncapi.yaml
```

## Samples

```sh
cp samples/basic-station/.env.example samples/basic-station/.env
uv run python samples/basic-station/main.py DUT-001
```

Configuration reads identity and credentials from environment variables, so secrets remain outside source control. Library-provided stages live under `src/embeint_htf_station/stages/`; samples can register their own stage factories.

The `htf-station run` command only maintains a broker heartbeat; use a sample `main.py` as the starting point for a station that executes test plans.

Station-specific task secrets can be configured in the HTF operator UI. With
`HTF_API_KEY` set, the station pulls them from the server at startup and after
reconnecting, then exposes them to built-in and custom stages through
`context.require_secret("INFUSE_API_KEY")` or the read-only `context.secrets`
mapping. The runtime keeps the values in memory and does not add them to run
outputs or logs. A failed pull clears old values, keeps MQTT available and retries
in the background every five seconds. Runs use a snapshot of the available values;
`require_secret` fails when a value is unavailable. Declare
`required_secrets: [INFUSE_API_KEY]` on stages that need managed secrets: the runtime checks every
stage's declarations before any stage in the plan runs, so neither hardware nor
HTTP work starts without those values. Add these declarations to existing custom
plans that use managed secrets before upgrading. Custom stages should use
`require_secret` instead of an optional mapping lookup for required credentials. Restart or
reconnect after changing a secret; values are never reused after a failed pull.

## Station credentials

Create a station from the HTF operator UI and save the one-time `.env` output. Each station has its own MQTT username/password and API key:

```sh
HTF_MQTT_USERNAME=station-...
HTF_MQTT_PASSWORD=st_mqtt_...
HTF_API_KEY=st_api_...
```

Never reuse these values between stations. MQTT credentials are restricted by the broker to the station's own heartbeat, stage, log, and result topics, plus its command subscription. Rotate a credential in the operator UI after exposure; revoked credentials cannot reconnect or access station APIs.

### MQTT session takeover detection

The broker requires the provisioned MQTT username as the station's MQTT client ID. MQTT permits only one active connection for a client ID, so another connection using the same provisioned credentials will disconnect the active station session. This can be caused by a network or broker fault as well as credential reuse; MQTT does not expose enough information to distinguish them reliably.

An established session that ends unexpectedly emits a `broker.disconnected` warning with `possible_session_takeover=true`. Treat that event as a credential-exposure signal: investigate the broker and network logs, then rotate the station credential in the operator UI when reuse cannot be ruled out.

## Contract generation

The generated MQTT models are committed to the package. Regenerate them after changing the AsyncAPI contract:

```sh
./scripts/gen-mqtt-contracts.sh
git diff --exit-code -- src/embeint_htf_station/contracts
```

## MQTT TLS and station certificates

New configurations default to verified TLS on port 8883. The production endpoint
is `mqtt.app.embeint-htf.com:8883` and requires a unique station client certificate
**and** the station MQTT username/password. Download the one-time provisioning
bundle from the HTF station setup page. Keep its private key readable only by the
station service account (for example `chmod 600 client.key`). Never commit it.

```yaml
mqtt:
  transport: mtls
  host: mqtt.app.embeint-htf.com
  port: 8883
  client_cert: ./credentials/client.pem
  client_key: ./credentials/client.key
  # Optional custom broker trust; omit to use the system public CA store.
  # ca_cert: ./credentials/broker-ca.pem
station:
  org_id: ${HTF_ORG_ID}
  station_id: ${HTF_STATION_ID}
```

`HTF_MQTT_TRANSPORT`, `HTF_MQTT_HOST`, `HTF_MQTT_PORT`, `HTF_MQTT_USERNAME`,
`HTF_MQTT_PASSWORD`, `HTF_MQTT_CA_CERT`, `HTF_MQTT_CLIENT_CERT`, and
`HTF_MQTT_CLIENT_KEY` override their YAML values. Adjacent `.env` values fill
missing process environment variables. Certificate paths in YAML or its overrides
resolve relative to the YAML file. With the environment-only CLI, paths resolve
relative to the working directory. Legacy `HTF_BROKER_*` names remain supported
by the environment-only CLI; prefer `HTF_MQTT_*` for new installations.

Modes are `tls` (verified server TLS, optional paired client certificate/key),
`mtls` (requires both client files), and `plaintext` (explicit development only).
Local samples select plaintext; set both transport and port when switching an
existing sample to production. For an environment-only local development run,
set `HTF_MQTT_TRANSPORT=plaintext` and `HTF_MQTT_PORT=1883`.
There is no insecure TLS mode. A client trust CA issued for stations is not
necessarily the CA that signed the broker certificate.

Missing/unreadable PEM files and mismatched/encrypted keys stop startup before
MQTT connects. TLS handshake failure prevents the station from accepting runs.
For rejected connections check the broker hostname, system clock, broker CA
chain, client chain/expiry and MQTT credentials. Do not share keys or passwords
in support logs. To rotate, replace the certificate/key pair atomically while
the station is stopped, restart to load them, verify a heartbeat, then revoke the
old certificate. Existing contexts are not changed by overwriting files.

### Automatic renewal

Updated HTF servers support station-owned automatic certificate renewal. It is
enabled by default for `mtls`; set `HTF_MQTT_AUTO_RENEW=false` to opt out. Keep
`HTF_API_KEY` and a verified HTTPS `HTF_API_BASE_URL` configured. The station
does not need an OpenBao token. Initial certificate installation is still manual.

The runtime checks hourly while idle and renews seven days before expiry (or in
the last third of a shorter certificate lifetime). Active and queued jobs defer
renewal, so allow an idle interval before expiry. It generates a fresh private
key locally, proves possession of its current key, and requests a replacement
through the HTF API. Network failures retry with bounded backoff without
discarding the current pair. Revoked/expired certificates require admin recovery.

The certificate's parent directory must be writable by the station account.
The private `.htf-mtls-<station UUID>` directory stores pending requests and
versioned key/certificate pairs, using owner-only permissions on POSIX. Keep
this directory persistent across restarts, private, and out of Git/support logs.
An atomic pointer activates the replacement and MQTT reconnects between jobs.
The server retires the old certificate after the overlap (normally 24 hours).
Original enrollment files are preserved. For manual re-enrollment, stop the
station and securely archive the old renewal directory before installing the
new bundle. Do not run two station processes with the same identity.

Look for `station.certificate.renewed` or `station.certificate.renewal_failed` in
station logs. The GUI shows the new certificate's expiry and the old one's
retirement time. Older server deployments will reject renewal until upgraded;
do not assume installing only the station update enables end-to-end renewal.

Run `uv run pytest` for unit tests. Run
`HTF_TLS_INTEGRATION=1 uv run pytest tests/test_tls_integration.py` with Docker
available for real Mosquitto mTLS tests (also required by CI).

A complete production transport sample is in `samples/production-mtls/config.yaml`.
After installing the credentials and setting station environment variables, run
`uv run python samples/basic-station/main.py --listen --config samples/production-mtls/config.yaml`.

## Firmware programming by MCU family

The built-in `firmware_flash` stage is a **Nordic nRF** backend: it invokes
`nrfutil device program`. The `nrfutil_device_recover` and `nrfutil_reset`
stages also use Nordic nrfutil. A programmer with `kind: jlink` identifies the
probe; it does not make these stages generic J-Link flashers for every MCU.

| Target family | Programming support | Erase configuration |
| --- | --- | --- |
| Nordic nRF | Built-in `firmware_flash` through nrfutil | `chip_erase_mode`, described below; defaults to no erase |
| STM32 | Requires a custom stage factory using an STM32-capable programming backend | Define the erase policy in that backend; Nordic `chip_erase_mode` does not configure it |

There is currently no built-in STM32 flash/recover stage. Changing
`target_device` to an STM32 part does not select an STM32 backend. Register a
separate custom stage kind for it, as with other station-specific stages.

### Firmware filenames

The `firmware_flash` stage's `path` supports `*` in firmware filenames inside
ZIP and 7z archives, for example:

```yaml
stages:
  - name: flash
    kind: firmware_flash
    firmware_id: your-firmware-id
    firmware_version: latest
    path: 'steller-asset_tracker-*.hex'
```

The pattern must match exactly one file. No matches or multiple matches fail
the stage before programming; errors for multiple matches list the filenames.
Files may be nested inside the archive. Include a subdirectory in `path` to
narrow the match, such as `build/steller-asset_tracker-*.hex`. The programmer
receives the resolved file with its actual filename.

### Nordic nRF erase policy

The built-in Nordic `firmware_flash` and `infuse_provisioning` stages both use
read verification and an explicit nrfutil `chip_erase_mode`. UICR below refers
to Nordic's user information configuration registers; these settings do not describe STM32
programming or erase behaviour.

The default is `ERASE_NONE`: flashing does not request any internal flash or
UICR erase. Erasing requires an explicit stage setting or a separate recover
stage. `ERASE_NONE` requires the written locations to be programmable without
an erase; it does not replace conflicting existing flash content. Earlier
versions relied on nrfutil's full-erase default; stations that need that
behaviour must now set `chip_erase_mode: ERASE_ALL` explicitly.
To erase only firmware-touched ranges, set
`chip_erase_mode: ERASE_RANGES_TOUCHED_BY_FIRMWARE`. This preserves UICR when
the image contains no UICR records.
An image containing UICR records can still overwrite that storage. Untouched
application data also remains. `ERASE_CTRL_AP` is also accepted; unknown values
fail configuration validation. `infuse_provisioning`, including its managed
Infuse path, requires `ERASE_NONE` and rejects other modes before allocation or
hardware access. Erase explicitly before provisioning. This setting does not
change `nrfutil_device_recover` or other stage kinds.

**Recovery does not leave a guaranteed blank application image.** On nRF52,
nRF53, nRF54L and nRF91, [nrfutil recover](https://docs.nordicsemi.com/r/bundle/nrfutil/page/nrfutil-device/nrfutil-device-recover.html)
erases the device and then writes helper firmware to keep debug access open.
Explicitly select an erase mode on the subsequent application flash so it can
replace that helper. Do not assume a successful recover makes `ERASE_NONE`
sufficient. The programming samples select `ERASE_ALL` for every validation and
release firmware flash. Their sequence is recover → flash validation → validate
→ flash release with full erase → provision UICR. The basic programming samples
omit stages they do not demonstrate. All full-erase flashes finish before
provisioning, so a later flash cannot erase the newly written Infuse ID.

For a custom recover → provision UICR → flash release plan, recover before provisioning,
leave provisioning at `ERASE_NONE`, then explicitly range-erase the release's
application pages. Ensure the release image contains no UICR records, or that
erase can remove provisioning. `infuse_provisioning` also defaults to no erase
so inserting a UICR-only programming stage does not silently erase an existing
validation image. Rewriting non-blank UICR may require a deliberate recover and
reprovisioning sequence; no automatic erase is attempted.

```yaml
  # In the samples, this full-erase flash runs before infuse_provisioning.
  - name: Flash release before provisioning
    kind: firmware_flash
    firmware_id: your-release-id
    path: release.hex
    chip_erase_mode: ERASE_ALL
```

## Project ID pools

Project variables use uploaded CSV pools. Configure `HTF_API_KEY` and
`HTF_API_BASE_URL`, then reserve values, use them, and explicitly commit after
all required work succeeds:

```yaml
stages:
  - name: Reserve IDs
    kind: reserve_variables
    variables: [infuse_id, serial_number]
    record_version: v2

  - name: Show ID
    kind: print
    interpolate: true
    message: 'ID=${provisioning.infuse_id}'
    wait_seconds: 0

  - name: Register with external service
    kind: http_request
    interpolate: true
    http:
      url: https://manufacturing.example.com/devices
      method: POST
      headers:
        Authorization: 'Bearer ${MANUFACTURING_TOKEN}'
      json:
        dut_id: '${dut_id}'
        infuse_id: '${provisioning.infuse_id}'
        serial_number: '${provisioning.serial_number}'
      timeout_seconds: 30
      expected_statuses: [200, 201]
      outputs:
        external.receipt: receipt.id

  - name: Program reserved ID
    kind: infuse_provisioning
    provisioning_source: id_pool
    programmer: jlink_1
    uicr:
      - name: infuse_id
        source: context
        value: provisioning.infuse_id
        bytes: 8
        endian: LSB

  - name: Commit IDs
    kind: commit_variables
    variables: [infuse_id, serial_number]
```

Replace the example service URL and response mapping with your service contract.
`jlink_1` must be a local programmer with a target device that defines its UICR
address; alternatively supply an explicit UICR address. Hardware programming is
optional: use any required stages between reservation and commit. The same stage
syntax works inside named lane plans.

`reserve_variables` (also available as `allocate_variables`) **only reserves**.
Reservations are exclusive to the project/DUT/variable and never expire or
release automatically. The server handles concurrent stations atomically.
Re-requesting the same DUT returns its reserved or committed values, even if the
pool is otherwise empty. Additional variables in a later configuration version
are reserved without replacing existing committed values. Values stay strings,
including leading zeros.

Reservation writes `provisioning.<variable>` and `reservation.<variable>` into
this run's context. `${provisioning.infuse_id}`, `${external.receipt}`, `${dut_id}`,
and `${run_id}` can be used in string settings on stages with `interpolate: true`,
including nested HTTP JSON and headers. The default is `false`, preserving literal
`${...}` text in existing plans. `${context.provisioning.infuse_id}` is an
equivalent explicit context reference. References resolve once immediately before each stage; a missing
reference fails the stage. Stage names, kinds, programmer routing, variable
lists, locks and dependency declarations remain static. Numeric configuration
fields such as timeout and width must be literal numbers. Uppercase `${ENV_VAR}`
is the existing configuration-time environment expansion; runtime values use
lowercase/dotted names. Python stages can still use
`context.get_output_value("provisioning.infuse_id")`.

`http_request` supports GET/POST/PUT/PATCH/DELETE, explicit headers, optional JSON,
timeout up to 120 seconds, expected status codes, and response outputs mapped
from dotted JSON paths (including array indexes). Outputs must be strings or
integers; response JSON is limited to 1 MiB when extracting outputs. The station
credential is never automatically sent to an external service. Requests do not
follow redirects or retry automatically. The stage supplies an `Idempotency-Key`
derived from DUT, stage name and reservation IDs unless you provide one. It is
stable across retries for the same reservations, and changes after explicit
release/re-reservation. **Your service must implement idempotency** for this to
prevent duplicate side effects; keep the stage name, request and reserved
variable set stable when retrying.

A timeout may mean the external service consumed the ID. The run fails and keeps
the reservation. Reconcile the external outcome before rerunning side effects,
committing, or releasing; never release just because a request timed out. After
confirmed external success, an operator can use an approved recovery plan that
reserves the same DUT, verifies completion and commits without repeating that
side effect. Commit timeouts can be retried with the same reservation IDs.

Put `commit_variables` after every required operation. It commits exactly the
listed variables using their reservation IDs and is retry-safe. A missing,
released or replaced reservation is rejected, and a repeated commit preserves
the original timestamp/station. Plans containing a commit stop after any failed
stage. Re-reserving a variable within one run must return the same token and
value; a changed pair fails the run before it can be committed. Commit also
rejects failed prerequisites and changed context values. Every stage in a plan
that reserves IDs checks its declared dependencies, including standalone runs.
Same-lane dependencies use stages already completed in this run. A cross-lane
dependency without a batch result fails before that stage runs, so registration
cannot proceed without its verification prerequisite. Every dependency in a
reservation plan must declare and reach `passed`; a declared `failed` outcome
cannot authorize an external side effect or commit.
Only declared cross-lane dependencies are checked; independent lanes keep their
own contexts.

Admin release in the project's **DUT records & IDs** history is the only way to
make a reserved or committed value reusable. History retains reservation,
commit and release attribution. No failure, abort, disconnect or reimport clears
an ID.

`infuse_provisioning` with `provisioning_source: id_pool` can also reserve its
requested keys directly, but still needs a subsequent `commit_variables` stage.
Explicit `provisioning.hardware_id` references select the pool even when a chip
hardware ID exists. Context-only/literal UICR writes make no allocation request.
The default `infuse_api` retains the existing Infuse workflow; it is a separate
data source and does not automatically import legacy IDs into project pools.

Deploy the companion server and its reservation migration before this station
change, and update pool plans to include explicit commit. Existing permanent
assignments remain committed during migration. This change does not publish or
deploy automatically.

## License

Licensed under the Functional Source License, Version 1.1, ALv2 Future License
(FSL-1.1-ALv2). See [LICENSE.md](LICENSE.md) for the full terms.

## Captured DUT test reports

Custom stages contribute data with one call. The runner attaches the DUT, run,
lane, stage, and capture time, and sends the observations with the test result:

```python
async def run(self, logger, context):
    started_at = datetime.now(UTC)
    context.capture("modem.imei", imei)
    context.capture("sim.iccid", iccid)
    # Return the usual StageResult. Captures inherit its pass/fail outcome.
    return StageResult(self.settings.name, "passed", started_at, datetime.now(UTC))
```

Pass `verified=True` and `subtest="MODEM"` only when that source subtest has
successfully validated the value. This keeps a successful modem capture usable
when an unrelated test fails later. Values read from failed or interrupted stages
remain in the report as unverified observations.

A caller that receives a `TestResult` can collect the report without reading logs:

```python
report = result.report()                # JSON-ready report, including stages and observations
values = result.captured_values         # Successful values from this run, keyed by field name
observations = result.observations      # Complete observations with original stage provenance
Path("dut-report.json").write_text(json.dumps(report, indent=2))
```

For built-in stages, add `capture` mappings from report fields to stage outputs:

```yaml
stages:
  - name: Read modem hardware ID
    kind: hardware_id
    capture:
      modem.hardware_id: hardware_id
  - name: Validate modem
    kind: infuse_validation_rtt
    tests: [MODEM]
    capture:
      modem.imei: validation.modem.imei
      sim.iccid: validation.modem.iccid
      sim.imsi: validation.modem.imsi
      modem.model: validation.modem.model
      modem.firmware_version: validation.modem.firmware_version
```

Keep the programmer/transport settings required by those stages. Infuse validation
exports `VAL` fields as `validation.<test>.<field>` and recognizes existing modem
`INFO` labels for IMEI, ICCID, IMSI, model, manufacturer, and firmware version.
Modem fields are verified by MODEM PASS, independently of the overall validator
outcome. Contradictory modem values remain unverified.

The built-in J-Link validation transport finishes any nrfutil reset and waits
for JLinkExe's prompt before starting JLinkRTTClientExe. This prevents the
client from attaching to nrfutil's temporary RTT server during reset; configured
RTT ports remain unchanged. RTT and custom validation-command output is read
in bounded chunks. A line over 64 KiB is discarded through its next newline,
with a diagnostic message, rather than raising an asyncio readline-limit error.
Discarded output cannot satisfy a validation test: all required PASS records
and the completion record must still arrive. Startup cancellation closes the
J-Link processes and PTY before returning.

Fields use lowercase dotted names. Use separate component keys such as
`bluetooth.hardware_id` and `modem.hardware_id` for two parallel lanes. Capture
values are strings on the wire, preserving leading zeroes and long identifiers.
Only explicitly captured or mapped outputs are persisted; context outputs used by
later stages continue to work. A missing mapped output produces a capture warning
rather than reusing a previous stage's value or changing the test outcome.

Plans support at most 256 stages per lane, and stage names are limited to 128
UTF-16 code units (for example, 64 emoji). Both YAML and Python settings enforce
these server report and database limits. Older station versions accepted larger
plans, but the server cannot safely persist their reports. Before upgrading,
validate each local config and exported server runtime YAML without connecting:

```sh
uv run htf-station check-config samples/basic-station/config.yaml
uv run htf-station check-config station.yaml --runtime exported-runtime.yaml
```

Set the same environment variables used by your station. Shorten overlong names
consistently in `after` dependencies and split oversized plans into lane plans
before release; names are never truncated automatically. Python-configured
stations can construct `Settings` offline to run the same bounds checks.
`Settings.plugins` and the `programmers.base.Programmer` protocol remain available
for existing custom scripts; plugin names are metadata, not automatic imports.

Deploy the capture-capable server before upgrading stations or enabling `capture`.
Older servers accept legacy reports but cannot acknowledge capture envelopes,
which would stay in the new station's outbox. Existing station versions can keep
running with the new server. Credential-bearing HTTP clients reject redirects;
use the final API URL directly rather than relying on an HTTP-to-HTTPS redirect.
A stage can capture up to 64 observations (1024 per run); keys/source names are limited to 128
characters and values to 512 characters. Repeated identical captures in one stage
with identical verification/subtest metadata are coalesced. Changed metadata is
retained as another observation. Conflicting values are retained as unverified
observations. Invalid direct captures, empty values, and limit violations return
`False` and add a report warning without changing the hardware outcome. An empty
`capture:` mapping is optional. Quote output names that YAML would otherwise read
as booleans, numbers, or null.

Capture-bearing stage and result messages are saved under
`.htf-cache/report-outbox/<station-id>` by default, alongside the command receipts.
Keep this directory on persistent storage. Listening stations retry pending reports
after disconnect/restart with exponential backoff from 10 seconds to 10 minutes.
Accepted reports are removed only after a server database-commit acknowledgement.
Permanent server rejections and invalid local records move into `rejected/`, with
the original envelope and reason retained for inspection, and are no longer retried.
The active queue holds up to 10,000 reports; additional envelopes are written to
`deferred/` and promoted as space becomes available. All three directories require
disk space. A storage failure emits `report_storage_failed`, attempts live upload,
and leaves the hardware outcome intact; durability requires a successful disk write.
Final results repeat the same observation IDs so retries are
idempotent. Persistence occurs at stage completion/interruption, not at every
hardware read. `run_once()` callers can use the local report helper; production
server history uses the run IDs provided by server commands. Calls without a run
ID retain captures in the local helper but omit observations from MQTT messages.

Deploy capture-aware server support before enabling these station mappings.
Legacy stations remain accepted and have no observations. The DUT summary keeps
every run's history, promotes successful captures, retains omitted fields on
retests, and flags changes to hardware ID, IMEI, ICCID, or IMSI. Report readers can
fetch structured data without requesting raw console logs.

## Runtime configuration and production safety

Stations require a successfully fetched server configuration with explicit stages
or plans. Fetch, authentication, revision-type and YAML errors clear local and
previous-session plans and stop startup; a hardware-only local configuration no
longer enables a demo fallback. Both legacy `run-plan` and `run-batch` producers
must provide a positive integer `configRevision` matching the loaded revision.
Run IDs must be canonical UUID strings; malformed or noncanonical IDs reject a
batch before any lane is queued. Invalid IDs retained in old receipts are retired
without trying to encode an invalid result during restart recovery.
The station checks the live server revision at admission and again after queueing,
before touching hardware. A server edit rejects new work with a restart message;
active work retains its loaded revision. API outages reject new work.

`failure_policy` now defaults to `stop`, so a failed stage aborts the remaining
stages even without a variable-commit stage. Diagnostic plans can explicitly opt
into `continue`; product wrappers should reject that policy for production.
Empty plans cannot pass. Built-in recovery (including checked recovery and
recover-before-identify) and full-chip erase flashes must precede Infuse
provisioning on the same programmer, including cross-lane operations that would
otherwise race. Range erase still requires an image without UICR records.
Custom provisioning/erase stages still require product-specific validation.

The shared `run_logged_command` helper streams tool output and stops the process
tree before returning on cancellation, timeout cancellation or stream/log errors.
POSIX uses group TERM followed by KILL; Windows uses `taskkill /T /F`.

RTT validation after provisioning requires a reported Infuse ID matching
`provisioning.infuse_id`; absent, malformed or mismatched IDs fail. Functional
validation before provisioning remains supported. Current main's explicit erase
policy, read verification and UICR-preserving programming are retained.
