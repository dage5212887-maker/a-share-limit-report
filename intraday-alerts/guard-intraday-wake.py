"""Bounded, read-only GitHub wake guard. No Site, market, or PushPlus calls.

Independent HTTP schedulers may dispatch repeatedly. Only an eligible wake
without an already acquired market session proceeds to the existing runner.
The scan job also keeps GitHub concurrency for simultaneous-wake races.
"""
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

CN = ZoneInfo('Asia/Shanghai')
REPOSITORY = 'dage5212887-maker/a-share-limit-report'
WORKFLOW = 'intraday-alerts.yml'


class WakeError(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise WakeError('GitHub redirect refused')


class GitHub:
    def __init__(self, token, opener=None):
        self.token = token
        self.opener = opener or urllib.request.build_opener(NoRedirect())

    def get(self, path):
        if not path.startswith('/repos/' + REPOSITORY + '/actions/'):
            raise WakeError('Unexpected GitHub path')
        request = urllib.request.Request('https://api.github.com' + path, headers={
            'Authorization': 'Bearer ' + self.token,
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
            'User-Agent': 'ashare-session-wake-guard',
        })
        try:
            with self.opener.open(request, timeout=10) as response:
                raw = response.read(1_000_001)
                if len(raw) > 1_000_000:
                    raise WakeError('Oversized GitHub response')
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise WakeError('Invalid GitHub response')
                return data
        except urllib.error.HTTPError as error:
            raise WakeError('GitHub wake check HTTP ' + str(error.code)) from None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            raise WakeError('GitHub wake check failed; no scan started') from None


def decide(now, mode, current_run, get):
    if mode not in ('preflight', 'shadow', 'live'):
        raise WakeError('Invalid wake mode')
    if mode == 'preflight':
        return {'start': True, 'mode': mode, 'reason': 'read-only preflight'}
    now = now.astimezone(CN)
    minute = now.hour * 60 + now.minute
    if now.weekday() >= 5 or not 550 <= minute <= 900:
        return {'start': False, 'mode': mode, 'reason': 'outside session wake window'}
    base = '/repos/' + REPOSITORY + '/actions/'
    listing = get(base + 'workflows/' + WORKFLOW + '/runs?status=in_progress&per_page=100')
    runs = listing.get('workflow_runs')
    if not isinstance(runs, list) or listing.get('total_count', 0) > 100:
        raise WakeError('Cannot verify active sessions')
    # All reads are bounded. A burst of wake jobs must not become API polling.
    others = [run for run in runs if str(run.get('id')) != str(current_run)]
    if len(others) > 12:
        raise WakeError('Too many simultaneous wakes; retry on next scheduled wake')
    for run in others:
        run_id = run.get('id')
        if not isinstance(run_id, int) or run_id <= 0:
            raise WakeError('Invalid workflow run identifier')
        jobs = get(base + 'runs/' + str(run_id) + '/jobs?per_page=100')
        if not isinstance(jobs.get('jobs'), list) or jobs.get('total_count', 0) > 100:
            raise WakeError('Cannot verify running jobs')
        for job in jobs['jobs']:
            name = job.get('name', '')
            # "scan" covers the runner that was acquired before this upgrade.
            market_job = name == 'scan' or name.startswith('Market session (')
            if market_job and job.get('status') == 'in_progress':
                return {'start': False, 'mode': mode, 'reason': 'existing market session',
                        'activeRunId': run_id}
    return {'start': True, 'mode': mode, 'reason': 'no active market session'}


def main():
    if os.environ.get('GITHUB_REPOSITORY') != REPOSITORY:
        raise WakeError('Unexpected repository')
    mode = os.environ.get('ALERT_MODE', 'preflight')
    api = GitHub(os.environ.get('GITHUB_TOKEN', ''))
    result = decide(dt.datetime.now(CN), mode, os.environ.get('GITHUB_RUN_ID'), api.get)
    print(json.dumps({**result, 'modelCalls': 0, 'scanPerformed': False}, ensure_ascii=False), flush=True)
    with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
        output.write('start=' + str(result['start']).lower() + '\nmode=' + mode + '\n')
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as output:
            output.write('Wake check: ' + result['reason'] + '. Model calls: 0.\n')
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except WakeError as error:
        print(json.dumps({'wakeFailed': str(error), 'scanPerformed': False, 'modelCalls': 0}), file=sys.stderr)
        sys.exit(1)
