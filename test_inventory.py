from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
from threading import Event
import time
from types import SimpleNamespace
import unittest

from dashboard import Dashboard, ultrafast_entitlement
import speed_check


class Stop(BaseException): pass
def stop(_): raise Stop


class FakeProxy:
    def __init__(self, files, profiles, quotas, bodies, models):
        self.files, self.profiles, self.quotas, self.bodies, self.models, self.statuses = files, profiles, quotas, bodies, models, []
        self.patches = []
    def manage(self, path, method='GET', body=None, timeout=None):
        if path == '/credentials': return {'files': self.files}
        if path == '/routing/cooldown/reset' and method == 'POST':
            self.patches.append(body)
            target = next(f for f in self.files if f['auth_index'] == body['auth_index'])
            target.update(unavailable=False, quota_blocked=False, status='active', cooldowns=[])
            return {}
        if path.startswith('/credentials/models?'): return {'models': [{'id': m} for m in self.models]}
        if path == '/credentials/fields': self.patches.append(body)
        if path == '/credentials/status':
            self.statuses.append(body)
            for f in self.files:
                if f['name'] == body['name']: f['disabled'] = body['disabled']
        return {}
    def inventory(self, _): return []
    def native_catalog(self, *_): return {}
    def claude_profile(self, idx): return self.profiles[idx]
    def codex_call(self, *_, **__): return 200, {'credits': [{'id': 'c1', 'status': 'available', 'expires_at': '2026-11-20T00:00:00Z'}]}
    def quota(self, _, idx, __): return self.quotas.get(idx, {'Session': {'used': 100.0, 'reset': '2026-11-04T22:20:00+00:00'}}), self.bodies.get(idx, {})


def collect_once(files, profiles=None, labels=None, quotas=None, bodies=None, config=None, models=(), state=None):
    tmp = Path(state or tempfile.mkdtemp())
    key = tmp / 'k'
    key.write_text('k')
    app = Dashboard({'proxy': {'client_key_file': key, 'management_key_file': key},
                     'clickhouse': {'url': 'http://x', 'user': 'u', 'password_file': key}, 'accounts': labels or {},
                     'state_dir': tmp, 'logs_dir': tmp, 'tier_policy_path': str(tmp / 'policy.json'), **(config or {})})
    app.proxy = app.resets.proxy = FakeProxy(files, profiles or {}, quotas or {}, bodies or {}, models)
    app.policy.initialize = lambda: None
    app.inventory_changed = SimpleNamespace(clear=lambda: None, set=lambda: None, wait=stop)
    return app, run_pass(app)


def run_pass(app):
    try: app.collect()
    except Stop: pass
    return {r['label']: r for r in app.snapshot['accounts']}


acct = lambda name, idx, provider='claude', **f: {'name': name, 'id': name, 'provider': provider, 'auth_index': idx, 'status': 'active', **f}


