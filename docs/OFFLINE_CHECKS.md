# Offline verification on the designated test host

Use a clean checkout, an already provisioned virtual environment and no
credentials. Stop on any failure. No installation, deployment, provider probe,
agent session, publication of real data or campaign is part of these checks.

## 1. Synthetic suite

```bash
git rev-parse HEAD
git status --porcelain
PYTHONPATH=src .venv/bin/python -B -m unittest discover -s tests -v
```

Expect the reviewed commit, an empty status and `OK`. Tests use temporary
databases, mock HTTP transport and synthetic reference results. They check
exact request forwarding, rejected search tools, interrupted streams,
failed/incomplete responses with and without usage, binding mismatches,
blocked resume, pilot selection and scoped export integrity. No Docker or real
benchmark task is needed. Report the count, failures and exit code.

## 2. Inspect the pinned evaluator without starting its entrypoint

```bash
image=bigcodebench/bigcodebench-evaluate@sha256:a3cd34ec3840a49d6b7afb240f4bdd47c350bc5991043fd0a91773830f7cd405
docker image inspect "$image" --format '{{.Id}} {{json .RepoDigests}}'
docker run --rm --pull=never -i --network none --read-only --cap-drop ALL \
  --entrypoint python3 "$image" -B - < benchmarks/bigcodebench/probe.py
```

Expect the exact repository digest, a `# Python X.Y.Z ARCH` line and sorted
`package==version` lines. The probe reads distribution metadata only. Missing
images, packages, or version conflicts block approval. Do not pull or build here.
If an independently approved new agent image already exists, compare both:

```bash
PYTHONPATH=src .venv/bin/python -B -c 'from uharness.protocol import agent_compatibility; print(agent_compatibility("uharness-agent:0.1.0"))'
```

Expect matching installed versions, a lock hash and Codex `0.175.0`.

## 3. Optional reference validation on a separately authorized offline test volume

Only after permission for official reference execution, use a fresh, writable
test data root with both pinned datasets already prepared in `trusted/datasets`.
Do not inspect private records. A cache miss must stop without downloading.

```bash
./scripts/uharness --data-dir "${OFFLINE_TEST_ROOT:?}" --export-dir "$OFFLINE_TEST_ROOT/export" \
  validate-evaluator --experiment bcb-nonhard-pilot-v001 --phase pilot \
  --config configs/experiments/non-hard-pilot.yaml --subset full \
  --exclude-hard-task-ids --limit 2
```

Expected acceptance: exit 0, `validated: 2`, `failed: []`, and a reference
fingerprint. Validation writes immutable evidence under `trusted/reference-gates`.
Exit 1 means reference failure; exit 2 indicates a blocked check. Report only
metadata and error classes. A hash binds trusted evidence; it does not certify
the operator. No exception flag is valid for this pilot. Stop here.
