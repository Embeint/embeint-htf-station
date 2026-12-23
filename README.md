# Embeint HTF Station

An extensible Python runtime for Embeint Hardware Test Framework (HTF) stations. It subscribes to commands over MQTT, drives programmers and DUTs, and reports logs and results to a compatible HTF server.

The server and web UI are separate private deployments. This repository contains the station runtime, sample stations, and the public MQTT wire contract only.

## Install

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
├── programming/              # Common MCU programming interface and vendor backends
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

Programming stages use a common backend interface
(`embeint_htf_station.programming`). Stages resolve the programmer, firmware
archive and erase policy. A **backend** turns one explicit operation into vendor
tool commands. Program, erase, recover/unlock, reset, memory readback (identity)
and verify are separate operations: programming never implies an erase, and an
erase never implies recovery.

A programmer's `kind` identifies the probe or link (`jlink`, `cmsis-dap`,
`stlink`, `serial`, `usb`). Its `backend` selects the vendor tool. No backend is inferred
from a target name.

| Backend (`backend:`) | Vendor tool | Probe `kind` | Initial supported targets |
| --- | --- | --- | --- |
| `nrfutil` | `nrfutil device` | `jlink` | Nordic nRF52, nRF53, nRF54L, nRF91 |
| `stm32cubeprogrammer` | `STM32_Programmer_CLI` (STM32CubeProgrammer ≥ 2.16) | `stlink` (SWD or JTAG) | Internal flash of STM32 Cortex-M MCUs supported by STM32CubeProgrammer. Not STM32MP, external loaders or the UART/USB bootloader interfaces |
| `esptool` | `esptool` ≥ 5.0 | `serial` | ESP32, ESP32-S2, ESP32-S3, ESP32-C2, ESP32-C3, ESP32-C6, ESP32-H2 SPI flash through the ROM serial bootloader |
| `blhost` | NXP SPSDK `blhost` | `serial` (UART ISP) or `usb` (USB-HID ISP) | Internal flash (memory ID 0) of LPC55S0x/S1x/S2x/S6x and MCX N94x/N54x through the ROM bootloader |
| `openocd` | `openocd` ≥ 0.12 | `jlink` or `cmsis-dap` (SWD or JTAG) | Targets with a flash driver and `target_config`. No-erase support is limited to the scripts below. |

Capability and operation matrix ("✓" = implemented; "—" = rejected before any
command runs):

| Operation / erase | `nrfutil` | `stm32cubeprogrammer` | `esptool` | `blhost` | `openocd` |
| --- | --- | --- | --- | --- | --- |
| program, `erase_mode: none` (default) | ✓ `chip_erase_mode=ERASE_NONE` | ✓ `--skipErase -w` | — esptool always erases the 4 KiB sectors it writes | ✓ `write-memory` only | ✓ `flash write_image` on reviewed drivers only |
| program, `touched_ranges` | ✓ `ERASE_RANGES_TOUCHED_BY_FIRMWARE` | ✓ `-w` (CubeProgrammer pre-download sector erase) | ✓ `write-flash` | ✓ `flash-erase-region`, sector-aligned | ✓ `flash write_image erase` |
| program, `all` | ✓ `ERASE_ALL` | ✓ `-e all -w` | ✓ `write-flash --erase-all` | ✓ `flash-erase-all` | ✓ `flash erase_sector <bank> 0 last` for every main flash bank (`*.flash`) |
| Nordic `ERASE_CTRL_AP` | ✓ (`chip_erase_mode` only) | — | — | — | — |
| verify | ✓ `verify=VERIFY_READ` | ✓ `-v` | ✓ `verify-flash` | ✓ `read-memory` readback compare | ✓ `verify_image` |
| standalone erase (`mcu_erase`, `all` only) | ✓ `device erase --all` | ✓ `-e all` | ✓ `erase-flash` | ✓ `flash-erase-all` | ✓ every main flash bank (`*.flash`) |
| recover (`mcu_recover`) | ✓ `device recover` | ✓ `-rdu` (RDP 1→0, mass erase) | — | — | — (target-specific in OpenOCD) |
| reset (`mcu_reset`, `reset_after`) | ✓ | ✓ `-rst` | ✓ `--after hard-reset` | ✓ `reset` | ✓ `reset run` (without `reset_after`, the core stays halted after flashing; a reset starts the new image) |
| read memory (`hardware_id` with explicit address) | Nordic JLinkExe path | ✓ `--upload` | ✓ `read-flash` (flash offsets) | ✓ `read-memory` | ✓ `dump_image` |
| factory identity (`hardware_id`, no address) | Nordic address table | — | ✓ factory MAC (`espefuse summary`) | — | — |
| image formats | `.hex`, `.zip` | `.hex`, `.bin`+`load_address`, `.elf`, `.srec`, `.s19` | `.hex`, `.bin`+`load_address` | `.hex`, `.bin`+`load_address` | `.hex`, `.bin`+`load_address`, `.elf`, `.s19` |
| target selection | `--serial-number` (optional, legacy) | `sn=` required | `--port` and `--chip` required | `-p port,baud` or `-u VID:PID` required | `adapter serial` and `target_config` required |

