from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest

import drain

NOW = datetime(2026, 11, 8, 21, 20, tzinfo=timezone.utc)
at = lambda hours: (NOW + timedelta(hours=hours)).isoformat()
positions = lambda order: [i for i, s in sorted(order.items(), key=lambda x: -x[1]['priority']) if s['position']]


def claude(identifier, weekly=None, session=None, reserve=False, **fields):
    quota = {**({'Weekly': {'used': weekly[0], 'reset': at(weekly[1])}} if weekly else {}),
             **({'Session': {'used': session[0], 'reset': at(session[1])}} if session else {})}
    return {'id': identifier, 'provider': 'claude', 'enabled': True, 'requires_sign_in': False, 'reserve': reserve, 'quota': quota, **fields}


class DrainTest(unittest.TestCase):
    def test_reserve_never_uses_the_last_75_percent_of_its_week(self):
        self.assertEqual((drain.RESERVE_FLOOR, drain.RESERVE_LIMIT), (75, 22))
        ok = drain.plan([claude('data', (26, 50)), claude('main', (21, 40), reserve=True)], NOW)['main']
        self.assertEqual((ok['pause'], ok['out_until']), (False, None))
        for used, hrs, tail in ((22, 40, '78% left · back in 1d 16h'), (100, 100, '0% left · back in 4d 4h')):
            order = drain.plan([claude('data', (26, 50)), claude('main', (used, hrs), reserve=True)], NOW)
            m = order['main']
            self.assertEqual((positions(order), m['pause'], m['priority'], m['out_until'], m['watch'], m['note']),
                             (['data'], True, drain.RESERVE_PRIORITY, at(hrs), False, f'Held out · reserve keeps 75% of its week, {tail}'))

    def test_a_held_reserve_stays_out_even_when_every_other_account_is(self):
        ai = claude('ai', (40, 50), (100, 2))
        pool = [claude('data', (100, 50)), ai, claude('main', (30, 40), reserve=True)]
        order = drain.plan(pool, NOW)
        self.assertEqual((order['main']['pause'], positions(order)), (True, []))
        pool[1] = {**ai, 'paid': {'enabled': True, 'used': 1.0, 'cap': 100}}
        self.assertFalse(drain.plan(pool, NOW)['ai']['pause'])
        pool[1], pool[2] = ai, claude('main', (100, 40), reserve=True, paid={'enabled': True, 'used': 0.0, 'cap': 100})
        m = drain.plan(pool, NOW)['main']
        self.assertEqual((m['pause'], m['priority']), (True, drain.RESERVE_PRIORITY))
        pool[2] = claude('main', (30, -0.1), reserve=True)
        self.assertFalse(drain.plan(pool, NOW)['main']['pause'])

    def test_paid_extra_usage_is_the_very_last_resort(self):
        pool = [claude('fb', (53, 100), (60, 2)), claude('ai', (14, 90), (100, 3), paid={'enabled': True, 'used': 20.0, 'cap': 100})]
        order = drain.plan(pool, NOW)
        self.assertEqual((positions(order), order['ai']['pause'], order['ai']['priority'], order['ai']['out_until']),
                         (['fb'], True, drain.PAID_PRIORITY, at(3)))
        self.assertIn('waits until every account is out', order['ai']['note'])
        pool[0] = claude('fb', (53, 100), (100, 1.7), available=False, cooldown_until=at(1.7))
        order = drain.plan(pool, NOW)
        self.assertEqual((order['ai']['pause'], order['ai']['out_until'], order['fb']['out_until']), (False, None, at(1.7)))
        self.assertIn('Paid last resort · $20.00 of $100', order['ai']['note'])

    def test_paid_usage_stops_at_the_cap(self):
        order = drain.plan([claude('ai', (14, 90), (100, 3), paid={'enabled': True, 'used': 100.38, 'cap': 100}),
                            claude('data', (100, 4), paid={'enabled': True, 'used': 3.0})], NOW)
        self.assertTrue(order['ai']['pause'] and order['data']['pause'])
        self.assertIn('at its $100 cap ($100.38 this month)', order['ai']['note'])
        self.assertIn('cap is $0', order['data']['note'])

    def test_a_passing_cooldown_still_counts_as_free(self):
        pool = [claude('fourboxes', (40, 100), (10, 2), available=False, cooldown_until=at(0.01)),
                claude('ai', (14, 90), (100, 3), paid={'enabled': True, 'used': 1.0, 'cap': 100})]
        self.assertTrue(drain.plan(pool, NOW)['ai']['pause'])
        pool[0] = {**pool[0], 'cooldown_until': at(1)}
        self.assertFalse(drain.plan(pool, NOW)['ai']['pause'])

    def test_paid_usage_from_a_usage_read(self):
        block = {'is_enabled': True, 'monthly_limit': 10000, 'used_credits': 2512.0, 'decimal_places': 2,
                 'disabled_reason': None, 'spend_limit_reached': False}
        read = lambda **changes: drain.paid_usage({'extra_usage': {**block, **changes}})
        self.assertEqual((read(), read(monthly_limit=None)),
                         ({'enabled': True, 'used': 25.12, 'limit': 100.0}, {'enabled': True, 'used': 25.12, 'limit': None}))
        self.assertEqual([read(used_credits=10038.0)['enabled'], read(is_enabled=False, disabled_reason='out_of_credits')['enabled'],
                          read(spend_limit_reached=True)['enabled'], drain.paid_usage({'five_hour': {}}), drain.paid_usage(None)],
                         [False, False, False, None, None])

    def test_a_billed_response_or_a_used_up_week_steps_back_before_the_next_usage_read(self):
        # The usage read is minutes old and says 98%, but a response was just billed.
        order = drain.plan([claude('fourboxes', (40, 100), (10, 2)),
                            claude('ai', (14, 90), (98, 3), paid={'enabled': True, 'used': 1.0, 'cap': 100, 'billing': True})], NOW)
        self.assertEqual((order['ai']['pause'], positions(order)), (True, ['fourboxes']))
        order = drain.plan([claude('ai', (100, 16)), claude('data', (26, 100))], NOW)
        self.assertEqual(positions(order), ['data'])
        self.assertTrue(0 < order['ai']['priority'] < order['data']['priority'])

    def test_chosen_accounts_draw_down_first_and_the_rest_stay_as_fallback(self):
        pool = [claude('data', (4, 6)), claude('main', (22, 16)), claude('ctr', (100, 20)),
                claude('main2', (5, 90), reserve=True), claude('fourboxes', (60, 97)), claude('fd', (54, 144))]
        first = {'fourboxes', 'fd'}
        order = drain.plan(pool, NOW, first)
        self.assertEqual(positions(order), ['fourboxes', 'fd', 'data', 'main'])
        # Equal at the top, so both sessions fill. The proxy only moves running conversations off negative priorities.
        self.assertEqual({order[i]['priority'] for i in first}, {drain.QUEUE_PRIORITY})
        self.assertTrue(all(order[i]['watch'] and not order[i]['pause'] for i in first))
        self.assertTrue(all(step['priority'] < 0 and not step['pause'] for i, step in order.items() if i not in first))
        # One near its session limit keeps its conversations; with both out, the usual order is back.
        pool[4] = claude('fourboxes', (70, 97), (92, 2))
        order = drain.plan(pool, NOW, first)
        self.assertEqual((order['fd']['priority'], order['fourboxes']['priority'] >= 0, order['data']['priority'] < 0), (100, True, True))
        pool[5] = claude('fd', (70, 144), (100, 3), available=False, cooldown_until=at(3))
        self.assertEqual(drain.plan(pool, NOW, first), drain.plan(pool, NOW))

    def test_draw_first_file_ends_at_its_time_and_ignores_bad_contents(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'draw-first.json'
            self.assertEqual(drain.draw_first(td, NOW), set())
            path.write_text('{"accounts": ["FourBoxes"], "until": "%s"}' % at(1))
            self.assertEqual((drain.draw_first(td, NOW), drain.draw_first(td, NOW + timedelta(hours=1))), ({'FourBoxes'}, set()))
            for bad in ('{', '[]', '{"accounts": ["FourBoxes"]}', '{"accounts": "FourBoxes", "until": "%s"}' % at(1)):
                path.write_text(bad)
                self.assertEqual(drain.draw_first(td, NOW), set())

    def test_single_pass_reply_headers_collector_signals_and_prune(self):
        big_padding = b"".join(f"X-Pad-{i:04d}: {'v' * 120}\n".encode() for i in range(300))  # > 38 KiB
        raw = (
            b"=== API RESPONSE 1 ===\nHeaders:\n"
            b"Anthropic-Ratelimit-Unified-Overage-In-Use: true\n"
            b"Anthropic-Ratelimit-Unified-7d-Utilization: 0.99\n"
            b"Anthropic-Ratelimit-Unified-7d-Reset: 1798500000\n\nBody:\nfirst\n"
            b"=== API RESPONSE 2 ===\nHeaders:\n"
            + big_padding +
            b"Anthropic-Ratelimit-Unified-Overage-In-Use: true\n"
            b"Anthropic-Ratelimit-Unified-Overage-Utilization: 0.4\n"
            b"Anthropic-Ratelimit-Unified-7d-Utilization: 0.22\n"
            b"Anthropic-Ratelimit-Unified-7d-Reset: 1798600000\n\nBody:\n"
            b"Anthropic-Ratelimit-Unified-7d-Utilization: 0.99\n"
        )
        col = drain.ReplyHeadersCollector()
        for line in raw.splitlines(keepends=True):
            col.feed_line(line)
        # Collector keeps only the 4 rate-limit headers (~200 B RAM) even past >38 KiB of preceding headers.
        self.assertLess(len(col.result), 300)
        self.assertEqual(drain.reply_headers(raw.decode()), drain.reply_headers(raw))
        (was_billed, share), weekly = drain.reply_signals(raw)
        self.assertEqual((was_billed, share), (True, 0.4))
        self.assertAlmostEqual(weekly[0], 22.0)
        self.assertEqual(drain.reply_signals(type("V", (), {"reply_headers": col.result})()),
                         ((True, 0.4), weekly))

        # A later API RESPONSE without rate-limit headers clears earlier attempt headers.
        raw_cleared = raw + b"=== API RESPONSE 3 ===\nHeaders:\nContent-Type: application/json\n\nBody:\n{}\n"
        col2 = drain.ReplyHeadersCollector()
        for line in raw_cleared.splitlines(keepends=True):
            col2.feed_line(line)
        self.assertEqual(drain.reply_signals(type("V", (), {"reply_headers": col2.result})()), ((False, None), None))

        with tempfile.TemporaryDirectory() as td:
            rf = drain.ReserveFlags(Path(td))
            rf.set("keep.json", True)
            rf.set("gone.json", True)
            # Empty active_names must be a safe no-op (never wipe persisted operator choices).
            for empty in ([], set(), None, (x for x in ())):
                self.assertEqual(rf.prune(empty), 0)
            self.assertTrue(rf.peek("keep.json"))
            self.assertTrue(rf.peek("gone.json"))
            self.assertEqual(rf.prune(["keep.json"]), 1)
            self.assertTrue(rf.peek("keep.json"))
            self.assertFalse(rf.peek("gone.json"))

            ho = drain.HeldOut(Path(td))
            ho.set("keep.json", True)
            ho.set("gone.json", True)
            for empty in ([], set(), None, (x for x in ())):
                self.assertEqual(ho.prune(empty), 0)
            self.assertIn("keep.json", ho)
            self.assertIn("gone.json", ho)
            self.assertEqual(ho.prune(["keep.json"]), 1)
            self.assertIn("keep.json", ho)
            self.assertNotIn("gone.json", ho)
