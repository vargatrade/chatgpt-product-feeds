"""Offline tests of the manual alarm fixture and routine monitor contract."""
import io
import json
import runpy
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import automation


class MonitorAlarm(unittest.TestCase):
    def test_manual_fixture_exits_once_with_exact_marker_and_no_network(self):
        script = str(SCRIPTS/'automation.py')
        with patch.object(sys, 'argv', [script, 'alarm-fixture']), \
             patch('urllib.request.build_opener', side_effect=AssertionError('Network must stay unused')) as network, \
             redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr, \
             self.assertRaises(SystemExit) as exit:
            runpy.run_path(script, run_name='__main__')
        self.assertEqual(exit.exception.code, 1)
        self.assertEqual(stderr.getvalue(), 'MCP_ALARM_TEST_12H\n')
        self.assertEqual(stdout.getvalue(), '')
        network.assert_not_called()

    def test_fixture_age_alone_causes_alarm(self):
        inspected = []

        def inspect(transport):
            observed = json.loads(transport(automation.BASE+'/health'))
            self.assertEqual(observed['status'], 'ok')
            self.assertIs(observed['stale'], False)
            checked = datetime.fromisoformat(observed['xml_checked_at'])
            age = datetime.now(timezone.utc) - checked
            self.assertTrue(timedelta(hours=13) <= age < timedelta(hours=13, seconds=5))
            inspected.append(observed)
            raise ValueError(automation.FRESHNESS_ERROR)

        with patch.object(automation, 'monitor', side_effect=inspect):
            automation.alarm_fixture()
        self.assertEqual(len(inspected), 1)

    def test_fixture_rejects_unexpected_failure_or_missing_alarm(self):
        with patch.object(automation, 'monitor', side_effect=ValueError('Unexpected public tool error')):
            with self.assertRaisesRegex(ValueError, 'Unexpected public tool error'):
                automation.alarm_fixture()
        with patch.object(automation, 'monitor', return_value={}):
            with self.assertRaisesRegex(AssertionError, 'Expected freshness alarm did not fire'):
                automation.alarm_fixture()

    def test_normal_monitor_still_accepts_fresh_catalog_and_checks_all_tools(self):
        tools = ('search_products', 'get_product', 'get_categories')
        snapshot = {'status': 'ok', 'stale': False, 'xml_checked_at': datetime.now(timezone.utc).isoformat()}
        calls = []

        def transport(url, body=None):
            if body is None:
                self.assertEqual(url, automation.BASE+'/health')
                return json.dumps(snapshot).encode()
            self.assertEqual(url, automation.BASE+'/mcp')
            params = body['params']
            if body['method'] == 'initialize':
                result = {}
            elif body['method'] == 'tools/list':
                result = {'tools': [{'name': name} for name in tools]}
            else:
                args = params['arguments']
                market = args.get('market', args.get('id', '').split(':')[0])
                domain, currency = ('kupteraz.sk', 'EUR') if market == 'SK' else ('svetpristroju.cz', 'CZK')
                name = params['name']
                calls.append((name, market))
                product = {'id': market+':sample', 'currency': currency, 'url': 'https://'+domain+'/sample'}
                content = {'search_products': {'products': [product]}, 'get_product': {'product': product},
                           'get_categories': {'categories': ['sample']}}
                result = {'structuredContent': content[name]}
            return json.dumps({'result': result}).encode()

        self.assertEqual(automation.monitor(transport=transport), snapshot)
        self.assertEqual(calls, [(tool, market) for market in ('SK', 'CZ') for tool in tools])


if __name__ == '__main__':
    unittest.main()