**Validation status.** The tests simulate command/response behaviour with
injected runners; they never start a vendor tool or touch a probe. The
`nrfutil` command shapes come from the existing Nordic stages. The STM32,
esptool, espefuse, blhost and OpenOCD command lines follow primary
documentation (ST UM2237 Rev 31, the esptool/espefuse 5.x docs, the SPSDK
blhost docs, the OpenOCD user guide and `startup.tcl`). The eFuse helper was also
tested with espefuse 5.1 virtual chips for all six supported chip types. These operations have
**not** been validated on hardware in this repository. Run a bench check on
each MCU family before production use. In particular:

- STM32: confirm that the installed CubeProgrammer accepts `--skipErase` and
  exits with an error on unknown options. The UM2237 example and ST community
  reports use `--skipErase` before or after the download command; ST's 2.23
  online docs print `--skiperase`. Also confirm that its pre-download sector erase only
  touches the image's sectors. Until then, an `erase_mode: none` image may not
  share an erase sector with a protected region on this backend.
- nRF53/nRF91: confirm that `ERASE_RANGES_TOUCHED_BY_FIRMWARE` never escalates
  to a full erase when an image contains UICR records. The automatic
  provisioned-range protection already rejects such images after provisioning.
- ESP32: burn the Infuse ID on a sacrificial board of each chip type before
  production, and confirm the firmware reads it back.
- OpenOCD: confirm the target script's flash driver and bank layout. `all`
  erases only banks named `*.flash` (the naming OpenOCD target scripts use for
  main flash), so STM32 `.otp` and Nordic `.uicr` banks are skipped. A script
  with no `*.flash` bank (for example `stm32h7x.cfg`, `bank1.cm7`) makes the
  erase fail before anything is erased. The erase script was run in `tclsh`
  against the `flash list` format, not in OpenOCD's Jim Tcl. `speed_khz` is
  applied after the target script and again after `reset init`, because
  target scripts set their own adapter speed in both places; confirm the
  effective speed in the OpenOCD log.

### Erase policy across backends

`erase_mode` is `none` (default), `touched_ranges` or `all`. Every erase must be
requested explicitly, including the automatic sector erase some tools perform.
If a tool cannot program without erasing (esptool), `erase_mode: none` fails
before any command runs, and the error names the erase mode to set. A Nordic
`chip_erase_mode` other than `ERASE_NONE` on a non-Nordic backend is rejected
with the same guidance. On Nordic stages, `chip_erase_mode` remains supported.
If both are set, they must agree, including an explicit `ERASE_NONE`.
Use only one spelling of each programming field per stage. For example,
setting both `efuse_burn` and `efuseBurn` fails configuration validation.
`verify` defaults to `true` and `reset_after` defaults to `false`.

