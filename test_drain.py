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

    def test_reserve_joins_in_its_last_two_days(self):
        order = drain.plan([claude('data', (26, 50)), claude('main', (5, 40), reserve=True)], NOW)
        self.assertEqual(positions(order), ['main', 'data'])
        self.assertFalse(order['main']['pause'])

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

    def test_a_reply_counts_before_the_next_usage_read(self):
        order = drain.plan([claude('data', (26, 50)), claude('main', (20, 40), reserve=True, weekly_seen=22.0)], NOW)
        self.assertTrue(order['main']['pause'])
        # A lower figure from an older reply doesn't undo the usage read.
        order = drain.plan([claude('data', (26, 50)), claude('main', (24, 40), reserve=True, weekly_seen=10.0)], NOW)
        self.assertTrue(order['main']['pause'])
        # Non-reserve accounts keep going by their usage read.
        order = drain.plan([claude('data', (26, 50), weekly_seen=99.0)], NOW)
        self.assertEqual(positions(order), ['data'])

    def test_live_reserves_and_the_queue_head_are_watched(self):
        order = drain.plan([claude('data', (26, 50)), claude('ai', (26, 60)), claude('main', (5, 100), reserve=True)], NOW)
        self.assertEqual({name for name, step in order.items() if step['watch']}, {'data', 'main'})

    def test_unknown_quota_queues_last_and_holds_a_reserve_out(self):
        order = drain.plan([claude('new'), claude('ai', (50, 16)), claude('main', reserve=True)], NOW)
        self.assertEqual(positions(order), ['ai', 'new'])
        self.assertTrue(order['main']['pause'])
        self.assertEqual(order['main']['note'], "Held out · reserve usage unknown, so it can't be kept above 75%")

    def test_only_usable_claude_accounts_are_ordered(self):
        order = drain.plan([claude('off', (50, 1), enabled=False), claude('out', (50, 1), requires_sign_in=True),
                            {**claude('codex', (50, 1)), 'provider': 'codex'}], NOW)
        self.assertEqual(order, {})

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

    def test_a_billed_response_counts_before_the_next_usage_read(self):
        # The usage read is minutes old and says 98%, but a response was just billed.
        pool = [claude('fourboxes', (40, 100), (10, 2)),
                claude('ai', (14, 90), (98, 3), paid={'enabled': True, 'used': 1.0, 'cap': 100, 'billing': True})]
        order = drain.plan(pool, NOW)
        self.assertTrue(order['ai']['pause'])
        self.assertEqual(positions(order), ['fourboxes'])

    def test_a_passing_cooldown_still_counts_as_free(self):
        pool = [claude('fourboxes', (40, 100), (10, 2), available=False, cooldown_until=at(0.01)),
                claude('ai', (14, 90), (100, 3), paid={'enabled': True, 'used': 1.0, 'cap': 100})]
        self.assertTrue(drain.plan(pool, NOW)['ai']['pause'])
        pool[0] = {**pool[0], 'cooldown_until': at(1)}
        self.assertFalse(drain.plan(pool, NOW)['ai']['pause'])

    def test_paid_usage_from_a_usage_read(self):
        read = {'extra_usage': {'is_enabled': True, 'monthly_limit': 10000, 'used_credits': 2512.0,
                                'decimal_places': 2, 'disabled_reason': None, 'spend_limit_reached': False}}
        self.assertEqual(drain.paid_usage(read), {'enabled': True, 'used': 25.12, 'limit': 100.0})
        spent = {'extra_usage': {**read['extra_usage'], 'used_credits': 10038.0}}
        self.assertFalse(drain.paid_usage(spent)['enabled'])
        no_credits = {'extra_usage': {**read['extra_usage'], 'is_enabled': False, 'disabled_reason': 'out_of_credits'}}
        self.assertFalse(drain.paid_usage(no_credits)['enabled'])
        unlimited = {'extra_usage': {**read['extra_usage'], 'monthly_limit': None}}
        self.assertEqual(drain.paid_usage(unlimited), {'enabled': True, 'used': 25.12, 'limit': None})
        self.assertIsNone(drain.paid_usage({'five_hour': {}}))
        self.assertIsNone(drain.paid_usage(None))

    def test_reset_times_in_other_shapes(self):
        self.assertEqual(drain.parse_time('2026-11-09T14:00:00Z'), datetime(2026, 11, 9, 14, tzinfo=timezone.utc))
        self.assertEqual(drain.parse_time(0), datetime(1970, 1, 1, tzinfo=timezone.utc))
        self.assertIsNone(drain.parse_time('soon'))
        self.assertIsNone(drain.parse_time(True))


