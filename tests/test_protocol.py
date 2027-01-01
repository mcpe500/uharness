"""Synthetic fixtures only. No containers, provider, evaluator, or benchmark data."""
import asyncio
import contextlib
import io
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
import yaml
from fastapi import HTTPException, Request

from uharness import cli, evaluation, protocol, quota
from uharness.config import Settings
from uharness.gateway.app import Gateway
from uharness.runner import RunnerEnvironment, SessionRunner, render_config, termination_reason
from uharness.storage.artifacts import SessionArtifacts
from uharness.storage.database import Database
from uharness.storage.publication import Publisher
from uharness.util import atomic_json, sha256_bytes, sha256_file


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.settings = Settings(data_dir=self.root, export_dir=self.root / "export", min_free_disk_gib=0)
        self.db = Database(self.root / "uharness.sqlite", self.settings.source_id)
        self.addCleanup(self.db.close)
        self.artifacts = self.root / "artifacts"

    def session(self, name):
        self.db.create_experiment(name, "smoke", {"id": name}, [{"id": name}], 1, "rev", "checksum", 0, "v")
        return self.db.start_session(self.db.next_slot(name)["id"], token_hash=sha256_bytes(b"synthetic"))["id"]


class Launch(Fixture):
    def setUp(self):
        super().setUp()
        reader = patch.object(protocol, "_read", return_value="synthetic-image")
        reader.start()
        self.addCleanup(reader.stop)
        self.tasks = [{"id": k, "prompt": "synthetic"} for k in ("one", "two")]
        self.records = self.root / "fixture"
        self.records.write_text("synthetic")
        for egress in (self.root / "evaluator-egress", self.root / "trusted/evaluator-egress"):
            (egress / "ca").mkdir(parents=True)
            (egress / "logs").mkdir()
            (egress / "ca/mitmproxy-ca-cert.pem").write_text("synthetic")
            (egress / "logs/egress.jsonl").write_text("")
        self.config = cli._experiment_config(protocol.ROOT / "configs/experiments/non-hard-pilot.yaml")
        self.manifest = {
            "repository": self.config["dataset_repository"], "revision": self.config["dataset_revision"],
            "split": "v0.1.4", "subset": "full", "source_parquet": {"sha256": "fixture"},
            "private_records": {"sha256": sha256_file(self.records)}, "task_ids_sha256": "ids",
        }

    def proof(self, spec, outcomes):
        record = {"binding": spec, "outcomes": outcomes}
        key = protocol.digest(record)
        atomic_json(self.root / "trusted/reference-gates" / f"{key}.json", record)
        return key

    def test_binding_and_approval(self):
        for phase in ("pilot", "main", "exploratory"):
            spec = protocol.binding(["one", "two"], self.manifest, phase)
            key = self.proof(spec, {"one": "passed", "two": "failed"})
            def check(binding, approval=None):
                return protocol.check_evidence(self.root / "trusted", binding, key, approval)
            with self.assertRaises(RuntimeError):
                check(spec)
            if phase == "exploratory":
                self.assertEqual(check(spec, "approval-1"), ["two"])
            else:
                with self.assertRaises(RuntimeError):
                    check(spec, "approval-1")
            key = self.proof(spec, {"one": "passed"})
            with self.assertRaises(RuntimeError):
                check(spec)
            key = self.proof(spec, {"one": "passed", "two": "passed"})
            self.assertEqual(check(spec), [])
            for field, changed in (("ids", ["two"]), ("evaluator", "other"), ("settings", {}), ("dataset", {})):
                with self.assertRaises(RuntimeError):
                    check({**spec, field: changed})

    def test_offline_reference_driver_covers_every_selected_id(self):
        self.records.write_text("".join(json.dumps({"task_id": t["id"], "code_prompt": "def synthetic():",
                                                   "canonical_solution": "\n    return 1"}) + "\n" for t in self.tasks))
        self.manifest["private_records"]["sha256"] = sha256_file(self.records)
        spec = protocol.binding(["one", "two"], self.manifest, "pilot")
        seen = []

        def fake_docker(command, **kwargs):
            self.assertEqual(command[command.index("--network") + 1], evaluation.EGRESS_NETWORK)
            self.assertIn(f"HTTPS_PROXY={evaluation.EGRESS_PROXY}", command)
            self.assertIn(evaluation.EVALUATOR, command)
            task = command[command.index("--selective_evaluate") + 1]
            seen.append(task)
            with (self.root / "evaluator-egress/logs/egress.jsonl").open("a") as log:
                log.write(json.dumps({"event": "request", "url": f"https://example.test/{task}", "allowed": False}) + "\n")
            work = Path(command[command.index("--volume") + 1].split(":")[0])
            atomic_json(work / "fixture_eval_results.json", {"eval": {task: [{"status": "pass"}]}})
            atomic_json(work / "fixture_pass_at_k.json", {"gt_pass_rate": 1})
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with (patch.object(protocol, "resolved_image_digest", return_value=evaluation.EVALUATOR),
              patch.object(evaluation.subprocess, "run", side_effect=fake_docker)):
            proof = protocol.make_evidence(self.root, spec, self.records)
        self.assertEqual(seen, ["one", "two"])
        self.assertEqual(protocol.check_evidence(self.root, spec, proof["reference_sha256"], None), [])
        summaries = sorted((self.root / "reference-work/logs").glob("*/*/summary.json"))
        self.assertEqual([json.loads(p.read_bytes())["outcome"] for p in summaries], ["passed", "passed"])
        # Each reference keeps only the egress events of its own evaluator run.
        self.assertEqual([json.loads(p.read_bytes())["egress"]["blocked_urls"] for p in summaries],
                         [["https://example.test/one"], ["https://example.test/two"]])

    def test_reference_validation_requires_the_egress_proxy(self):
        (self.root / "evaluator-egress/logs/egress.jsonl").unlink()
        spec = protocol.binding(["one"], self.manifest, "pilot")
        with patch.object(protocol, "resolved_image_digest", return_value=evaluation.EVALUATOR):
            with self.assertRaisesRegex(evaluation.EvaluationError, "egress"):
                protocol.make_evidence(self.root, spec, self.records)

    def test_every_evaluation_records_scan_and_egress(self):
        self.db.create_experiment("scan", "smoke", {"id": "scan"}, [{"id": "one"}], 1, "rev", "checksum", 0, "v")
        sid = self.db.start_session(self.db.next_slot("scan")["id"], token_hash=sha256_bytes(b"synthetic"))["id"]
        self.db.finish_session(sid, "completed", "codex_exit")
        solution = b"import requests\nURL = 'https://huggingface.co/datasets/bigcode/bigcodebench'\n"

        def fake_execute(work, *rest):
            with (self.root / "trusted/evaluator-egress/logs/egress.jsonl").open("a") as log:
                log.write(json.dumps({"event": "request", "url": "https://huggingface.co/x", "allowed": False}) + "\n")
            atomic_json(work / "x_eval_results.json", {"eval": {"one": [{"status": "fail"}]}})
            atomic_json(work / "x_pass_at_k.json", {"gt_pass_rate": 1})
            return ["synthetic"], subprocess.CompletedProcess([], 0, b"", b"")

        with (patch.object(evaluation, "resolved_image_digest", return_value=evaluation.EVALUATOR),
              patch.object(evaluation, "_execute", side_effect=fake_execute)):
            result = evaluation.evaluate_solution(
                self.db, self.artifacts, self.root / "runtime", "scan", sid, "one", "full",
                self.records, solution, evaluation.EVALUATOR, records_sha256=sha256_file(self.records))
        scan = result["suspicion"]
        self.assertTrue(scan["suspicious"])
        self.assertEqual({m["rule"] for m in scan["matches"]}, {"benchmark_name", "huggingface"})
        self.assertEqual(scan["egress"]["blocked_urls"], ["https://huggingface.co/x"])
        stored = json.loads(self.db.query("SELECT result_json FROM evaluations")[0]["result_json"])
        self.assertEqual(stored["suspicion"], scan)
        clean = evaluation.scan_solution(b"def task_func():\n    return 1\n")
        self.assertEqual((clean["matches"], clean["suspicious"]), ([], False))

    def test_reference_crash_is_logged_and_validation_continues(self):
        self.records.write_text("".join(json.dumps({"task_id": t["id"], "code_prompt": "def synthetic():",
                                                   "canonical_solution": "\n    return 1"}) + "\n" for t in self.tasks))
        self.manifest["private_records"]["sha256"] = sha256_file(self.records)
        spec = protocol.binding(["one", "two"], self.manifest, "pilot")

        def fake_docker(command, **kwargs):
            task = command[command.index("--selective_evaluate") + 1]
            if task == "one":
                return subprocess.CompletedProcess(command, 137, b"", b"synthetic memory failure")
            work = Path(command[command.index("--volume") + 1].split(":")[0])
            atomic_json(work / "fixture_eval_results.json", {"eval": {task: [{"status": "pass"}]}})
            atomic_json(work / "fixture_pass_at_k.json", {"gt_pass_rate": 1})
            return subprocess.CompletedProcess(command, 0, b"", b"")

        with (patch.object(protocol, "resolved_image_digest", return_value=evaluation.EVALUATOR),
              patch.object(evaluation.subprocess, "run", side_effect=fake_docker)):
            proof = protocol.make_evidence(self.root, spec, self.records)
        self.assertEqual(proof["failed"], ["one"])
        log = next((self.root / "reference-work/logs").glob("*/one"))
        self.assertEqual((log / "evaluator-stderr.log").read_bytes(), b"synthetic memory failure")
        self.assertEqual(json.loads((log / "summary.json").read_bytes())["returncode"], 137)
        with self.assertRaises(RuntimeError):
            protocol.check_evidence(self.root, spec, proof["reference_sha256"], None)
        # A failure the protocol lists with a reason does not block, and its task stays scored.
        self.assertEqual(protocol.check_evidence(self.root, spec, proof["reference_sha256"], None,
                                                 {"one": "synthetic reason"}), [])
        with self.assertRaises(RuntimeError):
            protocol.check_evidence(self.root, spec, proof["reference_sha256"], None, {"two": "synthetic reason"})

    def test_hard_baseline_config_runs_three_replications(self):
        config = cli._experiment_config(protocol.ROOT / "configs/experiments/bcb-hard-baseline-r3.yaml")
        self.assertEqual((config["phase"], config["subset"], config["replications"]), ("main", "hard", 3))
        self.assertEqual(config["evaluator"], evaluation.EVALUATOR_SETTINGS)
        self.assertEqual(set(config["known_reference_failures"]), {"BigCodeBench/101", "BigCodeBench/590"})

    def test_known_reference_failure_is_scored_like_the_official_evaluator(self):
        self.db.create_experiment("known", "smoke", {"id": "known"}, [{"id": "one"}, {"id": "two"}], 1,
                                  "rev", "checksum", 0, "v")
        sessions = []
        for _ in range(2):
            sid = self.db.start_session(self.db.next_slot("known")["id"], token_hash=sha256_bytes(b"synthetic"))["id"]
            self.db.finish_session(sid, "completed", "codex_exit")
            sessions.append(sid)

        def fake_execute(work, records, task_id, *rest):
            atomic_json(work / "x_eval_results.json", {"eval": {task_id: [{"status": "fail"}]}})
            atomic_json(work / "x_pass_at_k.json", {"gt_pass_rate": 0, "failed_tasks": [task_id]})
            return ["synthetic"], subprocess.CompletedProcess([], 0, b"", b"")

        with (patch.object(evaluation, "resolved_image_digest", return_value=evaluation.EVALUATOR),
              patch.object(evaluation, "_execute", side_effect=fake_execute)):
            known = evaluation.evaluate_solution(
                self.db, self.artifacts, self.root / "runtime", "known", sessions[0], "one", "full",
                self.records, b"x = 1\n", evaluation.EVALUATOR, records_sha256=sha256_file(self.records),
                known_reference_failure=True)
            with self.assertRaisesRegex(evaluation.EvaluationError, "ground-truth"):
                evaluation.evaluate_solution(
                    self.db, self.artifacts, self.root / "runtime", "known", sessions[1], "two", "full",
                    self.records, b"x = 1\n", evaluation.EVALUATOR, records_sha256=sha256_file(self.records))
        self.assertEqual((known["outcome"], known["reference_failed"], known["known_reference_failure"]),
                         ("fail", True, True))

    def test_known_reference_failures_must_name_selected_tasks(self):
        args = cli._parser().parse_args(["validate-evaluator", "--phase", "pilot", "--experiment",
            self.config["experiment_id"], "--config", "fixture", "--subset", "full", "--limit", "2",
            "--exclude-hard-task-ids"])
        for known in ({"missing": "reason"}, {"one": " "}):
            with self.assertRaises(RuntimeError):
                protocol.select_tasks(args, {**self.config, "known_reference_failures": known},
                                      self.tasks, self.manifest, self.settings)

    def test_pilot_cannot_include_hard(self):
        args = cli._parser().parse_args(["validate-evaluator", "--phase", "pilot", "--experiment",
            self.config["experiment_id"], "--config", "fixture", "--subset", "full", "--limit", "2"])
        with self.assertRaises(RuntimeError):
            protocol.select_tasks(args, self.config, self.tasks, self.manifest, self.settings)
        args.exclude_hard_task_ids = True
        self.assertEqual(protocol.select_tasks(args, self.config, self.tasks, self.manifest, self.settings), self.tasks)
        args.limit = 1
        with self.assertRaises(RuntimeError):
            protocol.select_tasks(args, self.config, self.tasks, self.manifest, self.settings)

    def test_exploratory_exception_never_spends_an_attempt(self):
        config = {"not_evaluated_ids": ["one"], "exception_approval": "fixture"}
        with self.assertRaises(ValueError):
            self.db.create_experiment("blocked", "pilot", config, self.tasks, 1, "r", "sha", 0, "v")
        self.db.create_experiment("selected", "exploratory", config, self.tasks, 1, "r", "sha", 0, "v")
        self.assertEqual(self.db.next_slot("selected")["task_id"], "two")
        self.assertEqual(self.db.experiment_summary("selected")["not_evaluated"], 1)
        self.assertFalse(self.db.query("SELECT * FROM sessions"))

    def test_nonzero_attempt_retains_identity_and_exit_code(self):
        catalog = self.root / "catalog"
        catalog.write_text("{}")
        plan = {"runtime": {"commit": "fixture", "agent": "agent-id", "gateway": "gateway-id"},
                "codex_config": render_config(protocol.ROOT), "model_catalog_sha256": sha256_file(catalog)}
        self.db.create_experiment("fixture", "smoke", plan, self.tasks, 1, "r", "sha", 0, "v")
        env = RunnerEnvironment("placeholder", catalog, plan, agent_image="agent-id")
        slot = self.db.next_slot("fixture")
        runner = SessionRunner(self.settings, self.db, protocol.ROOT)
        with (patch("uharness.runner.os.getuid", return_value=1111),
              patch("uharness.runner.ResourceSampler") as sampler,
              patch("uharness.runner.subprocess.Popen") as popen):
            process = popen.return_value
            process.stdin, process.stdout, process.stderr = io.BytesIO(), io.BytesIO(), io.BytesIO()
            process.wait.return_value = 1
            sampler.return_value.stop.return_value = {}
            result = runner.run_session("fixture", slot, {"id": slot["task_id"], "prompt": "synthetic"}, environment=env)
            self.assertIn('web_search="disabled"', popen.call_args.args[0])
            self.assertIn("agent-id", popen.call_args.args[0])
        sid = result["session_id"]
        revision = self.artifacts / "experiments/fixture/sessions" / sid / "0"
        for item in (json.loads((revision / "metadata.json").read_bytes()), json.loads((revision / "summary.json").read_bytes()),
                     json.loads(self.db.session(sid)["metadata_json"])):
            self.assertEqual(item["codex_return_code"], 1)
            self.assertEqual(item["runtime"], plan["runtime"])
            self.assertEqual(item["configuration_hash"], protocol.digest(plan))
        self.assertEqual(result["termination"], "codex_exit_nonzero")

    def test_reference_failure_stops_before_next_slot_and_blocks_resume(self):
        self.config.update(phase="main", experiment_id="fixture")
        del self.config["task_limit"], self.config["exclude_hard_task_ids"]
        config = self.root / "config.yaml"
        config.write_text(yaml.safe_dump(self.config))
        spec = protocol.binding(["one", "two"], self.manifest, "main")
        key = self.proof(spec, {"one": "passed", "two": "passed"})
        gate = self.root / "gate"
        atomic_json(gate, {"schema_version": "uharness.provider-gate.v1", "model": self.settings.model,
                           "endpoint": self.settings.provider_base_url, "checks": {
                               k: {"status": "passed"} for k in ("endpoint_and_model", "streaming",
                                                                "nonstream_usage", "stream_usage")}})
        args = cli._parser().parse_args([
            "run", "--experiment", "fixture", "--phase", "main", "--subset", "full", "--config", str(config),
            "--model-catalog", str(config), "--provider-key-file", "unused", "--provider-gate", str(gate),
            "--reference-sha256", key, "--frozen-sha256", "unused", "--confirm-provider-policy",
            "--yes-i-approve-provider-usage"])
        runtime = {"agent": "test", "commit": "c", "gateway": "g", "evaluator": "e",
                   "evaluator_image_id": "synthetic-image"}
        def simulate(experiment, slot, task, **kwargs):
            sid = self.db.start_session(slot["id"])["id"]
            self.db.finish_session(sid, "completed", "codex_exit")
            artifacts = SessionArtifacts(self.artifacts, experiment, sid)
            artifacts.write_bytes("solution.py", b"synthetic")
            artifacts.finalize()
            return {"session_id": sid, "solution_sha256": sha256_bytes(b"synthetic")}

        def reject(work, *rest):
            atomic_json(work / "synthetic_eval_results.json", {"eval": {}})
            atomic_json(work / "synthetic_pass_at_k.json", {"gt_pass_rate": 0})
            return [], subprocess.CompletedProcess([], 0, b"", b"")

        with (patch.object(cli, "_experiment_rows", return_value=(
                  self.tasks, {t["id"]: self.records for t in self.tasks}, self.manifest)),
              patch.object(cli, "_database", return_value=self.db),
              patch.object(cli, "read_secret_file", return_value="synthetic"),
              patch.object(protocol, "runtime_identity", return_value=runtime),
              patch.object(protocol, "agent_compatibility", return_value={"codex": "synthetic"}),
              patch.object(evaluation, "resolved_image_digest", return_value=evaluation.EVALUATOR),
              patch.object(evaluation, "_execute", side_effect=reject),
              patch.object(cli.SessionRunner, "run_session", side_effect=simulate) as agent,
              contextlib.redirect_stdout(io.StringIO()) as log):
            def freeze():
                return protocol.digest(protocol.frozen_plan(args, self.settings, self.config, spec, self.tasks))
            args.frozen_sha256 = freeze()
            self.assertEqual(cli._run_like(args, self.settings), 1)
            self.assertEqual(json.loads(log.getvalue())["reason"], "evaluation_error")
            self.assertEqual(self.db.experiment_summary("fixture")["not_evaluated"], 1)
            args.command = "resume"
            with patch.object(Database, "has_evaluation_error", return_value=False):
                cli._stop(args, self.settings)
                self.assertEqual(cli._run_like(args, self.settings), 0)
                self.assertFalse(cli._stop_requested(self.settings, "fixture"))
                self.assertEqual(agent.call_count, 1)
            with self.assertRaisesRegex(RuntimeError, "previous evaluation failure"):
                cli._run_like(args, self.settings)
            for component in ("agent", "commit", "gateway", "evaluator"):
                original = runtime[component]
                runtime[component] = "changed"
                args.frozen_sha256 = freeze()
                with self.assertRaisesRegex(RuntimeError, "resume rejected"):
                    cli._run_like(args, self.settings)
                runtime[component] = original
            self.assertEqual(agent.call_count, 1)

    def test_quota_refusal_runs_the_slot_again_at_most_once(self):
        """Every session of the first task is refused; the second task is not."""
        self.config.update(phase="main", experiment_id="fixture", wait_for_provider_quota=True)
        del self.config["task_limit"], self.config["exclude_hard_task_ids"]
        config = self.root / "config.yaml"
        config.write_text(yaml.safe_dump(self.config))
        args = cli._parser().parse_args([
            "run", "--experiment", "fixture", "--phase", "main", "--subset", "full", "--config", str(config),
            "--model-catalog", str(config), "--provider-key-file", "unused", "--provider-gate", str(config),
            "--reference-sha256", "unused", "--frozen-sha256", "unused", "--confirm-provider-policy",
            "--yes-i-approve-provider-usage"])
        spec = protocol.binding(["one", "two"], self.manifest, "main")
        plan = {**self.config, "runtime": {"agent": "test"}, "not_evaluated_ids": [], "seed": 0,
                "model_catalog_sha256": sha256_file(config), "reference": spec,
                "protocol_version": self.settings.protocol_version}
        args.frozen_sha256 = protocol.digest(plan)
        ran = []

        def simulate(experiment, slot, task, **kwargs):
            sid = self.db.start_session(slot["id"], retry_of=kwargs["retry_of"])["id"]
            ran.append((task["id"], kwargs["retry_of"] is not None))
            artifacts = SessionArtifacts(self.artifacts, experiment, sid)
            refused = task["id"] == "one"
            artifacts.write_json("response.json", {"message": "Your limit will reset at 2026-12-29 13:59:25"})
            request = self.db.create_request(sid, "inbound.json")
            call = self.db.start_model_call(request["id"], "u", "glm-5.3-flash", True, "r")
            self.db.update_model_call(call, status="provider_error" if refused else "completed",
                                      http_status=429 if refused else 200, response_ref="response.json")
            self.db.finish_session(sid, "failed", "solution_missing")
            return {"session_id": sid, "solution_sha256": None, "termination": "solution_missing"}

        with (patch.object(cli, "_experiment_rows", return_value=(
                  self.tasks, {t["id"]: self.records for t in self.tasks}, self.manifest)),
              patch.object(cli, "_database", return_value=self.db),
              patch.object(cli, "read_secret_file", return_value="synthetic"),
              patch.object(protocol, "frozen_plan", return_value=plan),
              patch.object(protocol, "runtime_identity", return_value=plan["runtime"]),
              patch.object(quota, "wait") as wait,
              patch.object(cli.SessionRunner, "run_session", side_effect=simulate),
              contextlib.redirect_stdout(io.StringIO())):
            self.assertEqual(cli._run_like(args, self.settings), 0)
        self.assertEqual(ran, [("one", False), ("one", True), ("two", False)])
        self.assertEqual(wait.call_args.args[0].isoformat(), "2026-12-29T13:59:25+08:00")
        lines = (self.root / "trusted/bigcodebench/fixture/rate-limited.jsonl").read_text().splitlines()
        self.assertEqual([json.loads(line)["requeued"] for line in lines], [True, False])

    def test_quota_wait_ends_when_a_stop_is_requested(self):
        with patch.object(quota.time, "sleep") as sleep:
            quota.wait(None, lambda: True)
        sleep.assert_not_called()

    def test_hard_gpu_config_differs_only_in_identity_and_quota_rule(self):
        base, gpu = (cli._experiment_config(protocol.ROOT / "configs/experiments" / name)
                     for name in ("bcb-hard-baseline-r3.yaml", "bcb-hard-baseline-r3-gpu.yaml"))
        self.assertTrue(gpu.pop("wait_for_provider_quota"))
        self.assertEqual(gpu.pop("experiment_id"), "bcb-hard-baseline-r3-gpu-v001")
        base.pop("experiment_id")
        self.assertEqual(gpu, base)

    def test_incompatible_agent_image_error_message(self):
        expected = "# Python 3.10.16 x86_64\nnumpy==1.24.3"
        missing_packaging = subprocess.CalledProcessError(
            1, ["docker"], stderr="Traceback (most recent call last):\nModuleNotFoundError: No module named 'packaging'\n"
        )
        with patch.object(protocol, "_read", side_effect=[expected, missing_packaging]):
            with self.assertRaises(RuntimeError) as error:
                protocol.agent_compatibility("uharness-agent:0.1.0")
        message = str(error.exception)
        self.assertIn("uharness-agent:0.1.0", message)
        self.assertIn("ModuleNotFoundError: No module named 'packaging'", message)
        self.assertIn("Dockerfile.agent", message)
        self.assertIsNone(error.exception.__cause__)
        with patch.object(protocol, "_read", side_effect=[expected, "# Python 3.12.3 x86_64\nnumpy==1.24.3"]):
            with self.assertRaisesRegex(RuntimeError, "uharness-agent:0\\.1\\.0.*Dockerfile\\.agent"):
                protocol.agent_compatibility("uharness-agent:0.1.0")


