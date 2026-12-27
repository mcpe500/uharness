# U-Harness — Architecture

## Deployment
Host: Docker Engine + Compose v2, SSH, persistent disk, optional private VPN/reverse proxy for TLS. Use non-root users, least privilege, no Docker socket in agent, no privileged containers. Orchestrator is trusted; can launch isolated task containers through host CLI. Separate internal agent network (only gateway reachable) from gateway outbound provider network; evaluator has no direct network: it reaches only the exact URLs in `configs/evaluator-egress/allowed-urls.txt` through the `evaluator-egress` proxy, which logs every request. Gateway alone holds provider secret. Export API read-only, separate read credential and network. Resource-limit each service and run agent/evaluator heavy steps sequentially until validated.

Compose services: `gateway` (FastAPI + HTTPX SSE forwarding and logging), `agent` (pinned Node/Codex/Python and task dependencies), `evaluator` (official pinned BigCodeBench image or validated equivalent), `export-api` (read-only published data). Trusted runner controls lifecycle and session attribution. Agent sees task workspace and per-session Codex home only; collect its event files into protected storage outside agent access. Separate evaluation queue and output access. Native Responses first: upstream `https://api.z.ai/api/v1`; Codex points to internal gateway `/v1`, `wire_api=responses`. Model catalog and `glm-5.3-flash` settings validated on selected version, not copied from other model. If native endpoint fails, test and document adapter equivalence before approval. Capture both sides of any required transformation; no silent fallback. Streaming forwards incrementally without changing event order. Preserve continuation semantics, tool call IDs and errors.

## Suggested tree
```
u-harness/
  compose.yaml
  pyproject.toml
  .env.example
  configs/codex/config.toml.template
  configs/codex/models.json.template
  configs/experiments/bcb-exploratory.yaml
  src/uharness/{cli,gateway,providers,modes,telemetry,storage,export_api}/
  benchmarks/bigcodebench/{Dockerfile.agent,prepare.py,runner.py,evaluate.py}
  benchmarks/featurebench/README.md
  scripts/{bootstrap.sh,doctor.sh}
  tests/{unit,integration,contract,faults}/
  docs/{REQUIREMENTS.md,ARCHITECTURE.md,DATA_CONTRACT.md}
```

## Operation (proposed CLI, not yet implemented)
```
cp .env.example .env
# Set secrets locally; do not commit.
docker compose build --pull
docker compose up -d gateway export-api
./scripts/doctor.sh
# Trusted host wrapper invokes Compose jobs, not a Docker socket mounted into agent.
./scripts/uharness prepare --benchmark bigcodebench --subset hard
./scripts/uharness smoke
./scripts/uharness run --experiment bcb-hard-exploratory-v001 --phase exploratory --replications 1
./scripts/uharness status
./scripts/uharness resume --experiment bcb-hard-exploratory-v001
./scripts/uharness interactive
./scripts/uharness publish
```
Bootstrap must install official Docker Engine/Compose for Ubuntu 24.04, check available RAM/disk, set permissions and configure TLS/private access. No command above represents an existing implementation. Keep Compose startup separate from campaign launch.

## Environment example (application-defined)
```
NODE_ID=vps-01
HARNESS_MODE=baseline
CLOUD_PROVIDER=zai
CLOUD_MODEL=glm-5.3-flash
CLOUD_BASE_URL=https://api.z.ai/api/v1
ZAI_API_KEY_FILE=/run/secrets/zai_api_key
EXPORT_TOKEN_FILE=/run/secrets/export_token
HOST_DATA_DIR=/srv/u-harness/data
HOST_EXPORT_DIR=/srv/u-harness/export
BENCHMARK=bigcodebench
BENCHMARK_SUBSET=hard
BENCHMARK_SPLIT=instruct
BENCHMARK_CONCURRENCY=1
TELEMETRY_LEVEL=full
TELEMETRY_FAILURE_POLICY=stop
MIN_FREE_DISK_GIB=5
EXPORT_INCLUDE_ACTIVE=false
TZ=UTC
```
Exact Codex version, catalog, reasoning effort, timeout/token/request limits and image digests are explicit config fields, resolved only by validation. Secrets must never be injected into agent or evaluator or included in exported config; use restricted secret files, sanitize logs. Use separate scoped internal authentication/attribution for sessions, not upstream key.

## Research data model
Tables: experiments, configurations, devices, tasks, run_slots, sessions, requests, model_calls, tool_actions, request_actions, resource_metrics, evaluations, artifacts, exports, telemetry_gaps. Future: routing_events, compression_events, requirement_results, distillation_results. Primary keys globally unique or namespaced by source_id. Raw provider usage is authoritative for token counts; Codex usage only cross-check. Maintain logical request ID, distinct call/attempt IDs, provider IDs and action IDs. Capture first request containing each result; count unique requests with newly reported failures, not raw failures or repeated history. Mark unknown outcomes and missing usage separately. See shared contract for fields and publication.
