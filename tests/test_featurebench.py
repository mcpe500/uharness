"""FeatureBench wiring with synthetic fixtures only: no FeatureBench, Docker, provider or dataset."""
import datetime
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

from uharness.config import Settings
from uharness.featurebench import CODEX_HOME, DATASET_REVISION, campaign, codex, pack
from uharness.util import atomic_json

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = (ROOT / "configs/codex/config.toml.template").read_text(encoding="utf-8")
PILOT = ROOT / "configs/experiments/featurebench-pilot-v001.yaml"
MAIN = ROOT / "configs/experiments/featurebench-baseline-r4.yaml"


def row(instance, image="libercoders/img-a"):
    return {"instance_id": instance, "image_name": image, "repo": "o/r", "problem_statement": f"build {instance}",
            "patch": "", "test_patch": "", "FAIL_TO_PASS": [], "PASS_TO_PASS": [], "base_commit": "c",
            "repo_settings": "{}"}


class CodexConfig(unittest.TestCase):
    def test_only_gateway_and_catalog_change(self):
        config = codex.render_config(TEMPLATE, "http://172.17.0.1:18080/v1")
        self.assertIn('base_url = "http://172.17.0.1:18080/v1"', config)
        self.assertIn(f'model_catalog_json = "{CODEX_HOME}/models.json"', config)
        self.assertIn('sandbox_mode = "danger-full-access"', config)
        for setting in ('model_reasoning_effort = "max"', 'web_search = "disabled"', "request_max_retries = 0",
                        "stream_max_retries = 0", 'env_key = "UHARNESS_INTERNAL_TOKEN"'):
            self.assertIn(setting, config)
        changed = [(a, b) for a, b in zip(TEMPLATE.splitlines(), config.splitlines()) if a != b]
        self.assertEqual(len(changed), 3)

    def test_template_without_gateway_line_is_refused(self):
        with self.assertRaises(RuntimeError):
            codex.render_config(TEMPLATE.replace("gateway:8080", "elsewhere:1"), "http://x/v1")

    def test_setup_lines_and_command(self):
        lines = codex.setup_lines("a = 1", "{}", "tok'en", "session_1")
        self.assertIn("export UHARNESS_INTERNAL_TOKEN='tok'\"'\"'en'", lines)
        self.assertIn(f"export CODEX_HOME={CODEX_HOME}", lines)
        with self.assertRaises(RuntimeError):
            codex.setup_lines("UHARNESS_CODEX_CONFIG", "{}", "t", "s")
        command = codex.run_command("do it's thing")
        self.assertIn("-c 'web_search=\"disabled\"'", command)
        self.assertIn("--sandbox danger-full-access", command)
        self.assertIn("| tee /agent-logs/codex_events.jsonl", command)
        self.assertIn("-- 'do it'\"'\"'s thing'", command)


class Configuration(unittest.TestCase):
    def test_shipped_configs_validate(self):
        pilot = campaign.load_config(PILOT)
        main = campaign.load_config(MAIN)
        self.assertEqual((pilot["replications"], len(pilot["task_ids"])), (1, 1))
        self.assertEqual((main["replications"], main.get("task_ids")), (4, None))
        self.assertEqual(main["dataset_revision"], DATASET_REVISION)

    def test_protocol_mismatch_and_unknown_keys_are_refused(self):
        base = yaml.safe_load(MAIN.read_text())
        with tempfile.TemporaryDirectory() as temp:
            for change in ({"provider_request_retries": 3}, {"web_search": "live"}, {"surprise": 1},
                           {"launch_requires": {"reference_solution_gate": False, "provider_policy_approval": True}}):
                path = Path(temp) / "c.yaml"
                path.write_text(yaml.safe_dump({**base, **change}))
                with self.assertRaises(RuntimeError, msg=str(change)):
                    campaign.load_config(path)

    def test_selection(self):
        rows = [row("b.lv1", "img-2"), row("a.lv1", "img-2"), row("c.lv1", "img-1"), row("d.lv2")]
        selected = campaign.select_rows(rows, {})
        self.assertEqual([r["instance_id"] for r in selected], ["c.lv1", "a.lv1", "b.lv1"])
        self.assertEqual([r["instance_id"] for r in campaign.select_rows(rows, {"task_ids": ["b.lv1"]})], ["b.lv1"])
        for bad in ({"task_ids": ["d.lv2"]}, {"task_ids": ["a.lv1", "a.lv1"]},
                    {"task_ids": ["a.lv1"], "known_reference_failures": {"b.lv1": "x"}}):
            with self.assertRaises(RuntimeError):
                campaign.select_rows(rows, bad)


