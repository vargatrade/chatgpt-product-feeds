"""Offline rollback exercise using a fake platform. No credentials or requests."""
import copy
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from rollback_drill import drill, enabled, validate_plan
from automation import monitor

NOW = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
A_ID = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
B_ID = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
A_DEPLOYMENT = '11111111-1111-1111-1111-111111111111'
B_DEPLOYMENT = '22222222-2222-2222-2222-222222222222'
CONTRACT = [{'name': 'search_products'}, {'name': 'get_product'}, {'name': 'get_categories'}]


def snapshot(version, deployment, hours, commit):
    return {'version_id': version, 'deployment_id': deployment, 'source_commit': commit * 40,
            'catalog_counts': {'SK': 223, 'CZ': 223}, 'xml_checked_at': (NOW - timedelta(hours=hours)).isoformat()}


def same_time(value, offset):
    return datetime.fromisoformat(value).astimezone(timezone(timedelta(hours=offset))).isoformat()


class FakePlatform:
    def __init__(self, plan):
        self.snapshots = {plan['a']['version_id']: copy.deepcopy(plan['a']), plan['b']['version_id']: copy.deepcopy(plan['b'])}
        self.history = [self.resource(plan[key]['version_id'], plan[key]['deployment_id']) for key in ('b', 'a')]
        self.switches = []
        self.visits = []
        self.reject_check = None
        self.lost_response = None
        self.competing_switch = False
        self.refuse_return = False

    @staticmethod
    def resource(version, deployment):
        return {'id': deployment, 'versions': [{'version_id': version, 'percentage': 100}]}

    def deployments(self):
        return self.history

    def active(self):
        active = self.history[0]
        return {'deployment_id': active['id'], 'version_id': active['versions'][0]['version_id']}

    def health(self):
        version = self.active()['version_id']
        value = copy.deepcopy(self.snapshots[version])
        return {**value, 'status': 'ok', 'stale': False}

    def verify(self, checked, expected_contract):
        active = self.active()['version_id']
        self.visits.append(active)
        assert expected_contract == CONTRACT
        if self.reject_check == active:
            raise RuntimeError('Test postcheck failure')
        health = self.health()
        assert checked == health['xml_checked_at']
        if self.competing_switch and active == A_ID:
            self.history.insert(0, self.resource(A_ID, '99999999-9999-9999-9999-999999999999'))
        return health

    def switch(self, version):
        self.switches.append(version)
        if self.refuse_return and version == B_ID:
            raise RuntimeError('Test switch rejected')
        identifier = f'{len(self.switches)+3:08d}-3333-3333-3333-333333333333'
        self.history.insert(0, self.resource(version, identifier))
        if self.lost_response == version:
            raise RuntimeError('Test response lost after commit')
        return {'id': identifier}


