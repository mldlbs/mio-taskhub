import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "configure_technical_research_job.py"
SPEC = importlib.util.spec_from_file_location("configure_technical_research_job", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(MODULE)


class TechnicalResearchJobConfigTests(unittest.TestCase):
    def test_payload_uses_existing_create_task_contract(self):
        payload = MODULE.build_payload("research prompt", "0 8 * * *")
        self.assertEqual(payload["action_type"], "create_task")
        self.assertEqual(payload["action_config"]["description"], "research prompt")
        self.assertEqual(payload["action_config"]["max_pending_tasks"], 1)
        self.assertIn("technical-ratchet", payload["action_config"]["labels"])

    def test_dry_run_performs_no_api_calls(self):
        payload = MODULE.build_payload("research prompt", "0 8 * * *")
        with patch.object(MODULE, "request_json") as request:
            result = MODULE.configure_job("http://localhost:48620", payload, dry_run=True)
        self.assertEqual(result, "dry-run")
        request.assert_not_called()

    def test_creates_when_no_exact_name_match(self):
        payload = MODULE.build_payload("research prompt", "0 8 * * *")
        with patch.object(MODULE, "request_json", side_effect=[[], {"id": "job-1"}]) as request:
            result = MODULE.configure_job("http://localhost:48620", payload)
        self.assertEqual(result, "created:job-1")
        self.assertEqual(request.call_count, 2)

    def test_updates_single_existing_job(self):
        payload = MODULE.build_payload("research prompt", "0 8 * * *")
        existing = [{"id": "job-1", "name": MODULE.JOB_NAME}]
        with patch.object(MODULE, "request_json", side_effect=[existing, {}]) as request:
            result = MODULE.configure_job("http://localhost:48620", payload)
        self.assertEqual(result, "updated:job-1")
        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args.kwargs["method"], "PATCH")

    def test_refuses_ambiguous_duplicate_jobs(self):
        payload = MODULE.build_payload("research prompt", "0 8 * * *")
        existing = [
            {"id": "job-1", "name": MODULE.JOB_NAME},
            {"id": "job-2", "name": MODULE.JOB_NAME},
        ]
        with patch.object(MODULE, "request_json", return_value=existing) as request:
            with self.assertRaisesRegex(RuntimeError, "refusing ambiguous update"):
                MODULE.configure_job("http://localhost:48620", payload)
        request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
