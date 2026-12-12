"""The batch coordinator must not turn a preview digest into approval."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_agent_fabric import project_update_many as batch


class UpdateManyTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name).resolve()
        self.source = root / "source"
        self.targets = [root / "one", root / "two"]
        for path in [self.source, *self.targets]:
            path.mkdir()

    @staticmethod
    def preview(project, source):
        return {"project_root": str(project), "source_root": str(source),
                "preview_sha256": str(project)}

    def test_offline_and_review_are_required_before_any_write(self):
        with (patch.object(batch, "project_update_preview", side_effect=self.preview),
              patch.object(batch, "update_project_only") as update):
            result = batch.update_many(self.targets, self.source, offline_confirmed=False,
                                       review=lambda _: self.fail("must not review"))
            self.assertEqual(result["status"], "blocked")
            result = batch.update_many(self.targets, self.source, offline_confirmed=True,
                                       review=lambda _: False)
            self.assertEqual(result["status"], "declined")
            update.assert_not_called()

    def test_failure_stops_later_targets(self):
        def apply(target, source, **kwargs):
            raise ValueError("injected failure")
        with (patch.object(batch, "project_update_preview", side_effect=self.preview),
              patch.object(batch, "update_project_only", side_effect=apply) as update):
            result = batch.update_many(self.targets, self.source, offline_confirmed=True,
                                       review=lambda _: True)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["remaining"], [str(self.targets[1])])
        self.assertEqual(update.call_count, 1)

    def test_reviewed_targets_apply_in_order_with_their_digests(self):
        calls = []
        def apply(target, source, **kwargs):
            calls.append((target, kwargs))
            return {"status": "updated"}
        with (patch.object(batch, "project_update_preview", side_effect=self.preview),
              patch.object(batch, "update_project_only", side_effect=apply)):
            result = batch.update_many(self.targets, self.source, offline_confirmed=True,
                                       review=lambda _: True)
        self.assertEqual(result["status"], "updated")
        self.assertEqual([call[0] for call in calls], list(map(str, self.targets)))
        self.assertEqual([call[1]["expected_preview_sha256"] for call in calls], list(map(str, self.targets)))

    def test_changed_batch_after_review_never_writes(self):
        calls = 0
        def changing(project, source):
            nonlocal calls
            calls += 1
            value = self.preview(project, source)
            value["state"] = calls // 3
            return value
        with (patch.object(batch, "project_update_preview", side_effect=changing),
              patch.object(batch, "update_project_only") as update):
            result = batch.update_many(self.targets, self.source, offline_confirmed=True,
                                       review=lambda _: True)
        self.assertEqual(result["status"], "blocked")
        update.assert_not_called()

    def test_duplicate_and_nested_targets_refused(self):
        child = self.targets[0] / "child"
        child.mkdir()
        for targets in ([self.targets[0], self.targets[0]], [self.targets[0], child]):
            with self.subTest(targets=targets), self.assertRaises(ValueError):
                batch.update_many_preview(targets, self.source)

    def test_later_changed_preview_requires_a_new_decision(self):
        updated = []
        decisions = []
        def preview(project, source):
            result = self.preview(project, source)
            if Path(project) == self.targets[1] and updated:
                result["preview_sha256"] = "changed"
            return result
        def apply(project, source, **kwargs):
            updated.append(project)
            return {"status": "updated"}
        def review(plan):
            decisions.append(plan)
            return len(decisions) == 1
        with (patch.object(batch, "project_update_preview", side_effect=preview),
              patch.object(batch, "update_project_only", side_effect=apply)):
            result = batch.update_many(self.targets, self.source, offline_confirmed=True, review=review)
        self.assertEqual(result["status"], "declined")
        self.assertEqual(len(decisions), 2)
        self.assertEqual(result["remaining"], [str(self.targets[1])])
        self.assertEqual(updated, [str(self.targets[0])])


if __name__ == "__main__":
    unittest.main()
