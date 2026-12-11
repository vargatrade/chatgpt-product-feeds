"""Offline tests for schedule admission, bounded writes and release integration."""
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import pilot_guard as guard
import release
from test_release_ownership import (
    FOREIGN_DEPLOYMENT, NEW, NEW_DEPLOYMENT, OLD, OLD_DEPLOYMENT, Platform, catalog, owned,
)


START = datetime.fromisoformat('2026-12-11T10:17:00Z')
FIRST = 450
SECOND = 451
BASELINE = owned(OLD, OLD_DEPLOYMENT)
NEW_BASELINE = owned(NEW, NEW_DEPLOYMENT)


class AdmissionTests(unittest.TestCase):
    def setUp(self):
        self.plan = {
            'first': {'run_number': FIRST, 'start_utc': '2026-12-11T10:17:00Z'},
            'second': {'run_number': SECOND, 'start_utc': '2026-12-11T14:17:00Z'},
            'baseline': BASELINE,
            'receipt': None,
        }
        self.env = {
            'GITHUB_EVENT_NAME': 'schedule',
            'GITHUB_RUN_ATTEMPT': '1',
            'GITHUB_WORKFLOW_REF': guard.WORKFLOW,
            'GITHUB_RUN_NUMBER': str(FIRST),
        }

    def permit(self, now=START, run_number=FIRST):
        return guard.require_permit({
            **self.env, 'MCP_AUTOMATION_PILOT': json.dumps(self.plan),
            'GITHUB_RUN_NUMBER': str(run_number),
        }, now)

    def clear_second(self):
        self.plan['receipt'] = {'first_run_number': FIRST, 'deployment': NEW_BASELINE}

    def test_exactly_two_run_numbers_and_first_attempt_only(self):
        self.clear_second()
        admitted = []
        for attempt in ('1', '2'):
            self.env['GITHUB_RUN_ATTEMPT'] = attempt
            for number in range(FIRST - 20, SECOND + 20):
                for start in (START, START + timedelta(hours=4)):
                    try:
                        self.permit(start, number)
                    except guard.PilotDenied:
                        continue
                    admitted.append((attempt, number, start))
        self.assertEqual(admitted, [('1', FIRST, START), ('1', SECOND, START + timedelta(hours=4))])

    def test_no_plan_or_invalid_document(self):
        for payload in (None, '', '{'):
            with self.subTest(payload=payload):
                env = self.env if payload is None else {**self.env, 'MCP_AUTOMATION_PILOT': payload}
                with self.assertRaisesRegex(guard.PilotDenied, 'missing_or_invalid_plan'):
                    guard.require_permit(env, START)

    def test_rejects_manual_and_wrong_workflow(self):
        for key, value in (('GITHUB_EVENT_NAME', 'workflow_dispatch'), ('GITHUB_WORKFLOW_REF', 'other@refs/heads/main')):
            with self.subTest(key=key), patch.dict(self.env, {key: value}):
                with self.assertRaisesRegex(guard.PilotDenied, 'event_workflow_or_attempt'):
                    self.permit()

    def test_rejects_early_expired_late_and_cross_slot_starts(self):
        offsets = (timedelta(seconds=-1), timedelta(minutes=55), timedelta(hours=1), timedelta(hours=4))
        for offset in offsets:
            with self.subTest(offset=offset):
                with self.assertRaisesRegex(guard.PilotDenied, 'outside_window_or_reserve'):
                    self.permit(START + offset)
        self.assertEqual(self.permit(START + timedelta(minutes=54, seconds=59)).expected, BASELINE)

    def test_slot_two_denied_if_first_missing_failed_or_uncleared(self):
        with self.assertRaisesRegex(guard.PilotDenied, 'first_release_not_cleared'):
            self.permit(START + timedelta(hours=4), SECOND)
        self.plan['receipt'] = {'first_run_number': FIRST, 'deployment': BASELINE}
        with self.assertRaisesRegex(guard.PilotDenied, 'first_release_not_cleared'):
            self.permit(START + timedelta(hours=4), SECOND)

    def test_slot_two_binds_to_exact_receipt(self):
        self.clear_second()
        start = START + timedelta(hours=4)
        permit = self.permit(start, SECOND)
        health = {'status': 'ok', 'stale': False, 'xml_checked_at': START.isoformat()}
        permit.check_baseline(NEW_BASELINE, health, start)
        with self.assertRaisesRegex(guard.PilotDenied, 'unexpected_deployment'):
            permit.check_baseline(owned(NEW, FOREIGN_DEPLOYMENT), health, start)

    def test_rejects_nonconsecutive_or_drifted_slots(self):
        for second in ({'run_number': SECOND + 1, 'start_utc': '2026-12-11T14:17:00Z'},
                       {'run_number': SECOND, 'start_utc': '2026-12-11T18:17:00Z'},
                       {'run_number': SECOND, 'start_utc': '2026-12-11T14:17:00+01:00'}):
            with self.subTest(second=second), patch.dict(self.plan, {'second': second}):
                with self.assertRaises(guard.PilotDenied):
                    self.permit()

    def test_freshness_requires_a_safe_return_margin(self):
        permit = self.permit()
        for age in (timedelta(hours=12), timedelta(hours=12, days=1), -timedelta(minutes=6)):
            with self.subTest(age=age):
                health = {'status': 'ok', 'stale': False, 'xml_checked_at': (START-age).isoformat()}
                with self.assertRaisesRegex(guard.PilotDenied, 'baseline_not_fresh_for_recovery'):
                    permit.check_baseline(BASELINE, health, START)


class PilotReleaseTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)
        self.platform = Platform()
        self.platform.old = {**catalog(self.now - timedelta(hours=1), 'a'), 'status': 'ok', 'stale': False}
        self.permit = guard.Permit(self.now, BASELINE)
        self.uploaded = []
        self.verification = []

    def deploy(self, advance_upload=False, advance_ownership=False, fail_postchecks=False):
        def read(path, **kwargs):
            if path.name == 'manifest.json':
                return json.dumps({'baseline': release.identity(self.platform.old)})
            return json.dumps(self.platform.new)

        def upload(path, *, timeout):
            self.uploaded.append(timeout)
            if advance_upload:
                self.now += timedelta(hours=1)
            return NEW

        snapshot = self.platform.active
        read_count = 0

        def active(**kwargs):
            nonlocal read_count
            read_count += 1
            if advance_ownership and read_count == 3:
                self.now += timedelta(hours=1)
            return snapshot(**kwargs)

        def verify(checked, *, timeout):
            self.verification.append((checked, timeout))
            if fail_postchecks:
                self.now += timedelta(hours=1)
                raise ValueError('simulated postcheck failure')

        with (patch.object(guard, 'utc_now', lambda: self.now), patch.object(Path, 'read_text', read),
              patch.object(self.platform, 'upload', upload), patch.object(self.platform, 'active', active),
              patch.object(self.platform, 'verify', verify)):
            return release.deploy(Path('offline-release-fixture'), self.platform, lambda *_: None, pilot=self.permit)

    def test_success_reports_exact_new_deployment_for_receipt(self):
        result = self.deploy()
        self.assertEqual(self.uploaded, [120])
        self.assertEqual(self.verification, [(self.platform.new['xml_checked_at'], 60)])
        self.assertEqual(self.platform.switches, [NEW])
        self.assertEqual(result['deployment_id'], NEW_DEPLOYMENT)

    def test_expired_after_validation_blocks_upload(self):
        self.now += timedelta(hours=1)
        with self.assertRaisesRegex(guard.PilotDenied, 'outside_window'):
            self.deploy()
        self.assertEqual(self.uploaded, [])
        self.assertEqual(self.platform.switches, [])

    def test_time_rechecked_even_after_last_ownership_read(self):
        with self.assertRaisesRegex(guard.PilotDenied, 'outside_window'):
            self.deploy(advance_ownership=True)
        self.assertEqual(self.uploaded, [120])
        self.assertEqual(self.platform.switches, [])

    def test_timeout_during_upload_blocks_traffic_switch(self):
        with self.assertRaisesRegex(guard.PilotDenied, 'outside_window'):
            self.deploy(advance_upload=True)
        self.assertEqual(self.uploaded, [120])
        self.assertEqual(self.platform.switches, [])

    def test_owned_recovery_allowed_if_postchecks_fail_at_cutoff(self):
        with self.assertRaisesRegex(RuntimeError, 'exact previous version restored'):
            self.deploy(fail_postchecks=True)
        self.assertEqual(self.platform.switches, [NEW, OLD])


if __name__ == '__main__':
    unittest.main()
