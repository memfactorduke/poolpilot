from datetime import datetime, timedelta, timezone
import tempfile
import unittest

import drain

NOW = datetime(2026, 11, 8, 21, 20, tzinfo=timezone.utc)


def at(hours):
    return (NOW + timedelta(hours=hours)).isoformat()


def claude(identifier, weekly=None, session=None, reserve=False, **fields):
    quota = {}
    if weekly:
        quota['Weekly'] = {'used': weekly[0], 'reset': at(weekly[1])}
    if session:
        quota['Session'] = {'used': session[0], 'reset': at(session[1])}
    return {'id': identifier, 'provider': 'claude', 'enabled': True, 'requires_sign_in': False,
            'reserve': reserve, 'quota': quota, **fields}


def positions(order):
    return [identifier for identifier, step in sorted(order.items(), key=lambda item: -item[1]['priority'])
            if step['position']]


class DrainTest(unittest.TestCase):
    def test_soonest_weekly_reset_goes_first(self):
        # The pool as it stood on November 8: ai resets in 16h, FourBoxes in 28h, data in 4 days.
        order = drain.plan([claude('fourboxes', (61, 28.7), (25, 0.8)), claude('ai', (67, 16.7), (41, 0.8)),
                            claude('data', (26, 104.7), (29, 0.8)), claude('main', (5, 114.7), reserve=True)], NOW)
        self.assertEqual(positions(order), ['ai', 'fourboxes', 'data'])
        self.assertEqual([order[name]['priority'] for name in ('ai', 'fourboxes', 'data')], [100, 99, 98])
        self.assertEqual(order['ai']['note'], '1st in line · weekly resets in 16h')
        self.assertEqual(order['main']['priority'], drain.RESERVE_PRIORITY)
        self.assertEqual(order['main']['note'], 'Reserve · joins the queue in 2d 18h')

    def test_a_nearly_spent_session_steps_back_until_it_resets(self):
        order = drain.plan([claude('ai', (67, 16), (92, 2)), claude('data', (26, 100), (10, 3))], NOW)
        self.assertEqual(positions(order), ['data'])
        self.assertEqual(order['ai']['priority'], drain.HELD_PRIORITY)
        self.assertEqual(order['ai']['note'], 'Session 92% used · back in 2h')
        # Once its session has reset, a stale reading no longer holds it back.
        order = drain.plan([claude('ai', (67, 16), (92, -0.1)), claude('data', (26, 100), (10, 3))], NOW)
        self.assertEqual(positions(order), ['ai', 'data'])

    def test_a_used_up_week_steps_back(self):
        order = drain.plan([claude('ai', (100, 16)), claude('data', (26, 100))], NOW)
        self.assertEqual(positions(order), ['data'])
        self.assertTrue(0 < order['ai']['priority'] < order['data']['priority'])

    def test_reserve_joins_in_its_last_two_days_and_keeps_a_floor(self):
        order = drain.plan([claude('data', (26, 50)), claude('main', (5, 40), reserve=True)], NOW)
        self.assertEqual(positions(order), ['main', 'data'])
        order = drain.plan([claude('data', (26, 50)), claude('main', (71, 40), reserve=True)], NOW)
        self.assertEqual(positions(order), ['data'])
        self.assertEqual(order['main']['note'], 'Reserve · keeping the last 30% of its week')
        self.assertEqual(order['main']['priority'], drain.RESERVE_PRIORITY)

    def test_unknown_quota_queues_last_and_never_wakes_a_reserve(self):
        order = drain.plan([claude('new'), claude('ai', (50, 16)), claude('main', reserve=True)], NOW)
        self.assertEqual(positions(order), ['ai', 'new'])
        self.assertEqual(order['main']['priority'], drain.RESERVE_PRIORITY)

    def test_only_usable_claude_accounts_are_ordered(self):
        order = drain.plan([claude('off', (50, 1), enabled=False), claude('out', (50, 1), requires_sign_in=True),
                            {**claude('codex', (50, 1)), 'provider': 'codex'}], NOW)
        self.assertEqual(order, {})

    def test_reset_times_in_other_shapes(self):
        self.assertEqual(drain.parse_time('2026-11-09T14:00:00Z'), datetime(2026, 11, 9, 14, tzinfo=timezone.utc))
        self.assertEqual(drain.parse_time(0), datetime(1970, 1, 1, tzinfo=timezone.utc))
        self.assertIsNone(drain.parse_time('soon'))
        self.assertIsNone(drain.parse_time(True))


class ReserveFlagsTest(unittest.TestCase):
    def test_first_sight_takes_the_priority_then_the_choice_sticks(self):
        directory = tempfile.mkdtemp()
        flags = drain.ReserveFlags(directory)
        self.assertTrue(flags.get('main.json', -100))
        self.assertFalse(flags.get('team.json', 0))
        self.assertTrue(flags.get('main.json', 100))
        flags.set('team.json', True)
        self.assertTrue(drain.ReserveFlags(directory).get('team.json', 0))


if __name__ == '__main__':
    unittest.main()
