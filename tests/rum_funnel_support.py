"""Test-only oracle for RUM business-event ordering and collector response completeness."""
from pathlib import Path
import sqlite3

FIXTURES = Path(__file__).resolve().parent / 'fixtures'
WINDOW_MS = 30 * 60 * 1000
PAGE_LIMIT = 1000
NAMES = ('login_success', 'prompt_ready', 'generation_requested', 'generation_finished', 'image_download_requested')
FIELDS = ('event_id', 'action_name', 'flow_id', 'flow_origin', 'flow_started_at_ms', 'occurred_at_ms', 'event_order', 'attempt_id', 'task_id', 'result', 'attribution')
NUMBERS = {'flow_started_at_ms', 'occurred_at_ms', 'event_order'}


def complete_rows(page, app_id):
    """Validate one bounded acceptance response; never infer continuity of pasted pages."""
    if not isinstance(page, dict):
        raise ValueError('Expected one complete Owl acceptance response')
    data = page.get('data', {})
    if page.get('success') is not True or data.get('partial') is not False or data.get('is_running') is not False or data.get('sample') != 1 or data.get('sampling_required') is not False:
        raise ValueError('Failed, partial, pending or sampled query cannot support funnel counts')
    items = data.get('items')
    if not isinstance(items, list):
        raise ValueError('Owl items are missing')
    if data.get('page_info', {}).get('has_more') is not False or len(items) >= PAGE_LIMIT:
        raise ValueError('Acceptance response may be truncated; narrow the query window')
    for event in items:
        if event.get('app_id') != app_id or event.get('action_type') != 'custom' or str(event.get('funnel_schema')) != '1' or event.get('action_name') not in NAMES:
            raise ValueError('Result is outside the requested app/business schema')
    return items


def calculate(rows, start_ms, end_ms, observed_ms):
    if not start_ms < end_ms <= observed_ms:
        raise ValueError('Require start < end <= observed-through, in milliseconds')
    unique = {}
    for event in rows:
        value = tuple(event.get(field) for field in FIELDS)
        for field in FIELDS[:7]:
            item = event.get(field)
            if field in NUMBERS:
                if isinstance(item, bool) or not isinstance(item, (int, float)) or int(item) != item:
                    raise ValueError('Invalid numeric context: ' + field)
            elif not isinstance(item, str) or not item:
                raise ValueError('Missing business context: ' + field)
        key = event['event_id']
        if key in unique and unique[key] != value:
            raise ValueError('Conflicting payloads for the same event_id')
        if event['occurred_at_ms'] > observed_ms:
            raise ValueError('Event occurs after the stated observation boundary')
        unique[key] = value
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE events (' + ','.join(field + (' INTEGER' if field in NUMBERS else ' TEXT') for field in FIELDS) + ')')
        db.executemany('INSERT INTO events VALUES (' + ','.join('?' for _ in FIELDS) + ')', unique.values())
        result = db.execute((FIXTURES / 'rum_funnel.sql').read_text(), {'start_ms': start_ms, 'end_ms': end_ms, 'window_ms': WINDOW_MS}).fetchall()
    steps = []
    previous = None
    for step, name, flows in result:
        steps.append({'step': step, 'name': name, 'flows': flows, 'denominator': previous,
                      'conversion_from_previous': flows / previous if previous else None,
                      'conversion_from_login': flows / result[0][2] if result[0][2] else None})
        previous = flows
    return {'window_ms': WINDOW_MS, 'cohort_start_ms': start_ms, 'cohort_end_ms': end_ms, 'observed_through_ms': observed_ms,
            'provisional': observed_ms < end_ms + WINDOW_MS + 5000, 'raw_events': len(rows), 'deduplicated_events': len(unique),
            'steps': steps, 'overall_conversion': steps[-1]['conversion_from_login']}
