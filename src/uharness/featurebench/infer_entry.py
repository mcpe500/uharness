"""`fb infer` with the official Codex agent replaced by the U-Harness one.

With UHARNESS_FB_APT_MIRROR set, apt-get inside the task container uses that mirror
instead of the image's mirrors.aliyun.com; nothing else changes.
"""

from __future__ import annotations

import os
import sys


def main() -> int:
    import featurebench.infer.run_infer as run_infer

    from .agent import UHarnessCodexAgent

    def get_agent(agent_name: str, **kwargs):
        if agent_name.lower() != "codex":
            raise ValueError("the U-Harness FeatureBench baseline runs only Codex")
        return UHarnessCodexAgent(**kwargs)

    run_infer.get_agent = get_agent
    mirror = os.environ.get("UHARNESS_FB_APT_MIRROR", "")
    if mirror:
        from featurebench.infer.container import ContainerManager

        from .codex import apt_mirror_line

        switch = apt_mirror_line(mirror)
        original = ContainerManager.exec_command

        def exec_command(self, container, command, *args, **kwargs):
            if "apt-get" in command:
                command = f"{switch}; {command}"
            return original(self, container, command, *args, **kwargs)

        ContainerManager.exec_command = exec_command
    sys.argv = ["fb infer", *sys.argv[1:]]
    return run_infer.main()


if __name__ == "__main__":
    sys.exit(main())
