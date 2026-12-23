import datetime as dt
import importlib.util
import io
import unittest
import urllib.error
from pathlib import Path

spec = importlib.util.spec_from_file_location('wake', Path(__file__).with_name('guard-intraday-wake.py'))
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)
NOW = dt.datetime(2026, 12, 23, 9, 10, tzinfo=w.CN)


class WakeTests(unittest.TestCase):
    def choose(self, responses, mode='live', now=NOW):
        calls = []
        def get(path):
            calls.append(path)
            return responses.pop(0)
        result = w.decide(now, mode, '123', get)
        return result, calls

    def test_preflight_never_checks_or_blocks_live_session(self):
        result, calls = self.choose([], 'preflight')
        self.assertTrue(result['start']); self.assertEqual(calls, [])

    def test_weekend_before_wake_and_after_close_make_no_requests(self):
        for now in (NOW.replace(day=26), NOW.replace(hour=9, minute=9), NOW.replace(hour=15, minute=1)):
            result, calls = self.choose([], now=now)
            self.assertFalse(result['start']); self.assertEqual(calls, [])

    def test_empty_running_list_allows_wake(self):
        result, calls = self.choose([{'workflow_runs': [], 'total_count': 0}])
        self.assertTrue(result['start']); self.assertEqual(len(calls), 1)

    def test_current_gate_job_is_not_an_existing_session(self):
        result, calls = self.choose([{'workflow_runs': [{'id': 123}]}])
        self.assertTrue(result['start']); self.assertEqual(len(calls), 1)

    def test_old_and_new_live_sessions_block_duplicate(self):
        for name in ('scan', 'Market session (live)', 'Market session (shadow)'):
            result, _ = self.choose([{'workflow_runs': [{'id': 456}]}, {'jobs': [{'name': name, 'status': 'in_progress'}]}])
            self.assertFalse(result['start']); self.assertEqual(result['activeRunId'], 456)

    def test_completed_or_queued_job_does_not_block_recovery(self):
        for status in ('completed', 'queued'):
            result, _ = self.choose([{'workflow_runs': [{'id': 456}]}, {'jobs': [{'name': 'Market session (live)', 'status': status}]}])
            self.assertTrue(result['start'])

    def test_other_wake_and_readonly_jobs_do_not_block_recovery(self):
        for name in ('Wake check', 'Site access check'):
            result, _ = self.choose([{'workflow_runs': [{'id': 456}]}, {'jobs': [{'name': name, 'status': 'in_progress'}]}])
            self.assertTrue(result['start'])

    def test_lunch_wake_can_acquire_runner_for_afternoon(self):
        result, _ = self.choose([{'workflow_runs': []}], now=NOW.replace(hour=12, minute=40))
        self.assertTrue(result['start'])

    def test_malformed_or_truncated_listing_blocks_unverified_start(self):
        for listing in ({}, {'workflow_runs': [], 'total_count': 101}):
            with self.assertRaises(w.WakeError): self.choose([listing])

    def test_wake_burst_has_bounded_api_calls(self):
        with self.assertRaises(w.WakeError): self.choose([{'workflow_runs': [{'id': i + 1} for i in range(13)]}])

    def test_missing_job_list_is_not_assumed_inactive(self):
        with self.assertRaises(w.WakeError): self.choose([{'workflow_runs': [{'id': 456}]}, {}])

    def test_invalid_mode_is_not_live(self):
        with self.assertRaises(w.WakeError): self.choose([], 'unexpected')

    def test_redirect_and_unexpected_destination_refused(self):
        with self.assertRaises(w.WakeError): w.NoRedirect().redirect_request(None, None, 302, '', {}, 'https://elsewhere.invalid')
        with self.assertRaises(w.WakeError): w.GitHub('secret-fixture').get('/anything-else')

    def test_auth_error_has_no_token_or_body_and_is_not_retried(self):
        class Opener:
            count = 0
            def open(self, request, timeout):
                self.count += 1
                raise urllib.error.HTTPError(request.full_url, 403, 'secret-fixture', {}, io.BytesIO(b'secret-fixture'))
        opener = Opener()
        with self.assertRaisesRegex(w.WakeError, '^GitHub wake check HTTP 403$'):
            w.GitHub('secret-fixture', opener).get('/repos/' + w.REPOSITORY + '/actions/runs')
        self.assertEqual(opener.count, 1)


if __name__ == '__main__': unittest.main()
