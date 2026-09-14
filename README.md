# Hermes Tailcat linking — 0.1.0 development preview

Standalone, opt-in Hermes plugin for a small group of trusted operator-owned devices. One gateway-owned adapter and one private-stdio Go helper per enabled profile provide network enrollment and named-peer delegation through Hermes's existing A2A tools. This is not a fleet scheduler, sandbox, public service, or generally supported Hermes release.

## Supported development base

Use a dedicated, non-multiplexed profile on the isolated Hermes compatibility checkout at `a7bf30bbdf30ea7c04deff1083eb5bc336c4f5e4`, based on `277268d83ff2204de9646f0b1e376e73ac0a5d20`. It contains Farhan Noor's authorship-preserving A2A hardening backport `43588764a295037b45810f58221450801c691bab` and a separate exact-route ownership/scoping follow-up. Installation never patches Hermes. Receiving on ordinary/unreviewed Hermes is intentionally unavailable; setup currently applies the same conservative gate to controllers.

The gate checks the Git HEAD of the checkout actually imported by the adapter and the SHA-256 of its loaded A2A adapter, protocol and security source paths. It runs at setup, gateway startup, invitation creation and helper restart. Missing Git metadata, missing/modified security files, inconsistent imported paths and unsupported revisions refuse operation. There is no skip/force switch. This catches accidental incompatible source, not a local administrator changing Python, Git, bytecode, dependencies or this plugin. Only this exact development checkout has support evidence; no upstream version range is implied.

## Source package and helper

Prerequisites: Git, Python 3.11 with this Hermes base and its normal dependencies installed, and the Go toolchain specified in `go.mod` (1.27.1). The helper pins Tailcat v0.6.0; its tag resolves to commit `790406204c002a6f109ef7c6a30a436601a1f6a8`. Checksums are in `go.sum`; helper protocol is `hermes-link-helper/1 tailcat/v0.6.0`.

Paths below are REPLACEABLE ABSOLUTE PATHS, not paths to an existing live installation. Use the `hermes` executable belonging to the isolated compatible environment, and explicitly set `HERMES_HOME` to a fresh profile on each device.

```sh
# From the supplied source bundle (not an automatically downloaded binary):
git clone /ABS/artifacts/hermes-tailcat-link.bundle /ABS/link-source
cd /ABS/link-source
go mod verify
mkdir -p /ABS/link-bin
go build -trimpath -o /ABS/link-bin/hermes-link-helper ./cmd/hermes-link-helper
/ABS/link-bin/hermes-link-helper --version

# From any other working directory, with compatible Hermes installed:
export HERMES_HOME=/ABS/disposable-worker
hermes plugins install file:///ABS/link-source --enable
hermes link setup --helper /ABS/link-bin/hermes-link-helper --region-file /ABS/region.json --receive --json
hermes gateway run
```

Build/setup may use the normal pinned Go dependency/toolchain download path. Ordinary startup downloads no executable. Setup records the helper's hash and requires explicit setup again if that executable changes. The enabled helper can contact the selected relay; importing or disabling the plugin starts no transport.

The source archive is also supplied for inspection. To produce distributions from a clean committed checkout: `python3 scripts/package.py /ABS/artifacts`. This emits a source tarball, installable Git bundle, revision and checksum manifest, and refuses dirty source or an output directory inside the repository. No generated binaries or fixture credentials belong in Git. See `third_party/TAILCAT-LICENSE`, `NOTICE` and the module manifests.

## First operator journey

Configure controllers in their own profiles with the same command but WITHOUT `--receive`, then run their gateways. The worker grants access by issuing an invitation; accepting it does not grant reciprocal permission or enroll any third peer. Aliases are local: the controller chooses `spark`, whereas the worker lists an independently generated `peer-...` alias for revocation.

In a second terminal on the worker:

```sh
umask 077
hermes link invite --ttl 300 --json > /ABS/private/invitation.json
```

Transfer this file through an operator-approved confidential channel. On the controller, either use the hidden prompt with `hermes link join --name spark --json`, or pass ONLY the invitation field on stdin:

```sh
python3 -c 'import json,sys; print(json.load(sys.stdin)["invitation"])' < /ABS/private/invitation.json | hermes link join --name spark --stdin --json
hermes tools enable a2a --platform cli
hermes link list --json
hermes link status spark --json
hermes chat --query "Ask spark to run its test suite and summarize."
hermes link tasks --json
hermes link task SUBMISSION_ID --json
```

Never paste invitations into command arguments, ordinary chat, tickets or logs. Delete protected invitation transfer files when finished. Tasks run with the receiving profile's configured inference provider, tools and workspace; credentials and model settings are not copied to the controller. A receiving agent with terminal/file tools is trusted code execution with that profile's OS permissions: linking is NOT a sandbox and cannot prevent such tools from reading local secrets or making arbitrary network requests. No reciprocal or transitive network credential is issued by enrollment; this must not be mistaken for containment of a malicious remote shell task.

Enrollment persists pending trust and consumes the invitation before issuing credentials. A separate Tailcat client-key-restricted ACK proves possession before the worker activates task access. The controller stores a pending connection before sending that ACK. A lost ACK response is an unknown pairing outcome, not permission to reuse the invitation. Status may promote a saved pending controller only after an authenticated card probe confirms activation. Incomplete inbound grants are revoked on helper restart; expired pending grants are cleaned up after at most the bounded maintenance interval. Worker records remain traceable and revocable.

