import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from ai_agent_fabric import validation_batch


class ValidationBatchTests(unittest.TestCase):
    def test_failure_blocks_dependent_and_rerun_reuses_unrelated_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            parallel = threading.Barrier(2, timeout=2)
            first_calls = []

            def fail_contract(_, name, output, deadline):
                first_calls.append(name)
                if name in {"adapters", "runtime-update"}:
                    parallel.wait()
                log = output / f"{name}.log"
                log.write_text(name, encoding="utf-8")
                return {"status": "failed" if name == "snapshot-contract" else "passed", "log": str(log)}

            with patch.object(validation_batch, "run_check", side_effect=fail_contract):
                first = validation_batch.run_batch(root, root, timeout=5)
            self.assertCountEqual(first_calls, ["adapters", "runtime-update", "snapshot-contract"])
            self.assertEqual(first["status"], "failed")
            self.assertEqual(first["groups"]["snapshot-export"]["status"], "blocked")
            self.assertTrue(Path(first["groups"]["snapshot-contract"]["log"]).is_file())

            with patch.object(validation_batch, "run_check", return_value={"status": "passed"}) as check:
                second = validation_batch.run_batch(root, root, timeout=5, previous=Path(first["summary"]))
            self.assertEqual([call.args[1] for call in check.call_args_list], ["snapshot-contract", "snapshot-export"])
            self.assertEqual(second["reused_groups"], 2)
            self.assertEqual(second["status"], "passed")
            self.assertEqual(json.loads(Path(second["summary"]).read_bytes()), second)
