from datetime import datetime, timezone
import json
from threading import Event, Lock, Thread
import unittest

from pathlib import Path
import tempfile

from dashboard import Dashboard, claude_plan
import drain
from resets import BankedResets
import speed_check


class Stop(BaseException):
    pass


class OnePass:
    def wait(self, _):
        raise Stop

    def clear(self):
        pass

    def set(self):
        self.woken = True


class FakeProxy:
    def __init__(self, files, profiles):
        self.files = files
        self.profiles = profiles
        self.profile_calls = []
        self.quota_calls = []
        self.patches = []

    def manage(self, path, method='GET', body=None, timeout=None):
        if path == '/credentials':
            return {'files': self.files}
        if path.startswith('/credentials/models?'):
            return {'models': [{'id': model} for model in getattr(self, 'models', [])]}
        if path == '/credentials/fields' and method == 'PATCH':
            self.patches.append(body)
            return {}
        if path == '/credentials/status' and method == 'PATCH':
            self.statuses = getattr(self, 'statuses', []) + [body]
            for file in self.files:
                if file['name'] == body['name']:
                    file['disabled'] = body['disabled']
            return {}
        raise AssertionError(path)

    def inventory(self, provider):
        return []

    def native_catalog(self, auth_index, account_id):
        return {}

    def claude_profile(self, auth_index):
        self.profile_calls.append(auth_index)
        profile = self.profiles[auth_index]
        if isinstance(profile, Exception):
            raise profile
        return profile

    def codex_call(self, auth_index, account_id, method, url, body=None):
        self.reset_calls = getattr(self, 'reset_calls', []) + [auth_index]
        return 200, {'credits': [{'id': 'credit-1', 'status': 'available', 'expires_at': '2026-11-20T00:00:00Z'}]}

    def quota(self, provider, auth_index, account_id):
        self.quota_calls.append(auth_index)
        quota = getattr(self, 'quotas', {}).get(auth_index, {'Session': {'used': 100.0, 'reset': '2026-11-04T22:20:00+00:00'}})
        if isinstance(quota, Exception):
            raise quota
        return quota, getattr(self, 'bodies', {}).get(auth_index, {})

    def claude_call(self, auth_index, method, url, body=None):
        raise AssertionError('Claude resets must come from the usage read, not a second request')


class Policy:
    def initialize(self):
        pass


class History:
    def observe(self, rows):
        pass


def collect_once(files, profiles=None, labels=None, quotas=None, bodies=None, config=None):
    app = Dashboard.__new__(Dashboard)
    app.proxy = FakeProxy(files, profiles or {})
    app.policy = Policy()
    app.labels = labels or {}
    app.config = {}
    app.lock = Lock()
    app.snapshot = {'accounts': [], 'models': {}, 'proxy_ok': False, 'updated_at': None}
    app.auth_history = History()
    app.inventory_changed = OnePass()
    app.ultrafast_auth_ids = None
    app.ultrafast_model_map = None
    app.speed_checks = speed_check.UltrafastChecks(tempfile.mkdtemp())
    app.ultrafast_targets = []
    app.speed_lock = Lock()
    app.quota_stale = set()
    app.passes_started = 0
    app.passes_done = 0
    app.pending_fields = {}
    app.resets = BankedResets(app.proxy, Path(tempfile.mkdtemp()))
    app.reserve_flags = drain.ReserveFlags(tempfile.mkdtemp())
    app.drain_head = set()
    app.held_out = drain.HeldOut(tempfile.mkdtemp())
    app.status_lock = Lock()
    app.paid_reads = {}
    app.billing_seen = {}
    app.weekly_seen = {}
    app.paid_serving = set()
    app.proxy.quotas = quotas or {}
    app.proxy.bodies = bodies or {}
    app.config = config or {}
    return app, run_pass(app)


def run_pass(app):
    try:
        app.collect()
    except Stop:
        pass
    return {row['label']: row for row in app.snapshot['accounts']}


def claude_file(name, index, **fields):
    return {'name': name, 'id': name, 'provider': 'claude', 'auth_index': index, 'status': 'active', **fields}