class Continuation(Fixture):
    """A run cut off by an endpoint change continues in a new experiment with only the unfinished tasks."""

    def setUp(self):
        super().setUp()
        self.tasks = [{"id": k, "prompt": "synthetic"} for k in ("one", "two", "three")]
        self.plan = {"experiment_id": "early", "provider_base_url": "old", "model": "m", "replications": 2,
                     "runtime": {"commit": "a"}}
        self.db.create_experiment("early", "main", self.plan, self.tasks, 2, "rev", "checksum", 0, "v")
        self.mark("one", 0, "completed")
        self.mark("one", 1, "completed")

    def mark(self, task, replication, state):
        with self.db.transaction() as connection:
            connection.execute("UPDATE run_slots SET state=? WHERE experiment_id='early' AND task_id=? AND replication=?",
                               (state, task, replication))

    def config(self, **change):
        continues = {"experiment_id": "early", "frozen_sha256": protocol.digest(self.plan),
                     "completed_task_ids": ["one"], **change.pop("continues", {})}
        return {"experiment_id": "later", "provider_base_url": "new", "model": "m", "replications": 2,
                "continues": continues, **change}

    def test_runs_only_unfinished_tasks(self):
        remaining = protocol.continuation_tasks(self.config(), self.tasks, self.db)
        self.assertEqual([t["id"] for t in remaining], ["two", "three"])
        self.assertEqual(protocol.continuation_tasks({"model": "m"}, self.tasks, self.db), self.tasks)

    def test_retried_slots_count_as_unfinished(self):
        self.mark("two", 0, "retry_pending")
        remaining = protocol.continuation_tasks(self.config(), self.tasks, self.db)
        self.assertEqual([t["id"] for t in remaining], ["two", "three"])

    def test_rejects_any_mismatch_with_the_earlier_run(self):
        for config in (self.config(model="other"), self.config(replications=1),
                       self.config(continues={"completed_task_ids": []}),
                       self.config(continues={"completed_task_ids": ["one", "two"]}),
                       self.config(continues={"completed_task_ids": ["missing", "one"]}),
                       self.config(continues={"frozen_sha256": "0" * 64}),
                       self.config(continues={"experiment_id": "later"}),
                       self.config(continues={"extra": True})):
            with self.subTest(config=config), self.assertRaises(RuntimeError):
                protocol.continuation_tasks(config, self.tasks, self.db)
        with self.assertRaises(RuntimeError):
            protocol.continuation_tasks(self.config(), self.tasks[:2], self.db)

    def test_rejects_partly_completed_or_running_tasks(self):
        self.mark("two", 0, "completed")
        with self.assertRaises(RuntimeError):
            protocol.continuation_tasks(self.config(), self.tasks, self.db)
        self.mark("two", 0, "running")
        with self.assertRaises(RuntimeError):
            protocol.continuation_tasks(self.config(), self.tasks, self.db)

    def test_rejects_nothing_left(self):
        for task in ("two", "three"):
            self.mark(task, 0, "completed")
            self.mark(task, 1, "completed")
        with self.assertRaises(RuntimeError):
            protocol.continuation_tasks(self.config(continues={"completed_task_ids": ["one", "three", "two"]}),
                                        self.tasks, self.db)


