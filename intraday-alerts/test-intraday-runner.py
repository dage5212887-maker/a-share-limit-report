import datetime as dt
import email.message
import importlib.util
import io
import json
import unittest
import urllib.error
from pathlib import Path

spec = importlib.util.spec_from_file_location('runner', Path(__file__).with_name('run-intraday-alerts.py'))
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
NOW = dt.datetime(2026, 12, 17, 10, 0, tzinfo=r.CN)
READY = {'pool': {'tradeDate': '2026-12-17', 'historyAsOf': '2026-12-16', 'total': 74, 'sessionActive': True}, 'settings': {'enabled': True, 'intervalSeconds': 300}, 'external': {'config': {'enabled': True}}}


class FakeClient:
    def __init__(self, steps, now=NOW):
        self.steps, self.calls, self.waits, self.elapsed, self.date = list(steps), [], [], 0, now
    def clock(self): return self.elapsed
    def now(self): return self.date + dt.timedelta(seconds=self.elapsed)
    def sleep(self, seconds): self.waits.append(seconds); self.elapsed += seconds
    def request(self, path, deadline, body=None):
        self.calls.append((path, body)); self.elapsed += 1
        return self.steps.pop(0)


class RunnerTests(unittest.TestCase):
    def test_off_session_no_requests(self):
        for when in [NOW.replace(hour=12), NOW.replace(day=19), NOW.replace(hour=15, minute=1)]:
            c = FakeClient([], when); r.run(c, 'live', emit=lambda _: None); self.assertEqual(c.calls, [])
    def test_preflight_no_post(self):
        c = FakeClient([READY]); logs = []; r.run(c, emit=logs.append)
        self.assertEqual(len(c.calls), 1); self.assertIsNone(c.calls[0][1]); self.assertFalse(logs[0]['scanPerformed'])
    def test_off_session_preflight_verifies_access(self):
        c = FakeClient([READY], NOW.replace(hour=16)); logs = []; r.run(c, 'preflight', emit=logs.append)
        self.assertEqual(len(c.calls), 1); self.assertTrue(logs[0]['accessVerified']); self.assertFalse(logs[0]['scanPerformed'])
    def test_preflight_rejects_unexpected_response(self):
        c = FakeClient([{'error': 'unexpected'}])
        with self.assertRaises(r.RunnerError): r.run(c, 'preflight', emit=lambda _: None)
    def test_old_backend_cooldown_cannot_silently_defeat_five_minute_schedule(self):
        c = FakeClient([{**READY, 'settings': {'enabled': True, 'intervalSeconds': 600}}])
        with self.assertRaisesRegex(r.RunnerError, 'not 300 seconds'): r.run(c, 'shadow', emit=lambda _: None)
        self.assertEqual(len(c.calls), 1)
    def test_stale_pool_blocks_without_history(self):
        c = FakeClient([{**READY, 'pool': {**READY['pool'], 'tradeDate': '2026-12-16'}}])
        with self.assertRaises(r.RunnerError): r.run(c, 'live', emit=lambda _: None)
        self.assertEqual(len(c.calls), 1)
    def test_holiday_site_guard(self):
        c = FakeClient([{**READY, 'pool': {**READY['pool'], 'sessionActive': False}}]); r.run(c, 'live', emit=lambda _: None)
        self.assertEqual(len(c.calls), 1)
    def test_live_gate(self):
        c = FakeClient([{**READY, 'external': {'config': {'enabled': False}}}])
        with self.assertRaises(r.RunnerError): r.run(c, 'live', emit=lambda _: None)
        self.assertEqual(len(c.calls), 1)
    def test_progress_and_health_readback(self):
        final = {'mode': 'shadow', 'done': True, 'next': 74, 'total': 74, 'emitted': 1, 'historyDownloads': 0, 'health': {'status': 'degraded', 'issues': ['minute1']}}
        c = FakeClient([READY, {'done': False, 'next': 24}, final, {'external': {'lastRun': final}}]); logs = []
        r.run(c, 'shadow', emit=logs.append)
        self.assertEqual(c.calls[1][1], {'mode': 'shadow'}); self.assertEqual(len(c.calls), 4)
        self.assertEqual(logs[-1]['checkpoint']['health']['status'], 'degraded'); self.assertEqual(logs[-1]['modelCalls'], 0)
    def test_busy_backs_off(self):
        final = {'mode': 'live', 'done': True}
        c = FakeClient([READY, {'busy': True, 'retryAt': (NOW + dt.timedelta(seconds=12)).isoformat()}, final, {'external': {'lastRun': final}}])
        r.run(c, 'live', emit=lambda _: None); self.assertEqual(c.waits, [10])
    def test_backoff_longer_than_budget(self):
        c = FakeClient([READY, {'busy': True, 'retryAt': (NOW + dt.timedelta(seconds=600)).isoformat()}])
        with self.assertRaises(r.RunnerError): r.run(c, 'live', emit=lambda _: None)
        self.assertEqual(c.waits, [])
    def test_time_budget_reads_checkpoint_and_continues_next_schedule(self):
        saved = {'mode': 'shadow', 'done': False, 'next': 24, 'total': 74}
        class SlowClient(FakeClient):
            def request(self, path, deadline, body=None):
                result = super().request(path, deadline, body)
                if body: self.elapsed += 39
                return result
        c = SlowClient([READY, saved, {'external': {'lastRun': saved}}]); logs = []
        r.run(c, 'shadow', budget=80, emit=logs.append)
        self.assertTrue(logs[-1]['continuationPending']); self.assertEqual(logs[-1]['checkpoint']['next'], 24)
        self.assertEqual(len(c.calls), 3); self.assertLess(c.elapsed, 80)
    def test_http_auth_failure_redacted_no_retry(self):
        class Opener:
            def open(self, request, timeout):
                self.request = request
                raise urllib.error.HTTPError(request.full_url, 403, 'secret-fixture', {}, io.BytesIO(b'secret-fixture'))
        opener = Opener(); c = r.Client('secret-fixture', opener=opener, clock=lambda: 0)
        with self.assertRaisesRegex(r.RunnerError, '^Site HTTP 403$'): c.request('/api/alerts/status', 480)
        self.assertEqual(opener.request.host, r.ORIGIN.split('//')[1])
    def test_redirect_rejected(self):
        with self.assertRaises(urllib.error.HTTPError): r.NoRedirect().redirect_request(r.urllib.request.Request(r.ORIGIN), None, 302, '', {}, 'https://elsewhere.invalid')
    def test_post_timeout_not_replayed(self):
        class Opener:
            count = 0
            def open(self, *args, **kwargs): self.count += 1; raise TimeoutError()
        opener = Opener(); c = r.Client('secret-fixture', opener=opener, clock=lambda: 0)
        with self.assertRaises(r.RunnerError): c.request('/api/alerts/external-drive', 480, {'mode': 'live'})
        self.assertEqual(opener.count, 1)
    def test_retry_after_respected(self):
        class Opener:
            count = 0
            def open(self, *args, **kwargs):
                self.count += 1
                if self.count == 1: raise urllib.error.HTTPError(r.ORIGIN, 429, '', {'Retry-After': '15'}, None)
                response = io.BytesIO(b'{"done":true}'); response.headers = email.message.Message(); response.headers['Content-Type'] = 'application/json'; return response
        clock = [0]; waits = []
        def sleep(s): waits.append(s); clock[0] += s
        c = r.Client('secret-fixture', opener=Opener(), clock=lambda: clock[0], sleep=sleep)
        self.assertTrue(c.request('/api/alerts/status', 480)['done']); self.assertEqual(waits, [15])


if __name__ == '__main__': unittest.main()
