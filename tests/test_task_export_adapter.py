from datetime import datetime, timedelta, timezone
import json
import unittest
import uuid

from ai_agent_fabric.task_export_adapter import parse_export


class ExportAdapterTests(unittest.TestCase):
    def test_freshness_boundaries_and_future(self):
        binding = str(uuid.uuid4())
        now = datetime(2026, 1, 2, tzinfo=timezone.utc)
        document = {'schema_version': 1, 'binding_id': binding,
                    'collection_started_at': '2026-01-01T00:00:00Z',
                    'collection_completed_at': '2026-01-01T00:00:00Z', 'lifecycle': [], 'guards': []}
        raw = json.dumps(document).encode()
        self.assertEqual(parse_export(raw, binding, now - timedelta(microseconds=1))['freshness'], 'fresh')
        self.assertEqual(parse_export(raw, binding, now)['freshness'], 'stale')
        self.assertEqual(parse_export(raw, binding, now - timedelta(days=2))['freshness'], 'unknown')
        with self.assertRaises(ValueError):
            parse_export(raw, str(uuid.uuid4()), now)

    def test_rejects_bad_guard_and_version(self):
        binding = str(uuid.uuid4())
        doc = {'schema_version': 2, 'binding_id': binding, 'collection_started_at': '2026-01-01T00:00:00Z',
               'collection_completed_at': '2026-01-01T00:00:00Z', 'lifecycle': [], 'guards': []}
        with self.assertRaises(ValueError):
            parse_export(json.dumps(doc).encode(), binding, datetime.now(timezone.utc))
        doc['schema_version'] = 1
        doc['guards'] = [{'task_id': 'missing', 'kind': 'failure', 'status': 'open', 'recorded_at': '2026-01-01T00:00:00Z'}]
        with self.assertRaises(ValueError):
            parse_export(json.dumps(doc).encode(), binding, datetime.now(timezone.utc))


if __name__ == '__main__':
    unittest.main()
