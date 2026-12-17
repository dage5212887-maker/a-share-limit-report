"""Deterministic runner: no AI, daily-K downloads, or locally calculated alerts.

Default preflight is read-only. shadow uses isolated Site state and never pushes.
live requires --mode live and the separate Site external enable switch.
Keep private Site service access in the environment, never this file.
"""
import argparse
import datetime as dt
import email.utils
import json
import os
import sys
import time
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

ORIGIN = 'https://ashare-pattern-observatory.racingbough.chatgpt.site'
CN = ZoneInfo('Asia/Shanghai')
SCAN_INTERVAL_SECONDS = 300


class RunnerError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, 'Redirect refused', headers, fp)


def in_session(now):
    now = now.astimezone(CN)
    minute = now.hour * 60 + now.minute
    return now.weekday() < 5 and (570 <= minute <= 690 or 780 <= minute <= 900)


def retry_seconds(value, now):
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        try:
            parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        except (AttributeError, ValueError):
            try:
                parsed = email.utils.parsedate_to_datetime(value)
            except (TypeError, ValueError):
                return None
        if parsed.tzinfo is None:
            return None
        return max(0.0, (parsed - now).total_seconds())


class Client:
    def __init__(self, token, *, opener=None, clock=time.monotonic,
                 sleep=time.sleep, now=lambda: dt.datetime.now(CN)):
        self.token, self.clock, self.sleep, self.now = token, clock, sleep, now
        self.opener = opener or urllib.request.build_opener(NoRedirect())

    def request(self, path, deadline, body=None):
        for attempt in range(3):
            remaining = deadline - self.clock()
            if remaining < 3:
                raise RunnerError('Time budget exhausted; Site checkpoint retained')
            request = urllib.request.Request(
                ORIGIN + path,
                data=None if body is None else json.dumps(body).encode(),
                headers={'Content-Type': 'application/json',
                         'OAI-Sites-Authorization': 'Bearer ' + self.token},
                method='GET' if body is None else 'POST')
            try:
                with self.opener.open(request, timeout=min(90, remaining)) as response:
                    if response.headers.get_content_type() != 'application/json':
                        raise RunnerError('Site returned non-JSON; check private service access')
                    raw = response.read(2_000_001)
                    if len(raw) > 2_000_000:
                        raise RunnerError('Unexpected oversized Site response')
                    data = json.loads(raw)
                    if not isinstance(data, dict):
                        raise RunnerError('Invalid Site response')
                    return data
            except urllib.error.HTTPError as error:
                # Never print response bodies, redirects, or auth headers.
                if error.code not in (429, 500, 502, 503, 504, 520) or attempt == 2:
                    raise RunnerError('Site HTTP ' + str(error.code)) from None
                delay = retry_seconds(error.headers.get('Retry-After'), self.now())
                delay = max(5 * (attempt + 1), delay or 0)
            except (urllib.error.URLError, TimeoutError, OSError):
                # A timed-out POST may still finish. Never blindly replay it.
                raise RunnerError('Site request failed; checkpoint retained, no blind replay') from None
            except (json.JSONDecodeError, UnicodeDecodeError):
                raise RunnerError('Invalid Site JSON') from None
            if delay >= deadline - self.clock() - 3:
                raise RunnerError('Source backoff exceeds this run; checkpoint retained')
            self.sleep(delay)
        raise RunnerError('Retry limit reached')


def safe_summary(data):
    health = data.get('health') or {}
    return {**{k: data.get(k) for k in (
        'mode', 'done', 'next', 'total', 'emitted', 'skipped', 'busy', 'cooldown',
        'historyDownloads', 'batchesProcessed', 'driverElapsedMs', 'checked', 'performance')},
        'health': {k: health.get(k) for k in ('status', 'checked', 'total', 'counts', 'issues', 'newIssues')}}