class Outcomes(unittest.TestCase):
    def test_termination(self):
        self.assertEqual(campaign.termination(None, {}), "infer_output_missing")
        self.assertEqual(campaign.termination({"model_patch": "diff", "success": True}, {}), "codex_exit")
        self.assertEqual(campaign.termination({"model_patch": "", "success": True}, {}), "solution_missing")
        self.assertEqual(campaign.termination({"model_patch": "", "success": False, "error": "[TIMEOUT after 3600 seconds]"}, {}),
                         "session_timeout")
        self.assertEqual(campaign.termination({"model_patch": "", "success": False}, {"status": "transport_error"}),
                         "transport_error")
        self.assertEqual(campaign.termination({"model_patch": "", "success": False}, {"finish_reason": "max_output_tokens"}),
                         "output_budget_exhausted")
        self.assertEqual(campaign.termination({"model_patch": "", "success": False}, {}), "codex_exit_nonzero")

    def test_report_outcome(self):
        self.assertEqual(campaign.report_outcome({"t": {"resolved": True}}, "t"), ("pass", None))
        self.assertEqual(campaign.report_outcome({"t": {"resolved": False}}, "t"), ("fail", None))
        self.assertEqual(campaign.report_outcome({"t": {"resolved": False, "error": "boom"}}, "t"), ("not_evaluated", "boom"))
        self.assertEqual(campaign.report_outcome({}, "t")[0], "not_evaluated")


