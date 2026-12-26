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

    def test_codex_cooldown_with_quota_left_keeps_its_countdown_and_no_reset_hint(self):
        def codex(label, **fields):
            record = poolpilot.seat_record(row(label, provider='codex', **fields))
            return record, poolpilot.mb.parse_seat(record)   # the default pool: Codex
        now = poolpilot.mb.parse_time('2026-12-12T17:00:00+00:00')
        banked = {'available': 2, 'next_expiry': '2027-01-01T00:00:00+00:00'}
        full = {'Weekly': {'used': 0.0, 'reset': '2026-12-18T00:00:00+00:00'},
                'Session': {'used': 0.0, 'reset': '2026-12-12T21:00:00+00:00'}}
        record, cooling = codex('Cooling', available=False, status='Cooling down',
                                cooldown_until='2026-12-12T18:30:00Z', quota=full, resets=banked)
        self.assertEqual((record['state'], poolpilot.mb.STATE_PILL[cooling.state]), ('cooldown', 'Cooling down'))
        self.assertEqual(poolpilot.seat_right_text(cooling, now), 'Back in 1h 30m · week resets in 5d 7h')
        self.assertEqual((cooling.resets, cooling.reset_helps), (2, False))
        self.assertEqual(poolpilot.seat_right_text(cooling, cooling.until), 'Back soon')

        for spent_window in ('Session', 'Weekly'):
            quota = {**full, spent_window: {**full[spent_window], 'used': 100.0}}
            record, out = codex('Spent', available=False, status='Cooling down', quota=quota, resets=banked)
            self.assertEqual((record['state'], poolpilot.mb.STATE_PILL[out.state]), ('exhausted', 'Out'), spent_window)
            self.assertEqual((out.resets, out.reset_helps), (2, True), spent_window)
            self.assertTrue(poolpilot.seat_right_text(out, now).startswith('Back in '), spent_window)

        held = poolpilot.mb.parse_seat(poolpilot.seat_record(row(
            'Held', available=False, status='Held out', quota={'Weekly': {'used': 100.0}, 'Session': {'used': 0.0}},
            resets=banked, drain={'note': 'Held out · past its limit, and its paid-usage cap is $0'})), 'claude')
        self.assertEqual((held.state, poolpilot.ClaudeUI.state_label(held, 'Out')), ('cooldown', 'Held out'))
        self.assertEqual((held.resets, held.reset_helps), (2, True))
        record, blocked = codex('Blocked', available=False, requires_sign_in=True, resets=banked)
        self.assertEqual((blocked.state, poolpilot.mb.STATE_PILL[blocked.state], blocked.resets),
                         ('blocked', 'Blocked', 0))
        record, paused = codex('Paused', enabled=False, available=False, resets=banked)
        self.assertEqual((paused.state, poolpilot.mb.STATE_PILL[paused.state], paused.resets, paused.reset_helps),
                         ('disabled', 'Paused', 0, False))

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

    def reset_text(self, **fields):
        seat = poolpilot.mb.parse_seat(poolpilot.seat_record(row('a', **fields)), 'claude')
        now = poolpilot.mb.parse_time('2026-11-04T21:00:00+00:00')
        return poolpilot.seat_right_text(seat, now)

    def test_out_account_shows_return_and_weekly_reset(self):
        self.assertEqual(self.reset_text(available=False, status='Cooling down', quota={
            'Session': {'used': 100.0, 'reset': '2026-11-04T21:41:00+00:00'},
            'Weekly': {'used': 14.0, 'reset': '2026-11-10T02:00:00+00:00'}}), 'Back in 41m · week resets in 5d 5h')
        self.assertEqual(self.reset_text(quota={
            'Session': {'used': 30.0, 'reset': '2026-11-04T22:00:00+00:00'},
            'Weekly': {'used': 100.0, 'reset': '2026-11-06T06:00:00+00:00'}}), 'Back in 1d 9h')
        self.assertEqual(self.reset_text(quota={
            'Session': {'used': 100.0, 'reset': '2026-11-04T22:00:00+00:00'},
            'Weekly': {'used': 100.0, 'reset': '2026-11-06T06:00:00+00:00'}}), 'Back in 1d 9h')

    def test_history_append_only_lossless_and_incremental_poll(self):
        import json, tempfile
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            old_state = poolpilot.STATE
            try:
                poolpilot.STATE = tmp_path
                hub = poolpilot.Hub()
                seats = [poolpilot.seat_record(row('A', provider='codex', weight=5.0, capacity_known=True))]
                base_t = 1766500000.0
                # Record 350 1-minute samples (> old 288-bucket cap) and confirm zero downsampling.
                for step in range(350):
                    raw = {'generated_at': poolpilot.reset_time(base_t + step * 60), 'seats': seats,
                           'pool': {'running': True, 'headline': 'all', 'display': 'left', 'reserve_in_use': False}}
                    hub.record_history('codex', raw)
                hist = tmp_path / 'codex-history.jsonl'
                lines = [json.loads(line) for line in hist.read_text().splitlines()]
                self.assertEqual(lines[0].get('meta'), 'membership')
                sample_lines = [entry for entry in lines if 't' in entry]
                self.assertEqual(len(sample_lines), 350)
                self.assertTrue(all('membership' not in entry for entry in sample_lines))

                ds = poolpilot.mb.DataSource(tmp_path / 'codex-status.json', hist, pool='codex')
                ds.poll(force=True)
                self.assertIsInstance(ds.history, poolpilot.mb.SampleStore)
                self.assertEqual(len(ds.history), 350)
                ino_before = hist.stat().st_ino
                # Appending one more sample keeps the same inode and DataSource reads only the delta.
                raw = {'generated_at': poolpilot.reset_time(base_t + 351 * 60), 'seats': seats,
                       'pool': {'running': True, 'headline': 'all', 'display': 'left', 'reserve_in_use': False}}
                hub.record_history('codex', raw)
                self.assertEqual(hist.stat().st_ino, ino_before)
                self.assertTrue(ds.poll())
                self.assertEqual(len(ds.history), 351)

                # Adding a sample >8 days later triggers retention pruning without bucketing recent samples.
                hub._history_state['codex']['appends'] = poolpilot.HISTORY_REWRITE_EVERY - 1
                raw = {'generated_at': poolpilot.reset_time(base_t + 8 * 86400 + 300 * 60), 'seats': seats,
                       'pool': {'running': True, 'headline': 'all', 'display': 'left', 'reserve_in_use': False}}
                hub.record_history('codex', raw)
                self.assertNotEqual(hist.stat().st_ino, ino_before)
                self.assertTrue(ds.poll())
                # Samples at step 301..349 (49 samples) + step 351 + new sample = 51 samples retained losslessly.
                self.assertEqual(len(ds.history), 51)
            finally:
                poolpilot.STATE = old_state

    def test_keepalive_connection_reused_and_images_decoupled_from_model(self):
        import gc, http.server, json, socketserver, threading, weakref
        conns = set()

        class LocalHTTPServer(http.server.ThreadingHTTPServer):
            def server_bind(self):
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address[:2]

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_):
                pass

            def do_GET(self):
                conns.add(self.client_address)
                body = json.dumps({'ok': True}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = LocalHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        old_base = poolpilot.BASE
        try:
            poolpilot.BASE = f'http://127.0.0.1:{server.server_port}'
            self.assertEqual(poolpilot.request('api/status'), {'ok': True})
            self.assertEqual(poolpilot.request('api/status'), {'ok': True})
            self.assertEqual(len(conns), 1)
        finally:
            poolpilot._HTTP_POOL.close_all()
            poolpilot.BASE = old_base
            server.shutdown()
            server.server_close()

        # Verify symbol_image caches NSImage and menubar_image does not retain Model/history.
        img1 = poolpilot.mb.symbol_image('globe', 12, poolpilot.mb.C.label())
        img2 = poolpilot.mb.symbol_image('globe', 12, poolpilot.mb.C.label())
        self.assertIs(img1, img2)

        # Verify app_mark clears _MARK_IMAGE_CACHE when an app icon is rebuilt/replaced.
        old_marks = dict(poolpilot.mb._MARKS)
        old_app_bundle = poolpilot.mb.app_bundle
        old_build_mark = poolpilot.mb.build_mark
        try:
            poolpilot.mb._MARKS['codex'] = [0.0, ('/App1', '1.0'), object()]
            poolpilot.mb._MARK_IMAGE_CACHE[('stale', 11.0, 11.0, 'c')] = object()
            poolpilot.mb.app_bundle = lambda _ids: ('/App2', '2.0')
            new_mark = object()
            poolpilot.mb.build_mark = lambda _pool, _path: new_mark
            self.assertIs(poolpilot.mb.app_mark('codex'), new_mark)
            self.assertEqual(len(poolpilot.mb._MARK_IMAGE_CACHE), 0)
        finally:
            poolpilot.mb._MARKS.clear()
            poolpilot.mb._MARKS.update(old_marks)
            poolpilot.mb.app_bundle = old_app_bundle
            poolpilot.mb.build_mark = old_build_mark

        model = poolpilot.mb.Model(now=poolpilot.mb.utcnow(), status='regular', headline=40.0,
                                   history=[poolpilot.mb.Sample(1.0, 40.0, False, 40.0)])
        ref = weakref.ref(model)
        bar_img = poolpilot.mb.menubar_image(model)
        del model
        gc.collect()
        self.assertIsNone(ref())
        self.assertIsNotNone(bar_img)

    def test_post_and_get_survive_server_closed_idle_keepalive_socket(self):
        import http.server, json, socketserver, threading, time
        peer_sockets = []

        class LocalHTTPServer(http.server.ThreadingHTTPServer):
            def server_bind(self):
                socketserver.TCPServer.server_bind(self)
                self.server_name, self.server_port = self.server_address[:2]

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *_):
                pass

            def do_GET(self):
                peer_sockets.append(self.connection)
                body = json.dumps({'method': 'GET'}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                if self.path == '/api/close-after':
                    self.close_connection = True

            def do_POST(self):
                length = int(self.headers.get('Content-Length') or 0)
                if length:
                    self.rfile.read(length)
                body = json.dumps({'method': 'POST', 'ok': True}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = LocalHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        old_base = poolpilot.BASE
        try:
            poolpilot.BASE = f'http://127.0.0.1:{server.server_port}'
            poolpilot._HTTP_POOL.close_all()
            # Populate pool with an idle keep-alive socket, then have the server silently close it
            # without sending Connection: close (simulating BoundedHTTPServer HTTP_IDLE_TIMEOUT).
            self.assertEqual(poolpilot.request('api/close-after'), {'method': 'GET'})
            time.sleep(0.05)
            # POST must never reuse a stale idle socket and must succeed cleanly.
            self.assertEqual(poolpilot.request('api/refresh', {}), {'method': 'POST', 'ok': True})

            # Also verify GET detects and discards a peer-closed idle socket cleanly.
            poolpilot._HTTP_POOL.close_all()
            self.assertEqual(poolpilot.request('api/close-after'), {'method': 'GET'})
            time.sleep(0.05)
            self.assertEqual(poolpilot.request('api/status'), {'method': 'GET'})
        finally:
            poolpilot._HTTP_POOL.close_all()
            poolpilot.BASE = old_base
            server.shutdown()
            server.server_close()


if __name__ == '__main__':
    unittest.main()
