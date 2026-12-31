# Changelog

All notable changes to this project are documented in this file. The format follows Keep a Changelog.

## BigCodeBench-Hard: baseline on the benchmark computer

- Configuration `bcb-hard-baseline-r3-gpu.yaml` (`bcb-hard-baseline-r3-gpu-v001`): the r3
  baseline as a new experiment on the GTX 1070 Ti benchmark computer.
- `wait_for_provider_quota` for BigCodeBench: a session cut by HTTP 429 runs again at most once
  after the quota resets, does not count as a missing solution, and is recorded in
  `rate-limited.jsonl`. Without the option nothing changes.

## FeatureBench: baseline on the benchmark computer

- Configuration `featurebench-baseline-r4-gpu.yaml`: the r4 baseline as a new experiment
  (`featurebench-baseline-r4-gpu-v001`) on the GTX 1070 Ti benchmark computer.

## FeatureBench: wait for the provider quota

- A session the provider stops with HTTP 429 (plan quota used up) no longer spends its slot:
  with `wait_for_provider_quota`, the slot runs again as a new attempt after the reset time
  the provider gives, and every refusal is recorded in `rate-limited.jsonl`.
- `python -m uharness.featurebench requeue-rate-limited` puts back slots that ended
  incomplete only because of such a refusal, and writes the list it requeued.
- A session cut by HTTP 429 after Codex left part of a patch also runs again; the summary
  counts the latest attempt of each slot.
- When the provider's refusal gives a reset time (also the weekly limit), `run` waits until
  it, up to 8 days, instead of waking after at most 5 h 15 min and spending another attempt.
- `python -m uharness.featurebench requeue-interrupted` puts back incomplete slots whose latest
  session stopped because the provider's answer stream or connection broke off
  (`stream_interrupted`, `transport_error`), and writes the list it requeued.

## Unreleased

- FeatureBench: `exclude_reference_failures` leaves out exactly the tasks whose official gold patch failed in `validate`, and records each with its failing tests, error lines and cause in `excluded.json` and in the experiment configuration. Enabled in `featurebench-baseline-r4.yaml`: on 2026-12-28 several astropy gold patches fail because the leap-second file in the official image is past its expiry date.
- FeatureBench: `pack_finished_sessions` packs each finished session into one tar.zst (about 23 times smaller) and removes the originals only after every file in the archive matches its size and SHA-256; `pack` and `unpack` commands. `validate` removes each task image after its last task, as `run` does.
- Add the FeatureBench baseline (`python -m uharness.featurebench`). The official FeatureBench 0.3.0 `fb infer` and `fb eval` prepare, run and grade every task; U-Harness replaces only the Codex agent, which installs Codex 0.175.0 the official way, checks the version, and runs with the BigCodeBench Codex configuration (only the gateway address and model-catalog path differ). Every model call goes through the gateway, which compose now also publishes on `127.0.0.1:${GATEWAY_HOST_PORT:-18080}`; calls still need a session token. The official gold patches must pass (`validate`) before `prepare`. Configs: `featurebench-pilot-v001.yaml` (one task) and `featurebench-baseline-r4.yaml` (fast split, 100 tasks x 4).
- Require full offline reference evidence, an explicit frozen plan and runtime identity checks before scored sessions.
- Record attempt provenance, terminal response failures, HTTP and stream errors, and incomplete usage independently.
- Disable web search and derive agent Python package pins from the pinned evaluator's installed metadata.
- Add scoped exports with all session revisions, independent assessment and usage summaries, and synthetic offline fixtures.
- Add `configs/experiments/pilot-v002.yaml`, a five-task non-Hard pilot with its own experiment ID.
- Count repair rounds from the plain-text shell and `apply_patch` results of Codex CLI 0.175.0. Counts recorded by earlier gateway builds may be too low.
- Clear the stop request once it has stopped a run, so the next `resume` continues.
- Raise the evaluator address-space and data limits from 5120 MB to 30720 MB, the BigCodeBench 0.2.5 defaults. The container memory cap stays at 3 GB. Runs recorded before this change used 5120 MB; their reference evidence no longer matches and must be regenerated.
- Reference validation now evaluates every selected ID even when one crashes, records a crash as `failed`, and keeps each evaluator's stdout, stderr, result files and a summary under `trusted/reference-work/logs/`.
- Add `configs/experiments/bcb-hard-baseline-r3.yaml`: the full 148-task Hard baseline in the `main` phase with three replications (444 sessions).
- Give the evaluator a writable `nltk_data` tmpfs; NLTK 3.8 could not save `punkt` and `stopwords` (BigCodeBench/177, /655) on the read-only root.
- Allow the Google Drive redirect target used by BigCodeBench/1012.
- Add `known_reference_failures` to experiment configs. A listed task with a reason no longer blocks launch when its reference fails, and is still run and scored, as the official evaluator does (it only warns). Every evaluation records `reference_failed` and `known_reference_failure`. Unlisted failures still block. The Hard baseline lists /101 (lib.stat.cmu.edu does not answer) and /590 (Wikibooks answers 403 to the Python-urllib User-Agent).
- Route the official evaluator through the `evaluator-egress` proxy (mitmproxy 12.3.2, pinned digest). It forwards only the exact URLs in `configs/evaluator-egress/allowed-urls.txt`, which come from the texts, references and tests of BigCodeBench-Hard tasks 101, 177, 590, 655 and 1012, and blocks and logs everything else. The official setup gives the evaluator full internet; `--network none` made these five references fail. Codex keeps no internet access.
- Scan every candidate solution before evaluation and store the scan, plus the proxy events of that evaluation, in `evaluation.json`, the evaluations table and the session artifacts (`suspicion-scan.json`, `evaluator-egress.jsonl`). Reference validation keeps `egress.jsonl` per task. A missing proxy log blocks evaluation.
- Replace the Apache-2.0 declaration with the U-Harness Thesis Research License. AI training, AI input and text and data mining are prohibited.

