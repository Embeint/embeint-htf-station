# Web operator interaction protocol (v1)

Deploy compatible server support before enabling `runtime_schema: 2` with
`operator.transport: web` and `required_capabilities: [operator-prompts-v1]`.
Legacy YAML keeps the existing runtime. Transport is explicit: a web plan never
falls back to desktop or standalone `run_once`. Shared Nordic production plans
require `nordic-production-v1`, `infuse-validation-policy-v1`, and
`run-command-receipts-v1`. The legacy Tauro plugin capability remains supported
for older pinned plans.

The station publishes `/interaction` events and receives `/cmd` commands at
`htf/v1/{orgId}/{stationId}`. Use QoS 1 and never retain actions. Broker permissions
are limited to the authenticated station. Persist report/interaction outboxes and
command receipts on local durable storage. A broker PUBACK is insufficient.

| Event / command | Application receipt and effect |
| --- | --- |
| `epoch-register` | `operator-event-ack` establishes a fresh process epoch and fences unfinished old executions. |
| `run-command-received` | `operator-event-ack` confirms the SDK's durable claim of an initial run command. It binds command ID, revision and every run/execution/lane to the current epoch. The SDK waits for acceptance before preparing the run; duplicate starts repeat the receipt without enqueueing again. |
| `epoch-heartbeat` | Replaceable liveness snapshot with no durable receipt or reply; lists exact registered waiting identities. The first heartbeat after registration enables run submission. |
| `operator-prompt-opened` | `operator-event-ack`; retries preserve delivery ID and prompt ID. Server renders only the pinned YAML definition. |
| `operator-prompt-response` | `command-applied` stops command retry; the station also sends `operator-prompt-consume-requested`. Recording or delivering a choice alone grants nothing. |
| `operator-prompt-consume-requested` | `operator-prompt-consume-result`; grant serializes with cancellation/expiry. A transient liveness rejection has `retryable: true` and keeps the same request queued. |
| `operator-prompt-consume-result` | `command-applied` stops retry. Resolve only a matching live waiter, response ID and control version; unmatched commands never supply future input. |
| `operator-prompt-cancel` | `command-applied`; closes a waiter without approval. |
| `operator-prompt-cancelled` | `operator-event-ack`; station cleanup closes pending server state. A consumed decision remains historical evidence. |
| `command-applied` | `operator-event-ack`; duplicate command applications replay this receipt without resolving twice. Event acknowledgements themselves need no application receipt. |

All prompt messages bind org, station, run, lane, configuration revision, execution
ID, stage execution ID, stage index, prompt key, prompt ID and attempt. The runner
supplies these identities; plugins request a declared key through
`await context.operator.request(prompt_key="connect_ble", attempt=attempt)`.
The SDK registers the waiter before publishing, returns a typed decision only
after consumption, and removes it on exit. New connection attempts need a new
prompt/decision. `OperatorAborted`, `OperatorExpired`, `OperatorUnavailable` and
`OperatorConfigurationError` fail closed.

The server stores pending → answer-recorded → consumed. Cancelled, expired,
superseded and invalidated prompts cannot approve later work. Consumption means
accepting a decision for the current wait, not successful programming. Cancellation
after consumption requests stopping remaining work and cannot undo in-flight work.
Browser refresh/disconnect provides no answer. Null wait timeout is indefinite;
bounded waits accept 1–86400 seconds, independently of probe timeout.
The server owns the expiry deadline and serializes it with consumption; the SDK
does not abandon an already consumed decision through a second local deadline.

Temporary MQTT disconnects preserve in-process scheduler/waiters. Stage entry
waits for database acknowledgement before hardware runs. A process restart never
restores hardware tasks or approvals. Replay durable final results before epoch
fencing so completed hardware stays complete; incomplete commands become interrupted
and require reconciliation and a new explicit run. Uploaded configuration is fetched
by run ID and pinned for that execution. Changing transport or lane topology requires
restarting the idle station.
Queued abort reports use the queued run's pinned revision, execution and epoch
and are stored durably. Configuration fetches run outside the receive loop, so
responses and cancellations remain responsive while another command is prepared.
Each StageContext carries its pinned `operator_transport` for plugin selection.

Prompt objects reject unknown fields, expressions and `${...}` references before
environment expansion. V1 supports static plain text plus the server's contextual
station/lane/DUT/stage projection; arbitrary dynamic display fields are rejected.
Completion views accept only `run.dut_id` and `confirmed.infuse_id`. Confirmed
IDs are nonzero 64-bit canonical hex strings, never JavaScript numbers. Production
completion evidence is reported durably and validated by the server; dismissing
the notice has no hardware meaning.

## Shared Nordic and managed Infuse stages

`nordic_wait_for_target` gates each bounded attempt behind a fresh Continue;
`recover_before_identify: true` explicitly authorizes nRF91 erase/unlock within
that attempt. The checked recovery, flash, modem-upgrade, validation and hardware-ID
stages require the same connected MCU throughout the execution. Programmer
`excluded_hardware_id` can reject a DK's onboard chip. Firmware stages reject
unbootable nRF91 application-only images after recovery.

`validation_policy` uses exact counts. Its optional
`corrupted_output_fallback: exact_summary` accepts missing individual PASS records
only when output corruption was detected and the final intact SYS:PASS summary
matches the pinned count. Default `reject` preserves strict telemetry requirements.
Explicit FAIL/ERROR, missing/bad completion and required modem identifiers are
never repaired. Substituted tests do not gain PASS evidence or verified telemetry.
`manual_pass_substitution: [LED]` still needs the separate later visual question.

`infuse_reserve` supplies `infuse_board_id` as a nonzero UUID. The existing cloud
provisioning API uses the project's Infuse integration credentials to look up the
MCU, reuse an exact registration or reserve the modern project `infuse_id` pool.
The cloud persists identity selection before creating a registration and confirms
the returned MCU, board, organisation and ID. No API key reaches the station.
`infuse_provisioning` with `provisioning_source: managed_infuse` writes the
documented 64-bit little-endian ID at nRF9151 UICR 0xFF8108, and verifies both MCU
and ID on the chip. Nonblank conflicting storage requires explicit reconciliation.
`nordic_production_flash` verifies the same MCU and unchanged full UICR page;
`infuse_commit` obtains the cloud's pool commit or reuse receipt and produces
completion facts. Broker/HTTP recovery never repeats an uncertain hardware write.

New desktop runtimes advertise `supportsCommandReceipts` and repeat durable
`commandReceiptIds` in heartbeats. The cloud retries their starts until receipt;
older runtimes keep legacy publication semantics. Web receipts always use the full
epoch/execution handshake, even when heartbeat receipt IDs are present.
