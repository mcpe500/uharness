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

## 4. Build the agent image and evaluator image

```bash
docker build -f benchmarks/bigcodebench/Dockerfile.agent -t uharness-agent:0.1.0 .
docker pull bigcodebench/bigcodebench-evaluate:latest
```

The agent image installs Codex CLI `0.175.0`, Node.js 22, Python 3.12, and git. It does not contain the Z.ai API key.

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

## 6. Run the small non-Hard pilot first

```bash
./scripts/uharness run \
  --experiment bcb-nonhard-pilot-v001 \
  --phase pilot \
  --config configs/experiments/non-hard-pilot.yaml \
  --subset full \
  --exclude-hard-task-ids \
  --limit 2 \
  --provider-key-file /run/secrets/zai_api_key \
  --model-catalog configs/codex/models.json \
  --evaluator-image bigcodebench/bigcodebench-evaluate:latest \
  --yes-i-approve-provider-usage
```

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
- `resume` closes slots left incomplete by an earlier `solution_missing` session and
  continues with pending slots. The final summary reports counts for the whole
  experiment: `pass`, `fail`, `no_solution`, and slot states.

## 7. Validate the live provider gate separately

Run this only with explicit approval because it performs a minimal paid probe:

```bash
./scripts/uharness validate-provider \
  --provider-key-file /run/secrets/zai_api_key \
  --yes-i-approve-provider-usage
```

Do not proceed to a paid Hard campaign unless streaming, usage, and Coding Plan permission are verified.

## 8. Run the full exploratory Hard campaign only after pilot success

```bash
./scripts/uharness run \
  --experiment bcb-hard-exploratory-v001 \
  --phase exploratory \
  --config configs/experiments/bcb-exploratory.yaml \
  --subset hard \
  --provider-key-file /run/secrets/zai_api_key \
  --model-catalog configs/codex/models.json \
  --evaluator-image bigcodebench/bigcodebench-evaluate:latest \
  --yes-i-approve-provider-usage \
  --authorized-full-hard-task-set
```

This command does not start by container startup. It starts only when run manually with both authorization flags.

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
./scripts/uharness verify
./scripts/uharness publish
```

Publish creates a consistent SQLite snapshot, immutable content-addressed blobs, manifest, coverage, and atomic `latest.json`.

## 10. Pull on the laptop

```bash
~/.local/share/uharness-pull/venv/bin/uharness-pull doctor --online
~/.local/share/uharness-pull/venv/bin/uharness-pull pull
~/.local/share/uharness-pull/venv/bin/uharness-pull status
```

The laptop source ID must match `NODE_ID`, the base URL must use HTTPS unless it is the explicit loopback test exception, and the token file must be mode `0600`.
