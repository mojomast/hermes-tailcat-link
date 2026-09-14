# Reproducible validation and acceptance boundaries

Use only disposable profiles/workspaces and a Python environment with the exact compatible Hermes checkout installed (editable installation is supported). Do not inherit live API credentials. The installed test verifies that imported Hermes resolves to HERMES_LINK_TEST_REPO; it removes PYTHONPATH, installs the plugin from an exported Git bundle, builds the helper from that distribution, and runs commands outside the source checkout. The deterministic provider executes real receiving terminal tooling; its fixed prose is not used as proof of execution. The workspace counter and journal/remote-ID assertions are the proof.

From a CLEAN COMMITTED plugin checkout:

```sh
export HERMES_LINK_TEST_PYTHON=/ABS/isolated-python/bin/python
export HERMES_LINK_TEST_REPO=/ABS/compatible-hermes
export GOPATH=/ABS/go-cache
export GOCACHE=/ABS/go-build-cache
# Populate pinned dependencies explicitly during development if needed.
go mod verify
$HERMES_LINK_TEST_PYTHON -m unittest discover -s tests -p 'test_*.py' -v
go test -race -count=1 -v -timeout 20m ./...
ruff format --check .
ruff check --select F,E9 .
git diff --check
```

Run unittest with disposable HOME and HERMES_HOME. Go integration tests SKIP when their required environment variables are missing; a skipped run is not acceptance. The installed test builds its helper with `-race` and retains race reports privately so helper stderr suppression cannot conceal a race. Its gateways use env-isolated subprocesses. Test model holds use events and bounded release, not a pretend A2A implementation. The local relay has no dependency on paid inference or a public relay.

On the compatible Hermes checkout run its required wrapper:

```sh
HOME=/ABS/disposable-home HERMES_PYTHON=/ABS/isolated-python/bin/python scripts/run_tests.sh tests/plugins/test_a2a_peer_ownership_http.py tests/plugins/test_a2a_plugin.py tests/plugins/test_a2a_phase23.py tests/hermes_cli/test_plugin_cli_registration.py
```

The source-package script refuses dirty files. Keep result logs OUTSIDE the repository; full profile logs can contain credentials/session content. Publish only reviewed/redacted summaries. Package manifests bind source revision and SHA-256 values. Final command results and full revisions belong in the separate contribution handoff, not self-referential product version strings.

## Evidence coverage

The installed journey checks native installation, setup and gateway lifecycle; controller-only invitation refusal; two network enrollments; replay denial; regular chat and deferred existing-tool dispatch; initial script execution exactly once; real owner/Bob-owned task controls, cross-peer get/cancel/list denial and conversation isolation; root/profile/tenant refusal; polling-only cards and rejected subscriptions/push; concurrent redemption through two real Tailcat clients; pending task denial and wrong client-key ACK denial; interrupted pending cleanup after helper death; bounded concurrent submissions with a healthy peer control; unknown submission after remote side effects/helper loss, no automatic replay, and explicit operator acknowledgment; helper/gateway identity recovery; active revocation with earlier authorized work, restart persistence, another peer remaining usable; idempotent disable, alias cleanup, helper exit and surviving unrelated gateway process.

Transport tests additionally cover wrong bearer, unknown client key, redirect refusal, fixed-address restart, bounded stalled headers and oversized bodies. Contract tests cover source-hash/path checks at configure/factory/restart call sites, unsupported Git revisions, inert registration, redacted request failures, actual task-store limits that survive detached callers, and disabled admission/ACK cutoff. Enrollment unit tests cover state transitions and durable tombstones. The separate Hermes HTTP regressions cover legacy unowned records and owner streaming/push semantics in CORE (not support for those modes through this plugin).

## Do not overstate acceptance

The finite closeout fixture enumerates durable consumption, pending metadata, secret issuance, listener/response creation, both activation commits, controller persistence, and final ACK response loss. It traces the installed source without replacing transport/authentication/storage, and abruptly exits the owning test gateway at each selected boundary. Transaction-internal interruptions are grouped with their pre-commit side because SQLite FULL transactions roll back; individual machine instructions are not separate cases. The fixture also synchronizes ACK/revoke orderings, crashes before/after task-ID journaling, stalls an actual GetTask response while killing its owned helper, seeds legacy unowned records into the actual receiving task store, and checks them through installed forwarding. Socket saturation tests exercise refusal and recovery, alongside the actual task-store and installed submission quotas. These are test definitions, not standalone proof: require the matching candidate's detached run record and successful exit statuses.

The fault launcher is exclusively a test executable. Its private filesystem controls are not registered plugin commands or network interfaces. It runs the native gateway CLI and does not modify imported security source. Receiving terminal access remains trusted execution; hostile shell containment and transitive shell-network prevention are explicitly not promised.

A single local forced-relay journey does not prove direct connectivity, two-network NAT behavior, DGX Spark operation, all platform runtimes, durable remote task execution recovery, or an exactly-once distributed protocol. Polling-only support deliberately leaves streaming/callback requirements unmet. Review this as a restricted development preview; neither a merged security dependency nor these remaining acceptance cases may be inferred from packaging success.
