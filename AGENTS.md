# U-Harness Agent Instructions

## Scope and authority

- Work only inside this repository.
- `REQUIREMENTS.md`, `ARCHITECTURE.md`, and `DATA_CONTRACT.md` are authoritative.
- `DATA_CONTRACT.md` must stay byte-identical across U-Harness and U-Harness-Pull.
- U-Harness is the trusted benchmark server. Codex CLI is the experimental coding agent. Do not substitute OpenCode for Codex inside the benchmark pipeline. Do not record OpenCode development work or token consumption as research telemetry.

## Development-environment boundary

This development PC is for writing code only. Do not run the approved benchmark, the full 148-task BigCodeBench-Hard campaign, the official evaluator, Docker builds, live Z.ai provider calls, servers, paid experiments, or large dataset downloads here. Run approved tests only on the designated testing machine. Record tests as not run here.

## Security and privacy

- Never commit secrets, private keys, provider credentials, authentication tokens, raw telemetry, research databases, benchmark datasets, or `.env` files.
- Never publish repositories or flip visibility to public without explicit owner approval. Private repositories are allowed only after this security review and without real credentials.
- Redact credentials before logs or research records are written.
- Do not expose services publicly, change firewall rules, or publish private hostnames or evaluation results without explicit owner approval.
- Leave existing host agent installations untouched.

## Engineering rules

- Python 3.10+ compatible, typed, modular, CLI-first, lightweight enough for a single small server host.
- Write source code, comments, documentation, configuration descriptions, and commit messages in English.
- Preserve exact provider identity, model identifier, endpoint, retry policy, reasoning settings, and dataset revisions for reproducibility.
- Never invent missing usage, hidden reasoning, test outcomes, provider permissions, or integration success.
- Separate transport failures from research-data completeness. Missing usage must remain incomplete, never zero.
- Keep SQLite single-writer, append-only telemetry, immutable artifacts, and consistent snapshot publication.
- Do not add local SLM, compression, routing, fallback, prompt rewriting, or extra inference in the baseline mode.

## Current milestone

v0.1.0 baseline and research observability. Treatment modes `u_harness`, `code_selection`, and `staged_planning` are reserved and must be rejected until implemented.