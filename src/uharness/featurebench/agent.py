"""Official FeatureBench Codex agent with the U-Harness Codex home. Imported only inside `fb infer`."""

from __future__ import annotations

import os
from pathlib import Path

from featurebench.infer.agents.codex import CodexAgent
from featurebench.infer.container import DOCKER_HOST_GATEWAY

from . import CODEX_HOME
from . import codex


class UHarnessCodexAgent(CodexAgent):
    """Installs Codex the official way, then runs it against the U-Harness gateway."""

    def _setting(self, key: str) -> str:
        value = os.environ.get(key, "")
        if not value:
            raise RuntimeError(f"{key} is required for the U-Harness Codex agent")
        return value

    @property
    def install_script(self) -> str:
        script = super().install_script
        mirror = os.environ.get("UHARNESS_FB_APT_MIRROR", "")
        if not mirror:
            return script
        head, _, rest = script.partition("\n")
        return f"{head}\n{codex.apt_mirror_line(mirror)}\n{rest}" if head.startswith("#!") else f"{codex.apt_mirror_line(mirror)}\n{script}"

    def get_env_setup_script(self) -> str:
        template = Path(self._setting("UHARNESS_FB_CODEX_TEMPLATE")).read_text(encoding="utf-8")
        catalog = Path(self._setting("UHARNESS_FB_MODEL_CATALOG")).read_text(encoding="utf-8")
        port = self._setting("UHARNESS_FB_GATEWAY_PORT")
        config = codex.render_config(template, f"http://{DOCKER_HOST_GATEWAY}:{port}/v1")
        lines = ["#!/bin/bash"]
        lines += codex.setup_lines(config, catalog, self._setting("UHARNESS_INTERNAL_TOKEN"),
                                   self._setting("UHARNESS_SESSION_ID"))
        lines += self._get_proxy_unset_lines()
        lines += ["", 'export NVM_DIR="/opt/featurebench/nvm"', '[ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh" || true']
        return "\n".join(lines)

    def get_run_command(self, instruction: str) -> str:
        return codex.run_command(instruction)

    def pre_run_hook(self, container, log_file) -> bool:
        if not super().pre_run_hook(container, log_file):
            return False
        expected = self._setting("UHARNESS_FB_CODEX_VERSION")
        code, output = self.cm.exec_command(
            container, '. /opt/featurebench/nvm/nvm.sh >/dev/null 2>&1; codex --version', log_file=log_file)
        if code != 0 or expected not in str(output):
            self.logger.error(f"Codex {expected} required, found: {output}")
            return False
        return True

    def _collect(self, container, log_file) -> None:
        log_dir = Path(log_file).parent
        self.cm.exec_command(container, f"tar -C {CODEX_HOME} -czf /agent-logs/codex-home.tgz . || true",
                             log_file=log_file)
        for name in ("codex-home.tgz", "final-message.txt"):
            try:
                self.cm.copy_from_container(container, f"/agent-logs/{name}", log_dir / name)
            except Exception:
                pass

    def post_run_hook(self, container, log_file) -> bool:
        self._collect(container, log_file)
        return super().post_run_hook(container, log_file)

    def failure_hook(self, container, log_file) -> None:
        self._collect(container, log_file)
        super().failure_hook(container, log_file)
