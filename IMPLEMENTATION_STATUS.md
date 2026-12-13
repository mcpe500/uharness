# U-Harness Implementation Status

Last updated: 2026-12-13
Repository: `u-harness`
Milestone: `v0.1.0` — Baseline and Research Observability

## Current status

Baseline implementation only. `validate-evaluator`, `freeze`, run/resume checks,
search restrictions, agent dependency probing, terminal-event accounting and
experiment-scoped publication are implemented in source. Runtime acceptance of
these changes is pending on the designated host. See `docs/OFFLINE_CHECKS.md`.
No formal configuration or exclusion list has been selected. Treatment modes
remain reserved and rejected; a baseline run cannot demonstrate treatment effects.

The development host is coding-only. No synthetic test execution, image inspection,
build, live provider call, deployment, or campaign for these changes occurred here.
Do not infer permission to run from this document. Historical snapshots are not
retroactively certified by the new controls.

---

## Historical implementation notes (2026-12-11)

The remaining sections describe the original development snapshot, not current
test coverage, launch instructions, or deployment readiness.

## Completed functionality

### Repository governance
- Root `AGENTS.md`, `README.md`, `REQUIREMENTS.md`, `ARCHITECTURE.md`, `DATA_CONTRACT.md`, `IMPLEMENTATION_STATUS.md`, and `CHANGELOG.md`.
- `.env.example`, `.gitignore`, provider gate plan, pre-push security review, and implementation plan.

### Partial CLI
- Initial CLI entry point exists for `doctor`, `prepare`, `status`, `stop`, `run`, `resume`, `publish`, `verify`, `validate-provider`, `serve-gateway`, and `serve-export`.
- Explicit provider-usage approval gate and full Hard campaign authorization gate.
- Static verification on this development PC: every module imports cleanly after dependencies are installed, and `uharness doctor` returns `status: ok` with scratch data/export directories.
- Three entry-point defects were found by that check and fixed: relative imports in `src/uharness/providers/live.py` and `src/uharness/cli.py` that pointed beyond the top-level package, `main(argv)` ignoring its argument, and a missing `src/uharness/__main__.py` for `python -m uharness`.
- No provider call, dataset preparation, evaluator run, Docker build, gateway server, campaign, or export API request has been executed here.

### Untested deployment scaffolding
- Bootstrap script creates `.env`, host directories, secret placeholders, and installs Docker only if missing.
- Install-server script creates a virtual environment, installs the benchmark extra, builds containers, and starts only gateway and export API.
- Dockerfiles exist for the gateway, export API, and isolated Codex agent image.
- Compose defines internal agent network, provider egress network, export-only network, read-only services, non-root users, secret files, and no agent Docker socket.
- Runbook, wrapper script, doctor script, and `.dockerignore` exist.
- No container build, Compose startup, Docker image pull, provider call, dataset download, or campaign has been executed here.

### Configuration and validation
- Baseline-only mode enforcement; reserved treatment modes are rejected.
- Validated provider identity: `zai`, model `glm-5.3-flash`, endpoint `https://api.z.ai/api/v1`.
- Safe default settings, file-based secrets, owner-only secret-file checks, bounded disk gate.
- Codex pin recorded: version `0.175.0`, npm integrity `sha512-sKjmKQxqx9+m5pQGuh1jfEQpr9J2e5mDd12tIeppLpQmNMVOeNBaX/fjUxzMEw5IXtIBod/HMCQxezB2nNn7pw==`.
- BigCodeBench pin recorded: package `0.2.5`, source revision `09dd993f46c3fbf3a799465bb96d524edcb0b199`, Hard dataset revision `298d2cc7b96612e15e47313c3603ee124cee0c1f`, split `v0.1.4`.

### Measurement correctness
- Original provider usage normalization for Responses usage, including cached input and reasoning output subsets.
- Known subtotal vs incomplete total. Missing usage is never treated as zero.
- Ordered SSE decoder with incremental UTF-8 handling, chunk and event capture, duplicate event detection, and conflicting duplicate rejection.
- Exact repair-round calculation from unique action IDs and first-reported failures; repeated request history cannot increment rounds.
- Telemetry fail-closed path: disk gate, artifact persistence, journal persistence, and durable recording before provider calls.

### Durable storage and publication
- SQLite schema, WAL, single writer, full transactions, watermarks, attempt lineage, sessions, requests, model calls, tool actions, request actions, resources, evaluations, events, and gaps.
- Durable queue attempt states and stale-running reconciliation.
- Immutable per-session artifacts with manifests, SHA-256 references, deterministic compressed JSONL, original and evaluated solutions, config snapshots, sanitized runtime output, and codex-history collection.
- Consistent SQLite snapshot publication using backup API, content-addressed blobs, logical fingerprinting, unchanged-version suppression, atomic latest publication, and SQLite quick_check.

