import unittest

from rum_funnel_support import calculate, complete_rows, WINDOW_MS


def event(name, order, flow='flow', attempt=None, task=None, **extra):
    return dict(event_id=f'{flow}:{attempt or task or "login"}:{name}', action_name=name, flow_id=flow,
                flow_origin='login', flow_started_at_ms=1000, occurred_at_ms=1000 + order,
                event_order=order, attempt_id=attempt, task_id=task, **extra)


def chain(flow='flow', attempt='a', task='task'):
    return [event('login_success', 1, flow), event('prompt_ready', 2, flow, attempt),
            event('generation_requested', 3, flow, attempt), event('generation_finished', 4, flow, attempt, task, result='success'),
            event('image_download_requested', 5, flow, attempt, task, attribution='current_attempt')]


def counts(rows):
    return [s['flows'] for s in calculate(rows, 1000, 1100, 1100 + WINDOW_MS + 5000)['steps']]


class FunnelTest(unittest.TestCase):
    def test_dedup_flows_not_event_totals_and_same_attempt(self):
        first, second = chain(), chain(attempt='b', task='second')
        self.assertEqual(counts(first + first + second), [1] * 5)
        # A prompt from A, request from B, success from C never complete a chain.
        second[2]['attempt_id'] = 'unready'
        self.assertEqual(counts([first[0], first[1], *second[2:]]), [1, 1, 0, 0, 0])

    def test_other_task_history_failed_and_unobserved_do_not_fill(self):
        rows = chain()
        rows[4]['task_id'] = 'different'
        self.assertEqual(counts(rows), [1, 1, 1, 0, 0])  # ambiguous binding is rejected
        rows = chain(); rows[4]['attribution'] = 'history'
        self.assertEqual(counts(rows), [1, 1, 1, 1, 0])
        rows = chain(); rows[3]['result'] = 'failed'
        self.assertEqual(counts(rows), [1, 1, 1, 0, 0])
        self.assertEqual(counts(chain()[:3]), [1, 1, 1, 0, 0])

    def test_order_window_restored_and_zero_denominator(self):
        rows = chain(); rows[4]['event_order'] = 3
        self.assertEqual(counts(rows), [1, 1, 1, 1, 0])
        rows = chain(); rows[4]['occurred_at_ms'] += WINDOW_MS
        self.assertEqual(counts(rows), [1, 1, 1, 1, 0])
        rows = chain(); rows[0]['flow_origin'] = 'restored'
        self.assertEqual(counts(rows), [0] * 5)
        self.assertIsNone(calculate([], 1000, 1100, 2000)['overall_conversion'])
        self.assertTrue(calculate(chain(), 1000, 1100, 2000)['provisional'])

    def test_duplicate_conflict_and_incomplete_data_fail_closed(self):
        rows = chain(); changed = {**rows[0], 'occurred_at_ms': 999}
        with self.assertRaises(ValueError): counts(rows + [changed])
        good = dict(success=True, data=dict(items=[], partial=False, is_running=False, sample=1, sampling_required=False, page_info={'has_more': False}))
        self.assertEqual(complete_rows(good, 'app'), [])
        for key, value in [('partial', True), ('is_running', True), ('sample', .1), ('sampling_required', True), ('page_info', {'has_more': True})]:
            with self.assertRaises(ValueError): complete_rows({**good, 'data': {**good['data'], key: value}}, 'app')

    def test_observation_boundary_and_unverified_page_sequences(self):
        rows = chain()
        rows[-1]['occurred_at_ms'] = 2001
        with self.assertRaisesRegex(ValueError, 'observation boundary'):
            calculate(rows, 1000, 1100, 2000)
        with self.assertRaisesRegex(ValueError, 'one complete'):
            complete_rows([{'success': True}, {'success': True}], 'app')

    def test_two_logins_cross_session_and_duplicate_delivery_count_flows(self):
        rows = chain() + [event('login_success', 20, flow='second')]
        for row in rows:
            row.update(app_id='app', action_type='custom', funnel_schema='1', session_id='login-session')
        rows[4]['session_id'] = 'download-session'
        page = dict(success=True, data=dict(items=rows + [dict(rows[4])], partial=False,
                    is_running=False, sample=1, sampling_required=False, page_info={'has_more': False}))
        result = calculate(complete_rows(page, 'app'), 1000, 1100, 1100 + WINDOW_MS + 5000)
        self.assertEqual([s['flows'] for s in result['steps']], [2, 1, 1, 1, 1])
        self.assertEqual(result['overall_conversion'], .5)
        self.assertFalse(result['provisional'])
        self.assertEqual(result['raw_events'], 7)
        self.assertEqual(result['deduplicated_events'], 6)


if __name__ == '__main__':
    unittest.main()
