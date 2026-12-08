"""Offline checks for exact ownership and confirmation of a restored catalog."""
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'scripts'))
import release

OLD = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
NEW = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
OLD_DEPLOYMENT = '11111111-1111-1111-1111-111111111111'
NEW_DEPLOYMENT = '22222222-2222-2222-2222-222222222222'
RESTORE_DEPLOYMENT = '33333333-3333-3333-3333-333333333333'
FOREIGN_DEPLOYMENT = '99999999-9999-9999-9999-999999999999'


def owned(version, deployment):
    return {'version_id': version, 'deployment_id': deployment}


def catalog(checked, commit):
    return {'xml_checked_at': checked.isoformat(), 'source_commit': commit*40,
            'catalog_counts': {'SK': 223, 'CZ': 223},
            'products': [{'market': market, 'xml_matches': True} for market in ('SK', 'CZ') for _ in range(223)]}


class Platform:
    def __init__(self):
        now = datetime.now(timezone.utc)
        self.old = catalog(now-timedelta(hours=25), 'a')
        self.new = catalog(now-timedelta(minutes=1), 'b')
        self.current = owned(OLD, OLD_DEPLOYMENT)
        self.switches = []
        self.restore_reads = 0
        self.restored_lag = 0
        self.reject_new = False
        self.lose_response = None
        self.foreign_on_switch = None
        self.foreign_on_verify = False
        self.foreign_after_restore_read = False
        self.invalid_receipt = None

    def active(self, *, timeout=45):
        return self.current.copy()

    def health(self, *, timeout=45):
        if self.switches == [NEW, OLD]:
            self.restore_reads += 1
            if self.foreign_after_restore_read:
                self.current = owned(OLD, FOREIGN_DEPLOYMENT)
            if self.restore_reads <= self.restored_lag:
                return self.new
        return self.old if self.current['version_id'] == OLD else self.new

    def upload(self, candidate):
        return NEW

    def switch(self, version):
        self.switches.append(version)
        deployment = NEW_DEPLOYMENT if version == NEW else RESTORE_DEPLOYMENT
        self.current = owned(version, FOREIGN_DEPLOYMENT if version == self.foreign_on_switch else deployment)
        if version == self.lose_response:
            raise OSError('private transport detail')
        if version == self.invalid_receipt:
            return {'id': 'invalid'}
        return {'id': deployment}

    def verify(self, checked):
        assert checked == self.new['xml_checked_at']
        if self.foreign_on_verify:
            self.current = owned(NEW, FOREIGN_DEPLOYMENT)
        if self.reject_new:
            raise ValueError('private postcheck detail')


class ReleaseOwnership(unittest.TestCase):
    def setUp(self):
        self.platform = Platform()
        self.elapsed = 0

    def advance(self, seconds):
        self.elapsed += seconds

    def deploy(self):
        def read(path, **kwargs):
            if path.name == 'manifest.json':
                return json.dumps({'baseline': release.identity(self.platform.old)})
            if path.name == 'catalog.json':
                return json.dumps(self.platform.new)
            raise AssertionError('Unexpected fixture read')

        verify_restored = release.verify_restored
        with patch.object(Path, 'read_text', read), patch.object(release, 'verify_restored', side_effect=
                lambda *args: verify_restored(*args, clock=lambda: self.elapsed, pause=self.advance)):
            return release.deploy(Path('offline-release-fixture'), self.platform, lambda *_: None)

    def test_success_confirms_exact_current_id(self):
        result = self.deploy()
        self.assertEqual(result, {'result': 'deployed', 'previous_version': OLD, 'version': NEW})
        self.assertEqual(self.platform.current, owned(NEW, NEW_DEPLOYMENT))
        self.assertEqual(self.platform.switches, [NEW])

    def test_transient_restore_confirms_exact_expired_snapshot(self):
        self.platform.reject_new = True
        self.platform.restored_lag = 1
        with self.assertRaisesRegex(RuntimeError, 'exact previous version restored'):
            self.deploy()
        self.assertEqual(self.platform.current, owned(OLD, RESTORE_DEPLOYMENT))
        self.assertEqual(self.platform.switches, [NEW, OLD])
        self.assertEqual(self.platform.restore_reads, 2)

    def test_persistent_mismatch_is_reported_without_more_switches(self):
        self.platform.reject_new = True
        self.platform.restored_lag = 4
        with self.assertRaisesRegex(RuntimeError, 'restored catalog identity not confirmed'):
            self.deploy()
        self.assertEqual(self.platform.restore_reads, 3)
        self.assertEqual(self.platform.switches, [NEW, OLD])

    def test_unacknowledged_candidate_switch_cannot_grant_rollback_ownership(self):
        self.platform.lose_response = NEW
        with self.assertRaisesRegex(RuntimeError, 'Switch result unknown'):
            self.deploy()
        self.assertEqual(self.platform.switches, [NEW])

    def test_invalid_deployment_id_cannot_grant_ownership(self):
        self.platform.invalid_receipt = NEW
        with self.assertRaisesRegex(RuntimeError, 'did not provide a new deployment ID'):
            self.deploy()
        self.assertEqual(self.platform.switches, [NEW])

    def test_same_version_foreign_deployment_cannot_be_rolled_back(self):
        self.platform.foreign_on_verify = True
        self.platform.reject_new = True
        with self.assertRaisesRegex(RuntimeError, 'Active deployment changed'):
            self.deploy()
        self.assertEqual(self.platform.switches, [NEW])
        self.assertEqual(self.platform.current, owned(NEW, FOREIGN_DEPLOYMENT))

    def test_foreign_candidate_is_not_accepted_as_success(self):
        self.platform.foreign_on_verify = True
        with self.assertRaisesRegex(RuntimeError, 'Active deployment changed'):
            self.deploy()
        self.assertEqual(self.platform.switches, [NEW])

    def test_foreign_restore_of_same_version_is_not_confirmed(self):
        self.platform.reject_new = True
        self.platform.foreign_on_switch = OLD
        with self.assertRaisesRegex(RuntimeError, 'Active deployment changed'):
            self.deploy()
        self.assertEqual(self.platform.switches, [NEW, OLD])
        self.assertEqual(self.platform.restore_reads, 0)

    def test_restored_health_read_cannot_hide_ownership_change(self):
        self.platform.reject_new = True
        self.platform.foreign_after_restore_read = True
        with self.assertRaisesRegex(RuntimeError, 'Active deployment changed'):
            self.deploy()
        self.assertEqual(self.platform.switches, [NEW, OLD])

    def test_unacknowledged_rollback_is_not_retried(self):
        self.platform.reject_new = True
        self.platform.lose_response = OLD
        with self.assertRaisesRegex(RuntimeError, 'Switch result unknown'):
            self.deploy()
        self.assertEqual(self.platform.switches, [NEW, OLD])

    def test_late_health_response_does_not_confirm_restoration(self):
        self.platform.current = owned(OLD, RESTORE_DEPLOYMENT)
        original_health = self.platform.health

        def late_read(*, timeout=45):
            self.advance(31)
            return original_health(timeout=timeout)

        with patch.object(self.platform, 'health', side_effect=late_read):
            with self.assertRaisesRegex(RuntimeError, 'not confirmed before deadline'):
                release.verify_restored(self.platform, self.platform.current, self.platform.old,
                                        clock=lambda: self.elapsed, pause=self.advance)
        self.assertEqual(self.platform.switches, [])


if __name__ == '__main__':
    unittest.main()
