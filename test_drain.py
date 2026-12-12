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


    def test_reserve_never_uses_the_last_75_percent_of_its_week(self):
        # The user's rule (November 25): Main, the personal Ultra, may use 25% of its week and no more.
        self.assertEqual(drain.RESERVE_FLOOR, 75)
        self.assertEqual(drain.RESERVE_LIMIT, 22)
        for used, reset in ((21, 40), (21, 100)):
            order = drain.plan([claude('data', (26, 50)), claude('main', (used, reset), reserve=True)], NOW)
            self.assertFalse(order['main']['pause'])
            self.assertIsNone(order['main']['out_until'])
        for used in (22, 71, 100):
            order = drain.plan([claude('data', (26, 50)), claude('main', (used, 40), reserve=True)], NOW)
            self.assertEqual(positions(order), ['data'])
            self.assertTrue(order['main']['pause'])
            self.assertEqual(order['main']['priority'], drain.RESERVE_PRIORITY)
            self.assertEqual(order['main']['out_until'], at(40))
            self.assertFalse(order['main']['watch'])
        self.assertEqual(order['main']['note'], 'Held out · reserve keeps 75% of its week, 0% left · back in 1d 16h')
        order = drain.plan([claude('data', (26, 50)), claude('main', (24, 100), reserve=True)], NOW)
        self.assertEqual(order['main']['note'], 'Held out · reserve keeps 75% of its week, 76% left · back in 4d 4h')

    def test_a_held_reserve_stays_out_even_when_every_other_account_is(self):
        pool = [claude('data', (100, 50)), claude('ai', (40, 50), (100, 2)), claude('main', (30, 40), reserve=True)]
        order = drain.plan(pool, NOW)
        self.assertTrue(order['main']['pause'])
        self.assertEqual(positions(order), [])
        # A held reserve isn't an account that can answer, so a capped paid account becomes the last resort.
        pool[1] = claude('ai', (40, 50), (100, 2), paid={'enabled': True, 'used': 1.0, 'cap': 100})
        self.assertFalse(drain.plan(pool, NOW)['ai']['pause'])
        # Extra usage switched on doesn't let a reserve past its limit serve either, whatever its paid cap.
        pool[1] = claude('ai', (40, 50), (100, 2))
        pool[2] = claude('main', (100, 40), reserve=True, paid={'enabled': True, 'used': 0.0, 'cap': 100})
        order = drain.plan(pool, NOW)
        self.assertTrue(order['main']['pause'])
        self.assertEqual(order['main']['priority'], drain.RESERVE_PRIORITY)
        self.assertTrue(order['main']['note'].startswith('Held out · reserve keeps 75% of its week'))
        # Its week resets: the stale reading no longer holds it.
        pool[2] = claude('main', (30, -0.1), reserve=True)
        self.assertFalse(drain.plan(pool, NOW)['main']['pause'])


    def test_paid_extra_usage_is_the_very_last_resort(self):
        # November 12, 18:17 local: ai's session spent, data's and Main's weeks spent, FourBoxes still answering.
        billable = {'enabled': True, 'used': 20.0, 'cap': 100}
        pool = [claude('fourboxes', (53, 100), (60, 2)), claude('ai', (14, 90), (100, 3), paid=billable),
                claude('data', (100, 4), paid={**billable, 'used': 0.0}),
                claude('main', (100, 15), reserve=True, paid={'enabled': False, 'used': 11.75, 'cap': 0})]
        order = drain.plan(pool, NOW)
        self.assertEqual(positions(order), ['fourboxes'])
        for name in ('ai', 'data'):
            self.assertTrue(order[name]['pause'])
            self.assertEqual(order[name]['priority'], drain.PAID_PRIORITY)
            self.assertIn('waits until every account is out', order[name]['note'])
        self.assertEqual(order['ai']['out_until'], at(3))
        # Main can't be billed (Anthropic refuses); the reserve floor holds it out.
        self.assertTrue(order['main']['pause'])
        self.assertEqual(order['main']['priority'], drain.RESERVE_PRIORITY)
        # FourBoxes runs out too: now ai and data answer, paid, below everything else.
        pool[0] = claude('fourboxes', (53, 100), (100, 1.7), available=False, cooldown_until=at(1.7))
        order = drain.plan(pool, NOW)
        self.assertFalse(order['ai']['pause'])
        self.assertFalse(order['data']['pause'])
        self.assertIsNone(order['ai']['out_until'])
        self.assertEqual(order['fourboxes']['out_until'], at(1.7))
        self.assertIn('Paid last resort · $20.00 of $100', order['ai']['note'])

    def test_paid_usage_stops_at_the_cap(self):
        pool = [claude('ai', (14, 90), (100, 3), paid={'enabled': True, 'used': 100.38, 'cap': 100}),
                claude('data', (100, 4), paid={'enabled': True, 'used': 3.0})]
        order = drain.plan(pool, NOW)
        self.assertTrue(order['ai']['pause'])
        self.assertIn('at its $100 cap ($100.38 this month)', order['ai']['note'])
        # No cap configured means none at all.
        self.assertTrue(order['data']['pause'])
        self.assertIn('cap is $0', order['data']['note'])


if __name__ == '__main__':
    unittest.main()
