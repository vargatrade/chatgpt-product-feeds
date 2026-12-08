"""Manually approved rollback exercise on the existing MCP Worker."""
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

from automation import ROOT, SourceHTTPFailure
from release import Platform, deployment_identity

WARNING_WINDOW = timedelta(hours=12)
JOB_RESERVE = timedelta(minutes=15)
VERIFY_WINDOW_SECONDS = 30
READ_MAX_SECONDS = 5
VERIFY_ATTEMPTS = 3
VERIFY_PAUSE_SECONDS = 5
SNAPSHOT_FIELDS = {'deployment_id', 'version_id', 'xml_checked_at', 'source_commit', 'catalog_counts'}


class RollbackStopped(RuntimeError):
    """The active deployment cannot safely be used for further writes."""


class PublicVerificationFailed(RuntimeError):
    """The expected deployment is owned, but public checks did not pass in time."""


def utc_now():
    return datetime.now(timezone.utc)


def timestamp(value):
    checked = datetime.fromisoformat(value)
    if checked.tzinfo is None:
        raise ValueError('Snapshot time must include a timezone')
    return checked


def deployment_ids(snapshot):
    return {key: snapshot[key] for key in ('deployment_id', 'version_id')}


def validate_plan(plan, now):
    if set(plan) != {'confirmation', 'a', 'b'} or plan['confirmation'] != 'B_TO_A_TO_B':
        raise ValueError('Explicit rollback confirmation required')
    for snapshot in (plan['a'], plan['b']):
        if set(snapshot) != SNAPSHOT_FIELDS:
            raise ValueError('Incomplete snapshot evidence')
        for value in deployment_ids(snapshot).values():
            if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', value):
                raise ValueError('Invalid deployment or version ID')
        if not re.fullmatch(r'[0-9a-f]{40}', snapshot['source_commit']):
            raise ValueError('Invalid source commit')
        counts = snapshot['catalog_counts']
        if set(counts) != {'SK', 'CZ'} or any(type(n) is not int or n < 100 for n in counts.values()):
            raise ValueError('Invalid catalog counts')
        require_fresh(snapshot, now, JOB_RESERVE)
    a, b = plan['a'], plan['b']
    if a['deployment_id'] == b['deployment_id'] or a['version_id'] == b['version_id']:
        raise ValueError('Two distinct deployments and versions required')
    if timestamp(a['xml_checked_at']) >= timestamp(b['xml_checked_at']):
        raise ValueError('B must have a newer catalog than A')
    return a, b


def require_fresh(snapshot, now, reserve=timedelta()):
    age = now - timestamp(snapshot['xml_checked_at'])
    if age < timedelta() or age + reserve >= WARNING_WINDOW:
        raise ValueError('Snapshot outside the rollback freshness window')


def verify_snapshot(platform, snapshot, active, contract, phase, record, clock, pause):
    deadline = clock() + VERIFY_WINDOW_SECONDS

    def read_timeout():
        remaining = deadline - clock()
        if remaining <= 0:
            raise TimeoutError('Rollback verification window ended')
        return min(READ_MAX_SECONDS, remaining)

    def confirm_ownership(attempt, check):
        try:
            observed = platform.active(timeout=read_timeout())
            read_timeout()  # A late response cannot confirm ownership.
        except Exception:
            record({'stage': 'verification_stopped', 'phase': phase, 'attempt': attempt,
                    'check': check, 'reason': 'ownership_unconfirmed'})
            raise RollbackStopped('Cannot confirm active deployment ownership; no further writes') from None
        if observed != active:
            record({'stage': 'verification_stopped', 'phase': phase, 'attempt': attempt,
                    'check': check, 'reason': 'deployment_changed'})
            raise RollbackStopped('Active deployment changed during verification; no further writes')

    for attempt in range(1, VERIFY_ATTEMPTS + 1):
        if clock() >= deadline:
            break
        confirm_ownership(attempt, 'ownership_before')
        check = 'health_read'
        try:
            initial = platform.health(timeout=read_timeout())
            read_timeout()
            check = 'health_identity'
            check_identity(initial, snapshot)
            check = 'mcp_checks'
            verified = platform.verify_once(initial['xml_checked_at'], contract, read_timeout)
            read_timeout()
            check = 'mcp_identity'
            check_identity(verified, snapshot)
        except Exception as exc:
            reason = 'deadline_exceeded' if clock() >= deadline else 'public_check_failed'
            detail = {'stage': 'verification_read_failed', 'phase': phase, 'attempt': attempt,
                      'check': check, 'reason': reason}
            if isinstance(exc, SourceHTTPFailure):
                detail['http_status'] = exc.status
            record(detail)
            if reason == 'deadline_exceeded':
                break
            if attempt < VERIFY_ATTEMPTS:
                pause(min(VERIFY_PAUSE_SECONDS, max(0, deadline - clock())))
        else:
            confirm_ownership(attempt, 'ownership_after')
            return
    raise PublicVerificationFailed('Public health, catalog identity or MCP checks did not pass in time')


