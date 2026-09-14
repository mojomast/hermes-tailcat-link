# Hermes Tailcat linking — development components, not an installable feature

This repository is an incomplete implementation milestone. Do not install it into a live Hermes profile or expose a live A2A gateway with it. It does not yet register `hermes link` commands. Pairing over the network, credential provisioning, process ownership, full revocation, task recovery, packaging and operator setup remain unfinished.

## Implemented and exercised

`transport/` wraps Tailcat v0.6.0 as a Go library, with an explicit persistent identity, PSK, fixed relay region, required client-key allowlist and one fixed TCP HTTP endpoint. It does not expose SSH, filesystem, UDP, exit-node, subnet or arbitrary-port forwarding APIs. Constructing a client does not start the network stack. Server startup rejects missing identity/relay/allowlist prerequisites. HTTP redirects and changes to the logical peer origin are rejected. Server close closes accepted HTTP connections and its Tailcat engine, not agent execution.

`enrollment.py` is a durable one-way authorization state component, not yet connected to the transport. Invitations are random single-use capabilities; only SHA-256 verifiers are persisted. SQLite serializes concurrent redemption. A successful redemption commits a consumed invitation and pending peer before provisioning credentials. Activation takes a Hermes secret reference, not a bearer value. Interrupted pending grants can be abandoned without restoring the invitation. Revoked peers retain a tombstone and a reference for outstanding credential cleanup. Ordinary status omits public identity, invitation and credential references. The receiving worker grants controller-to-worker access only.

`tests/hermes_fixture.py` uses the real Hermes A2A adapter, real named-peer config resolution and real A2A client tools. Only inference is replaced: a deterministic handler executes a tiny test suite in its disposable workspace and returns its stdout through the A2A reply path. `TestHermesA2ATask` connects those pieces through real Tailcat engines and local DERP/STUN. It verifies one execution and rejection of a wrong A2A bearer token. This is not a demonstration of completed enrollment or plugin registration.

## Versions

Initial Hermes test target: `277268d83ff2204de9646f0b1e376e73ac0a5d20`. No broader supported Hermes version range has been established.

Tailcat: `v0.6.0`, source commit `790406204c002a6f109ef7c6a30a436601a1f6a8`. Dependencies are recorded in `go.mod` / `go.sum`. Go 1.27.1 is required by this pinned dependency. No automatic binary download or runtime installation exists.

The integration belongs in a standalone plugin according to Hermes CONTRIBUTING.md, Third-Party Product Integrations. No Tailcat-specific Hermes core patch is proposed.

## Reproduce the current tests

Create a separate Hermes checkout and Python environment with its dev extras. Do not point the fixtures at a live profile. From this repository:

```sh
python3 -m unittest discover -s tests -p 'test_enrollment.py' -v
export HERMES_LINK_TEST_PYTHON=/absolute/path/to/disposable/venv/bin/python
export HERMES_LINK_TEST_REPO=/absolute/path/to/hermes/checkout
go test -race -count=1 ./transport
TS_DEBUG_ALWAYS_USE_DERP=true go test -count=1 -v ./transport
```

The Hermes integration test skips if either test-path variable is missing; a skipped test is not integration evidence. Child environments are constructed without inherited model credentials. The tests use localhost DERP following Tailscale's `integration.RunDERPAndSTUN`, and suppress Tailcat diagnostic strings which may contain secret-bearing addresses. The force-DERP setting is a test-only upstream engine knob, not an operator-facing configuration feature and does not change the host firewall.

```sh
GOOS=linux GOARCH=arm64 go build ./transport
GOOS=windows GOARCH=amd64 go build ./transport
GOOS=darwin GOARCH=arm64 go build ./transport
```

These are package cross-compilation checks, not evidence of runtime support or a compiled helper executable. Linux amd64 is the only runtime exercised. DGX Spark/ARM64 hardware and two separately networked machines were unavailable. Direct-path status was not measured. Forced DERP successfully carried the fixture task, but no operator health/status command exists yet.

## Security prerequisites before exposing A2A

The target Hermes checkout drops authenticated identity before task get/list/cancel/subscribe/push dispatch. A separate real-HTTP witness confirmed authenticated Bob can retrieve Alice's task. Do not mistake the green existing A2A tests for peer isolation.

Existing upstream work overlaps these prerequisites:

- https://github.com/NousResearch/hermes-agent/pull/102672 — authenticated task/conversation scope and callback hardening; author Farhan Noor, commit `19763dac9b7b3268aca582496c75956fe4380f39`.
- https://github.com/NousResearch/hermes-agent/pull/111123 — origin-bound credentials, client streaming and ambiguous outcomes; contains unrelated carried changes that must not be blindly imported.

The selected A2A changes from 102672 do not apply cleanly to the initial checkout (adapter and security conflicts). They have not been imported or independently reimplemented here. Preserve authorship when integrating the appropriate upstream fix. The base client also follows card-advertised URLs; the spike's transport pins its own destination, but this is not yet a completed integration into the normal Hermes client.

## Remaining release requirements

Complete native plugin registration and CLI, protected invitation exchange, Tailcat identity-to-A2A principal enforcement, single profile-scoped process owner, helper control contract, secret persistence, active per-peer revocation, alias reuse/re-pair policy, submission journal and recovery, cancellation reporting, bounded active requests and slow-reader tests, trusted installation metadata, and operator documentation. Enrollment status currently describes stored authorization state only, not connectivity or completed cleanup.

The current server has HTTP timeouts and header limits, but does not yet impose the required global concurrency and message-size quotas. The library suppresses diagnostics instead of providing production structured observability. It must not be advertised as production safe.

Tailcat is experimental and relies on DERP bootstrap/relay infrastructure. It is not infrastructure-free. See its upstream SECURITY.md and installation documentation before designing the final trusted-device deployment. A production self-hosted relay setup guide is still required.
