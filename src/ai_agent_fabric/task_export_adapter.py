"""Validate and classify explicitly produced task exports without I/O."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import uuid

from .identifiers import require_task_id
from .task_export_contract import GUARD_STATUS, LIFECYCLE_STATUS, MAX_BYTES, MAX_GUARDS, MAX_TASKS, NEXT_ACTION, TASK_ADAPTERS


def _timestamp(value):
    if not isinstance(value, str) or len(value.encode('utf-8')) > 256:
        raise ValueError('invalid timestamp')
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError as error:
        raise ValueError('invalid timestamp') from error
    if parsed.tzinfo is None:
        raise ValueError('timezone required')
    return parsed.astimezone(timezone.utc)


def parse_export(raw: bytes, expected_binding: str, now: datetime) -> dict:
    if not isinstance(raw, bytes) or len(raw) > MAX_BYTES:
        raise ValueError('export size invalid')
    try:
        binding = str(uuid.UUID(expected_binding))
        def unique(pairs):
            value = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError('duplicate key')
                value[key] = item
            return value
        payload = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, TypeError, UnicodeDecodeError) as error:
        raise ValueError('invalid export') from error
    if not isinstance(payload, dict) or set(payload) != {'schema_version', 'binding_id', 'collection_started_at', 'collection_completed_at', 'lifecycle', 'guards'}:
        raise ValueError('invalid export shape')
    version = payload['schema_version']
    if type(version) is not int or version not in (1, 2):
        raise ValueError('unsupported export version')
    if payload['binding_id'] != binding:
        raise ValueError('invalid export binding')
    start, end = _timestamp(payload['collection_started_at']), _timestamp(payload['collection_completed_at'])
    if end < start:
        raise ValueError('invalid collection interval')
    lifecycles, guards = payload['lifecycle'], payload['guards']
    if not isinstance(lifecycles, list) or len(lifecycles) > MAX_TASKS or not isinstance(guards, list) or len(guards) > MAX_GUARDS:
        raise ValueError('invalid export records')
    seen = set()
    lifecycle_keys = {'task_id', 'status', 'next_action', 'recorded_at'}
    if version == 2:
        lifecycle_keys.add('adapter')
    for item in lifecycles:
        if not isinstance(item, dict) or set(item) != lifecycle_keys:
            raise ValueError('invalid lifecycle')
        task_id = require_task_id(item['task_id'])
        if (len(task_id.encode('utf-8')) > 256 or task_id in seen
                or not (item['status'] is None or isinstance(item['status'], str) and item['status'] in LIFECYCLE_STATUS)
                or not (item['next_action'] is None or isinstance(item['next_action'], str) and item['next_action'] in NEXT_ACTION)
                or item['recorded_at'] is not None
                or not (item.get('adapter') is None or isinstance(item['adapter'], str) and item['adapter'] in TASK_ADAPTERS)):
            raise ValueError('invalid lifecycle')
        seen.add(task_id)
        if version == 1:
            item['adapter'] = None
    for item in guards:
        if not isinstance(item, dict) or set(item) != {'task_id', 'kind', 'status', 'recorded_at'}:
            raise ValueError('invalid guard')
        if not isinstance(item['task_id'], str) or item['task_id'] not in seen or item['kind'] not in ('failure', 'outcome', 'resolution'):
            raise ValueError('invalid guard')
        allowed = {'resolved'} if item['kind'] == 'resolution' else GUARD_STATUS[item['kind']] | {None}
        if not (item['status'] is None and None in allowed or isinstance(item['status'], str) and item['status'] in allowed):
            raise ValueError('invalid guard')
        _timestamp(item['recorded_at'])
    if not isinstance(now, datetime) or now.tzinfo is None:
        freshness = 'unknown'
    else:
        delta = now.astimezone(timezone.utc) - end
        freshness = 'unknown' if delta < timedelta(0) else 'fresh' if delta < timedelta(hours=24) else 'stale'
    return {'collection_completed_at': payload['collection_completed_at'], 'freshness': freshness,
            'lifecycle': lifecycles, 'guards': guards}