def run(client, mode='preflight', budget=240, emit=lambda d: print(json.dumps(d, ensure_ascii=False), flush=True)):
    started = client.clock()
    if mode != 'preflight' and not in_session(client.now()):
        emit({'skipped': 'outside trading sessions', 'modelCalls': 0})
        return
    deadline = started + budget
    status = client.request('/api/alerts/status', deadline)
    pool = status.get('pool') or {}
    if status.get('settings', {}).get('intervalSeconds') != SCAN_INTERVAL_SECONDS:
        raise RunnerError('Site scan interval is not 300 seconds; finish backend upgrade first')
    today = client.now().astimezone(CN).date().isoformat()
    if mode == 'preflight':
        if 'external' not in status or not isinstance(status.get('settings', {}).get('enabled'), bool):
            raise RunnerError('Private Site access / external driver response invalid')
        emit({'mode': mode, 'accessVerified': True, 'poolReady': not pool.get('error') and pool.get('tradeDate') == today,
              'poolTotal': pool.get('total'), 'historyAsOf': pool.get('historyAsOf'),
              'sessionActive': pool.get('sessionActive') is True, 'backendIntervalSeconds': status.get('settings', {}).get('intervalSeconds'), 'modelCalls': 0,
              'notificationsSent': 0, 'scanPerformed': False})
        return
    if pool.get('error') or pool.get('tradeDate') != today:
        raise RunnerError('Trading calendar / precomputed pool not ready; no history collection started')
    if pool.get('sessionActive') is not True:
        emit({'skipped': 'Site calendar/session is inactive', 'modelCalls': 0})
        return
    if status.get('settings', {}).get('enabled') is not True:
        emit({'skipped': 'Site alerts are paused', 'modelCalls': 0})
        return
    if mode == 'live' and status.get('external', {}).get('config', {}).get('enabled') is not True:
        raise RunnerError('External live execution has not been enabled on the Site')
    emitted, calls, backoffs = 0, 0, 0
    previous_call_seconds, continuation = 0, False
    while True:
        # Reserve time for persisted-progress readback and the next five-minute job.
        if deadline - client.clock() < max(15, previous_call_seconds * 1.25 + 10):
            continuation = True
            break
        if not in_session(client.now()):
            break
        call_started = client.clock()
        data = client.request('/api/alerts/external-drive', deadline - 10, {'mode': mode})
        previous_call_seconds = max(0, client.clock() - call_started)
        calls += 1
        emitted += data.get('emitted') or 0
        emit(safe_summary(data))
        if data.get('error'):
            raise RunnerError('Backend failed; inspect the private Site status')
        if data.get('done') or data.get('skipped') or data.get('cooldown'):
            break
        if data.get('busy') or data.get('retryAt'):
            backoffs += 1
            delay = retry_seconds(data.get('retryAt'), client.now())
            if backoffs > 2 or delay is None or delay + 3 >= deadline - client.clock():
                raise RunnerError('Backend busy/backoff; checkpoint retained for next schedule')
            client.sleep(max(2, delay))
    # Read persisted progress; traversal completion does not imply healthy data.
    status = client.request('/api/alerts/status', deadline)
    saved = status.get('external', {}).get('lastRun') or {}
    if calls and saved.get('mode') != mode:
        raise RunnerError('External checkpoint readback failed')
    emit({'mode': mode, 'driverCalls': calls, 'emitted': emitted,
          'elapsedSeconds': round(client.clock() - started, 2), 'budgetSeconds': budget,
          'continuationPending': continuation and saved.get('done') is not True, 'modelCalls': 0,
          'checkpoint': safe_summary(saved)})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('preflight', 'shadow', 'live'), default='preflight')
    args = parser.parse_args()
    if args.mode != 'preflight' and not in_session(dt.datetime.now(CN)):
        print(json.dumps({'skipped': 'outside trading sessions', 'modelCalls': 0}))
        return 0
    if os.environ.get('ASHARE_SITE_ORIGIN', ORIGIN) != ORIGIN:
        raise RunnerError('Unexpected Site origin')
    token = os.environ.get('ASHARE_SITE_SERVICE_TOKEN', '')
    if not token:
        raise RunnerError('Missing ASHARE_SITE_SERVICE_TOKEN')
    run(Client(token), args.mode)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except RunnerError as error:
        print(json.dumps({'failed': str(error), 'modelCalls': 0}), file=sys.stderr)
        sys.exit(1)