class Slots(unittest.TestCase):
    """prepare and run against a fake fb that writes the files the official harness writes."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        self.settings = Settings(data_dir=self.data, min_free_disk_gib=0)
        config = campaign.load_config(PILOT)
        self.instance = config["task_ids"][0]
        self.campaign = campaign.Campaign(self.settings, {**config, "replications": 2})
        self.campaign.ensure_image = Mock()  # no Docker here; SecondModel tests the pull itself
        self.rows = [row(self.instance)]
        self.tokens = []

    def fake_run(self, patch_text, resolved, calls, success=True):
        def run(command, **kwargs):
            if "infer_entry" in " ".join(map(str, command)):
                session = kwargs["env"]["UHARNESS_SESSION_ID"]
                token = kwargs["env"]["UHARNESS_INTERNAL_TOKEN"]
                self.tokens.append(token)
                self.assertGreaterEqual(self.campaign.ensure_image.call_count, len(self.tokens))
                self.assertTrue(kwargs["env"]["UHARNESS_FB_CODEX_TEMPLATE"].endswith("config.toml.template"))
                self.assertEqual(command[command.index("--force-rerun") + 1], self.instance)
                self.assertIn('CODEX_VERSION = "0.175.0"', (Path(kwargs["cwd"]) / "config.toml").read_text())
                output = Path(command[command.index("--output-dir") + 1]) / "2026-12-28__00-00-00"
                attempt = output / "run_outputs" / self.instance / "attempt-1"
                attempt.mkdir(parents=True)
                (attempt / "run.log").write_text(f"export UHARNESS_INTERNAL_TOKEN={token}\n")
                (output / "output.jsonl").write_text(json.dumps(
                    {"instance_id": self.instance, "model_patch": patch_text, "success": success}) + "\n")
                for _ in range(calls):
                    request = self.campaign.database.create_request(session, "requests/x/inbound.json")
                    call = self.campaign.database.start_model_call(request["id"], "u", "glm-5.3-flash", True, "r")
                    self.campaign.database.update_model_call(call, status="completed", input_tokens=10, output_tokens=2)
            else:
                predictions = Path(command[command.index("-p") + 1])
                report = predictions.parent / "eval_outputs" / self.instance / "attempt-1"
                report.mkdir(parents=True)
                (report / "report.json").write_text(json.dumps({self.instance: {"resolved": resolved}}))
            return subprocess.CompletedProcess(command, 0)
        return run

    def prepare(self):
        atomic_json(self.campaign.trusted / "reference.json",
                    {"results": {self.instance: {"outcome": "pass"}}, "unexpected_failures": []})
        self.campaign.prepare(self.rows)

    def test_prepare_requires_reference_evidence(self):
        with self.assertRaises(RuntimeError):
            self.campaign.prepare(self.rows)
        atomic_json(self.campaign.trusted / "reference.json",
                    {"results": {self.instance: {"outcome": "fail"}}, "unexpected_failures": [self.instance]})
        with self.assertRaises(RuntimeError):
            self.campaign.prepare(self.rows)

    def test_patch_is_graded_and_token_never_stored(self):
        self.prepare()
        with patch.object(campaign, "fb_binary", return_value=Path("fb")), \
                patch.object(campaign.subprocess, "run", side_effect=self.fake_run("diff --git a b", True, 2)):
            result = self.campaign.run()
        summary = result["summary"]
        self.assertEqual((summary["pass"], summary["slots"]), (2, {"completed": 2}))
        self.assertEqual(summary["usage"]["calls"], 4)
        stored = b"".join(p.read_bytes() for p in (self.data / "artifacts").rglob("*") if p.is_file())
        self.assertEqual(len(self.tokens), 2)
        self.assertIn(b"[REDACTED]", stored)
        for token in self.tokens:
            self.assertNotIn(token.encode(), stored)
            self.assertNotIn(token.encode(), (self.data / "uharness.sqlite").read_bytes())

    def test_failed_infer_with_patch_is_a_fail_without_grading(self):
        self.prepare()
        with patch.object(campaign, "fb_binary", return_value=Path("fb")), \
                patch.object(campaign.subprocess, "run", side_effect=self.fake_run("diff", True, 1, False)) as run:
            result = self.campaign.run()
        self.assertEqual((result["summary"]["fail"], result["summary"]["pass"]), (2, 0))
        self.assertTrue(all("infer_entry" in " ".join(map(str, c.args[0])) for c in run.call_args_list))

    def test_empty_patch_is_a_no_solution_and_not_graded(self):
        self.prepare()
        with patch.object(campaign, "fb_binary", return_value=Path("fb")), \
                patch.object(campaign.subprocess, "run", side_effect=self.fake_run("", True, 1)) as run:
            result = self.campaign.run()
        self.assertEqual(result["summary"]["no_solution"], 2)
        self.assertTrue(all("infer_entry" in " ".join(map(str, c.args[0])) for c in run.call_args_list))

    def test_finished_sessions_are_packed_without_losing_a_byte(self):
        self.prepare()
        with patch.object(campaign, "fb_binary", return_value=Path("fb")), \
                patch.object(campaign.subprocess, "run", side_effect=self.fake_run("diff --git a b", True, 2)):
            self.campaign.run()
        sessions = self.data / "artifacts" / "experiments" / self.campaign.experiment_id / "sessions"
        ids = sorted(p.name for p in sessions.iterdir())
        before = {sid: pack._listing(self.data, [sessions / sid, self.campaign.runtime / "sessions" / sid])
                  for sid in ids}
        self.campaign.config["pack_finished_sessions"] = True
        records = self.campaign.pack_finished()
        self.assertEqual(sorted(r["session_id"] for r in records), ids)
        self.assertEqual(list(sessions.iterdir()), [])
        self.assertEqual(self.campaign.pack_finished(), [])
        for sid in ids:
            pack.unpack_session(self.data, self.campaign.experiment_id, sid)
            after = pack._listing(self.data, [sessions / sid, self.campaign.runtime / "sessions" / sid])
            self.assertEqual(after, before[sid])
            self.assertGreater(len(after), 3)
        with self.assertRaises(FileExistsError):
            pack.unpack_session(self.data, self.campaign.experiment_id, ids[0])

    def test_validate_removes_each_image_after_its_last_task(self):
        rows = [row("t1", "img-a"), row("t2", "img-a"), row("t3", "img-b")]
        self.campaign.config["remove_image_after_use"] = True
        with patch.object(campaign, "fb_binary", return_value=Path("fb")), \
                patch.object(campaign.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.campaign.validate(rows)
        removed = [c.args[0][2] for c in run.call_args_list if c.args[0][:2] == ["docker", "rmi"]]
        self.assertEqual(removed, ["img-a", "img-b"])

    def test_reference_failures_are_excluded_with_their_reason(self):
        rows = [row(self.instance), row("astropy__x.lv1")]
        atomic_json(self.campaign.trusted / "reference.json",
                    {"results": {self.instance: {"outcome": "pass", "error": None},
                                 "astropy__x.lv1": {"outcome": "fail", "error": None}},
                     "failed": ["astropy__x.lv1"], "unexpected_failures": ["astropy__x.lv1"]})
        with self.assertRaises(RuntimeError):
            self.campaign.prepare(rows)
        attempt = self.campaign.runtime / "gold" / "runs" / "gold" / "eval_outputs" / "astropy__x.lv1" / "attempt-1"
        attempt.mkdir(parents=True)
        (attempt / "report.json").write_text(json.dumps({"astropy__x.lv1": {"resolved": False, "pass_rate": 1.0,
            "tests_status": {"FAIL_TO_PASS": {"success": ["a"], "failure": []},
                             "PASS_TO_PASS": {"success": [], "failure": ["t::old"]}}}}))
        (attempt / "test_output_p2p_1.txt").write_text(
            "E   astropy.utils.iers.iers.IERSStaleWarning: leap-second file is expired.\n")
        self.campaign.config["exclude_reference_failures"] = True
        self.campaign.prepare(rows)
        tasks = [r["id"] for r in self.campaign.database.query("SELECT id FROM tasks")]
        self.assertEqual(tasks, [self.instance])
        excluded = json.loads((self.campaign.trusted / "excluded.json").read_text())
        self.assertEqual((excluded["selected"], excluded["kept"]), (2, 1))
        record = excluded["excluded"]["astropy__x.lv1"]
        self.assertIn("leap-second", record["cause"])
        self.assertEqual(record["failed_tests"]["PASS_TO_PASS"], ["t::old"])
        self.assertTrue(record["error_lines"][0].startswith("E   astropy"))

    def quota_run(self, refusals):
        """Like fake_run, but the first `refusals` sessions get one HTTP 429 and no patch."""
        graded = self.fake_run("diff --git a b", True, 1)
        seen = []

        def run(command, **kwargs):
            if "infer_entry" not in " ".join(map(str, command)) or len(seen) >= refusals:
                return graded(command, **kwargs)
            session = kwargs["env"]["UHARNESS_SESSION_ID"]
            seen.append(session)
            output = Path(command[command.index("--output-dir") + 1]) / "2026-12-29__00-00-00"
            output.mkdir(parents=True)
            (output / "output.jsonl").write_text(json.dumps(
                {"instance_id": self.instance, "model_patch": "", "success": False,
                 "error": "Agent did not complete successfully"}) + "\n")
            base = self.data / "artifacts" / "experiments" / self.campaign.experiment_id / "sessions" / session / "0"
            (base / "requests" / "q").mkdir(parents=True)
            (base / "requests" / "q" / "upstream-response.json").write_text(json.dumps(
                {"body": {"error": {"code": "rate_limit_exceeded", "message": "Usage limit reached for 5 hour. "
                                    "Your limit will reset at 2026-12-29 13:59:25"}}, "status_code": 429}))
            request = self.campaign.database.create_request(session, "requests/q/inbound.json")
            call = self.campaign.database.start_model_call(request["id"], "u", "glm-5.3-flash", True, "r")
            self.campaign.database.update_model_call(call, status="provider_error", http_status=429,
                                                     finish_reason="rate_limit_exceeded",
                                                     response_ref="requests/q/upstream-response.json")
            return subprocess.CompletedProcess(command, 0)
        return run

    def test_provider_quota_refusal_waits_and_runs_the_slot_again(self):
        self.prepare()
        self.campaign.config["wait_for_provider_quota"] = True
        with patch.object(campaign, "fb_binary", return_value=Path("fb")), \
                patch.object(campaign.subprocess, "run", side_effect=self.quota_run(1)), \
                patch.object(self.campaign, "wait_for_quota", return_value=True) as wait:
            result = self.campaign.run()
        self.assertEqual(result["summary"]["slots"], {"completed": 2})
        self.assertEqual(result["summary"]["pass"], 2)
        reset = wait.call_args.args[0]
        self.assertEqual(reset.isoformat(), "2026-12-29T13:59:25+08:00")
        attempts = self.campaign.database.query("SELECT attempt,state FROM sessions ORDER BY started_at")
        self.assertEqual([(a["attempt"], a["state"]) for a in attempts], [(1, "failed"), (2, "evaluated"), (1, "evaluated")])
        records = [json.loads(line) for line in (self.campaign.trusted / "rate-limited.jsonl").read_text().splitlines()]
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]["requeued"])
        self.assertIn("Usage limit reached", records[0]["provider_message"])

    def test_quota_refusals_already_spent_are_requeued_with_a_record(self):
        self.prepare()
        with patch.object(campaign, "fb_binary", return_value=Path("fb")), \
                patch.object(campaign.subprocess, "run", side_effect=self.quota_run(1)):
            result = self.campaign.run()
        self.assertEqual(result["summary"]["slots"], {"completed": 1, "incomplete": 1})
        done = self.campaign.requeue_rate_limited()
        self.assertEqual(len(done), 1)
        self.assertEqual(self.campaign.database.experiment_summary(self.campaign.experiment_id)["slots"],
                         {"completed": 1, "retry_pending": 1})
        self.assertEqual(len(list(self.campaign.trusted.glob("requeued-rate-limited-*.json"))), 1)
        self.assertEqual(self.campaign.requeue_rate_limited(), [])

    def test_interrupted_stream_is_requeued_with_a_record(self):
        self.prepare()
        graded = self.fake_run("", False, 1)
        cut = []

        def run(command, **kwargs):
            result = graded(command, **kwargs)
            if "infer_entry" in " ".join(map(str, command)) and not cut:
                session = kwargs["env"]["UHARNESS_SESSION_ID"]
                cut.append(session)
                request = self.campaign.database.create_request(session, "requests/q/inbound.json")
                call = self.campaign.database.start_model_call(request["id"], "u", "glm-5.3-flash", True, "r")
                self.campaign.database.update_model_call(call, status="stream_interrupted", http_status=200)
            return result
        with patch.object(campaign, "fb_binary", return_value=Path("fb")), \
                patch.object(campaign.subprocess, "run", side_effect=run):
            result = self.campaign.run()
        self.assertEqual(result["summary"]["slots"].get("incomplete"), 1)
        self.assertEqual(self.campaign.requeue_rate_limited(), [])
        done = self.campaign.requeue_interrupted()
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0]["last_call_status"], "stream_interrupted")
        self.assertEqual(len(list(self.campaign.trusted.glob("requeued-interrupted-*.json"))), 1)
        self.assertEqual(self.campaign.requeue_interrupted(), [])

    def test_wait_for_quota_waits_for_a_weekly_reset_days_away(self):
        clock = [0.0]
        reset = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=3)
        with patch.object(campaign.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(campaign.time, "sleep", side_effect=lambda s: clock.__setitem__(0, clock[0] + s)):
            self.assertTrue(self.campaign.wait_for_quota(reset))
        self.assertGreater(clock[0], 3 * 86400 - 60)
        self.assertLess(clock[0], 3 * 86400 + 300)

    def test_wait_for_quota_stops_on_the_stop_file(self):
        stop = self.data / "stop" / self.campaign.experiment_id
        stop.parent.mkdir(parents=True)
        stop.touch()
        with patch.object(campaign.time, "sleep") as sleep:
            self.assertFalse(self.campaign.wait_for_quota(None))
        sleep.assert_not_called()

    def test_quota_cut_after_a_patch_is_run_again_and_the_latest_attempt_counts(self):
        self.prepare()
        graded = self.fake_run("diff --git a b", False, 1)
        cut = []

        def run(command, **kwargs):
            result = graded(command, **kwargs)
            if "infer_entry" in " ".join(map(str, command)) and not cut:
                session = kwargs["env"]["UHARNESS_SESSION_ID"]
                cut.append(session)
                request = self.campaign.database.create_request(session, "requests/q/inbound.json")
                call = self.campaign.database.start_model_call(request["id"], "u", "glm-5.3-flash", True, "r")
                self.campaign.database.update_model_call(call, status="provider_error", http_status=429)
            return result
        with patch.object(campaign, "fb_binary", return_value=Path("fb")), \
                patch.object(campaign.subprocess, "run", side_effect=run):
            first = self.campaign.run()
        self.assertEqual(first["summary"]["slots"], {"completed": 2})
        self.assertEqual(len(self.campaign.requeue_rate_limited()), 1)
        self.campaign.config["wait_for_provider_quota"] = True
        with patch.object(campaign, "fb_binary", return_value=Path("fb")), \
                patch.object(campaign.subprocess, "run", side_effect=run), \
                patch.object(self.campaign, "wait_for_quota", return_value=True) as wait:
            second = self.campaign.run()
        wait.assert_not_called()
        self.assertEqual(second["summary"]["slots"], {"completed": 2})
        self.assertEqual(second["summary"]["fail"], 2)
        attempts = self.campaign.database.query("SELECT attempt FROM sessions WHERE id!=? ORDER BY started_at", (cut[0],))
        self.assertIn(2, [a["attempt"] for a in attempts])

class SecondModel(unittest.TestCase):
    """This branch takes the cloud model from the environment and has each image ready before a session."""

    def test_model_provider_and_effort_come_from_the_environment(self):
        root = Path(__file__).resolve().parents[1]
        code = ("from uharness.featurebench import campaign, codex\n"
                "text = codex.render_config(campaign.TEMPLATE.read_text(encoding='utf-8'), 'http://172.17.0.1:18081/v1')\n"
                "print(campaign.EXPECTED['provider'], campaign.EXPECTED['model'], campaign.EXPECTED['reasoning_effort'],"
                " campaign.CATALOG)\n"
                "assert 'model = \"other-model\"' in text and 'glm-5.3-flash' not in text\n"
                "assert 'model_reasoning_effort = \"high\"' in text\n")
        env = {**os.environ, "PYTHONPATH": str(root / "src"), "CLOUD_PROVIDER": "qwen", "CLOUD_MODEL": "other-model",
               "CLOUD_REASONING_EFFORT": "high", "UHARNESS_MODEL_CATALOG": "/x/models.json"}
        done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.split(), ["qwen", "other-model", "high", "/x/models.json"])

    def test_image_is_pulled_with_retries_before_the_session(self):
        target = campaign.Campaign.__new__(campaign.Campaign)
        target.settings = type("S", (), {"data_dir": Path(tempfile.gettempdir())})()
        codes = iter([1, 1, 1, 0, 0])  # missing, pull fails, missing, pull works, present
        with patch.object(campaign, "ensure_free_disk"), patch.object(campaign.time, "sleep") as sleep, \
                patch.object(campaign.subprocess, "run",
                             side_effect=lambda c, **k: subprocess.CompletedProcess(c, next(codes))) as run:
            target.ensure_image("repo/image")
        self.assertEqual([c.args[0][1] for c in run.call_args_list], ["image", "pull", "image", "pull", "image"])
        sleep.assert_called_once()


class AptMirror(unittest.TestCase):
    def test_line_rewrites_only_the_aliyun_ubuntu_source(self):
        from uharness.featurebench.codex import apt_mirror_line
        line = apt_mirror_line("http://archive.ubuntu.com/ubuntu")
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "sources.list"
            source.write_text("deb http://mirrors.aliyun.com/ubuntu/ jammy main\n"
                              "deb http://mirrors.aliyun.com/ubuntu jammy-updates main\ndeb http://other/x jammy main\n")
            script = line.replace("/etc/apt/sources.list ", f"{source} ", 1)
            subprocess.run(["bash", "-c", script], check=True)
            self.assertEqual(source.read_text(), "deb http://archive.ubuntu.com/ubuntu/ jammy main\n"
                             "deb http://archive.ubuntu.com/ubuntu/ jammy-updates main\ndeb http://other/x jammy main\n")
        for bad in ("ftp://x", "http://x/'; rm -rf /", "http://x#y"):
            with self.assertRaises(ValueError):
                apt_mirror_line(bad)

    def test_campaign_passes_the_mirror_to_infer(self):
        config = campaign.load_config(Path(__file__).resolve().parents[1] / "configs/experiments/featurebench-baseline-r4.yaml")
        self.assertEqual(config["apt_mirror"], "http://archive.ubuntu.com/ubuntu")


if __name__ == "__main__":
    unittest.main()
