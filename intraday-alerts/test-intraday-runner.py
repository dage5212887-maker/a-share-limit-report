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


class ContinuationRunnerTests(unittest.TestCase):
    def test_continuation_preflight_read_only(self):
        c = FakeClient([{'settings': {}, 'counts': {}}]); r.run_continuation(c, emit=lambda _: None)
        self.assertEqual(c.calls[0], ('/api/continuation/status?mode=shadow', None))
    def test_closed_calendar_never_scans(self):
        c = FakeClient([{'tradeDate':'2026-12-16'}])
        with self.assertRaises(r.RunnerError): r.run_continuation(c, 'live', emit=lambda _: None)
        self.assertEqual(len(c.calls), 1)
    def test_continuation_checkpoint_readback(self):
        c=FakeClient([{'tradeDate':'2026-12-17','initialized':True}, {'done':True,'mode':'shadow'}, {'lastRun':{'done':True}}])
        r.run_continuation(c,'shadow',emit=lambda _:None)
        self.assertEqual(c.calls[1],('/api/continuation/drive',{'mode':'shadow'}))
        self.assertIsNone(c.calls[-1][1])
    def test_legacy_error_does_not_starve_continuation(self):
        c=FakeClient([{'error':'old pool failed'},{'settings':{},'counts':{}}])
        with self.assertRaises(r.RunnerError):r.run_all(c,emit=lambda _:None)
        self.assertEqual(c.calls[-1][0],'/api/continuation/status?mode=shadow')
    def test_session_weekend_or_after_close_never_requests(self):
        for now in [NOW.replace(day=19),NOW.replace(hour=15,minute=1),NOW.replace(hour=9,minute=9)]:
            c=FakeClient([],now);r.run_session(c,'shadow',emit=lambda _:None);self.assertEqual(c.calls,[])
    def simulated_session(self, hour, minute):
        from unittest.mock import patch
        c=FakeClient([],NOW.replace(hour=hour,minute=minute));cycles=[];logs=[]
        def cycle(client,mode,emit):cycles.append((client.now(),mode));client.elapsed+=2
        with patch.object(r,'run_all',cycle):r.run_session(c,'shadow',emit=logs.append)
        self.assertEqual(c.calls,[]);self.assertTrue(all(v<=60 for v in c.waits));self.assertLess(c.elapsed,356*60)
        self.assertEqual(logs[0]['sessionScope'],'through-afternoon-close')
        return c,cycles
    def test_morning_runner_survives_lunch_and_resumes_afternoon(self):
        c,cycles=self.simulated_session(11,24)
        self.assertTrue(any(t.hour==11 for t,_ in cycles));self.assertTrue(any(t.hour==13 and t.minute<=4 for t,_ in cycles))
        self.assertTrue(any(t.hour==14 for t,_ in cycles));self.assertFalse(any(t.hour==12 or t.hour==11 and t.minute>30 for t,_ in cycles))
        self.assertTrue(all(mode=='shadow' for _,mode in cycles));self.assertEqual(c.now().hour,15);self.assertEqual(c.now().minute,1)
    def test_lunch_start_waits_without_requests_then_covers_afternoon(self):
        _,cycles=self.simulated_session(12,0);self.assertGreater(len(cycles),0);self.assertEqual(cycles[0][0].hour,13)
    def test_premarket_wake_covers_both_sessions_inside_job_limit(self):
        _,cycles=self.simulated_session(9,10);self.assertEqual(cycles[0][0].hour,9);self.assertEqual(cycles[0][0].minute,30)
        self.assertTrue(any(t.hour==14 for t,_ in cycles));self.assertLessEqual(len(cycles),50)