class InventoryTest(unittest.TestCase):
    def test_only_a_fresh_codex_refill_releases_the_old_quota_hold(self):
        hold = {'scope': 'credential', 'reason': 'credential_quota'}
        ready = {'account_id': 'workspace', 'rate_limit': {'allowed': True, 'limit_reached': False}}
        week = {'Weekly': {'used': 0, 'reset': 4071504000}}
        for case, fields, usage, quota in [
            ('weekly', {}, ready, week),
            ('team', {}, ready, {**week, 'Session': {'used': 0, 'reset': 4070908900}}),
            ('paused', {'disabled': True}, ready, week),
            ('signed out', {'requires_sign_in': True}, ready, week),
            ('backoff', {'cooldowns': [{'scope': 'credential', 'reason': 'transient_error'}]}, ready, week),
            ('mixed', {'cooldowns': [hold, {'scope': 'model', 'reason': 'forbidden'}]}, ready, week),
            ('wrong workspace', {}, {**ready, 'account_id': 'other'}, week),
            ('still limited', {}, {'account_id': 'workspace', 'rate_limit': {'allowed': False, 'limit_reached': True}}, week),
            ('missing flags', {}, {}, week),
            ('same window', {}, ready, {'Weekly': {'used': 0, 'reset': 4070908801}}),
            ('session spent', {}, ready, {**week, 'Session': {'used': 100}}),
            ('no weekly evidence', {'quota': {}}, ready, week),
            ('short hold', {'next_retry_after': '2098-12-31T19:00:00Z'}, ready, week),
            ('short fraction', {'next_retry_after': '2099-01-01T00:00:00.12345Z'}, ready, week),   # as Go writes it
        ]:
            with self.subTest(case=case):
                prefix = 'X-Codex-Secondary-' if 'Session' in quota else 'X-Codex-Primary-'
                file = acct('c.json', 'idx', 'codex', id_token={'chatgpt_account_id': 'workspace'},
                            unavailable=True, quota_blocked=True, next_retry_after='2099-01-01T00:00:00Z',
                            quota={'signals': {prefix + 'Window-Minutes': '10080', prefix + 'Reset-At': '4070908801'}},
                            cooldowns=[hold, {'scope': 'model', 'reason': 'quota'}])
                file.update(fields)
                app, _ = collect_once([file], labels={'c.json': {'label': 'C'}},
                                      quotas={'idx': quota}, bodies={'idx': usage})
                row = run_pass(app)['C']
                recovered = case in ('weekly', 'team', 'short fraction')
                self.assertEqual(app.proxy.patches, [{'auth_index': 'idx'}] if recovered else [])
                self.assertEqual(row['available'], recovered)
                if recovered:
                    self.assertEqual((row['status'], row['cooldown_until']), ('active', None))

    def test_claude_plan_sets_account_weight(self):
        cases = [
            ('Max', 'a', ('claude_max', 'default_claude_max_20x'), ('ultra', 10, True)),
            ('Five', 'b', ('claude_max', 'default_claude_max_5x'), ('max', 5, True)),
            ('Pro', 'c', ('claude_pro', None), ('pro', 1, True)),
            ('Down', 'd', None, ('', None, False)),
            ('Premium', 'e', ('claude_team', 'default_claude_max_5x'), ('team_premium', 6.25, True)),
            ('Standard', 'f', ('claude_team', 'default_claude_team'), ('team', 1.25, True)),
        ]
        profiles = {i: {'organization_type': p[0], **({'rate_limit_tier': p[1]} if p[1] else {})} for _, i, p, _ in cases if p}
        _, rows = collect_once([acct(f'{n}.json', i) for n, i, _, _ in cases], profiles, {f'{n}.json': {'label': n} for n, _, _, _ in cases})
        self.assertEqual({n: (r['plan'], r['weight'], r['capacity_known']) for n, r in rows.items()}, {n: e for n, _, _, e in cases})

    def test_an_account_that_would_bill_is_held_out_until_it_is_the_last_one(self):
        soon, later, ai = '2099-01-01T00:00:00+00:00', '2099-01-03T00:00:00+00:00', 'claude-54663085-ai@example.com.json'
        quotas = {'f': {'Session': {'used': 10.0, 'reset': soon}, 'Weekly': {'used': 50.0, 'reset': later}},
                  'a': {'Session': {'used': 100.0, 'reset': soon}, 'Weekly': {'used': 14.0, 'reset': later}}}
        bodies = {'a': {'extra_usage': {'is_enabled': True, 'monthly_limit': 50000, 'used_credits': 2000, 'decimal_places': 2}}}
        app, rows = collect_once([acct('fb.json', 'f'), acct(ai, 'a')], labels={'fb.json': {'label': 'FB'}, ai: {'label': 'ai'}},
                                 quotas=quotas, bodies=bodies, config={'claude_paid_caps': {'ai@example.com': 100}})
        self.assertEqual((app.proxy.statuses, rows['ai']['enabled'], rows['ai']['available'], rows['ai']['status'], rows['ai']['paid']),
                         ([{'name': ai, 'disabled': True}], True, False, 'Held out',
                          {'enabled': True, 'used': 20.0, 'limit': 500.0, 'cap': 100.0, 'billing': False}))
        quotas['f']['Session']['used'] = 100.0
        app.quota_stale = {rows['FB']['id'], rows['ai']['id']}
        rows = run_pass(app)
        self.assertEqual((app.proxy.statuses[-1], rows['FB']['drain']['out_until']), ({'name': ai, 'disabled': False}, soon))
        self.assertTrue(rows['ai']['drain']['note'].startswith('Paid last resort · $20.00 of $100'))

    def test_a_reserve_reply_at_its_limit_wakes_the_next_pass(self):
        app, _ = collect_once([])
        app.reserve_flags.set('main.json', True)
        hdr = (b"=== API RESPONSE 1 ===\nStatus: 200\nHeaders:\nAnthropic-Ratelimit-Unified-7d-Reset: 4070908800\n"
               b"Anthropic-Ratelimit-Unified-7d-Utilization: %s\nBody:\n")
        def send(name, share):
            app.inventory_changed = Event()
            app.on_trace({'provider': 'claude', 'account': name, 'status': 200, 'trace_id': 't'}, hdr % share, 0)
            return app.inventory_changed.is_set()
        self.assertEqual([send(a, s) for a, s in (('main.json', b'0.21'), ('team.json', b'0.9'), ('main.json', b'0.22'))], [False, False, True])
        self.assertAlmostEqual(app.weekly_seen['main.json'][0], 22.0)
        app.held_out.set('main.json', True)
        self.assertFalse(send('main.json', b'0.24'))

    def test_pause_disables_the_credential_and_shows_at_once(self):
        flags = lambda r: (r['paused'], r['enabled'], r['available'])
        app, rows = collect_once([acct('a.json', 'a')], labels={'a.json': {'label': 'A'}})
        aid = rows['A']['id']
        res = app.pause(aid, True)
        app.reserve(aid, True)
        self.assertEqual((app.proxy.statuses, res['paused'], res['settle'], flags(app.snapshot['accounts'][0]), app.pending_fields[aid][1]['paused']),
                         ([{'name': 'a.json', 'disabled': True}], True, 2, (True, False, False), True))
        app.passes_started, app.proxy.files[0]['disabled'] = 0, False
        self.assertTrue(run_pass(app)['A']['paused'])
        app.proxy.files[0]['disabled'] = True
        self.assertEqual((flags(run_pass(app)['A']), app.pending_fields), ((True, False, False), {}))
        app.pause(aid, False)
        self.assertEqual((app.proxy.statuses[-1], flags(app.snapshot['accounts'][0])), ({'name': 'a.json', 'disabled': False}, (False, True, True)))
        self.assertRaises(ValueError, app.pause, aid, 'yes')
        self.assertRaises(KeyError, app.pause, '0' * 24, True)

    def test_account_answered_by_a_stand_in_is_reported_until_it_serves_the_model_again(self):
        fd = acct('fd.json', 'f', 'codex', stand_in={'since': '2026-12-24T01:00:00Z', 'last_seen': '2026-12-24T04:00:00Z'})
        main = acct('main.json', 'm', 'codex')
        app, _ = collect_once([fd, main], labels={'fd.json': {'label': 'FD'}, 'main.json': {'label': 'Main'}})
        told = lambda: [i['message'] for i in app.open_issues(app.snapshot) if i['kind'] == 'stand_in']
        self.assertIn('sends them to Main', told()[0])
        main['disabled'] = True
        run_pass(app)
        self.assertIn('weaker answers are being used', told()[0])
        del fd['stand_in']
        run_pass(app)
        self.assertEqual(told(), [])

    def test_account_not_served_at_ultrafast_stays_listed_but_gets_no_ultrafast_requests(self):
        fd, main, ib = (acct('fd.json', 'f', 'codex', id_token={'chatgpt_plan_type': 'promax'}),
                        acct('main.json', 'm', 'codex', priority=-100, id_token={'chatgpt_plan_type': 'pro'}), acct('ib.json', 'i', 'codex'))
        app, rows = collect_once([fd, main, ib], models=['gpt-6.2-sol'], config={'ultrafast_models': ['gpt-6.2-sol']},
                                 labels={'fd.json': {'label': 'FD', 'ultrafast': True}, 'main.json': {'label': 'Main', 'ultrafast': True}, 'ib.json': {'label': 'IB'}})
        read = lambda: json.loads(app.policy_path().read_text())
        store = lambda n: app.speed_checks.store(n, speed_check.NOT_DELIVERING, [{'status': 200, 'tokens': 678, 'seconds': 13.5}] * 2, 'gpt-6.2-sol')
        self.assertEqual((read()['ultrafast_auth_ids'], [(t['name'], t['auth_index'], t['models']) for t in app.ultrafast_targets], rows['FD']['ultrafast_check']),
                         (['fd.json', 'main.json'], [('fd.json', 'f', ['gpt-6.2-sol']), ('main.json', 'm', ['gpt-6.2-sol'])], None))
        store('fd.json')
        rows, p = run_pass(app), read()
        self.assertEqual((p['ultrafast_auth_ids'], p['ultrafast_auth_id'], p['ultrafast_models'], rows['FD']['ultrafast'],
                          rows['FD']['ultrafast_models'], rows['FD']['ultrafast_check']['verdict'], rows['FD']['ultrafast_check']['tok_s'], rows['IB']['ultrafast_check']),
                         (['main.json', 'fd.json'], 'main.json', {'fd.json': [], 'main.json': ['gpt-6.2-sol']}, True, ['gpt-6.2-sol'], 'not_delivering', 50.2, None))
        store('main.json')
        run_pass(app)
        self.assertEqual((read()['ultrafast_auth_ids'], read()['ultrafast_models']), (['fd.json', 'main.json'], {'fd.json': [], 'main.json': []}))
        fd['disabled'], main['requires_sign_in'] = True, True
        run_pass(app)
        self.assertEqual(app.ultrafast_targets, [])

    def test_claude_drain_order_becomes_priorities(self):
        soon, later = '2099-01-01T00:00:00+00:00', '2099-01-03T00:00:00+00:00'
        files = [acct('late.json', 'l'), acct('soon.json', 's'), acct('main.json', 'm', priority=-100)]
        quotas = {'l': {'Session': {'used': 10.0, 'reset': soon}, 'Weekly': {'used': 50.0, 'reset': later}},
                  's': {'Session': {'used': 10.0, 'reset': soon}, 'Weekly': {'used': 50.0, 'reset': soon}},
                  'm': {'Weekly': {'used': 5.0, 'reset': later}}}
        app, rows = collect_once(files, labels={'late.json': {'label': 'Late'}, 'soon.json': {'label': 'Soon'},
                                                'main.json': {'label': 'Main'}}, quotas=quotas)
        self.assertEqual(app.proxy.patches, [{'name': 'late.json', 'priority': 99}, {'name': 'soon.json', 'priority': 100}])
        self.assertEqual((rows['Soon']['drain']['position'], rows['Late']['drain']['position'], rows['Main']['priority']),
                         (1, 2, -100))
        # The head of the queue and a reserve that can still take work have their usage read often.
        self.assertEqual(app.drain_head, {rows['Soon']['id'], rows['Main']['id']})
        # An unchanged order writes nothing.
        files[0]['priority'], files[1]['priority'] = 99, 100
        app.proxy.patches.clear()
        run_pass(app)
        self.assertEqual(app.proxy.patches, [])

    def test_a_reserve_past_a_quarter_of_its_week_is_held_out(self):
        soon, later = '2099-01-01T00:00:00+00:00', '2099-01-03T00:00:00+00:00'
        quotas = {'t': {'Session': {'used': 10.0, 'reset': soon}, 'Weekly': {'used': 50.0, 'reset': soon}},
                  'm': {'Weekly': {'used': 20.0, 'reset': later}}}
        app, rows = collect_once([acct('team.json', 't'), acct('main.json', 'm', priority=-100)],
                                 labels={'team.json': {'label': 'Team'}, 'main.json': {'label': 'Main'}}, quotas=quotas)
        self.assertEqual((app.proxy.statuses, rows['Main']['available']), ([], True))
        # A reply says Main has reached 22% before its next usage read does: the pass that follows holds it out.
        app.weekly_seen['main.json'] = (22.0, datetime(2099, 1, 3, tzinfo=timezone.utc), time.time())
        main = run_pass(app)['Main']
        self.assertEqual((app.proxy.statuses, main['status'], main['available'], main['drain']['out_until']),
                         ([{'name': 'main.json', 'disabled': True}], 'Held out', False, later))
        self.assertNotIn(main['id'], app.drain_head)
        # A reading from a week that has since reset no longer counts.
        app.weekly_seen['main.json'] = (23.0, datetime(2000, 1, 1, tzinfo=timezone.utc), time.time())
        run_pass(app)
        self.assertEqual(app.proxy.statuses[-1], {'name': 'main.json', 'disabled': False})
        self.assertNotIn('main.json', app.held_out)
        # Nor does a reply from well before the latest usage read: a reset may have given the week back since.
        app.weekly_seen['main.json'] = (24.0, datetime(2099, 1, 3, tzinfo=timezone.utc), time.time() - 600)
        run_pass(app)
        self.assertNotIn('main.json', app.held_out)

    def test_a_hold_survives_a_restart_and_an_unanswered_switch(self):
        soon, later = '2099-01-01T00:00:00+00:00', '2099-01-03T00:00:00+00:00'
        fresh = {'Session': {'used': 10.0, 'reset': soon}, 'Weekly': {'used': 50.0, 'reset': later}}
        quotas = {'f': fresh, 'a': {**fresh, 'Session': {'used': 100.0, 'reset': soon}}}
        bodies = {'a': {'extra_usage': {'is_enabled': True, 'monthly_limit': None, 'used_credits': 0}}}
        files, labels = [acct('fb.json', 'f'), acct('ai.json', 'a')], {'fb.json': {'label': 'FB'}, 'ai.json': {'label': 'ai'}}
        app, _ = collect_once(files, labels=labels, quotas=quotas, bodies=bodies)
        self.assertTrue(files[1]['disabled'])
        # The hub starts again and can't read ai's usage: it must not go back to work and bill.
        again, _ = collect_once(files, labels=labels, quotas={**quotas, 'a': {}}, state=app.state)
        self.assertEqual((again.proxy.statuses, again.snapshot['accounts'][1]['status']), ([], 'Held out'))
        again.proxy.quotas['a'] = fresh
        again.quota_stale = {row['id'] for row in again.snapshot['accounts']}
        run_pass(again)
        self.assertFalse(files[1]['disabled'])
        # The proxy switches it off but its answer is lost: that's still a hold, not somebody's Pause.
        again.proxy.quotas['a'], again.proxy.bodies, answer = quotas['a'], bodies, again.proxy.manage

        def lost(path, *rest, **more):
            reply = answer(path, *rest, **more)
            if path == '/credentials/status':
                raise TimeoutError
            return reply
        again.proxy.manage = lost
        again.quota_stale = {row['id'] for row in again.snapshot['accounts']}
        run_pass(again)
        again.proxy.manage = answer
        self.assertEqual((files[1]['disabled'], run_pass(again)['ai']['paused']), (True, False))
        again.proxy.quotas['a'], again.quota_stale = fresh, {row['id'] for row in again.snapshot['accounts']}
        run_pass(again)
        self.assertFalse(files[1]['disabled'])

    def test_a_signed_out_account_shows_no_quota_until_it_signs_in_again(self):
        files, week, shown = [acct('a.json', 'a', 'codex'), acct('b.json', 'b', 'codex')], {'Weekly': {'used': 0.0}}, []
        app, _ = collect_once([])
        app.proxy.files, app.proxy.quotas = files, {'a': week, 'b': week}
        def wait(_):
            a, b = app.snapshot['accounts']
            shown.append(a['quota'])
            if len(shown) == 3: raise Stop
            files[0]['requires_sign_in'] = len(shown) == 1
            app.quota_stale = {b['id']}  # the other account's usage read rewrites every row
        app.inventory_changed.wait = wait
        run_pass(app)
        self.assertEqual(shown, [week, {}, week])

    def test_a_billed_reply_wakes_the_next_pass(self):
        app, _ = collect_once([])
        app.speeds_ready, app.inventory_changed = False, Event()
        trace = (b"=== API RESPONSE 1 ===\nStatus: 200\nHeaders:\nAnthropic-Ratelimit-Unified-Overage-In-Use: true\n"
                 b"Anthropic-Ratelimit-Unified-Overage-Utilization: 0.5\nBody:\n")
        app.on_trace({'provider': 'claude', 'account': 'ai.json', 'status': 200, 'trace_id': 't'}, trace, 0)
        self.assertEqual((app.inventory_changed.is_set(), app.billing_seen['ai.json'][1]), (True, 0.5))
        # A reply that wasn't billed, or a body that only mentions the header, wakes nothing.
        app.inventory_changed.clear()
        for quiet in (trace.replace(b"true", b"false"), b"=== API RESPONSE 1 ===\nStatus: 200\nHeaders:\nBody:\n" + trace[-90:]):
            app.on_trace({'provider': 'claude', 'account': 'other.json', 'status': 200, 'trace_id': 'u'}, quiet, 0)
        self.assertEqual((app.inventory_changed.is_set(), 'other.json' in app.billing_seen), (False, False))

    def test_use_reset_passes_the_chosen_kind_through(self):
        app, rows = collect_once([acct('team.json', 'a')], {'a': {'organization_type': 'claude_team'}}, {'team.json': {'label': 'Team'}})
        spent = []
        app.resets.redeem = lambda *args: spent.append(args[5]) or {'reset': True}
        app.recollect = lambda: 0
        for kind in (('fable',), (), ('standard',)):
            app.use_reset(rows['Team']['id'], *kind)
        self.assertRaises(ValueError, app.use_reset, rows['Team']['id'], 'bogus')
        self.assertEqual(spent, [True, False, False])

    def test_ultrafast_entitlement_prefers_fetched_catalog_over_stale_metadata(self):
        models = ['gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-6-astra']
        configured = ['gpt-6.3-astra', 'gpt-6.2-sol']
        no_ultra_catalog = {'gpt-6.3-astra': [{'id': 'priority'}], 'gpt-6.2-sol': []}
        partial_catalog = {'gpt-6.3-astra': [{'id': 'ultrafast'}], 'gpt-6.2-sol': [{'id': 'priority'}]}
        # Once native_tiers is fetched with 0 ultrafast models, stale ultrafast: true or promax plan cannot fabricate models.
        self.assertEqual(ultrafast_entitlement({'ultrafast': True}, 'prolite', no_ultra_catalog, models, configured), ([], None))
        self.assertEqual(ultrafast_entitlement({}, 'promax', no_ultra_catalog, models, configured), ([], None))
        # Before native_tiers is fetched ({}), operator override and promax plan still fall back to configured models.
        self.assertEqual(ultrafast_entitlement({'ultrafast': True}, 'prolite', {}, models, configured), (['gpt-6.2-sol', 'gpt-6.3-astra'], 'operator'))
        self.assertEqual(ultrafast_entitlement({}, 'promax', {}, models, configured), (['gpt-6.2-sol', 'gpt-6.3-astra'], 'plan'))
        self.assertEqual(ultrafast_entitlement({}, 'pro', {}, models, configured), ([], None))
        # Fetched native catalog wins per-model, and explicit ultrafast: false always disables.
        self.assertEqual(ultrafast_entitlement({}, 'pro', partial_catalog, models, configured), (['gpt-6.3-astra'], 'catalog'))
        self.assertEqual(ultrafast_entitlement({'ultrafast': True}, 'pro', partial_catalog, models, configured), (['gpt-6.3-astra'], 'operator'))
        self.assertEqual(ultrafast_entitlement({'ultrafast': False}, 'promax', partial_catalog, models, configured), ([], 'operator'))

    def test_check_ultrafast_breaks_ties_by_capability_order(self):
        app, _ = collect_once([])
        probed = []
        app.ultrafast_targets = [
            {'name': 'main.json', 'label': 'Main', 'auth_index': 'm', 'account_id': None,
             'models': ['gpt-6-astra', 'gpt-6.2-sol', 'gpt-6.3-astra']},
            {'name': 'other.json', 'label': 'Other', 'auth_index': 'o', 'account_id': None,
             'models': ['gpt-6-astra', 'gpt-6.2-sol', 'gpt-6.3-astra']},
        ]
        orig = speed_check.measure
        def fake_measure(proxy, auth_index, account_id, model, client_version):
            probed.append((auth_index, model, client_version))
            return {'status': 200, 'tokens': 680, 'seconds': 2.0}
        speed_check.measure = fake_measure
        try:
            self.assertEqual(app.check_ultrafast(sleep=lambda _: None), ['main.json', 'other.json'])
        finally:
            speed_check.measure = orig
        self.assertEqual([(idx, m) for idx, m, _ in probed], [('m', 'gpt-6.3-astra'), ('o', 'gpt-6.3-astra')])

    def test_collect_prunes_only_transient_caches_and_preserves_operator_state(self):
        f1, f2 = acct('keep.json', 'k'), acct('gone.json', 'g')
        app, rows = collect_once([f1, f2], labels={'keep.json': {'label': 'Keep'}, 'gone.json': {'label': 'Gone'}})
        keep_id, gone_id = rows['Keep']['id'], rows['Gone']['id']
        app.paid_reads[keep_id] = (1.0, {'enabled': True, 'used': 0.0, 'limit': 100.0})
        app.paid_reads[gone_id] = (1.0, {'enabled': True, 'used': 0.0, 'limit': 100.0})
        app.billing_seen['gone.json'] = (1.0, 0.5)
        app.weekly_seen['gone.json'] = (10.0, datetime(2099, 1, 1, tzinfo=timezone.utc), time.time())
        app.reserve_flags.set('gone.json', True)
        app.held_out.set('gone.json', True)
        app.speed_checks.store('gone.json', speed_check.NOT_DELIVERING,
                               [{'status': 200, 'tokens': 500, 'seconds': 10.0}] * 2, 'gpt-6.2-sol')
        # Non-empty active_ids prunes transient caches only, NEVER wiping persisted ReserveFlags / HeldOut / UltrafastChecks.
        app.proxy.files = [f1]
        run_pass(app)
        self.assertEqual((gone_id in app.paid_reads, 'gone.json' in app.billing_seen, 'gone.json' in app.weekly_seen,
                          'gone.json' in app.reserve_flags.flags, 'gone.json' in app.held_out,
                          app.speed_checks.view('gone.json') is not None),
                         (False, False, False, True, True, True))
        # Empty /credentials response (proxy reload) never prunes even transient caches.
        app.proxy.files = []
        run_pass(app)
        self.assertIn(keep_id, app.paid_reads)

    def test_snapshot_accounts_are_copy_on_write_across_mutations(self):
        app, rows = collect_once([acct('a.json', 'a')], labels={'a.json': {'label': 'A'}})
        aid = rows['A']['id']
        old_list = app.snapshot['accounts']
        old_row = old_list[0]
        self.assertFalse(old_row['paused'])
        app.pause(aid, True)
        self.assertIsNot(app.snapshot['accounts'], old_list)
        self.assertIsNot(app.snapshot['accounts'][0], old_row)
        self.assertFalse(old_row['paused'])
        self.assertTrue(app.snapshot['accounts'][0]['paused'])
        mid_row = app.snapshot['accounts'][0]
        app.reserve(aid, True)
        self.assertIsNot(app.snapshot['accounts'][0], mid_row)
        self.assertFalse(mid_row['reserve'])
        self.assertTrue(app.snapshot['accounts'][0]['reserve'])
