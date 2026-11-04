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


if __name__ == '__main__':
    unittest.main()