class CooldownBoundaryTests(unittest.TestCase):
    def test_original_waits_until_explicit_server_boundary_then_scans(self):
        final = {'mode': 'live', 'done': True, 'next': 29, 'total': 29}
        cooldown = {'mode': 'live', 'done': True, 'cooldown': True, 'nextAt': (NOW + dt.timedelta(seconds=3)).isoformat()}
        c = FakeClient([READY, cooldown, final, {'external': {'lastRun': final}}]); logs = []
        r.run(c, 'live', budget=115, emit=logs.append)
        self.assertEqual(c.waits, [1.25])
        self.assertEqual([body for path, body in c.calls if path.endswith('external-drive')], [{'mode': 'live'}, {'mode': 'live'}])
        self.assertEqual(logs[-1]['checkpoint']['next'], 29)

    def test_continuation_uses_same_boundary_without_skipping_cycle(self):
        ready = {'tradeDate': '2026-12-17', 'initialized': True}
        cooldown = {'done': True, 'cooldown': True, 'nextAt': (NOW + dt.timedelta(seconds=3)).isoformat()}
        c = FakeClient([ready, cooldown, {'done': True}, {'lastRun': {'done': True}}])
        r.run_continuation(c, 'live', emit=lambda _: None)
        self.assertEqual(c.waits, [1.25])
        self.assertEqual(sum(path.endswith('/drive') for path, _ in c.calls), 2)

    def test_long_missing_and_malformed_cooldown_do_not_poll(self):
        for next_at in (None, 'invalid', (NOW + dt.timedelta(seconds=120)).isoformat()):
            cooldown = {'mode': 'live', 'done': True, 'cooldown': True, 'nextAt': next_at}
            c = FakeClient([READY, cooldown, {'external': {'lastRun': cooldown}}])
            r.run(c, 'live', emit=lambda _: None)
            self.assertEqual(c.waits, [])
            self.assertEqual(sum(path.endswith('external-drive') for path, _ in c.calls), 1)

    def test_repeated_cooldown_is_bounded_to_one_wait(self):
        cooldown = {'mode': 'live', 'done': True, 'cooldown': True, 'nextAt': NOW.isoformat()}
        c = FakeClient([READY, cooldown, cooldown, {'external': {'lastRun': cooldown}}])
        r.run(c, 'live', emit=lambda _: None)
        self.assertEqual(c.waits, [0.25])
        self.assertEqual(sum(path.endswith('external-drive') for path, _ in c.calls), 2)

    def test_short_budget_retains_checkpoint_without_wait(self):
        cooldown = {'mode': 'live', 'done': True, 'cooldown': True, 'nextAt': NOW.isoformat()}
        c = FakeClient([READY, cooldown, {'external': {'lastRun': cooldown}}])
        r.run(c, 'live', budget=50, emit=lambda _: None)
        self.assertEqual(c.waits, [])

    def test_boundary_outside_trading_session_is_not_requested(self):
        c = FakeClient([], NOW.replace(hour=11, minute=29, second=50))
        data = {'cooldown': True, 'nextAt': c.now().replace(hour=11, minute=31, second=0).isoformat()}
        self.assertFalse(r.wait_short_cooldown(c, data, 115, 0, lambda _: None, 'original'))
        self.assertEqual(c.waits, [])


