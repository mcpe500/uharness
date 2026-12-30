# U-Harness Runbook

This runbook is for the approved Ubuntu Server 24.04 target host. It is not for the development PC. Docker Compose, installer scripts, and run commands are present, but live benchmark validation has not been completed.

## 1. Install server and Docker preparation

```bash
cd /srv
git clone https://github.com/mcpe500/uharness.git
cd u-harness
./scripts/bootstrap.sh
./scripts/install-server.sh
```

`bootstrap.sh`:

- Creates `.env` from `.env.example`.
- Creates host data, export, artifact, runtime, and trusted directories.
- Installs Docker Engine and Compose v2 only if Docker is absent.
- Creates empty secret placeholder files if missing.

`install-server.sh`:

- Creates `.venv`.
- Installs the package with the `benchmark` extra for dataset parsing.
- Builds `gateway` and `export-api`.
- Starts only those two services.

No firewall, public listener, provider call, dataset preparation, or campaign is started automatically.

## 2. Configure benchmark

Files to open, in this order:

1. `.env` — operational settings and secret file paths.
2. `configs/codex/models.json` — frozen model catalog.
3. `configs/codex/config.toml.template` — Codex provider and retry settings.
4. `configs/experiments/non-hard-pilot.yaml` — small pilot experiment.
5. `configs/experiments/bcb-exploratory.yaml` — full Hard exploratory experiment.

Secret values are not edited into these files. Create secret files instead:

```bash
sudo install -d -m 700 /run/secrets
sudo install -m 600 /dev/null /run/secrets/zai_api_key
```

Create the export token with random bytes:

```bash
umask 077
openssl rand -hex 32 > /tmp/uharness-export-token
sudo install -m 600 /tmp/uharness-export-token /run/secrets/export_token
rm -f /tmp/uharness-export-token
```

Then fill the provider credential with an approved key editor and leave mode `0600`.

Do not change:

- `HARNESS_MODE`
- `CLOUD_PROVIDER`
- `CLOUD_MODEL`
- `CLOUD_BASE_URL`
- `TELEMETRY_FAILURE_POLICY`

## 3. Check the target host

```bash
./scripts/doctor.sh
```

This checks environment variables, pinned provider identity, fail-closed policy, concurrency, Docker, Compose, and secret file modes.

## 4. Prepare the agent image on an approved build host

First follow [offline checks](OFFLINE_CHECKS.md). Use the Python patch version
reported by the **pinned image**, not an assumed version from an upstream Dockerfile.
Building is a separate operation requiring approval and package registry access.

```bash
docker build --build-arg PYTHON_VERSION="${PYTHON_VERSION:?use the probe result}" \
  -f benchmarks/bigcodebench/Dockerfile.agent -t uharness-agent:0.1.0 .
```

The independent agent stage receives only a package lock from the evaluator
stage. It checks Python, architecture, dependency closure, selected imports and
Codex version. A missing distribution or incompatible wheel is a blocker; do
not change package versions to make a benchmark task pass.

The runner uses Codex `danger-full-access` inside the hardened agent container.
This disables Codex's internal sandbox: Docker remains the isolation boundary.
The runner records `codex_sandbox_mode` in session metadata and the experiment
configuration hash. Use a new experiment ID for this mode; existing experiments
without a matching recorded mode cannot be continued under it.

## 5. Prepare pinned benchmark datasets

Export the configuration before running the CLI. Compose reads `.env` itself,
but the CLI does not. Use only a trusted `.env`, since sourcing it executes shell
code. Verify that `HOST_DATA_DIR` is the same host directory mounted by the
running gateway; setting the variable alone does not verify the mount.

The runner and gateway share sensitive artifacts through service group GID
`10001` in the default Compose configuration. Restrict membership in this group
to trusted operators: members can read benchmark artifacts and may modify
shared state. Ensure the runner user belongs to that group and start a new login
session after changing membership. The CLI and gateway set umask `0007` for
new shared files. Secret files remain owner-only.

Bootstrap sets group ownership and setgid permissions on the top-level data
directories. It does not recursively alter existing files or session directories.
Existing deployments must review and repair permissions on their existing data
separately before reuse. Do not change permissions on secret files. Rebuild and
recreate the gateway after updating its code.

```bash
set -a
. ./.env
set +a
```

```bash
./scripts/uharness prepare --subset hard
./scripts/uharness prepare --subset full --exclude-hard-task-ids
```

The first command validates the 148 unique Hard Instruct tasks. The second prepares the non-Hard pilot data without exposing hidden tests.

## 6. Validate and freeze the small non-Hard pilot

Run the offline checks first. The following is a launch template, **not**
part of offline verification. Obtain separate approval before any paid step.
Use the reviewed `reference_sha256` printed by `validate-evaluator`, the actual
provider evidence file from section 7, and explicit confirmation that the
provider permits this use. Confirm tool calls and continuation separately;
the minimal streaming probe alone does not establish either.

