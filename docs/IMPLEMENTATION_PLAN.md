# U-Harness v0.1.0 Implementation Plan

1. Initialize independent local repositories; install the authoritative specifications and shared Data Contract v1.
2. Implement measurement primitives first: provider usage, ordered SSE capture, deduplication, repair rounds, redaction, disk gates, durable SQLite, immutable artifacts, and consistent publication.
3. Implement the transparent Responses gateway, pinned Codex 0.175.0 agent image, isolated task workspaces, durable attempt lineage, recovery, and separate evaluator commands.
4. Implement the authenticated export API and content-addressed immutable blobs.
5. Implement u-harness-pull synchronization, offline catch-up, verification, versioning, offline dashboard, derived exports, and standalone archives/restoration.
6. Add synthetic unit, integration, contract, and fault tests. Run both suites and a local API-to-PULL integration test without provider calls.
7. Document deployment and validation gates. Leave Docker builds, live provider behavior, official evaluator execution, Coding Plan permission, and paid campaigns explicitly unverified until approved resources are available.

## Confirmed external facts

- Z.ai Codex documentation specifies `https://api.z.ai/api/v1` and `wire_api = "responses"`.
- Z.ai Coding Plan documentation lists GLM-5.3-Flash; configuration uses `glm-5.3-flash` as required by the project, subject to a live catalog gate.
- Coding Plan accounts are restricted to supported tools; permission for this custom transparent gateway is not established by the documentation.
- Codex npm version 0.175.0 is pinned with npm integrity and upstream tag `rust-v0.175.0`.
- BigCodeBench 0.2.5 and official local evaluation documentation are available. Dataset preparation must pin a Hugging Face commit and validate all 148 Hard IDs.

## Environment constraints

The development host uses Python 3.10 and has no Docker. It is not the deployment host. No system packages, firewall rules, host agent configuration, or external deployment will be changed.
