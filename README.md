# U-Harness

U-Harness is a benchmark execution server. It runs Codex CLI in an isolated Docker container, forwards its OpenAI Responses traffic through a transparent telemetry gateway to the frozen baseline provider, records reproducible artifacts, evaluates generated solutions with the official BigCodeBench evaluator, and publishes authenticated read-only snapshots.

This repository is under active v0.1.0 development. The baseline launch gates require
validation on the designated host. See [offline checks](docs/OFFLINE_CHECKS.md)
before using the [runbook](docs/RUNBOOK.md). No formal task selection ships here.

## Repository roles

- `u-harness`: trusted server, gateway, telemetry, benchmark execution, export API.
- `u-harness-pull`: independent laptop client for pull, verification, reporting, dashboard, and standalone archives.

## Baseline experiment

- Model: `glm-5.3-flash`
- Provider endpoint: `https://api.z.ai/api/v1`
- Wire API: OpenAI Responses
- Mode: `baseline`
- Additional context compression: none
- Local SLM: none
- Compressor or decompressor: none
- Intelligent routing: none
- Provider and stream retries: zero
- Web search: disabled at the agent and rejected at the gateway
- Telemetry: full and fail-closed

## Safety boundaries

- Codex runs inside Docker.
- The agent container has no provider credential, Docker socket, evaluator access, hidden tests, reference solutions, prior solutions, or exported task data.
- The official evaluator is trusted and runs in a separate container with no direct network. It may fetch only the exact URLs some BigCodeBench tasks download (`configs/evaluator-egress/allowed-urls.txt`), through a logging proxy. Codex never has internet access.
- Every candidate solution is scanned for references to the benchmark, its answers or the evaluator's files before evaluation. The scan and the proxy events are stored with every evaluation.
- The trusted runner controls lifecycle and durable state on the server host.
- The current development PC is coding-only. Do not run paid campaigns, provider probes, official evaluation, Docker, or servers on it.

## Status

See `IMPLEMENTATION_STATUS.md` for completed functionality, pending functionality, architectural decisions, test results, blockers, and next implementation steps. All integration claims are limited to code-level implementation because approved runtime validation has not yet occurred.

## Authoritative specifications

- `REQUIREMENTS.md`
- `ARCHITECTURE.md`
- `DATA_CONTRACT.md`

## License

Proprietary thesis research license. See [LICENSE](LICENSE). Use for AI or machine
learning training, as input to AI systems, and text and data mining are prohibited
without written permission.