```bash
pilot=(--experiment bcb-nonhard-pilot-v001 --phase pilot
  --config configs/experiments/non-hard-pilot.yaml
  --subset full --exclude-hard-task-ids --limit 2
  --reference-sha256 "${REFERENCE_SHA256:?}" --provider-gate "${PROVIDER_GATE_FILE:?}"
  --confirm-provider-policy --model-catalog configs/codex/models.json)
./scripts/uharness freeze "${pilot[@]}"
```

`freeze` checks the local checkout, gateway container, isolated network, mounts,
images, budget settings and evidence without calling a provider. Review and
retain its `frozen_sha256` independently before launch. Only with authorization:

```bash
./scripts/uharness run "${pilot[@]}" --frozen-sha256 "${FROZEN_SHA256:?}" \
  --provider-key-file "${ZAI_API_KEY_FILE:?}" --yes-i-approve-provider-usage
```

For the five-task pilot, use `--experiment bcb-nonhard-pilot-v002`,
`--config configs/experiments/pilot-v002.yaml` and `--limit 5` in every command,
including `validate-evaluator`. Rebuild the gateway first.

For the BigCodeBench-Hard baseline with three replications, use
`--experiment bcb-hard-baseline-r3-v001 --phase main --subset hard`,
`--config configs/experiments/bcb-hard-baseline-r3.yaml`, no `--limit`, and add
`--authorized-full-hard-task-set` to `run`. It plans 148 x 3 = 444 sessions.
Validation must report all 148 references as passed before freeze is accepted.

Every `validate-evaluator` pass keeps the evaluator output for each reference in
`$HOST_DATA_DIR/trusted/reference-work/logs/<timestamp>/<task>/`
(`summary.json`, `evaluator-stdout.log`, `evaluator-stderr.log` and result files).
Read `summary.json` of a failed task first. These logs contain reference code;
they stay in the trusted area and are never exported.

Start the evaluator egress proxy once before validation or scoring. Create its
directories as the user that runs the CLI, so the proxy writes files that user can read:

```bash
mkdir -p "$HOST_DATA_DIR/trusted/evaluator-egress/ca" "$HOST_DATA_DIR/trusted/evaluator-egress/logs"
docker compose up -d evaluator-egress
ls "$HOST_DATA_DIR/trusted/evaluator-egress/ca/mitmproxy-ca-cert.pem"
tail -1 "$HOST_DATA_DIR/trusted/evaluator-egress/logs/egress.jsonl"   # proxy_started
```

The evaluator can fetch only the URLs in `configs/evaluator-egress/allowed-urls.txt`.
Blocked URLs appear in `egress.jsonl` with `"allowed": false` and in each evaluation's
`suspicion.egress.blocked_urls`. Changing the allowlist changes the reference evidence,
so validate again afterwards.

A reference listed under `known_reference_failures` in the experiment config may
fail without blocking launch; its task is still run and scored, and each evaluation
records `reference_failed`. Report results with and without those tasks. Any other
failed reference blocks launch.

Check free disk before a long run with `df -h`. The run stops when free space
falls below `MIN_FREE_DISK_GIB` (default 5).

Expected stop-and-fix points:

- Missing `--yes-i-approve-provider-usage` blocks provider calls.
- Evaluator failures are recorded separately from code failures.
- Missing provider usage stays incomplete, never zero.
- Failed sessions are retained, not overwritten.
- A session that ends without `solution.py` is recorded as `failed` with termination
  `solution_missing`. Its slot is complete and it is reported under `no_solution`; it
  is not evaluated and not retried. The campaign stops only after three consecutive
  sessions without a solution, or immediately when telemetry persistence fails.
- A task whose reference answer fails evaluator validation is reported as
  `not_evaluated` with its error. It is neither a pass nor a fail.
- `stop` takes effect before the next session and applies to one invocation. Use
  `resume` to continue afterwards. A request left from an idle period stops the next
  `run` or `resume` once.
- Use `resume` with the same arguments. Configuration drift, legacy plans
  without provenance, and unresolved scored evaluation errors block continuation.
  Preserve prior experiments; never rewrite historical attempts.

## 7. Validate the live provider gate separately

Run this only with explicit approval because it performs a minimal paid probe:

```bash
./scripts/uharness validate-provider \
  --provider-key-file /run/secrets/zai_api_key \
  --yes-i-approve-provider-usage
```

Do not proceed to a paid Hard campaign unless streaming, usage, and Coding Plan permission are verified.

## 8. Scored phases

No formal subset is defined here. Main and non-Hard pilot require positive
evidence for every selected ID. No override is accepted. Only an explicitly
approved exploratory protocol may pass `--approve-exploratory-exception APPROVAL_ID`
to freeze and launch. Use a non-secret approval reference. Only known failed
references become `not_evaluated` slots, with no paid attempt. Missing evidence
cannot be waived. Full Hard still requires `--authorized-full-hard-task-set`.
An unexpected evaluator failure during scoring persists `not_evaluated` and
blocks further sessions. Investigate without modifying historical data.