### Gateway and benchmark design
- Transparent Responses gateway implementation with authenticated session attribution, provider key isolation, provider request/response capture, ordered streaming forwarding, no retries, no fallback, and raw usage capture.
- BigCodeBench preparation design with private/public task separation; only the Instruct prompt enters the agent workspace.
- Official evaluator command construction for isolated no-network execution using `BIGCODEBENCH_OVERRIDE_PATH`.
- Trusted session runner design for isolated Codex Docker execution, per-session token, per-session Codex home, resource sampling, solution hashing, graceful interruption, and durable finalization.
- Read-only authenticated export API routes for health, latest export, paginated exports, manifests, and immutable blobs.

## Pending functionality

- Complete CLI commands: `doctor`, `prepare`, `smoke`, `run`, `status`, `resume`, `stop`, `interactive`, `verify`, `publish`.
- Static smoke check of the gateway and export API applications without provider calls on the development PC; runtime routes remain unexercised.
- Execute and validate the Docker, Compose, bootstrap, install-server, and runbook workflow on the target host.
- Provider live-verification CLI command and recorded gate.
- Complete authoritative-dataset preparation workflow for both the 148-task Hard campaign and a small non-Hard pilot.
- Official evaluator cache preparation, reference-solution validation, ground-truth gate, calibrated evaluation verification, and resource-headroom measurement.
- Full automated test suite.
- Pull-client integration test and cross-repository contract test.
- Documentation of full installation, operation, recovery, limitations, and reproducible campaign protocol.

## Architectural decisions

- The trusted runner calls Docker through host CLI. The agent container never mounts the Docker socket.
- The gateway is the only service holding the provider credential. The agent receives only a per-session internal token.
- Codex provider retry and stream retry settings are zero. The gateway performs no retries or fallback calls.
- Codex native context management is preserved. U-Harness adds no compressor, prompt rewriter, router, cache, local SLM, or additional inference.
- Native Responses API is the required wire API. The Z.ai endpoint is frozen; adapters require explicit approval.
- BigCodeBench Hard data is pinned to a Hugging Face revision. Private records with tests and reference solutions remain outside all agent mounts.
- The official evaluator is trusted and offline after the Codex session ends.
- Failure states are explicit: infrastructure error, code failure, telemetry failure, missing usage, unknown outcome, and interrupted state are not conflated.
- Raw provider usage is authoritative for cloud token consumption. Codex usage may cross-check only.

## Test results

No automated tests, static execution, Docker builds, live provider probes, dataset downloads, official evaluator runs, smoke tasks, pilots, or benchmark campaigns were run on this development PC. The development environment was inspected only to record that it uses Python 3.10 and has no Docker, and is not the deployment host.

## Known issues

- The CLI entry point is implemented in source but has not been executed. Do not treat runnability as proven.
- No test suite exists yet.
- Docker and Docker Compose are absent on the development PC.
- Live Coding Plan permission, Responses streaming behavior, tool calling, usage payload, and credit behavior are not verified.
- Full 148-task BigCodeBench-Hard support is designed but not validated end to end.
- Docker and Compose scaffolding is source-complete but untested.
- The big developer environment risk is the provider gate: no paid campaign may begin until permission, streaming, tools, and usage are explicitly verified.

## Blockers

- Explicit owner approval for live Z.ai provider probes, any paid campaign, and public repository publication.
- Docker build and official evaluator execution on the target VPS.
- trusted evaluation of BigCodeBench Hard dataset preparation and reference-solution validation.
- Integration with `u-harness-pull` after the export API is deployed and tested.

## Next implementation steps

1. Implement the full CLI and argument validation.
2. Add Dockerfiles and Compose with isolated networks, secrets, persistent host storage, and no public ports by default.
3. Add bootstrap, doctor, prepare, smoke, run, status, resume, stop, verify, and publish workflows.
4. Create synthetic and fault tests for provider usage, streaming capture, duplicate events, missing usage, repair rounds, session isolation, restart recovery, disk failure, export authentication, snapshot consistency, and secret redaction.
5. Validate the provider gate only after owner approval.
6. Run a synthetic smoke task, then a small non-Hard pilot, and record metrics before any Hard exploratory campaign.
7. Verify pull-client synchronization, archive restoration, and research completeness.
