"""Fail closed for scheduled production releases outside an approved two-slot pilot."""
import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


WORKFLOW = 'vargatrade/chatgpt-product-feeds/.github/workflows/mcp-refresh.yml@refs/heads/main'
SCHEDULE_HOURS = (2, 6, 10, 14, 18, 22)
WINDOW = timedelta(hours=1)
WRITE_RESERVE = timedelta(minutes=5)
FRESH_RETURN_RESERVE = timedelta(minutes=15)
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}')


class PilotDenied(ValueError):
    """Only fixed diagnostic categories are allowed in this exception."""


def utc_now():
    return datetime.now(timezone.utc)


def parse_plan_time(value):
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:17:00Z', value):
        raise PilotDenied('plan_time')
    return datetime.fromisoformat(value)


def parse_identity(value):
    if not isinstance(value, dict) or set(value) != {'version_id', 'deployment_id'}:
        raise PilotDenied('plan_identity')
    if not all(isinstance(part, str) and UUID.fullmatch(part) for part in value.values()):
        raise PilotDenied('plan_identity')
    return value


@dataclass(frozen=True)
class Permit:
    start: datetime
    expected: dict

    def check_time(self, now=None):
        now = utc_now() if now is None else now
        if not self.start <= now < self.start + WINDOW - WRITE_RESERVE:
            raise PilotDenied('outside_window_or_reserve')

    def check_baseline(self, active, health, now=None):
        now = utc_now() if now is None else now
        self.check_time(now)
        if active != self.expected:
            raise PilotDenied('unexpected_deployment')
        try:
            checked = datetime.fromisoformat(health['xml_checked_at'])
        except (KeyError, TypeError, ValueError):
            raise PilotDenied('invalid_baseline_time') from None
        if (checked.tzinfo is None or health.get('stale') is not False or health.get('status') != 'ok' or
                not -timedelta(minutes=5) <= now - checked <= timedelta(hours=12) - FRESH_RETURN_RESERVE):
            raise PilotDenied('baseline_not_fresh_for_recovery')


def require_permit(env=None, now=None):
    env = os.environ if env is None else env
    if (env.get('GITHUB_EVENT_NAME') != 'schedule' or env.get('GITHUB_RUN_ATTEMPT') != '1' or
            env.get('GITHUB_WORKFLOW_REF') != WORKFLOW):
        raise PilotDenied('event_workflow_or_attempt')
    try:
        plan = json.loads(env['MCP_AUTOMATION_PILOT'])
    except (KeyError, ValueError, RecursionError):
        raise PilotDenied('missing_or_invalid_plan') from None
    if not isinstance(plan, dict) or set(plan) != {'first', 'second', 'baseline', 'receipt'}:
        raise PilotDenied('plan_shape')
    slots = (plan['first'], plan['second'])
    if any(not isinstance(slot, dict) or set(slot) != {'run_number', 'start_utc'} or
           type(slot['run_number']) is not int or not 1 <= slot['run_number'] < 10**12 for slot in slots):
        raise PilotDenied('plan_slot')
    first, second = slots
    try:
        start, next_start = (parse_plan_time(slot['start_utc']) for slot in slots)
    except ValueError:
        raise PilotDenied('plan_time') from None
    if (start.hour not in SCHEDULE_HOURS or next_start != start + timedelta(hours=4) or
            second['run_number'] != first['run_number'] + 1):
        raise PilotDenied('plan_sequence')

    initial = parse_identity(plan['baseline'])
    run_number = env.get('GITHUB_RUN_NUMBER')
    if run_number == str(first['run_number']):
        permit = Permit(start, initial)
    elif run_number == str(second['run_number']):
        receipt = plan['receipt']
        if not isinstance(receipt, dict) or set(receipt) != {'first_run_number', 'deployment'}:
            raise PilotDenied('first_release_not_cleared')
        if receipt['first_run_number'] != first['run_number']:
            raise PilotDenied('first_release_not_cleared')
        previous = parse_identity(receipt['deployment'])
        if previous['deployment_id'] == initial['deployment_id'] or previous['version_id'] == initial['version_id']:
            raise PilotDenied('first_release_not_cleared')
        permit = Permit(next_start, previous)
    else:
        raise PilotDenied('run_not_allowed')
    permit.check_time(now)
    return permit


if __name__ == '__main__':
    try:
        require_permit()
    except PilotDenied as exc:
        print('MCP pilot denied: '+str(exc), file=sys.stderr)
        sys.exit(1)
    print('MCP pilot admission passed')
