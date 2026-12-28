"""`fb infer` with the official Codex agent replaced by the U-Harness one; nothing else changes."""

from __future__ import annotations

import sys


def main() -> int:
    import featurebench.infer.run_infer as run_infer

    from .agent import UHarnessCodexAgent

    def get_agent(agent_name: str, **kwargs):
        if agent_name.lower() != "codex":
            raise ValueError("the U-Harness FeatureBench baseline runs only Codex")
        return UHarnessCodexAgent(**kwargs)

    run_infer.get_agent = get_agent
    sys.argv = ["fb infer", *sys.argv[1:]]
    return run_infer.main()


if __name__ == "__main__":
    sys.exit(main())
