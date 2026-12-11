# U-Harness Pre-Push Security Review and File Ranking

Last reviewed: 2026-12-11
Recommendation: safe to push privately after manual review of P0 files. Public-release sanitization for research, deployment, and host-agent wording has been applied with owner approval on 2026-12-11.

## Scan result

- No credentials, API keys, bearer tokens, password values, private keys, research databases, raw telemetry, benchmark parquet files, or real `.env` files were found.
- Binary or compressed artifact candidates: none.
- Matches for `token`, `secret`, `key`, and `bearer` are code identifiers, safe placeholders, redaction logic, or documentation. No secret value is present.
- No Git history exists yet; this is an initial commit.
- `.gitignore` now excludes secrets, `.env`, local configuration, data, export, runtime, trusted datasets, compressed archives, SQLite files, virtual environments, and editor junk.
- `.env.example` contains paths and non-secret defaults only.
- Source URL list contains only official Z.ai/HuggingFace endpoints, loopback/internal Docker names, and `your-private-host.example` in the companion pull client.

## File ranking to review before private push

Read in this order.

### P0 — Security-critical or experiment-integrity critical

| Rank | File | Why review |
|---:|---|---|
| 1 | `.env.example` | Ensure every value is a non-secret path or safe default. |
| 2 | `configs/codex/config.toml.template` | Frozen Codex configuration, zero retries, internal gateway URL, and no provider secret. |
| 3 | `configs/codex/models.json` | Frozen model catalog for `glm-5.3-flash`, context, reasoning levels, tool capabilities, and truncation policy. |
| 4 | `configs/experiments/bcb-exploratory.yaml` | Full campaign gates, dataset pins, evaluation semantics, and treatment settings. |
| 5 | `configs/experiments/non-hard-pilot.yaml` | Non-Hard pilot configuration and dataset pins. |
| 6 | `src/uharness/config.py` | Official endpoint/model enforcement, safe secret file handling, defaults, and configuration errors. |
| 7 | `src/uharness/security.py` | Recursive redaction for durable records and logs. |
| 8 | `src/uharness/gateway/app.py` | Provider credential handling, session authentication, model gating, streaming ordering, fail-closed telemetry, and usage capture. |
| 9 | `src/uharness/gateway/server.py` | Provider key file loading and service defaults. |
| 10 | `src/uharness/export_api/app.py` | Authenticated read-only API, bearer handling, pagination bounds, safe export IDs, blob path handling, and no filesystem exposure. |
| 11 | `src/uharness/export_api/server.py` | Export token file loading and bind defaults. |
| 12 | `src/uharness/providers/live.py` | Only explicitly approved live provider probe, record path, and no automatic call. |
| 13 | `src/uharness/providers/zai.py` | Provider endpoint and acceptance-gate policy. |
| 14 | `src/uharness/runner.py` | Docker isolation, per-session token, agent environment, workspace isolation, capture, and redaction. |
| 15 | `src/uharness/evaluation.py` | Official evaluator isolation, dataset override path, ground-truth checks, and result handling. |
| 16 | `src/uharness/dataset.py` | Pinned dataset download, public/private task separation, and prompt construction. |
| 17 | `src/uharness/storage/database.py` | Durable schema, attempt lineage, watermarks, requests, model calls, provider usage, telemetry gaps, and query surfaces. |
| 18 | `src/uharness/storage/artifacts.py` | Immutable artifacts, session directories, compression, manifests, and integrity checks. |
| 19 | `src/uharness/storage/publication.py` | Consistent snapshot publication, logical fingerprint, atomic manifests, blob store, and coverage. |
| 20 | `src/uharness/telemetry/usage.py` | Provider token accounting, missing usage, cached input, reasoning subset, and no fabricated totals. |
| 21 | `src/uharness/telemetry/streaming.py` | Ordered SSE capture, duplicate detection, conflict rejection, and completed-response extraction. |
| 22 | `src/uharness/telemetry/repair.py` | Exact repair-round definition and duplicate action handling. |
| 23 | `src/uharness/resources.py` | Resource sampling and peak definition. |
| 24 | `src/uharness/cli.py` | Authorization gates, run/publish commands, explicit provider approval, stop/resume semantics, and no implicit campaigns. |

### P1 — Repository governance and public-readiness blockers

| Rank | File | Why review |
|---:|---|---|
| 25 | `README.md` | Public statement of purpose, status, and safety boundaries. |
| 26 | `AGENTS.md` | Persistent agent rules and no-run boundary on development PC. |
| 27 | `IMPLEMENTATION_STATUS.md` | Claims, tests, blockers, and no false integration claims. |
| 28 | `REQUIREMENTS.md` | Authoritative requirements. Sanitized for public release. |
| 29 | `ARCHITECTURE.md` | Authoritative architecture and security boundaries. |
| 30 | `DATA_CONTRACT.md` | Shared research contract and cross-repository compatibility. |
| 31 | `CHANGELOG.md` | Accurate initial release history and test status. |
| 32 | `docs/IMPLEMENTATION_PLAN.md` | Plan and environment boundary. |
| 33 | `pyproject.toml` | Python version, dependencies, scripts, and test configuration. |

### P2 — Lower-risk supporting files

| Rank | File | Why review |
|---:|---|---|
| 34 | `src/uharness/util.py` | IDs, atomic writes, hashing, timestamps, safe identifiers. |
| 35 | `src/uharness/disk.py` | Free-space policy and no automatic pruning. |
| 36 | `src/uharness/modes.py` | Baseline-only treatment-mode enforcement. |
| 37 | `benchmarks/featurebench/README.md` | Explicitly unimplemented extension point. |

## Public-release sanitization record

Applied on 2026-12-11 before publication:

- Research, thesis, and institutional wording removed from `REQUIREMENTS.md` and `DATA_CONTRACT.md`.
- Host agent references replaced with generic wording in `ARCHITECTURE.md`, `AGENTS.md`, and `docs/IMPLEMENTATION_PLAN.md`.
- Deployment sizing details and development-host details generalized.
- Git history squashed into a single clean initial commit; no pre-sanitization blob remains in the published history.
- Confirmed no hostname, host path with a username, token, session transcript, dataset row, or provider usage data is present.

## Push recommendation

Safe to push privately and publicly only with the sanitized content above. No credentials, telemetry, or datasets are committed.