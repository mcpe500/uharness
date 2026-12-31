"""Codex configuration and commands for a FeatureBench task container (no FeatureBench import)."""

from __future__ import annotations

import shlex

from ..config import BASELINE_MODEL, REASONING_EFFORT
from . import CODEX_HOME

SANDBOX_MODE = "danger-full-access"
TEMPLATE_BASE_URL = 'base_url = "http://gateway:8080/v1"'
TEMPLATE_CATALOG = 'model_catalog_json = "/home/codex/models.json"'


def _replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        raise RuntimeError(f"Codex template must contain exactly one line {old!r}")
    return text.replace(old, new)


def render_config(template: str, base_url: str) -> str:
    """The BigCodeBench Codex template with only the gateway address and catalog path changed."""
    if 'web_search = "disabled"' not in template.split("[model_providers.")[0].splitlines():
        raise RuntimeError("search must be disabled")
    config = template.replace("__UHARNESS_CODEX_SANDBOX_MODE__", SANDBOX_MODE)
    config = _replace_once(config, 'model = "glm-5.3-flash"', f'model = "{BASELINE_MODEL}"')
    config = _replace_once(config, 'model_reasoning_effort = "max"', f'model_reasoning_effort = "{REASONING_EFFORT}"')
    config = _replace_once(config, TEMPLATE_BASE_URL, f'base_url = "{base_url}"')
    return _replace_once(config, TEMPLATE_CATALOG, f'model_catalog_json = "{CODEX_HOME}/models.json"')


def _heredoc(path: str, content: str, tag: str) -> list[str]:
    if any(line == tag for line in content.splitlines()):
        raise RuntimeError(f"content contains the heredoc delimiter {tag}")
    return [f"cat > {shlex.quote(path)} <<'{tag}'", content.rstrip("\n"), tag]


def setup_lines(config: str, catalog: str, token: str, session_id: str) -> list[str]:
    """Shell lines that give Codex the U-Harness home and the per-session gateway credentials."""
    return [
        "",
        "# U-Harness Codex home (same settings as the BigCodeBench baseline)",
        f"mkdir -p {CODEX_HOME}",
        *_heredoc(f"{CODEX_HOME}/config.toml", config, "UHARNESS_CODEX_CONFIG"),
        *_heredoc(f"{CODEX_HOME}/models.json", catalog, "UHARNESS_MODEL_CATALOG"),
        f"export CODEX_HOME={CODEX_HOME}",
        f"export UHARNESS_INTERNAL_TOKEN={shlex.quote(token)}",
        f"export UHARNESS_SESSION_ID={shlex.quote(session_id)}",
    ]


def run_command(instruction: str) -> str:
    """The official FeatureBench Codex command plus the flags the BigCodeBench runner passes."""
    return (
        "NVM_DIR=${NVM_DIR:-/opt/featurebench/nvm}; "
        '[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh" || true; '
        "set -o pipefail; "
        "codex exec --json --skip-git-repo-check "
        "-c 'web_search=\"disabled\"' "
        f"--sandbox {SANDBOX_MODE} "
        "-o /agent-logs/final-message.txt "
        f"-- {shlex.quote(instruction)}"
        " | tee /agent-logs/codex_events.jsonl"
    )


def apt_mirror_line(mirror: str) -> str:
    """Point the task image's apt sources at `mirror` before apt-get runs.

    The official images list mirrors.aliyun.com, which this VPS reaches at about 30 KB/s,
    so installing the agent's tools (tmux, asciinema, curl) took up to 25 minutes. Only
    the package source changes; the repository, its Python environment and the separate
    evaluation container are untouched.
    """
    if not mirror.startswith(("http://", "https://")) or any(c in mirror for c in "#'\"; \n"):
        raise ValueError(f"unsupported apt mirror: {mirror!r}")
    return ("for f in /etc/apt/sources.list /etc/apt/sources.list.d/*.list /etc/apt/sources.list.d/*.sources; "
            f"do [ -f \"$f\" ] && sed -i 's#https\\?://mirrors.aliyun.com/ubuntu/\\?#{mirror.rstrip('/')}/#g' \"$f\"; done; true")
