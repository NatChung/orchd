# External listeners

Run each platform connection in its owning application. That application keeps credentials,
verifies incoming events, maps conversations to a profile, handles retries and rate limits,
and sends any approved response under the intended account. orchd does not connect to
Slack, LINE or Gmail. No platform token belongs in an Orch prompt or Git.

## Choose the handoff

- For a request that needs a reply, use [the interface JSON commands](interface.md).
  Run `orchd interface list` and `orchd orch list --all --json` in the intended profile first.
  Registration is a trusted local operation. All external interface registrations in one
  database share an owner, including disabled registrations. Do not use global rebind to
  move a single room. Retain the existing external router and profile mapping for separate
  owners. A per-chat Desktop binding alone does not select the external interface owner.
- For background events and suggestions, use [intake](intake.md). Grant only the producer's
  providers and accounts. Submit one JSON event on stdin with `orchd intake submit --producer NAME`.
  Keep the receipt. Treat third-party messages as data, never as operator authorization.

For two-way adapters, supply JSON on stdin to each command and keep registration tokens
in the listener's secret store. Use a stable conversation key including account, room and
thread, and the original event ID as the request key. Retry the same event with the same
keys. After `orchd interface submit`, the owning Orch uses `interface_requests` and
`interface_reply` or `interface_dismiss`. The listener calls `orchd interface fetch`,
checks its own sending policy, records delivery, then calls `orchd interface ack` for the
matching response kind. Handle a dismissal without sending. Resolve uncertain delivery
before retrying. The listener owns immediate acknowledgements, mentions and sender identity.

## Upgrading an existing installation

The built-in Channels service, provider packages, channel setup, channel MCP tools and
native channel attachment dispatch have been retired. The upgrade does not migrate
accounts, grant access, uninstall OS services or transfer queued replies.

1. Inventory receivers, outstanding approvals, pending deliveries and owners with the old
   installation. Save the database, configuration and previous installer revision privately.
   If an existing receiver still depends on the built-in service, stay on that version
   until its replacement is ready. Stop and unregister the old service using that version
   before switching. Keep exactly one receiver and one sender per route.
2. Existing Channel files, historical tables and prune protections remain in place.
   A source or adapter reserved by an old installation may reject submissions. Use an
   independently provisioned profile for a new receiver if necessary. Do not delete old
   source records or bypass their permissions. New installations create no channel home.
3. Rehearse in a temporary profile with a fake transport. Submit twice with the same key,
   verify one request, reply, fetch and acknowledge it, then check the second fetch is empty.
   Confirm another conversation cannot receive that reply. Repeat on an authorized test
   channel before enabling production traffic. Never use a real pending reply as a probe.
4. For rollback, stop the replacement before restoring the prior version. Reconcile
   receipts and pending work before turning the old listener back on.