class RollbackDrill(unittest.TestCase):
    def setUp(self):
        self.plan = {'confirmation': 'B_TO_A_TO_B', 'a': snapshot(A_ID, A_DEPLOYMENT, 2, 'a'),
                     'b': snapshot(B_ID, B_DEPLOYMENT, 1, 'b')}
        self.platform = FakePlatform(self.plan)
        self.evidence = []

    def run_drill(self, now=lambda: NOW):
        return drill(self.plan, self.platform, CONTRACT, now=now, record=self.evidence.append)

    def test_runs_b_to_a_to_b_with_exact_checks_and_new_ids(self):
        self.platform.snapshots[A_ID]['xml_checked_at'] = same_time(self.plan['a']['xml_checked_at'], 1)
        result = self.run_drill()
        self.assertEqual(self.platform.switches, [A_ID, B_ID])
        self.assertEqual(self.platform.visits, [B_ID, A_ID, B_ID])
        self.assertEqual(result['b_before']['deployment_id'], B_DEPLOYMENT)
        self.assertEqual(result['b_after'], self.platform.active())
        self.assertNotEqual(result['b_after']['deployment_id'], B_DEPLOYMENT)
        self.assertEqual(self.evidence[-1]['stage'], 'verified_b_after')

    def test_repeated_plan_cannot_switch_again(self):
        self.run_drill()
        with self.assertRaisesRegex(RuntimeError, 'Expected B active'):
            self.run_drill()
        self.assertEqual(self.platform.switches, [A_ID, B_ID])

    def test_rejects_malformed_or_equivalent_version_ids(self):
        for invalid in ('wrong-id', B_ID):
            with self.subTest(version=invalid):
                self.plan['a']['version_id'] = invalid
                with self.assertRaises(ValueError):
                    self.run_drill()
        self.assertEqual(self.platform.switches, [])

    def test_rejects_absent_confirmation(self):
        self.plan['confirmation'] = ''
        with self.assertRaises(ValueError):
            self.run_drill()
        self.assertEqual(self.platform.switches, [])

    def test_age_reserve_blocks_stale_or_almost_stale_a(self):
        self.plan['a']['xml_checked_at'] = (NOW - timedelta(hours=11, minutes=50)).isoformat()
        with self.assertRaisesRegex(ValueError, 'freshness window'):
            self.run_drill()
        self.assertEqual(self.platform.switches, [])

    def test_rejects_future_timestamp(self):
        self.plan['b']['xml_checked_at'] = (NOW + timedelta(minutes=1)).isoformat()
        with self.assertRaisesRegex(ValueError, 'freshness window'):
            self.run_drill()
        self.assertEqual(self.platform.switches, [])

    def test_rejects_wrong_predecessor_and_split_traffic(self):
        original = self.platform.history[1]
        self.platform.history[1] = self.platform.resource(A_ID, '00000000-0000-0000-0000-000000000000')
        with self.assertRaisesRegex(RuntimeError, 'Expected B active'):
            self.run_drill()
        self.platform.history[1] = original
        self.platform.history[0]['versions'][0]['percentage'] = 95
        with self.assertRaisesRegex(ValueError, 'Split deployments'):
            self.run_drill()
        self.assertEqual(self.platform.switches, [])

    def test_rejects_wrong_b_catalog_before_switching(self):
        self.platform.snapshots[B_ID]['catalog_counts']['CZ'] = 224
        with self.assertRaisesRegex(ValueError, 'Unexpected public catalog identity'):
            self.run_drill()
        self.assertEqual(self.platform.switches, [])

    def test_failed_a_check_returns_to_verified_b_and_marks_failure(self):
        self.platform.reject_check = A_ID
        with self.assertRaisesRegex(RuntimeError, 'B was restored and verified'):
            self.run_drill()
        self.assertEqual(self.platform.switches, [A_ID, B_ID])
        self.assertEqual(self.evidence[-1]['stage'], 'verified_b_after')

    def test_unexpected_a_identity_returns_to_verified_b(self):
        self.platform.snapshots[A_ID]['source_commit'] = 'f' * 40
        with self.assertRaisesRegex(RuntimeError, 'A verification failed'):
            self.run_drill()
        self.assertEqual(self.platform.switches, [A_ID, B_ID])

    def test_never_overwrites_same_version_deployed_by_someone_else(self):
        self.platform.competing_switch = True
        with self.assertRaisesRegex(RuntimeError, 'changed before switch'):
            self.run_drill()
        self.assertEqual(self.platform.switches, [A_ID])

    def test_lost_a_switch_response_never_retries_or_guesses_ownership(self):
        self.platform.lost_response = A_ID
        with self.assertRaisesRegex(RuntimeError, 'Switch result unknown'):
            self.run_drill()
        self.assertEqual(self.platform.switches, [A_ID])

    def test_lost_b_switch_response_never_retries(self):
        self.platform.lost_response = B_ID
        with self.assertRaisesRegex(RuntimeError, 'Switch result unknown'):
            self.run_drill()
        self.assertEqual(self.platform.switches, [A_ID, B_ID])

    def test_stale_b_cannot_be_restored(self):
        dates = iter((NOW, NOW, NOW, NOW + timedelta(hours=12)))
        with self.assertRaisesRegex(ValueError, 'freshness window'):
            self.run_drill(now=lambda: next(dates))
        self.assertEqual(self.platform.switches, [A_ID])

    def test_flags_are_fail_closed(self):
        valid = {'MCP_ROLLBACK_TEST_ENABLED': 'true', 'MCP_DEPLOY_ENABLED': 'false'}
        self.assertTrue(enabled(valid))
        for flag, setting in [('MCP_ROLLBACK_TEST_ENABLED', ''), ('MCP_DEPLOY_ENABLED', 'true'),
                              ('MCP_AUTOMATION_ENABLED', 'true'), ('MCP_MONITOR_ENABLED', 'true')]:
            with self.subTest(flag=flag):
                self.assertFalse(enabled({**valid, flag: setting}))

    def test_bad_evidence_counts_fail_before_platform_interaction(self):
        self.plan['a']['catalog_counts']['CZ'] = True
        with self.assertRaisesRegex(ValueError, 'Invalid catalog counts'):
            validate_plan(self.plan, NOW)
        self.assertEqual(self.platform.switches, [])

    def test_monitor_rejects_contract_changes_with_same_tool_names(self):
        seen = []

        def transport(url, body=None):
            if body is None:
                return json.dumps({'status': 'ok', 'stale': False,
                                   'xml_checked_at': datetime.now(timezone.utc).isoformat()}).encode()
            seen.append(body['method'])
            if body['method'] == 'initialize':
                result = {'capabilities': {'tools': {}}}
            else:
                result = {'tools': [{**tool, 'description': 'changed'} for tool in CONTRACT]}
            return json.dumps({'result': result}).encode()

        with self.assertRaisesRegex(ValueError, 'Public MCP tool contract changed'):
            monitor(transport=transport, expected_contract=CONTRACT)
        self.assertEqual(seen, ['initialize', 'tools/list'])


if __name__ == '__main__':
    unittest.main()
