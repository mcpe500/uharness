"""FeatureBench baseline through the official FeatureBench harness.

The official `fb infer` and `fb eval` code prepares each task container, runs Codex,
extracts the patch and grades it. U-Harness only supplies the Codex configuration it
uses for BigCodeBench and routes every model call through its recording gateway.
Modules here other than `agent` and `infer_entry` import no FeatureBench code, so they
can be tested without it.
"""

DATASET_REPOSITORY = "LiberCoders/FeatureBench"
# Hugging Face tag v1.1, pinned to its commit so the task text cannot change underneath a run.
DATASET_REVISION = "6ed8be1152d3a159317122141dcbdfcfa911ba34"
DATASET_SPLIT = "fast"
FEATUREBENCH_VERSION = "0.3.0"
CODEX_HOME = "/uharness-codex"