def check_identity(health, snapshot):
    if (health['status'] != 'ok' or health['stale'] is not False
            or timestamp(health['xml_checked_at']) != timestamp(snapshot['xml_checked_at'])
            or health['source_commit'] != snapshot['source_commit']
            or health['catalog_counts'] != snapshot['catalog_counts']):
        raise ValueError('Unexpected public catalog identity')


def switch_from(platform, current, version, before_switch):
    try:
        active = platform.active()
    except Exception:
        raise RollbackStopped('Cannot confirm active deployment before switch; no write attempted') from None
    if active != current:
        raise RollbackStopped('Active deployment changed before switch; no write attempted')
    before_switch()
    try:
        # Use the deployment ID returned by this write to prove ownership.
        created_id = platform.switch(version)['id']
    except Exception:
        raise RollbackStopped('Switch result unknown; inspect active deployment before any further write') from None
    deployed = {'deployment_id': created_id, 'version_id': version}
    try:
        owned = bool(created_id) and created_id != current['deployment_id'] and platform.active() == deployed
    except Exception:
        owned = False
    if not owned:
        raise RollbackStopped('Cannot prove ownership of switched deployment; stop for manual review')
    return deployed


def drill(plan, platform, contract, now=utc_now, record=lambda value: None, *,
          clock=time.monotonic, pause=time.sleep):
    a, b = validate_plan(plan, now())
    history = platform.deployments()
    if [deployment_identity(item) for item in history[:2]] != [deployment_ids(b), deployment_ids(a)]:
        raise RollbackStopped('Expected B active and A immediately previous')
    verify_snapshot(platform, b, deployment_ids(b), contract, 'initial_b', record, clock, pause)
    record({'stage': 'verified_b_before', **deployment_ids(b)})

    def guard_a():
        checked = now()
        require_fresh(a, checked, JOB_RESERVE)
        require_fresh(b, checked, JOB_RESERVE)

    active_a = switch_from(platform, deployment_ids(b), a['version_id'], guard_a)
    record({'stage': 'switched_to_a', **active_a})
    try:
        verify_snapshot(platform, a, active_a, contract, 'switched_a', record, clock, pause)
    except PublicVerificationFailed:
        # Complete the planned return if we still own A and the known B is fresh.
        a_verified = False
        record({'stage': 'a_verification_failed', **active_a})
    else:
        a_verified = True
        record({'stage': 'verified_a', **active_a})

    restored_b = switch_from(platform, active_a, b['version_id'], lambda: require_fresh(b, now()))
    record({'stage': 'returned_to_b', **restored_b})
    try:
        verify_snapshot(platform, b, restored_b, contract, 'restored_b', record, clock, pause)
    except PublicVerificationFailed:
        raise RollbackStopped('Returned to B but public verification failed; stop for manual review') from None
    record({'stage': 'verified_b_after', **restored_b})
    if not a_verified:
        raise RollbackStopped('A verification failed; B was restored and verified')
    return {'result': 'rollback-test passed', 'b_before': deployment_ids(b), 'a': active_a, 'b_after': restored_b}


def enabled(env):
    return (env.get('MCP_ROLLBACK_TEST_ENABLED') == 'true' and env.get('MCP_DEPLOY_ENABLED') == 'false'
            and env.get('MCP_AUTOMATION_ENABLED') in (None, '', 'false')
            and env.get('MCP_MONITOR_ENABLED') in (None, '', 'false'))


if __name__ == '__main__':
    try:
        if not enabled(os.environ):
            raise ValueError('Rollback test requires explicit enable and inactive deploy, automation and monitor')
        raw = os.environ.get('MCP_ROLLBACK_PLAN', '')
        if not raw or len(raw) > 4000:
            raise ValueError('Rollback evidence is missing or oversized')
        plan = json.loads(raw)
        contract = json.loads((ROOT / 'test/tool-contract.json').read_text(encoding='utf-8'))
        result = drill(plan, Platform(), contract, record=lambda value: print(json.dumps(value), flush=True))
        print(json.dumps(result))
    except Exception as exc:
        # Do not log plans, credentials, response bodies, or untrusted values.
        detail = str(exc) if type(exc) in (RollbackStopped, PublicVerificationFailed) else type(exc).__name__
        print('MCP rollback test stopped: ' + detail, file=sys.stderr)
        sys.exit(1)