## [0.1.0] — 2026-12-11

### Changed
- Documentation sanitized for publication: research, deployment, and host-agent wording generalized.

### Fixed
- Relative imports in `providers/live.py` and `cli.py` that pointed beyond the top-level package; both prevented CLI startup.
- `main(argv)` now passes its argument through to the parser instead of reading `sys.argv` only.
- Added `src/uharness/__main__.py` so `python -m uharness` and `scripts/uharness` work.

## [0.1.0] — 2026-12-10

### Added
- Initial v0.1.0 baseline project structure.
- Pinned baseline configuration for Codex CLI 0.175.0, GLM-5.3-Flash, and the official Z.ai Responses endpoint.
- Baseline measurement primitives for provider token accounting, ordered SSE capture, duplicate detection, exact repair rounds, recursive redaction, and disk-space gates.
- SQLite schema, single-writer persistence, durable retry lineage, committed watermarks, telemetry gaps, and resource recording.
- Immutable session artifact storage, deterministic compression, manifests, consistent SQLite backup publication, content-addressed blobs, atomic export manifests, and an authenticated read-only export API.
- Transparent Responses gateway implementation with fail-closed telemetry, ordered raw and parsed SSE capture, request-action linkage, and provider usage normalization.
- BigCodeBench Hard preparation and official-offline evaluator command construction using the supported `BIGCODEBENCH_OVERRIDE_PATH`.
- Trusted Docker session runner with isolated workspaces, per-session Codex homes, no provider key inside the agent, resource sampling, and durable capture design.
- Explicit live provider validation command design and paid-campaign gating placeholders.
- Initial CLI source for prepare, status, stop, run, resume, publish, verify, provider validation, and service entry points.

### Security
- No credentials or research data are tracked.
- `.env.example` contains paths and non-secret defaults only.
- `.gitignore` excludes secrets, local data, databases, exports, runtime state, benchmark parquet files, compressed research artifacts, and virtual environments.

### Test status
- No automated tests were run on this development PC.
- Runtime integration and benchmark execution remain blocked for the designated testing environment.

### Known gaps
- Docker Compose, gateway and export service orchestration, full CLI bootstrap workflow, automated tests, live provider validation, official evaluator validation, and the pull-client integration remain pending.