## 8a. FeatureBench baseline

The official FeatureBench harness runs and grades the tasks; U-Harness supplies the Codex
configuration and records every model call through the gateway.

1. Install the pinned package in its own environment (not the U-Harness `.venv`):
   `uv venv -p /usr/bin/python3.12 ~/featurebench-env && VIRTUAL_ENV=~/featurebench-env uv pip install featurebench==0.3.0`.
2. Recreate the gateway so it listens on host loopback port 18080: `docker compose up -d gateway`.
3. Check free disk first. Docker here keeps each image both compressed and unpacked: the smallest
   task image (packaging) takes about 27.6 GB (10.18 GB compressed plus 17.41 GB unpacked, measured
   on 2026-12-28), and the gateway refuses model calls below `MIN_FREE_DISK_GIB`.
4. With the repository `.env` loaded and the `docker` and `uhsrv` groups, run each step with
   `PYTHONPATH=src ~/featurebench-env/bin/python -m uharness.featurebench <step> --config <config>`:
   - `validate`: official gold-patch evaluation of every selected task; writes
     `trusted/featurebench/<experiment>/reference.json`. `prepare` refuses any unlisted failure.
   - `prepare`: creates the experiment and its slots, ordered by task image. With
     `exclude_reference_failures: true`, every task whose gold patch failed is left out, and only
     those; `trusted/featurebench/<experiment>/excluded.json` keeps, per task, the failing tests,
     the `E` lines of the official test output and the cause, and the experiment configuration
     keeps the task IDs with their cause.
   - `run`: one `fb infer` and one `fb eval` per slot; resumable; stops at `data/stop/<experiment>`.
     With `remove_image_after_use: true` an image is removed once its last slot is done
     (`validate` does the same). With `pack_finished_sessions: true` each finished session's
     artifacts and working directory become `artifacts/experiments/<experiment>/packed/<session>.tar.zst`
     plus `<session>.json`, the size and SHA-256 of every file; the archive is read back and
     compared with that list before the originals are removed.
   - `pack`: pack any finished session left unpacked. `unpack --session <id>`: restore one session
     in place and check every file again; restore sessions before `publish`.
   - `status`: the experiment summary.
5. Start with `configs/experiments/featurebench-pilot-v001.yaml` (one task, one session). It is a
   paid session: run it only with approval.

Provider quota: with `wait_for_provider_quota: true`, a session cut by HTTP 429 is recorded in
`trusted/featurebench/<experiment>/rate-limited.jsonl`, its slot becomes `retry_pending`, and
`run` sleeps until the reset time in the provider's message (checking the stop file every
minute). Slots spent by 429s before this existed are put back with
`python -m uharness.featurebench requeue-rate-limited --config <config>`.
Slots left incomplete because the provider's answer stream or connection broke off are put
back with `python -m uharness.featurebench requeue-interrupted --config <config>`; the list is
written to `requeued-interrupted-<time>.json` in the same folder.

## 9. Check, publish, and verify

Publication normally stops if a finalized session has no manifest. After
reviewing affected sessions, an operator may use
`./scripts/uharness publish --allow-missing-session-manifests` to publish a
partial snapshot. The SQLite snapshot still contains all experiments and
sessions. The publication manifest lists missing session manifests explicitly;
it does not reconstruct missing artifacts. Other artifact integrity errors
still stop publication.

New publication manifests and blobs are group-readable by the trusted service
group. Existing exports and reused blobs retain their prior permissions; review
and repair their group ownership, directory traversal, and file read permissions
before serving them. Re-running publish alone may reuse an unchanged export or
existing blobs and will not repair their permissions. Do not change secret
permissions.

The export API uses a dedicated non-internal bridge network to support its
published port. The host port remains bound to `127.0.0.1`; containers on that
bridge may reach the service. Recreate the service after changing Compose.

```bash
./scripts/uharness status --experiment bcb-nonhard-pilot-v001
./scripts/uharness publish --experiment bcb-nonhard-pilot-v001
./scripts/uharness verify
```

Publish creates a consistent SQLite snapshot, immutable content-addressed blobs, manifest, coverage, and atomic `latest.json`.
The optional selector filters a private backup and all revisions of matching
sessions, not the live database. `latest.json` now refers to that scoped export;
older versions remain retrievable. Unscoped publication includes all experiments.
`completeness` describes export files, `assessment` reports evaluation and slot
states, and `usage` reports known subtotals separately from nullable totals.
An export marked `final` can still contain failures or missing usage.

## 10. Pull on the laptop

```bash
~/.local/share/uharness-pull/venv/bin/uharness-pull doctor --online
~/.local/share/uharness-pull/venv/bin/uharness-pull pull
~/.local/share/uharness-pull/venv/bin/uharness-pull status
```

The laptop source ID must match `NODE_ID`, the base URL must use HTTPS unless it is the explicit loopback test exception, and the token file must be mode `0600`.