## Task and recovery contract

This preview supports polling: SendMessage, GetTask, ListTasks and CancelTask (and their supported legacy spellings). Streaming, subscriptions and push configuration are rejected on both forwarding directions; link-served cards advertise `streaming: false` and `pushNotifications: false`. Routed profile/tenant access is not exposed by the link facade.

The submission journal records `dispatching`, `answered` or `unknown`, plus a remote ID when actually received. `answered` means an RPC result was received, NOT that execution succeeded. Inspect the remote task state using `link task`. A missing ID, unavailable remote, or a task lost from Hermes's in-memory task store remains execution-unknown. A gateway restart does not recover lost remote execution state from the local journal.

There is no application retry of task submission, and requests do not carry retry-enabling idempotency headers. Go may retry connection establishment or a write known to have sent no bytes; it must not replay a possibly accepted POST. Failed persistent clients can be recreated for FUTURE requests, at most three times per forwarder. A helper can be restarted at most three times per gateway run, after 2/4/8-second waits plus the one-second monitor interval. Identities and credentials survive; tasks are not resubmitted. Readiness may require another safe status/poll probe after receiver restart. After those budgets are exhausted, restart the owning gateway explicitly.

Any unknown submission blocks subsequent submissions to that alias. First inspect the journal, the remote state if its ID is known, and the receiving workspace. Only an explicit operator action permits more work:

```sh
hermes link acknowledge SUBMISSION_ID --json
```

This records acknowledgment while retaining `unknown`; it neither proves execution nor replays the old request. A later submission is a NEW task and may duplicate an effect the operator could not reconcile. This is not an exactly-once distributed execution protocol.

## Revocation, limits and disable

On the worker, use the worker-side alias from `link list`; on the controller, use `spark`:

```sh
hermes link revoke PEER_ALIAS --json
hermes link disable --json
```

Revocation's authorization cutoff is the durable local deny committed under the same lock as forwarding admission. New requests are refused even on existing connections. Already authorized work may continue; revocation never reports it cancelled. Tombstones survive restarts. Local denial does not depend on contacting the remote, and `remote_cleanup: outstanding` remains honest until the operator also revokes that side. Repeated revocation can finish interrupted local cleanup. Offline deny-only operations require the owner lock to prove no competing local lifecycle owner. Disable removes link-owned A2A aliases, closes helpers/listeners and leaves unrelated gateway operation and A2A configuration alone. It retains identities/tombstones for an explicit later re-enable. Disable before `hermes plugins uninstall tailcat-link`; separately retire protected profile state only when no old invitation/credential must be accepted again.

Current fixed preview bounds: 32 connection records including tombstones, 8 live bootstrap listeners, 16 redemption attempts per invitation, 2 concurrent submissions and 2 nonterminal A2A tasks per peer, 8 globally active tasks/submissions, 16 TCP connections per helper HTTP listener/transport service, 8 concurrent helper handlers, and 16 facade handlers. Requests are capped at 1 MiB; incoming headers at 16 KiB. Helper responses are capped and its private response queue has two slots. Completed journal retention is capped; unknown outcomes remain visible and a full journal refuses new submissions. These are admission/resource limits, not OS process/memory limits for trusted terminal tools.

Helper header/body/write/idle deadlines are 5/30/110/10 seconds; forwarding response headers have a 30-second bound, private enrollment exchanges 20 seconds, helper control responses 30 seconds, and status probes 3 seconds. Ordinary facade forwarding waits at most 105 seconds. Saturated/stalled clients receive bounded refusal or connection closure; they do not create unbounded queues. Use dedicated OS isolation if running untrusted tasks.

## Relay, platforms and troubleshooting

`--region-file` takes a Tailcat DERPRegion JSON object with RegionID and Nodes, not a whole DERP map. Omitting it selects a region from the normal map; `--derp-map-url` and `--region` are explicit setup-time alternatives. Existing saved relay changes are refused rather than silently breaking identities; revoke/re-pair for a migration. Self-hosted relays require reachable addresses/certificates appropriate for the devices. The loopback/insecure test relay configuration is NEVER a production example.

`status` separates helper availability, transport evidence, A2A authentication/readiness and pairing state. Missing engine evidence stays `unknown`; connected does not mean direct. Established runtime evidence is Linux amd64 with a local DERP and forced relay, a deterministic local provider and real Hermes chat/tool dispatch. ARM64/DGX Spark, macOS runtime, direct paths and separate physical networks require the manual acceptance procedure in `docs/NETWORK-RUNBOOK.md`. Cross-compilation is not runtime proof; Windows plugin setup is refused.

If tools are missing, verify canonical enabled identities `tailcat-link` and `platforms/a2a`, and enable the existing `a2a` toolset for CLI. Hermes may dispatch it through deferred `tool_call`; the integration test exercises that path rather than synthesizing a result. If receiving refuses compatibility, inspect the actual imported checkout—never update hashes just to make the check green. Unknown after a transport failure means inspect, not retry. After repeated helper failures or a stale peer engine, use status and an explicit gateway restart. A receiver cannot share this preview's lifecycle with another native A2A listener in the same profile.

See `docs/VALIDATION.md` for reproducible gates and explicit unverified cases. This package is review material with an upstream security dependency, not a general-installation recommendation.
