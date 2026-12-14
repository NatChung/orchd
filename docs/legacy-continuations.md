# Operator admission of legacy tasks

An existing app-server task may predate authenticated dispatch receipts. A new
Operator authorization does not prove its historical origin. `legacy_continuations`
records the new authorization and exact destination separately; it never inserts a
`task_origins` row or changes owner, model, worktree, branch, generation or session.
Tasks with any existing origin or continuation lease cannot enter this path.

`authorize` requires a trusted Operator entry and all six original worker fields.
It creates a held native lease so close/retry/adopt keep their existing protection.
A repeated identical authorization is a read; changed or revoked grants are refused.
`check` verifies the grant, destination, repository and native lease at each boundary.

`restore` holds the native per-task delivery lock and first checks process birth
identities. A live but unhealthy controller is refused. Only confirmed-dead
controllers may restart. A recovery intent is durable before spawning. A launch
whose process identity was not recorded stays uncertain and requires inspection;
it is never blindly repeated. A restored supervisor resumes the same provider
thread and reconciles its native delivery history without starting an initial turn.

The task's logical worker identity remains unchanged. Only controller endpoints,
process identities and job ID may change. Followups use the ordinary native FIFO
and stable idempotency keys. Ambiguous provider deliveries stay held until positive
provider-history evidence resolves them; absence in history never authorizes resend.

This module does not migrate all legacy tasks or authorize all channel messages.
Deployment must separately bind one exact destination, preserve untrusted input
context, retain full worker reports, approve the public response and reconcile
outbound provider receipts. Do not enable unrelated tasks as an acceptance shortcut.

## Review routing for a retained interface author

Use `authorize_retained` only for a completed, idle app-server turn with a
held native lease and an authenticated interface origin. Supply the six original
worker fields, explicit authorization, the exact destination (account, workspace,
channel, thread, project and repository), and independently verified lease ID,
owner and origin digest. The operation records a typed routing grant in the
existing transport registry. It does not create or replace the original lease,
receipt, worker, pending close or delivery journal. The original `authorize`
entry still refuses native tasks.

Keep incoming traffic disabled during setup. First reconcile outstanding source
requests. Then install the destination using `delegated_reviews.install` and
verify `check` with the exact identity and route. A missing or revoked delegation
blocks use. The old owner cannot approve a retained route in its place. A failed
installation can be retried with identical inputs. A change in identity,
destination, original request or lease requires investigation. Do not replace
the source or re-send an uncertain delivery.

Admission does not submit work. Use a stable native followup key for one user
intent and inspect its original acceptance and provider evidence on recovery.
Do not grant product actions or enable unrelated destinations during validation.

## Status callbacks after delegation

A worker can retain instructions to report progress, ask a question, or record
a final status. These callbacks still store the message and update local task
state. Once a delegated review target exists, they do not wake the historical
owner or send an extra notification to the reviewer. A successful callback
confirms local recording only. The verified turn and its task-scoped handoff
remain necessary for review and publication. Revoking the grant keeps the
historical notification route closed.