OpenOCD drivers can erase during a write even when the command omits
`erase`. The [SAM3 driver](https://github.com/openocd-org/openocd/blob/v0.12.0/src/flash/nor/at91sam3.c#L3327)
does this. The station accepts no-erase requests only for the following
stock scripts and checks every bank returned by `flash list` before writing.

| Target script | Required driver |
| --- | --- |
| `target/stm32f4x.cfg` | `stm32f2x` |
| `target/stm32l4x.cfg` | `stm32l4x` |
| `target/nrf52.cfg` | `nrf5` |

A different script requires explicit erase consent. An empty bank list or a
driver mismatch, including an extra external bank, stops the no-erase write.
Use trusted stock scripts and check the installed OpenOCD version on the bench.

`protected_regions` lists address ranges a programming stage must neither write
nor erase, for example a product's provisioned identity record. Before any tool
runs, the stage rejects:

- images that write a protected range
- `erase_mode: all` or `ERASE_CTRL_AP`
- a `touched_ranges` erase whose sector-rounded ranges overlap a protected range

Image segments that share an esptool 4 KiB sector are written as one file,
with the gap filled with erased `0xFF`. blhost writes whole flash pages (512
bytes on LPC55Sxx, 128 bytes on MCX N; bench-check), padded with `0xFF`,
because those parts program each page once per erase. The protection check
covers the fill and padding. esptool uses 4 KiB sectors. blhost queries the sector size (`get-property 5`)
unless `flash_sector_size` is set. The check `infuse_provisioning` runs before
reserving IDs cannot query the device, so set `flash_sector_size` on blhost
programmers used with `touched_ranges` provisioning (otherwise it assumes the
conservative unit below and may refuse writes the device would allow).
nrfutil, STM32CubeProgrammer and OpenOCD choose erase pages themselves. Unless the programmer sets `flash_sector_size`,
the check assumes a conservative 256 KiB erase unit, which is at least the
largest sector of the supported families. On parts with mixed sector sizes
(for example STM32F4/F7), set `flash_sector_size` to the **largest** sector near
the image, never a smaller one. Protected-region checks read the image's
addresses from Intel HEX, `.bin` (with `load_address`), ELF (`PT_LOAD` at the
load address), S-record, or a `.zip` whose firmware members are all Intel HEX
(nrfutil multi-image packages; `.json` metadata is ignored). With configured
`protected_regions`, an image that cannot be read this way, such as a DFU
`.zip` of `.bin`/`.dat`, is rejected; flash the `.hex` instead. Images are
parsed off the event loop, as contiguous chunks. The station knows no
universal register map: addresses come from product configuration.

Before `infuse_provisioning` starts a write, it protects the planned ranges
for the rest of the run. A timeout or failed verification leaves that protection
in place because the device may already contain the ID. Later flashes must
have a readable layout and must preserve those ranges, even with no erase.
Program opaque packages such as nRF91 modem ZIPs before provisioning, or
supply a release with a checkable layout. Standalone erase and recovery
refuse to run with configured or recorded protected ranges. Across
separate runs (for example rework), configure `protected_regions` on the
release stage.

### Programming stage kinds

| Stage kind | Operation |
| --- | --- |
| `firmware_flash` | Resolve the firmware archive file and program it through the programmer's backend |
| `mcu_erase` | Standalone erase. Requires `erase_mode: all` |
| `mcu_recover` | Vendor recovery/unlock (Nordic recover, STM32 RDP regression) |
| `mcu_reset` | Reset the target |
| `nrfutil_device_recover`, `nrfutil_reset` | Nordic-only compatibility kinds. They reject other backends |
| `hardware_id` | J-Link probes read through JLinkExe as before. ESP32 (`esptool`) without an address reads the factory MAC. Otherwise reads `hardware_id_address`/`hardware_id_words` through the backend |
| `infuse_provisioning` | Programs the generated UICR/identity hex through the backend, with the same no-erase default and explicit erase settings. It protects the written ranges for the rest of the run |
| `infuse_efuse_provisioning` | ESP32: burns the Infuse ID permanently into eFuse. Requires `efuse_burn: true`. See below |

```yaml
programmers:
  - name: st_left
    kind: stlink
    backend: stm32cubeprogrammer
    serial_number: 066DFF555654725187123456   # ST-LINK serial, required
    target_device: stm32l476rg
    speed_khz: 4000                            # optional
    connect_under_reset: true                  # optional, mode=UR (STM32 only; other backends reject it)
  - name: esp_right
    kind: serial
    backend: esptool
    port: /dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_AA:BB-if00
    target_device: esp32s3
    baud_rate: 921600
  - name: nxp_isp
    kind: usb                                  # or serial with port/baud_rate
    backend: blhost
    usb_id: "0x1fc9:0x0021"
    target_device: lpc55s69
    timeout_seconds: 300                       # per tool invocation, default 600

stages:
  - name: Flash STM32 application (no erase)
    kind: firmware_flash
    programmer: st_left
    firmware_id: your-firmware-id
    path: app.bin
    load_address: 0x08000000                   # required for .bin
  - name: Flash ESP32 application
    kind: firmware_flash
    programmer: esp_right
    firmware_id: your-firmware-id
    path: merged.hex
    erase_mode: touched_ranges                 # required: esptool always erases written sectors
    protected_regions:
      - { name: nvs, address: 0x9000, size: 0x6000 }
  - name: Erase NXP flash
    kind: mcu_erase
    programmer: nxp_isp
    erase_mode: all
```

All new keys also accept camelCase (`eraseMode`, `loadAddress`,
`protectedRegions`, `resetAfter`, `baudRate`, `usbId`, `speedKhz`,
`connectUnderReset`, `timeoutSeconds`, `flashSectorSize`, `targetConfig`,
`efuseBurn`). Programmer hardware
details remain in the station's local YAML. Server-managed runtime plans only
carry stage fields, which the HTF server stores without interpreting.
`samples/multi-vendor-programming/config.yaml` is a complete example.

### ESP32 permanent Infuse ID (eFuse)

ESP32 boards keep the Infuse ID in one-time-programmable eFuse, so no flash
erase or release image can replace it. The hardware ID is the chip's factory
MAC (12 lowercase hex digits). The HTF server returns the same Infuse ID
whenever the same hardware ID asks again.

```yaml
      - name: ESP32 read factory MAC
        kind: hardware_id               # programmer backend: esptool
      - name: ESP32 burn Infuse ID
        kind: infuse_efuse_provisioning
        efuse_burn: true                # required: burning eFuse is irreversible
        locks: [infuse_api]             # provisioning_source: infuse_api (default) or id_pool
```

Install `embeint-htf-station[esp-efuse]` in the station Python environment
(`uv sync --extra esp-efuse` in this checkout). Permanent provisioning uses
the [espefuse Python API](https://docs.espressif.com/projects/esptool/en/latest/esp32/espefuse/scripting.html)
in a subprocess with the programmer timeout. A missing dependency fails
before ID allocation. Other backends and ordinary ESP32 flashing do not
require this extra.

The station locks the configured serial port across stages using that port
on concurrent lanes, including the ID lookup. Keep the board seated and
exclude other processes from the fixture. The stage checks the MAC against
any earlier `hardware_id`, then checks the MAC and user block again after
allocation. The worker validates the MAC and blank slot on the same open
connection that issues the burn. Readback must match both the MAC and ID.
The stage requests only the necessary fields and suppresses raw eFuse tool
output in station logs.

- same ID already burned → passes without burning (safe rework)
- a different ID burned → fails; eFuse is never rewritten
- blank → burns once, reads back and verifies

The stage refuses to run once any earlier stage in the run has failed, so an
irreversible burn never follows a failed test. With `provisioning_source:
id_pool`, its `after:` dependencies are enforced like other reservation stages.

Reruns match because the Infuse API returns the same ID for the same hardware
ID, and the ID pool returns the row already claimed for the same DUT ID. With
`provisioning_source: id_pool`, rerun with the DUT ID used for the first burn;
a new DUT ID claims a new row, which the stage refuses.

Outputs: `provisioning.infuse_id` (the API value, or the pool value exactly as
reserved, so a later `commit_variables` stage matches), `efuse.infuse_id`
(`0x` + 16 hex digits) and `efuse.status` (`burned` or `already_provisioned`).
With the ID pool, `efuse.claimed_reservation` names the reserved row as soon as
it is claimed, so a row claimed by a failed run can be reconciled.
For standalone `hardware_id`, the `espefuse` CLI is taken from next to the programmer's `executable` (for example
`/opt/esptool/esptool.py` → `/opt/esptool/espefuse.py`), otherwise from `PATH`.

**Storage contract** (Infuse firmware must read the same location; upstream
infuse-sdk does not provide an Espressif reader yet). The ID is a
little-endian `uint64`, as in the Nordic UICR and STM32 OTP layouts. Blank
eFuse reads as `0`, so firmware must treat `0` as unprovisioned.

| Chip | eFuse block | Byte offset | Constraint |
| --- | --- | --- | --- |
| ESP32-S2, ESP32-S3, ESP32-C3, ESP32-C6, ESP32-H2 | `BLOCK_USR_DATA` (BLOCK3) | 0–7 | RS-coded: the block can be burned once. The whole block must be blank, so a custom MAC cannot be added to it later |
| ESP32 (classic) | `BLOCK3` | 24–31 | `CODING_SCHEME` must be `NONE`. Custom MAC, ADC calibration, secure version and MAC version are untouched |
| ESP32-C2 | — | — | Unsupported: its user eFuse is too small |

Offsets follow ESP-IDF `components/efuse/<chip>/esp_efuse_table.csv`. The
station never write-protects or read-protects the block.

### Compatibility

- Existing `firmware_flash`, `nrfutil_device_recover`, `nrfutil_reset`,
  `hardware_id` and `infuse_provisioning` configurations keep working. A
  programmer with `kind: jlink` and no `backend`, or a stage without a
  programmer, still uses nrfutil. A `kind: jlink` programmer whose
  `target_device` names an STM32, ESP32, LPC/MCX or i.MX RT part is now rejected
  instead of running nrfutil against it. Set `backend` explicitly.
- Erase default: #30 made Nordic stages and `infuse_provisioning` pass
  `ERASE_NONE` explicitly instead of inheriting nrfutil's implicit `ERASE_ALL`;
  existing Nordic configurations see no further erase change here. Every new
  backend and stage follows the same rule: no erase unless `erase_mode` (or a
  Nordic `chip_erase_mode`) requests one. Stations upgrading from before #30
  that relied on the implicit full erase must set `erase_mode: all` (or
  `chip_erase_mode: ERASE_ALL`) explicitly; there is no switch that restores an
  implicit erase.
- `infuse_validation_rtt` with `reset_before_capture` still resets with nrfutil
  (the programmer's `executable` when set). It now rejects a programmer whose
  `backend` names another tool, or whose kind belongs to another built-in
  backend (`stlink`, `serial`, `usb`, `cmsis-dap`), instead of passing that
  probe's serial number to nrfutil; use an `mcu_reset` stage there instead.
  Explicit `backend: nrfutil` also validates the probe kind and target before reset.
  Other legacy probe names without a `backend` remain supported.
- Every programming tool invocation now has a timeout (`timeout_seconds`,
  default 600 s, up to 3600 s), including legacy nrfutil stages and the
  J-Link `hardware_id` read (which also honours `transport` and `speed_khz`
  now, defaulting to SWD at 4000 kHz as before). The RTT capture tools of
  `infuse_validation_rtt` keep that stage's own timeouts.
  Raise it on the programmer for slow operations such as nRF91 modem firmware
  updates at low probe speeds. Timeout or stage cancellation terminates the
  tool's process group. A command is complete when the tool itself exits:
  helpers left in its process group are stopped, and a detached helper that
  keeps the tool's output open no longer makes a finished command hang.

### Adding a backend

Implement the `ProgrammingBackend` protocol and declare its `Capabilities`.
Subclassing `programming.backends.base.CliBackend` gives you the runner,
timeout and erase/protected-region checks. Then register it with
`programming.register_backend("name", factory)` or pass
`BasicStation(..., programming_backends={"name": factory})`. Neither can replace
a built-in backend name. Programmers select
it with `backend: name`. Other NXP tools (LinkServer, pyOCD), additional
families and other vendors fit this way, without changing stages. Many of them
are already reachable through the `openocd` backend with a J-Link or CMSIS-DAP
probe and the target's OpenOCD script.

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

With the `nrfutil` backend, `firmware_flash` and `infuse_provisioning` both use
read verification and an explicit nrfutil `chip_erase_mode` (or the equivalent
generic `erase_mode`). UICR below refers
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
fail configuration validation. This setting applies to `firmware_flash` and
`infuse_provisioning` only; it does not change `nrfutil_device_recover` or other
stage kinds.

**Recovery does not leave a guaranteed blank application image.** On nRF52,
nRF53, nRF54L and nRF91, [nrfutil recover](https://docs.nordicsemi.com/r/bundle/nrfutil/page/nrfutil-device/nrfutil-device-recover.html)
erases the device and then writes helper firmware to keep debug access open.
For flash-backed nRF52/nRF53/nRF91 targets, explicitly select
`ERASE_RANGES_TOUCHED_BY_FIRMWARE` on the subsequent application flash so it can
replace that helper. Do not assume a successful recover makes `ERASE_NONE`
sufficient. The samples explicitly select range erase for their firmware
images; the stage default remains no erase.

For recover → provision UICR → flash release, recover before provisioning,
leave provisioning at `ERASE_NONE`, then explicitly range-erase the release's
application pages. Ensure the release image contains no UICR records, or that
erase can remove provisioning. `infuse_provisioning` also defaults to no erase
so inserting a UICR-only programming stage does not silently erase an existing
validation image. Rewriting non-blank UICR may require a deliberate recover and
reprovisioning sequence; no automatic erase is attempted.

```yaml
  - name: Flash provisioned release
    kind: firmware_flash
    firmware_id: your-release-id
    path: release.hex
    chip_erase_mode: ERASE_RANGES_TOUCHED_BY_FIRMWARE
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
RTT ports remain unchanged. The RTT client's stdin is held open, so a headless
service's `/dev/null` input cannot be interpreted as repeated `0xFF` keyboard
input. RTT and custom validation-command output is read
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