class SharedRoundBudgetTests(unittest.TestCase):
    def exercise(self, durations, *, now=NOW, fail_second=False):
        from unittest.mock import patch
        c = FakeClient([], now); calls = []; completed = []
        def original(client, mode, budget, emit):
            count = sum(name == 'original' for name, _ in calls)
            calls.append(('original', budget)); client.elapsed += durations[0] if count == 0 else 20
            if count: completed.append('original')
            return {'continuationPending': count == 0}
        def continuation(client, mode, budget, emit):
            calls.append(('continuation', budget)); client.elapsed += durations[1]
            if fail_second: raise r.RunnerError('second pool unavailable')
            completed.append('continuation'); return {'continuationPending': False}
        with patch.object(r, 'run', original), patch.object(r, 'run_continuation', continuation):
            if fail_second:
                with self.assertRaisesRegex(r.RunnerError, 'second pool unavailable'): r.run_all(c, 'live', emit=lambda _: None)
            else: r.run_all(c, 'live', emit=lambda _: None)
        return c, calls, completed

    def test_measured_partial_round_can_use_idle_time_after_other_pool(self):
        # The observed closing round used ~62s + ~88s, yet left 5 stocks pending.
        c, calls, completed = self.exercise((62, 88))
        self.assertEqual([name for name, _ in calls], ['original', 'continuation', 'original'])
        self.assertEqual(set(completed), {'original', 'continuation'})
        self.assertLessEqual(c.elapsed, 240)
        self.assertLessEqual(calls[-1][1], 240 - 62 - 88)

    def test_no_additional_work_when_both_budgets_are_used(self):
        _, calls, _ = self.exercise((110, 110))
        self.assertEqual(len(calls), 2)

    def test_donation_never_reopens_the_market_after_close(self):
        _, calls, _ = self.exercise((62, 88), now=NOW.replace(hour=14, minute=58, second=30))
        self.assertEqual(len(calls), 2)

    def test_one_pool_failure_preserves_progress_in_the_other_and_reports_failure(self):
        _, calls, completed = self.exercise((62, 10), fail_second=True)
        self.assertEqual([name for name, _ in calls], ['original', 'continuation', 'original'])
        self.assertIn('original', completed)


class NotificationDrainTests(unittest.TestCase):
    def test_queue_drain_uses_no_quote_or_history_endpoints(self):
        c=FakeClient([{'pending':2,'nextAt':(NOW+dt.timedelta(seconds=15)).isoformat()}]);logs=[]
        pending,delay=r.drain_notifications(c,logs.append)
        self.assertEqual(pending,2);self.assertGreaterEqual(delay,15)
        self.assertEqual(c.calls,[('/api/alerts/notification-drain',{})]);self.assertEqual(logs[0]['modelCalls'],0)
    def test_account_block_does_not_poll_provider_again(self):
        c=FakeClient([{'pending':20,'blockedUntil':'2026-12-18T00:00:00+08:00'}])
        pending,_=r.drain_notifications(c,lambda _:None);self.assertEqual(pending,0)
    def test_live_wait_drains_without_another_market_scan(self):
        from unittest.mock import patch
        c=FakeClient([{'pending':2},{'pending':0}],NOW.replace(hour=14,minute=59));cycles=[]
        with patch.object(r,'run_all',lambda *args:cycles.append(c.now())):r.run_session(c,'live',emit=lambda _:None)
        self.assertEqual(len(cycles),1);self.assertEqual(len(c.calls),2)
        self.assertTrue(all(path=='/api/alerts/notification-drain' for path,_ in c.calls))

class PlatformWarmupTests(unittest.TestCase):
    def test_premarket_preparation_is_bounded_and_stops_when_ready(self):
        c=FakeClient([{'done':False,'total':12},{'done':True,'total':12}],NOW.replace(hour=9,minute=10))
        self.assertTrue(r.prepare_platforms(c,50,lambda _:None))
        self.assertEqual(c.calls,[('/api/alerts/platform-prepare',{'limit':3})]*2)
    def test_intraday_and_lunch_never_prepare_history(self):
        for when in [NOW,NOW.replace(hour=12),NOW.replace(hour=9,minute=30)]:
            c=FakeClient([],when);self.assertFalse(r.prepare_platforms(c,50,lambda _:None));self.assertEqual(c.calls,[])
    def test_backoff_or_unready_pool_does_not_loop(self):
        for data in [{'busy':True},{'done':False,'reason':'pool pending'},{'total':4,'retryAt':'later'}]:
            c=FakeClient([data],NOW.replace(hour=9,minute=10));self.assertFalse(r.prepare_platforms(c,50,lambda _:None));self.assertEqual(len(c.calls),1)

if __name__ == '__main__': unittest.main()