class Stream(httpx.AsyncByteStream):
    def __init__(self, payload, exception):
        self.payload, self.exception = payload, exception

    async def __aiter__(self):
        yield self.payload[:10]
        yield self.payload[10:]
        if self.exception:
            raise self.exception


class Transport(Fixture):
    def setUp(self):
        super().setUp()
        self.sid = self.session("transport")
        SessionArtifacts(self.artifacts, "transport", self.sid)
        self.sent = []

    async def send(self, body, event=None, exception=None):
        def upstream(request):
            self.sent.append(request.content)
            if event is None:
                return httpx.Response(200, json={"status": "completed", "usage": {"input_tokens": 2, "output_tokens": 3}})
            data = b"data: " + json.dumps(event).encode() + b"\n\n"
            return httpx.Response(200, stream=Stream(data, exception))
        gateway = Gateway(self.settings, self.db, self.artifacts, "fixture-provider", httpx.MockTransport(upstream))
        async def receive():
            return {"type": "http.request", "body": body}
        request = Request({"type": "http", "headers": [(b"authorization", b"Bearer synthetic"),
                          (b"x-uharness-session-id", self.sid.encode())]}, receive)
        result = await gateway.responses(request)
        if event is not None:
            return b"".join([chunk async for chunk in result.body_iterator])
        return result.body

    def test_passthrough_and_search_rejection(self):
        payload = {"model": self.settings.model, "input": "literal web_search", "tools": [{"type": "function", "name": "read"}]}
        body = json.dumps(payload, indent=2).encode()
        asyncio.run(self.send(body))
        for key, value in (("tools", [{"type": "web_search"}]), ("tools", [{"type": "web_search_preview_2025_03_11"}]),
                           ("tool_choice", {"type": "web_search"}), ("tools", [{"function": {"name": "web_search"}}])):
            for stream in (True, False):
                with self.assertRaises(HTTPException) as error:
                    asyncio.run(self.send(json.dumps({**payload, key: value, "stream": stream}).encode()))
                self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.sent, [body])

    def test_repair_rounds_from_codex_text_results(self):
        def result(call_id, output, kind="function_call_output"):
            return {"type": kind, "call_id": call_id, "output": output}

        header = "Chunk ID: abc123\nWall time: 0.1000 seconds\n"
        passed = result("ok", header + "Process exited with code 0\nOutput:\nProcess exited with code 1")
        failed = result("bad", header + "Process exited with code 1\nOriginal token count: 3\nOutput:\nboom")
        running = result("live", header + "Process running with session ID 7\nOutput:\nExit code: 1")
        prose = result("prose", "Exit code 1 was mentioned in prose")
        patched = result("patch-ok", "Exit code: 0\nWall time: 0 seconds\nOutput:\nSuccess.", "custom_tool_call_output")
        rejected = result("patch-bad", "apply_patch verification failed: missing context", "custom_tool_call_output")
        history = []
        for new, rounds in (([passed, running, prose, patched], 0), ([failed], 1), ([], 1), ([rejected], 2)):
            history += new
            asyncio.run(self.send(json.dumps({"model": self.settings.model, "input": history}).encode()))
            self.assertEqual(self.db.repair_rounds(self.sid), rounds)
        rows = self.db.query("SELECT id,failed,exit_code FROM tool_actions")
        self.assertEqual({r["id"].split(":", 1)[1]: (r["failed"], r["exit_code"]) for r in rows},
                         {"ok": (0, 0), "bad": (1, 1), "patch-ok": (0, 0), "patch-bad": (1, None)})

    def test_terminal_events_and_disconnect(self):
        body = json.dumps({"model": self.settings.model, "stream": True}).encode()
        usage = {"input_tokens": 11, "output_tokens": 7}
        for status, fields in (("failed", {"usage": usage}), ("failed", {}),
                               ("incomplete", {"usage": usage, "incomplete_details": {"reason": "max_output_tokens"}}),
                               ("completed", {"usage": usage}), ("created", {})):
            event = {"type": "response." + status, "response": {"status": status, **fields}}
            self.assertEqual(asyncio.run(self.send(body, event)), b"data: " + json.dumps(event).encode() + b"\n\n")
        with self.assertRaises(httpx.ReadError):
            asyncio.run(self.send(body, {"type": "response.created"}, httpx.ReadError("fixture")))
        rows = self.db.query("SELECT * FROM model_calls ORDER BY rowid")
        self.assertEqual([r["status"] for r in rows], ["response_failed", "response_failed", "response_incomplete",
                                                          "completed", "stream_interrupted", "stream_interrupted"])
        self.assertEqual(rows[0]["output_tokens"], 7)
        self.assertIsNone(rows[1]["output_tokens"])
        self.assertEqual(rows[1]["usage_status"], "missing")
        self.assertEqual(termination_reason(1, False, False, rows[2]), "output_budget_exhausted")
        self.assertEqual(rows[-2]["error_type"], "MissingTerminalEvent")
        self.assertEqual(rows[-1]["error_type"], "ReadError")
        self.assertEqual(rows[-1]["http_status"], 200)
        self.assertEqual(termination_reason(1, False, False, rows[-1]), "stream_interrupted")
        self.assertEqual(termination_reason(1, False, True, {}), "codex_exit_nonzero")
        self.assertEqual(termination_reason(-9, True, False, {}), "session_timeout")
        self.assertEqual(self.db.usage_summary(), {"calls": 6, "missing": 3, "known_subtotal": 54, "total": None})


