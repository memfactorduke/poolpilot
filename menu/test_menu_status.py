"""Menu status mapping. Needs PyObjC; run with the app's bundled packages on PYTHONPATH, e.g.
PYTHONPATH=~/Applications/PoolPilot.app/Contents/Resources/python python3 -m unittest test_menu_status
"""
from pathlib import Path
import sys
import unittest

try:
    import AppKit  # noqa: F401
except ModuleNotFoundError:
    raise unittest.SkipTest('PyObjC is unavailable')

sys.path.insert(0, str(Path(__file__).parent))
import poolpilot  # noqa: E402


def row(label, **fields):
    return {'id': label, 'label': label, 'provider': 'claude', 'enabled': True, 'available': True,
            'status': 'active', 'requires_sign_in': False, 'plan': '', 'weight': None, 'capacity_known': False,
            'quota': {'Weekly': {'used': 20.0, 'reset': '2026-11-10T02:00:00+00:00'},
                      'Session': {'used': 10.0, 'reset': '2026-11-04T23:00:00+00:00'}}, **fields}


class MenuStatusTest(unittest.TestCase):
    def test_cooldown_is_distinct_from_exhausted_quota(self):
        note = 'Held out · reserve keeps 75% of its week, 78% left · back in 1d 21h'
        record = poolpilot.seat_record(row('Reserve', available=False, status='Held out', reserve=True,
                                           drain={'position': None, 'note': note, 'out_until': None}))
        self.assertEqual((record['state'], record['held']), ('cooldown', 'Reserve keeps 75% of its week, 78% left'))
        seat = poolpilot.mb.parse_seat(record, 'claude')
        self.assertEqual(poolpilot.ClaudeUI.state_label(seat, 'Out'), 'Held out')
        spent = poolpilot.mb.parse_seat(poolpilot.seat_record(row('Spent', available=False, status='Cooling down')),
                                        'claude')
        self.assertEqual(poolpilot.mb.STATE_PILL[spent.state], 'Cooling down')
        self.assertEqual(poolpilot.ClaudeUI.state_label(spent, 'Out'), 'Cooling down')
        self.assertEqual(poolpilot.mb.STATE_PILL['exhausted'], 'Out')
        full_quota = poolpilot.seat_record(row('Full quota', available=False, status='Cooling down',
                                               cooldown_until='2026-12-12T18:00:00Z', quota={
                                                   'Weekly': {'used': 0.0}, 'Session': {'used': 0.0}}))
        self.assertEqual((full_quota['state'], full_quota['week']['used'], full_quota['short']['used']),
                         ('cooldown', 0.0, 0.0))
        self.assertEqual(poolpilot.mb.STATE_PILL[full_quota['state']], 'Cooling down')
        paid = poolpilot.seat_record(row('Paid', available=False, status='Held out', drain={
            'note': 'Held out · past its limit, and its paid-usage cap is $0 · back at 5:30 pm'}))
        self.assertEqual(paid['held'], 'Past its limit, and its paid-usage cap is $0')

    def test_banked_resets_reach_the_seat(self):
        record = poolpilot.seat_record(row('Work', provider='codex', available=False, status='error',
                                           resets={'available': 2, 'next_expiry': 1795000000}))
        seat = poolpilot.mb.parse_seat(record)
        self.assertEqual(seat.resets, 2)
        self.assertEqual(seat.reset_expiry.year, 2026)
        self.assertEqual(poolpilot.mb.parse_seat(poolpilot.seat_record(row('Claude'))).resets, 0)
        signed_out = poolpilot.seat_record(row('Out', provider='codex', requires_sign_in=True, resets={'available': 1}))
        self.assertEqual(signed_out['resets']['available'], 0)

    def test_fable_resets_say_what_they_would_refill(self):
        fable = {'available': 2, 'next_expiry': '2027-03-09T07:59:00+00:00', 'clears_session': True}
        team = row('ai', quota={'Session': {'used': 0.0}, 'Weekly': {'used': 100.0}, 'Fable': {'used': 96}},
                   fable_resets=fable)
        count, expiry, refills = poolpilot.fable_resets({'accounts': [team]}, 'ai')
        self.assertEqual((count, expiry.year, refills), (2, 2027, ['fable']))
        data = row('data', quota={'Session': {'used': 100.0}, 'Fable': {'used': 91}}, fable_resets=fable)
        self.assertEqual(poolpilot.fable_resets({'accounts': [data]}, 'data')[2], ['fable', 'session'])
        main = row('Main', quota={'Weekly': {'used': 34.0}, 'Fable': {'used': 0}},
                   fable_resets={**fable, 'clears_session': False})
        self.assertEqual(poolpilot.fable_resets({'accounts': [main]}, 'Main')[::2], (2, []))
        signed_out = row('Out', requires_sign_in=True, fable_resets=fable)
        self.assertEqual(poolpilot.fable_resets({'accounts': [signed_out]}, 'Out')[0], 0)
        self.assertEqual(poolpilot.fable_resets({'accounts': []}, 'gone'), (0, None, []))

    def test_fable_limit_follows_the_hub_setting(self):
        claude = row('Claude', quota={**row('x')['quota'], 'Fable': {'used': 63.0, 'reset': '2026-11-21T00:00:00Z'}})
        self.assertEqual([x['name'] for x in poolpilot.seat_record(claude)['scoped']], ['Fable'])
        self.assertEqual(poolpilot.seat_record(claude, fable=False)['scoped'], [])
        self.assertTrue(poolpilot.show_fable({}))
        self.assertTrue(poolpilot.show_fable({'display': {'show_fable': True}}))
        self.assertFalse(poolpilot.show_fable({'display': {'show_fable': False}}))
        out = poolpilot.seat_record(row('Out', quota={**claude['quota'], 'Fable': {'used': 100.0}}))
        self.assertEqual(out['state'], 'ready', 'A spent Fable limit leaves the account serving other models')

    def test_rate_limited_account_is_out_not_signed_out(self):
        # The hub before the cooldown status reported a rate-limited account this way.
        seat = poolpilot.seat_record(row('FourBoxes', available=False, status='error', quota={
            'Session': {'used': 100.0, 'reset': '2026-11-04T22:20:00+00:00'}}))
        self.assertEqual((seat['state'], seat['detail'], seat['until']),
                         ('cooldown', '', '2026-11-04T22:20:00+00:00'))
        cooling = poolpilot.seat_record(row('Next', available=False, status='Cooling down',
                                            cooldown_until='2026-11-04T22:25:00Z'))
        self.assertEqual((cooling['state'], cooling['until']), ('cooldown', '2026-11-04T22:25:00Z'))

    def test_signed_out_account_needs_relogin(self):
        seat = poolpilot.seat_record(row('Gone', available=False, status='Sign-in required', requires_sign_in=True))
        self.assertEqual((seat['state'], seat['detail']), ('blocked', 'Sign-in required'))

    def test_pool_percentage_shows_when_plans_are_unknown(self):
        seats = poolpilot.estimate_capacity([poolpilot.seat_record(row(name)) for name in ('a', 'b', 'c')])
        parsed = [poolpilot.mb.parse_seat(seat, 'claude') for seat in seats]
        self.assertEqual(poolpilot.mb.weighted_used(parsed), 20.0)

    def test_unknown_accounts_take_the_typical_known_size(self):
        seats = poolpilot.estimate_capacity([poolpilot.seat_record(row('max', weight=20, capacity_known=True)),
                                             poolpilot.seat_record(row('pro', weight=1, capacity_known=True)),
                                             poolpilot.seat_record(row('unknown'))])
        self.assertEqual([seat['weight'] for seat in seats], [20, 1, 20])

    def reset_text(self, **fields):
        seat = poolpilot.mb.parse_seat(poolpilot.seat_record(row('a', **fields)), 'claude')
        now = poolpilot.mb.parse_time('2026-11-04T21:00:00+00:00')
        return poolpilot.seat_right_text(seat, now)

    def test_row_shows_both_resets(self):
        self.assertEqual(self.reset_text(), '5h resets in 2h · week in 5d 5h')
        self.assertEqual(self.reset_text(quota={'Weekly': {'used': 20.0, 'reset': '2026-11-10T02:00:00+00:00'}}),
                         'Resets in 5d 5h')

    def test_out_account_shows_return_and_weekly_reset(self):
        self.assertEqual(self.reset_text(available=False, status='Cooling down', quota={
            'Session': {'used': 100.0, 'reset': '2026-11-04T21:41:00+00:00'},
            'Weekly': {'used': 14.0, 'reset': '2026-11-10T02:00:00+00:00'}}), 'Back in 41m · week resets in 5d 5h')
        self.assertEqual(self.reset_text(quota={
            'Session': {'used': 30.0, 'reset': '2026-11-04T22:00:00+00:00'},
            'Weekly': {'used': 100.0, 'reset': '2026-11-06T06:00:00+00:00'}}), 'Back in 1d 9h')


if __name__ == '__main__':
    unittest.main()
