# Embedded Direct Execution V1

On macOS, JudgeAI launches the direct supervisor for one already reserved Embedded V1 run. The supervisor performs process containment and writes local cleanup evidence. JudgeAI owns the business lease, retry policy, and result publication.

## Commands

~~~text
python -B -m pdffast.direct_execution capabilities --state-root <private-directory>
python -B -m pdffast.direct_execution run --state-root <private-directory> --host-id <id> --run-id <judgeai-id> --owner-fd <fd> --start-fd <fd> --timeout <seconds> --log-path <absolute-path> -- <embedded-core-command>
python -B -m pdffast.direct_execution status --state-root <private-directory> --host-id <id> --run-id <judgeai-id>
python -B -m pdffast.direct_execution cancel --state-root <private-directory> --host-id <id> --run-id <judgeai-id>
~~~

Use an absolute, canonical path to a private state directory owned by the executing account (mode `0700`). Run `capabilities` first to initialize it. Use `judgeai_` followed by 32 lowercase hexadecimal digits for each `run_id`. Pass the same ID to the Embedded request. Normal callers persist its `host_id` in the business record and pass it on every operation. The identifier is tied to the directory incarnation and stable machine identity. A replaced state directory or a different host requires operator evidence before JudgeAI can retire the old attempt. On the same installation, a new kernel boot proves prior processes ended. The supervisor writes a durable HOST_REBOOT cleanup receipt for prior unfinished attempts and retains prior terminal receipts. Missing or unreadable evidence leaves the attempt pending.

The Worker holds the only write end of the owner lifetime pipe. The optional start descriptor is a bidirectional socket. The supervisor sends `R` only after persisting the claim and scope. The Worker reviews its business lease and sends `1` to authorize work. Cancellation or lease-holder loss before authorization closes the startup gate. Neither descriptor is inherited by providers. `run` blocks until the supervisor emits an outcome, outside of the Worker's business transaction.

Control commands write a single JSON object to stdout on successful protocol exchange. Their zero process exit does not represent the Core exit. The result includes `schema_version=1`, `host_id`, `run_id`, `state`, `reason`, `cleanup_complete`, and `core_exit_code`. A verified cleanup may also include `cleanup_evidence` and `scope`.

| State | Meaning |
| --- | --- |
| `MISSING` | No local claim was observed. Cleanup is unconfirmed. |
| `RUNNING` | The original supervisor is active, including while awaiting launch authorization. |
| `PENDING` | The scope still has live processes or its cleanup cannot be verified. |
| `COMPLETED` | Core returned a nonnegative exit code and the process scope was cleaned. JudgeAI still validates the Embedded execution receipt and artifacts. |
| `INTERRUPTED` | Core or supervisor ended abnormally, the owner disappeared, a deadline elapsed, or authorization was refused. Use the cleanup proof before retrying. |
| `CANCELLED` | A local stop completed, or cancellation fenced a run before any claim. |

Cancellation of a missing same-owner run writes a durable tombstone, so a delayed supervisor cannot launch that run ID. An ambiguous cleanup never authorizes another launch. Each manual probe must retain the original run ID and host identity.

## Platform boundary

- macOS uses a dedicated session and process group. An in-group guard stops its own group when the supervisor disappears. Recovery only observes the recorded group after supervisor loss. It sends no signal to an unanchored numeric process group. Provider processes must remain in the group. An observed escape makes the cleanup unconfirmed.
- The supervisor checks the guard pipe before authorizing Core and while Core runs. If the guard disappears, the supervisor can stop the group while it still holds the unreaped session leader. A lost guard can interrupt a run with reason `GUARD_EXITED`. Cleanup still requires proof that the group is empty. A child observed outside the group, including during shutdown, leaves the run `PENDING` with reason `SCOPE_ESCAPE`.

The macOS tests use synthetic short-lived providers.