class Export(Fixture):
    def test_isolation_revisions_and_history(self):
        sid = self.session("legacy")
        self.db.finish_session(sid, "failed", "codex_exit_nonzero")
        publisher = Publisher(self.db, self.artifacts, self.settings.export_dir, 0)
        previous = publisher.publish(allow_missing_session_manifests=True).manifest
        sid = self.session("selected")
        for revision in (0, 1):
            bundle = SessionArtifacts(self.artifacts, "selected", sid, revision)
            bundle.write_text("fixture.txt", str(revision))
            bundle.finalize()
        request = self.db.create_request(sid, "synthetic")
        self.db.start_model_call(request["id"], "synthetic", "synthetic", True, "synthetic")
        self.db.finish_session(sid, "completed", "codex_exit")
        self.db.record_evaluation(sid, 1, "rev", "sha", "fail", {}, None)
        manifest = publisher.publish(experiment_id="selected").manifest
        self.assertEqual(manifest["parent_export_id"], previous["export_id"])
        self.assertEqual(manifest["completeness"], "final")
        self.assertEqual(manifest["usage"]["missing"], 1)
        self.assertEqual(manifest["assessment"]["selected"]["fail"], 1)
        self.assertEqual([r["revision"] for r in manifest["session_revisions"]], [0, 1])
        path = publisher.blobs.path_for(manifest["database"]["sha256"])
        with contextlib.closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            self.assertEqual(db.execute("SELECT id FROM experiments").fetchall(), [("selected",)])
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertIsNotNone(self.db.experiment("legacy"))
        self.assertFalse(publisher.publish(experiment_id="selected").created)