class BilledTest(unittest.TestCase):
    TRACE = (b"=== REQUEST BODY ===\n{\"text\": \"Anthropic-Ratelimit-Unified-Overage-In-Use: true\"}\n\n"
             b"=== API RESPONSE 1 ===\nTimestamp: 2026-11-12T14:09:23-05:00\n\nStatus: 200\nHeaders:\n"
             b"Anthropic-Ratelimit-Unified-7d-Utilization: 1.0\n%s\nBody:\nevent: message_start\n")

    def test_reads_the_reply_headers_only(self):
        billed = self.TRACE % (b"Anthropic-Ratelimit-Unified-Overage-In-Use: true\n"
                               b"Anthropic-Ratelimit-Unified-Overage-Utilization: 0.48")
        self.assertEqual(drain.billed(billed), (True, 0.48))
        self.assertEqual(drain.billed(billed.decode()), (True, 0.48))
        # The same words inside the request body are not a bill.
        self.assertEqual(drain.billed(self.TRACE % b"Anthropic-Ratelimit-Unified-Overage-Status: allowed"), (False, None))
        self.assertEqual(drain.billed(b"=== REQUEST INFO ===\n"), (False, None))

    def test_weekly_usage_from_the_reply_headers(self):
        trace = self.TRACE % b"Anthropic-Ratelimit-Unified-7d-Reset: 1796047200"
        self.assertEqual(drain.weekly_seen(trace), (100.0, datetime.fromtimestamp(1796047200, timezone.utc)))
        reply = trace.replace(b"7d-Utilization: 1.0", b"7d-Utilization: 0.23")
        self.assertAlmostEqual(drain.weekly_seen(reply.decode())[0], 23.0)
        # Without its reset time a reading can't be trusted past a weekly reset.
        self.assertIsNone(drain.weekly_seen(self.TRACE % b""))
        self.assertIsNone(drain.weekly_seen(b"=== REQUEST INFO ===\n"))


class OutMessageTest(unittest.TestCase):
    def test_says_when_the_first_account_is_back(self):
        from dashboard import claude_out_message
        soon = (datetime.now(timezone.utc) + timedelta(hours=1, minutes=43)).replace(second=0, microsecond=0)
        later = soon + timedelta(hours=5)
        accounts = [{'label': 'FourBoxes', 'available': False, 'status': 'Cooling down',
                     'cooldown_until': soon.isoformat(), 'drain': {'out_until': soon.isoformat()}},
                    {'label': 'data', 'available': False, 'status': 'Cooling down',
                     'drain': {'out_until': later.isoformat()}}]
        message = claude_out_message(accounts)
        self.assertIn(f"until {drain.clock(soon)}, when FourBoxes is back", message)
        self.assertIn('Requests wait for it instead of failing', message)
        self.assertIn('wait up to 5 hours', claude_out_message([{'label': 'x', 'available': False}]))


class HeldOutTest(unittest.TestCase):
    def test_remembers_what_the_hub_switched_off(self):
        with tempfile.TemporaryDirectory() as state:
            held = drain.HeldOut(state)
            held.set('claude-ai.json', True)
            self.assertIn('claude-ai.json', drain.HeldOut(state))
            held.set('claude-ai.json', False)
            self.assertNotIn('claude-ai.json', drain.HeldOut(state))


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
