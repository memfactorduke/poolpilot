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
    def test_rate_limited_account_is_cooling_not_signed_out(self):
        app, rows = collect_once(
            [claude_file('limited.json', 'a', status='error', unavailable=True, requires_sign_in=False,
                         next_retry_after='2026-11-04T22:20:00Z'),
             claude_file('expired.json', 'b', status='error', unavailable=True, requires_sign_in=True)],
            {'a': {'organization_type': 'claude_pro'}, 'b': {'organization_type': 'claude_pro'}},
            {'limited.json': {'label': 'Limited'}, 'expired.json': {'label': 'Expired'}})
        limited, expired = rows['Limited'], rows['Expired']
        self.assertEqual((limited['available'], limited['status'], limited['requires_sign_in']),
                         (False, 'Cooling down', False))
        self.assertEqual(limited['cooldown_until'], '2026-11-04T22:20:00Z')
        self.assertEqual(limited['quota']['Session']['used'], 100.0)
        self.assertEqual((expired['status'], expired['cooldown_until']), ('Sign-in required', None))
        # A signed-out account is not probed: the proxy cannot use its token.
        self.assertEqual(app.proxy.quota_calls, ['a'])
        self.assertEqual(app.proxy.profile_calls, ['a'])

    def test_refused_claude_refresh_needs_sign_in_once_its_token_runs_out(self):
        # The proxy keeps retrying a Claude refresh the provider refused, so it never sets requires_sign_in.
        refused = {'code': 'invalid_grant', 'http_status': 400,
                   'message': 'token refresh failed with status 400: {"error": "invalid_grant", '
                              '"error_description": "Refresh token expired"}'}
        app, rows = collect_once(
            [claude_file('dead.json', 'a', status='error', unavailable=True, requires_sign_in=False,
                         refresh_error=refused, access_token_expires_at='2026-01-01T00:00:00Z'),
             claude_file('fresh.json', 'b', status='error', unavailable=True, requires_sign_in=False,
                         refresh_error=refused, access_token_expires_at='2999-01-01T00:00:00Z')],
            {'a': {'organization_type': 'claude_team'}, 'b': {'organization_type': 'claude_team'}},
            {'dead.json': {'label': 'Dead'}, 'fresh.json': {'label': 'Fresh'}})
        dead, fresh = rows['Dead'], rows['Fresh']
        self.assertEqual((dead['status'], dead['requires_sign_in'], dead['available']),
                         ('Sign-in required', True, False))
        self.assertEqual(dead['refresh_error'], refused)
        # A token that still works keeps serving while the proxy retries the refresh.
        self.assertEqual((fresh['status'], fresh['requires_sign_in']), ('Cooling down', False))
        self.assertEqual(app.proxy.quota_calls, ['b'])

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

    def test_an_account_the_hub_holds_out_keeps_its_plan(self):
        files = [claude_file('main.json', 'm', disabled=True)]
        app, rows = collect_once(files, {'m': {'organization_type': 'claude_max',
                                               'rate_limit_tier': 'default_claude_max_20x'}},
                                 {'main.json': {'label': 'Main'}})
        # Paused by the operator: not probed.
        self.assertEqual(app.proxy.profile_calls, [])
        # Switched off by the hub (the reserve floor, or paid extra usage): still probed, so its weight stays.
        app.held_out.set('main.json', True)
        rows = run_pass(app)
        self.assertEqual(app.proxy.profile_calls, ['m'])
        self.assertEqual((rows['Main']['plan'], rows['Main']['weight']), ('ultra', 10))

    def test_codex_plan_sets_account_weight(self):
        # After OpenAI's 2026-10-29 change: Pro $100 10x, Pro $200 20x, Pro $500 50x Plus.
        plans = {'plus': 'plus', 'pro100': 'prolite', 'pro200': 'pro', 'pro500': 'promax',
                 'premium': 'self_serve_business_prolite'}
        _, rows = collect_once([{'name': name, 'id': name, 'provider': 'codex', 'status': 'active',
                                 'id_token': {'plan_type': plan}} for name, plan in plans.items()],
                               labels={name: {'label': name} for name in plans})
        self.assertEqual({label: row['weight'] for label, row in rows.items()},
                         {'plus': 1, 'pro100': 10, 'pro200': 20, 'pro500': 50, 'premium': 10})

    def test_codex_plan_follows_the_usage_reply_over_a_stale_pin(self):
        # Pinned as Pro $500 by hand, then moved to Pro $100 upstream: the usage reply says so.
        files = [{'name': 'fd.json', 'id': 'fd.json', 'provider': 'codex', 'auth_index': 'f', 'status': 'active',
                  'id_token': {'plan_type': 'promax'}}]
        app, rows = collect_once(files, labels={'fd.json': {'label': 'FD', 'plan': 'promax'}},
                                 bodies={'f': {'plan_type': 'prolite'}})
        self.assertEqual((rows['FD']['plan'], rows['FD']['weight'], rows['FD']['capacity_known']), ('prolite', 10, True))

    def test_a_failed_usage_read_keeps_the_last_codex_plan(self):
        files = [{'name': 'fd.json', 'id': 'fd.json', 'provider': 'codex', 'auth_index': 'f', 'status': 'active',
                  'id_token': {'plan_type': 'promax'}}]
        app, _ = collect_once(files, labels={'fd.json': {'label': 'FD'}})
        passes = []

        class SecondPassFails(OnePass):
            def wait(self, _):
                passes.append({row['label']: (row['plan'], row['weight']) for row in app.snapshot['accounts']})
                if len(passes) == 2:
                    raise Stop
                app.proxy.quotas = {'f': OSError('down')}
                app.quota_stale = {row['id'] for row in app.snapshot['accounts']}

        app.proxy.bodies = {'f': {'plan_type': 'prolite'}}
        app.inventory_changed = SecondPassFails()
        run_pass(app)
        self.assertEqual(passes, [{'FD': ('prolite', 10)}, {'FD': ('prolite', 10)}])

    def test_an_unknown_codex_plan_falls_back_to_the_token_then_the_pin(self):
        files = [{'name': 'a.json', 'id': 'a.json', 'provider': 'codex', 'auth_index': 'a', 'status': 'active',
                  'id_token': {'plan_type': 'pro'}},
                 {'name': 'b.json', 'id': 'b.json', 'provider': 'codex', 'auth_index': 'b', 'status': 'active'}]
        app, _ = collect_once(files, labels={'a.json': {'label': 'A'}, 'b.json': {'label': 'B', 'plan': 'plus'}},
                              bodies={'a': {'plan_type': 'pro_ultra'}, 'b': {'plan_type': 'pro_ultra'}})
        rows = run_pass(app)
        self.assertEqual((rows['A']['plan'], rows['A']['weight']), ('pro', 20))
        self.assertEqual((rows['B']['plan'], rows['B']['weight']), ('plus', 1))

    def test_operator_weight_wins_but_a_pinned_plan_yields_to_the_provider(self):
        _, rows = collect_once([claude_file('max.json', 'a'), claude_file('pin.json', 'b')],
                               {'a': {'organization_type': 'claude_max', 'rate_limit_tier': 'default_claude_max_20x'},
                                'b': {'organization_type': 'claude_max', 'rate_limit_tier': 'default_claude_max_20x'}},
                               {'max.json': {'label': 'Max', 'plan': 'team', 'weight': 3},
                                'pin.json': {'label': 'Pin', 'plan': 'team'}})
        self.assertEqual((rows['Max']['plan'], rows['Max']['weight']), ('ultra', 3))
        self.assertEqual((rows['Pin']['plan'], rows['Pin']['weight']), ('ultra', 10))

    def test_a_pinned_plan_stands_in_when_the_provider_says_nothing(self):
        _, rows = collect_once([claude_file('quiet.json', 'q')], {'q': {}},
                               {'quiet.json': {'label': 'Quiet', 'plan': 'team_premium'}})
        self.assertEqual((rows['Quiet']['plan'], rows['Quiet']['weight']), ('team_premium', 6.25))

    def test_codex_rows_carry_banked_resets(self):
        app, rows = collect_once([{'name': 'a.json', 'id': 'a.json', 'provider': 'codex', 'auth_index': 'x',
                                   'status': 'active'}, claude_file('c.json', 'c')],
                                 {'c': {'organization_type': 'claude_pro'}},
                                 {'a.json': {'label': 'A'}, 'c.json': {'label': 'C'}})
        self.assertEqual(rows['A']['resets'], {'available': 1, 'next_expiry': '2026-11-20T00:00:00Z'})
        self.assertIsNone(rows['C']['resets'])
        self.assertEqual(app.proxy.reset_calls, ['x'])

    def test_claude_resets_come_from_the_usage_read(self):
        grant = {'id': 'grant_1', 'clears': ['five_hour', 'seven_day'], 'resets_left': 2, 'ends_at': '2026-12-10T22:00:00Z'}
        app, rows = collect_once([claude_file('team.json', 'a')], {'a': {'organization_type': 'claude_team'}},
                                 {'team.json': {'label': 'Team'}})
        self.assertIsNone(rows['Team']['resets'])  # a reply without reset status leaves the count unknown
        app.proxy.bodies = {'a': {'cedar_ember': {'eligible': True, 'grants': [grant], 'next_grant_id': 'grant_1'}}}
        rows = run_pass(app)
        self.assertEqual(rows['Team']['resets'], {'available': 2, 'next_expiry': '2026-12-10T22:00:00Z'})
        self.assertEqual(rows['Team']['fable_resets'], {'available': 0, 'next_expiry': None, 'clears_session': False})
        self.assertEqual(app.proxy.quota_calls, ['a', 'a'])

    def test_use_reset_passes_the_chosen_kind_through(self):
        app, rows = collect_once([claude_file('team.json', 'a')], {'a': {'organization_type': 'claude_team'}},
                                 {'team.json': {'label': 'Team'}})
        spent = []
        app.resets.redeem = lambda *args: spent.append(args) or {'reset': True}
        app.recollect = lambda: 0
        app.proxy.manage = lambda path, *rest, **kw: {'files': [claude_file('team.json', 'a')]}
        identifier = rows['Team']['id']
        app.use_reset(identifier, 'fable')
        app.use_reset(identifier)
        app.use_reset(identifier, 'standard')
        self.assertEqual([args[-1] for args in spent], [True, False, False])
        with self.assertRaises(ValueError):
            app.use_reset(identifier, 'bogus')
        self.assertEqual(len(spent), 3)

    def test_claude_fable_resets_ride_the_same_read_and_stay_apart(self):
        fable = {'id': 'launch-2610-fable', 'clears': ['five_hour', 'seven_day_overage_included'], 'resets_left': 1,
                 'ends_at': '2027-03-09T07:59:00+00:00', 'gives_back_weekly': True, 'usable_now': True}
        app, rows = collect_once([claude_file('team.json', 'a')], {'a': {'organization_type': 'claude_team'}},
                                 {'team.json': {'label': 'Team'}})
        self.assertIsNone(rows['Team']['fable_resets'])
        app.proxy.bodies = {'a': {'cedar_ember': {'eligible': True, 'next_grant_id': 'launch-2610-fable',
                                                  'grants': [fable, {**fable, 'id': 'launch-2610-fable-6mo'}]}}}
        rows = run_pass(app)
        self.assertEqual(rows['Team']['resets'], {'available': 0, 'next_expiry': None})
        self.assertEqual(rows['Team']['fable_resets'], {'available': 2, 'next_expiry': '2027-03-09T07:59:00+00:00',
                                                        'clears_session': True})
        self.assertEqual(app.proxy.quota_calls, ['a', 'a'])

    def test_a_refused_usage_read_is_logged_and_keeps_the_account_listed(self):
        import io
        from contextlib import redirect_stderr
        from dashboard import UsageReadError
        log = io.StringIO()
        with redirect_stderr(log):
            _, rows = collect_once([claude_file('busy.json', 'a')], {'a': {'organization_type': 'claude_team'}},
                                   {'busy.json': {'label': 'Busy'}},
                                   {'a': UsageReadError('HTTP 429 (rate_limit_error) retry-after 0')})
        self.assertEqual(rows['Busy']['quota'], {})
        self.assertIn('Usage read failed: claude a HTTP 429 (rate_limit_error) retry-after 0; retry in 60s', log.getvalue())

    def test_pass_counters_advance_once_the_pass_is_done(self):
        app, _ = collect_once([claude_file('a.json', 'a')], {'a': {'organization_type': 'claude_pro'}})
        self.assertEqual((app.passes_started, app.passes_done), (1, 1))
        # A pass that fails still finishes, so the web UI never waits on it forever.
        app.proxy.files = None
        run_pass(app)
        self.assertEqual((app.passes_started, app.passes_done, app.snapshot['proxy_ok']), (2, 2, False))

    def test_reserve_shows_at_once_and_a_stale_pass_does_not_undo_it(self):
        app, rows = collect_once([claude_file('a.json', 'a')], {'a': {'organization_type': 'claude_pro'}},
                                 {'a.json': {'label': 'A'}})
        self.assertEqual(app.proxy.patches, [{'name': 'a.json', 'priority': 100}])  # first in the drain queue
        app.proxy.files[0]['priority'] = 100
        app.proxy.patches.clear()
        result = app.reserve(rows['A']['id'], True)
        self.assertEqual(app.proxy.patches, [])  # the pass it wakes moves the priority
        self.assertEqual((result['reserve'], result['settle']), (True, 2))
        self.assertTrue(app.snapshot['accounts'][0]['reserve'])
        self.assertTrue(app.inventory_changed.woken)
        # Pretend the next pass began before the move, so it read the old priority.
        app.passes_started = 0
        self.assertTrue(run_pass(app)['A']['reserve'])
        # The pass the move asked for reads the proxy as it is and drops the hold.
        self.assertTrue(run_pass(app)['A']['reserve'])
        self.assertEqual(app.pending_fields, {})
        self.assertEqual(app.proxy.patches[-1], {'name': 'a.json', 'priority': -100})
        # The choice is kept apart from the priority, which the Claude drain order rewrites.
        app.proxy.files[0]['priority'] = 0
        self.assertTrue(run_pass(app)['A']['reserve'])
        app.reserve(rows['A']['id'], False)
        self.assertFalse(run_pass(app)['A']['reserve'])

    def test_codex_reserve_still_moves_the_priority(self):
        app, rows = collect_once([{'name': 'c.json', 'id': 'c.json', 'provider': 'codex', 'status': 'active'}],
                                 labels={'c.json': {'label': 'C'}})
        app.reserve(rows['C']['id'], True)
        self.assertEqual(app.proxy.patches, [{'name': 'c.json', 'priority': -100}])

    def test_existing_reserve_priority_becomes_the_saved_choice(self):
        files = [claude_file('main.json', 'm', priority=-100), claude_file('team.json', 't')]
        _, rows = collect_once(files, labels={'main.json': {'label': 'Main'}, 'team.json': {'label': 'Team'}})
        self.assertEqual((rows['Main']['reserve'], rows['Team']['reserve']), (True, False))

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

    def test_a_billed_reply_wakes_the_next_pass(self):
        app, _ = collect_once([])
        trace = (b"=== API RESPONSE 1 ===\nStatus: 200\nHeaders:\nAnthropic-Ratelimit-Unified-Overage-In-Use: true\n"
                 b"Anthropic-Ratelimit-Unified-Overage-Utilization: 0.5\nBody:\n")
        app.speeds_ready = False
        app.inventory_changed = Event()
        app.on_trace({'provider': 'claude', 'account': 'ai.json', 'status': 200, 'trace_id': 't'}, trace, 0)
        self.assertTrue(app.inventory_changed.is_set())
        self.assertEqual(app.billing_seen['ai.json'][1], 0.5)

    def test_a_reserve_past_a_quarter_of_its_week_is_held_out(self):
        soon, later = '2099-01-01T00:00:00+00:00', '2099-01-03T00:00:00+00:00'
        files = [claude_file('team.json', 't'), claude_file('main.json', 'm', priority=-100)]
        quotas = {'t': {'Session': {'used': 10.0, 'reset': soon}, 'Weekly': {'used': 50.0, 'reset': soon}},
                  'm': {'Weekly': {'used': 20.0, 'reset': later}}}
        app, rows = collect_once(files, labels={'team.json': {'label': 'Team'}, 'main.json': {'label': 'Main'}},
                                 quotas=quotas)
        self.assertEqual(getattr(app.proxy, 'statuses', []), [])
        self.assertTrue(rows['Main']['available'])
        # A reply says Main has reached 22% before its next usage read does: the pass that follows holds it out.
        app.weekly_seen['main.json'] = (22.0, datetime(2099, 1, 3, tzinfo=timezone.utc))
        rows = run_pass(app)
        self.assertEqual(app.proxy.statuses, [{'name': 'main.json', 'disabled': True}])
        self.assertEqual((rows['Main']['status'], rows['Main']['available']), ('Held out', False))
        self.assertTrue(rows['Main']['drain']['note'].startswith('Held out · reserve keeps 75% of its week'))
        self.assertEqual(rows['Main']['drain']['out_until'], later)
        self.assertNotIn(rows['Main']['id'], app.drain_head)
        # A reading from a week that has since reset no longer counts.
        app.weekly_seen['main.json'] = (23.0, datetime(2000, 1, 1, tzinfo=timezone.utc))
        rows = run_pass(app)
        self.assertEqual(app.proxy.statuses[-1], {'name': 'main.json', 'disabled': False})
        self.assertFalse(rows['Main']['drain']['note'].startswith('Held out'))
        self.assertNotIn('main.json', app.held_out)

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

    def test_claude_drain_order_becomes_priorities(self):
        soon, later = '2099-01-01T00:00:00+00:00', '2099-01-03T00:00:00+00:00'
        files = [claude_file('late.json', 'l'), claude_file('soon.json', 's'), claude_file('main.json', 'm', priority=-100)]
        quotas = {'l': {'Session': {'used': 10.0, 'reset': soon}, 'Weekly': {'used': 50.0, 'reset': later}},
                  's': {'Session': {'used': 10.0, 'reset': soon}, 'Weekly': {'used': 50.0, 'reset': soon}},
                  'm': {'Weekly': {'used': 5.0, 'reset': later}}}
        app, rows = collect_once(files, labels={'late.json': {'label': 'Late'}, 'soon.json': {'label': 'Soon'},
                                                'main.json': {'label': 'Main'}}, quotas=quotas)
        self.assertEqual(app.proxy.patches, [{'name': 'late.json', 'priority': 99}, {'name': 'soon.json', 'priority': 100}])
        self.assertEqual((rows['Soon']['drain']['position'], rows['Late']['drain']['position']), (1, 2))
        self.assertEqual(rows['Main']['priority'], -100)
        # The head of the queue and a reserve that can still take work have their usage read often.
        self.assertEqual(app.drain_head, {rows['Soon']['id'], rows['Main']['id']})
        # An unchanged order writes nothing.
        for file in files[:2]:
            file['priority'] = 100 if file['name'] == 'soon.json' else 99
        app.proxy.patches.clear()
        run_pass(app)
        self.assertEqual(app.proxy.patches, [])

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

    def test_pausing_a_held_out_account_keeps_the_drain_from_switching_it_back_on(self):
        soon, later = '2099-01-01T00:00:00+00:00', '2099-01-03T00:00:00+00:00'
        files = [claude_file('fourboxes.json', 'f'), claude_file('claude-54663085-ai@example.com.json', 'a')]
        quotas = {'f': {'Session': {'used': 10.0, 'reset': soon}, 'Weekly': {'used': 50.0, 'reset': later}},
                  'a': {'Session': {'used': 100.0, 'reset': soon}, 'Weekly': {'used': 14.0, 'reset': later}}}
        bodies = {'a': {'extra_usage': {'is_enabled': True, 'monthly_limit': 50000, 'used_credits': 2000,
                                        'decimal_places': 2}}}
        labels = {'fourboxes.json': {'label': 'FourBoxes'}, 'claude-54663085-ai@example.com.json': {'label': 'ai'}}
        app, rows = collect_once(files, labels=labels, quotas=quotas, bodies=bodies,
                                 config={'claude_paid_caps': {'ai@example.com': 100}})
        self.assertEqual(rows['ai']['status'], 'Held out')
        app.pause(rows['ai']['id'], True)
        self.assertNotIn('claude-54663085-ai@example.com.json', app.held_out)
        # FourBoxes runs out, which would bring ai back as the paid last resort, but it stays paused.
        quotas['f']['Session']['used'] = 100.0
        app.quota_stale = {rows['FourBoxes']['id'], rows['ai']['id']}
        rows = run_pass(app)
        self.assertEqual(app.proxy.statuses[-1], {'name': 'claude-54663085-ai@example.com.json', 'disabled': True})
        self.assertEqual((rows['ai']['paused'], rows['ai']['available']), (True, False))

    def test_a_pause_that_lands_mid_drain_is_not_undone(self):
        soon, later = '2099-01-01T00:00:00+00:00', '2099-01-03T00:00:00+00:00'
        name = 'claude-54663085-ai@example.com.json'
        files = [claude_file('fourboxes.json', 'f'), claude_file(name, 'a')]
        quotas = {'f': {'Session': {'used': 10.0, 'reset': soon}, 'Weekly': {'used': 50.0, 'reset': later}},
                  'a': {'Session': {'used': 100.0, 'reset': soon}, 'Weekly': {'used': 14.0, 'reset': later}}}
        bodies = {'a': {'extra_usage': {'is_enabled': True, 'monthly_limit': 50000, 'used_credits': 2000,
                                        'decimal_places': 2}}}
        app, rows = collect_once(files, labels={'fourboxes.json': {'label': 'FourBoxes'}, name: {'label': 'ai'}},
                                 quotas=quotas, bodies=bodies, config={'claude_paid_caps': {'ai@example.com': 100}})
        self.assertIn(name, app.held_out)
        # FourBoxes runs out, so this pass brings ai back. The operator pauses ai just as the drain switches it on.
        quotas['f']['Session']['used'] = 100.0
        app.quota_stale = {rows['FourBoxes']['id'], rows['ai']['id']}
        manage = app.proxy.manage
        pausing = []

        def racing(path, method='GET', body=None, timeout=None):
            if path == '/credentials/status' and body == {'name': name, 'disabled': False} and not pausing:
                pausing.append(Thread(target=app.pause, args=(rows['ai']['id'], True)))
                pausing[0].start()
                pausing[0].join(0.3)
            return manage(path, method, body, timeout)
        app.proxy.manage = racing
        run_pass(app)
        pausing[0].join(5)
        self.assertEqual(app.proxy.statuses[-1], {'name': name, 'disabled': True})
        self.assertNotIn(name, app.held_out)

    def test_paused_account_keeps_its_quota_and_its_ultrafast_listing(self):
        path = Path(tempfile.mkdtemp()) / 'policy.json'
        files = [{'name': 'fd.json', 'id': 'fd.json', 'provider': 'codex', 'auth_index': 'f', 'status': 'disabled',
                  'disabled': True, 'unavailable': True, 'id_token': {'chatgpt_plan_type': 'promax'}},
                 {'name': 'ib.json', 'id': 'ib.json', 'provider': 'codex', 'auth_index': 'i', 'status': 'active'}]
        app, _ = collect_once(files, labels={'fd.json': {'label': 'FD', 'ultrafast': True}, 'ib.json': {'label': 'IB'}},
                              config={'tier_policy_path': str(path), 'ultrafast_models': ['gpt-6.2-sol']})
        app.proxy.models = ['gpt-6.2-sol']
        app.proxy.quota_calls.clear()
        app.quota_stale = {app.snapshot['accounts'][0]['id'], app.snapshot['accounts'][1]['id']}
        rows = run_pass(app)
        self.assertEqual((rows['FD']['paused'], rows['FD']['status']), (True, 'disabled'))
        # Quota stays current while paused, so the account shows when it will be useful again.
        self.assertEqual(sorted(app.proxy.quota_calls), ['f', 'i'])
        self.assertEqual(rows['FD']['quota']['Session']['used'], 100.0)
        # The scheduler skips a disabled credential; keeping it listed makes Ultrafast fall back to Fast
        # rather than being rejected outright.
        self.assertEqual(json.loads(path.read_text())['ultrafast_auth_ids'], ['fd.json'])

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

    def test_claude_plan_names(self):
        # An unknown Max tier stays unsized rather than guessing between Max and Ultra.
        self.assertEqual(claude_plan({'organization_type': 'claude_max', 'rate_limit_tier': 'other'}), '')
        self.assertEqual(claude_plan({'organization_type': 'claude_team'}), 'team')
        # A Team Premium seat carries the Max tier, as Claude Code reads it.
        self.assertEqual(claude_plan({'organization_type': 'claude_team', 'rate_limit_tier': 'default_claude_max_5x'}),
                         'team_premium')
        self.assertEqual(claude_plan({}), '')


if __name__ == '__main__':
    unittest.main()