class InventoryTest(unittest.TestCase):


    def test_claude_plan_sets_account_weight(self):
        _, rows = collect_once(
            [claude_file('max.json', 'a'), claude_file('five.json', 'b'), claude_file('pro.json', 'c'),
             claude_file('down.json', 'd'), claude_file('premium.json', 'e'), claude_file('standard.json', 'f')],
            {'a': {'organization_type': 'claude_max', 'rate_limit_tier': 'default_claude_max_20x'},
             'b': {'organization_type': 'claude_max', 'rate_limit_tier': 'default_claude_max_5x'},
             'c': {'organization_type': 'claude_pro'}, 'd': ValueError('profile unavailable'),
             'e': {'organization_type': 'claude_team', 'rate_limit_tier': 'default_claude_max_5x'},
             'f': {'organization_type': 'claude_team', 'rate_limit_tier': 'default_claude_team'}},
            {'max.json': {'label': 'Max'}, 'five.json': {'label': 'Five'}, 'pro.json': {'label': 'Pro'},
             'down.json': {'label': 'Down'}, 'premium.json': {'label': 'Premium'},
             'standard.json': {'label': 'Standard'}})
        self.assertEqual({label: (row['plan'], row['weight'], row['capacity_known']) for label, row in rows.items()}, {
            'Max': ('ultra', 10, True), 'Five': ('max', 5, True), 'Pro': ('pro', 1, True),
            'Down': ('', None, False), 'Premium': ('team_premium', 6.25, True), 'Standard': ('team', 1.25, True)})


    def test_an_account_that_would_bill_is_held_out_until_it_is_the_last_one(self):
        soon, later = '2099-01-01T00:00:00+00:00', '2099-01-03T00:00:00+00:00'
        files = [claude_file('fourboxes.json', 'f'), claude_file('claude-54663085-ai@example.com.json', 'a')]
        quotas = {'f': {'Session': {'used': 10.0, 'reset': soon}, 'Weekly': {'used': 50.0, 'reset': later}},
                  'a': {'Session': {'used': 100.0, 'reset': soon}, 'Weekly': {'used': 14.0, 'reset': later}}}
        bodies = {'a': {'extra_usage': {'is_enabled': True, 'monthly_limit': 50000, 'used_credits': 2000,
                                        'decimal_places': 2}}}
        labels = {'fourboxes.json': {'label': 'FourBoxes'}, 'claude-54663085-ai@example.com.json': {'label': 'ai'}}
        app, rows = collect_once(files, labels=labels, quotas=quotas, bodies=bodies,
                                 config={'claude_paid_caps': {'ai@example.com': 100}})
        self.assertEqual(app.proxy.statuses, [{'name': 'claude-54663085-ai@example.com.json', 'disabled': True}])
        self.assertEqual((rows['ai']['enabled'], rows['ai']['available'], rows['ai']['status']), (True, False, 'Held out'))
        self.assertEqual(rows['ai']['paid'], {'enabled': True, 'used': 20.0, 'limit': 500.0, 'cap': 100.0,
                                              'billing': False})
        # FourBoxes runs out too: ai comes back as the paid last resort.
        quotas['f']['Session']['used'] = 100.0
        app.quota_stale = {rows['FourBoxes']['id'], rows['ai']['id']}
        rows = run_pass(app)
        self.assertEqual(app.proxy.statuses[-1], {'name': 'claude-54663085-ai@example.com.json', 'disabled': False})
        self.assertTrue(rows['ai']['drain']['note'].startswith('Paid last resort · $20.00 of $100'))
        self.assertEqual(rows['FourBoxes']['drain']['out_until'], soon)


    def test_a_reserve_reply_at_its_limit_wakes_the_next_pass(self):
        app, _ = collect_once([])
        app.speeds_ready = False
        app.reserve_flags.set('main.json', True)
        reply = (b"=== API RESPONSE 1 ===\nStatus: 200\nHeaders:\nAnthropic-Ratelimit-Unified-7d-Reset: 4070908800\n"
                 b"Anthropic-Ratelimit-Unified-7d-Utilization: %s\nBody:\n")
        for account, share, wakes in (('main.json', b'0.21', False), ('team.json', b'0.9', False),
                                      ('main.json', b'0.22', True)):
            app.inventory_changed = Event()
            app.on_trace({'provider': 'claude', 'account': account, 'status': 200, 'trace_id': 't'}, reply % share, 0)
            self.assertEqual(app.inventory_changed.is_set(), wakes, (account, share))
        self.assertAlmostEqual(app.weekly_seen['main.json'][0], 22.0)
        # Once it's held out, late replies don't start pass after pass.
        app.held_out.set('main.json', True)
        app.inventory_changed = Event()
        app.on_trace({'provider': 'claude', 'account': 'main.json', 'status': 200, 'trace_id': 't'}, reply % b'0.24', 0)
        self.assertFalse(app.inventory_changed.is_set())


    def test_pause_disables_the_credential_and_shows_at_once(self):
        app, rows = collect_once([claude_file('a.json', 'a')], {'a': {'organization_type': 'claude_pro'}},
                                 {'a.json': {'label': 'A'}})
        result = app.pause(rows['A']['id'], True)
        self.assertEqual(app.proxy.statuses, [{'name': 'a.json', 'disabled': True}])
        self.assertEqual((result['paused'], result['settle']), (True, 2))
        self.assertEqual({key: app.snapshot['accounts'][0][key] for key in ('paused', 'enabled', 'available')},
                         {'paused': True, 'enabled': False, 'available': False})
        # A pass that read the proxy before the pause must not show the account back in the pool.
        app.passes_started = 0
        app.proxy.files[0]['disabled'] = False
        self.assertTrue(run_pass(app)['A']['paused'])
        app.proxy.files[0]['disabled'] = True
        paused = run_pass(app)['A']
        self.assertEqual((paused['paused'], paused['enabled'], paused['available']), (True, False, False))
        self.assertEqual(app.pending_fields, {})
        app.pause(rows['A']['id'], False)
        self.assertEqual(app.proxy.statuses[-1], {'name': 'a.json', 'disabled': False})
        self.assertEqual({key: app.snapshot['accounts'][0][key] for key in ('paused', 'enabled', 'available')},
                         {'paused': False, 'enabled': True, 'available': True})
        # A Reserve move right after a Pause keeps the pause on its way to the next pass too.
        app.pause(rows['A']['id'], True)
        app.reserve(rows['A']['id'], True)
        self.assertTrue(app.pending_fields[rows['A']['id']][1]['paused'])
        with self.assertRaises(ValueError):
            app.pause(rows['A']['id'], 'yes')
        with self.assertRaises(KeyError):
            app.pause('0' * 24, True)


    def test_account_not_served_at_ultrafast_stays_listed_but_gets_no_ultrafast_requests(self):
        path = Path(tempfile.mkdtemp()) / 'policy.json'
        fd = {'name': 'fd.json', 'id': 'fd.json', 'provider': 'codex', 'auth_index': 'f', 'status': 'active',
              'id_token': {'chatgpt_plan_type': 'promax'}}
        main = {'name': 'main.json', 'id': 'main.json', 'provider': 'codex', 'auth_index': 'm', 'status': 'active',
                'priority': -100, 'id_token': {'chatgpt_plan_type': 'pro'}}
        ib = {'name': 'ib.json', 'id': 'ib.json', 'provider': 'codex', 'auth_index': 'i', 'status': 'active'}
        labels = {'fd.json': {'label': 'FD', 'ultrafast': True}, 'main.json': {'label': 'Main', 'ultrafast': True},
                  'ib.json': {'label': 'IB'}}
        app, rows = collect_once([fd, main, ib], labels=labels,
                                 config={'tier_policy_path': str(path), 'ultrafast_models': ['gpt-6.2-sol']})
        app.proxy.models = ['gpt-6.2-sol']
        rows = run_pass(app)
        # Unchecked accounts route as before, and only entitled, ready accounts are lined up for the check.
        self.assertEqual(json.loads(path.read_text())['ultrafast_auth_ids'], ['fd.json', 'main.json'])
        self.assertEqual([(target['name'], target['auth_index'], target['models']) for target in app.ultrafast_targets],
                         [('fd.json', 'f', ['gpt-6.2-sol']), ('main.json', 'm', ['gpt-6.2-sol'])])
        self.assertIsNone(rows['FD']['ultrafast_check'])
        slow = {'status': 200, 'tokens': 678, 'seconds': 13.5}
        app.speed_checks.store('fd.json', speed_check.NOT_DELIVERING, [slow, slow], 'gpt-6.2-sol')
        rows = run_pass(app)
        policy = json.loads(path.read_text())
        # The account that passes comes first even from reserve, so the single-ID key names a working one.
        self.assertEqual(policy['ultrafast_auth_ids'], ['main.json', 'fd.json'])
        self.assertEqual(policy['ultrafast_auth_id'], 'main.json')
        self.assertEqual(policy['ultrafast_models'], {'fd.json': [], 'main.json': ['gpt-6.2-sol']})
        # Entitlement is unchanged, so the speed stays in the catalog; the check result rides along.
        self.assertEqual((rows['FD']['ultrafast'], rows['FD']['ultrafast_models']), (True, ['gpt-6.2-sol']))
        self.assertEqual((rows['FD']['ultrafast_check']['verdict'], rows['FD']['ultrafast_check']['tok_s']),
                         ('not_delivering', 50.2))
        self.assertIsNone(rows['IB']['ultrafast_check'])
        # Both failing: the list stays non-empty, which is what keeps Ultrafast falling back to Fast.
        app.speed_checks.store('main.json', speed_check.NOT_DELIVERING, [slow, slow], 'gpt-6.2-sol')
        run_pass(app)
        policy = json.loads(path.read_text())
        self.assertEqual(policy['ultrafast_auth_ids'], ['fd.json', 'main.json'])
        self.assertEqual(policy['ultrafast_models'], {'fd.json': [], 'main.json': []})
        # A paused, signed-out or cooling account is never sent a check.
        fd['disabled'] = True
        main['requires_sign_in'] = True
        run_pass(app)
        self.assertEqual(app.ultrafast_targets, [])


if __name__ == '__main__':
    unittest.main()
