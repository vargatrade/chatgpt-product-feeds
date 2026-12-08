"""MCP release preparation and bounded monitoring. No credentials required here.

The production catalog is never overwritten by preparation. Failed runs retain
their evidence locally; GitHub runners are ephemeral and upload no artifacts.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from urllib.parse import urlsplit

from prepare_catalog import build, release_guard

ROOT = Path(__file__).resolve().parents[1]
BASE = 'https://varga-trade-product-mcp.vargatrade.workers.dev'
REPO = 'vargatrade/chatgpt-product-feeds'
LIMIT = 16 * 1024 * 1024
FRESHNESS_ERROR = 'Catalog unavailable, expired or older than warning threshold'
SOURCES = {
    'kupteraz': 'https://www.kupteraz.sk/fotky3776/xml/google_nakupy.xml',
    'svetpristroju': 'https://www.svetpristroju.cz/fotky16797/xml/google_nakupy.xml',
}
BOOTSTRAP = {'xml_checked_at': '2026-11-28T06:54:59.9361992Z',
             'source_commit': 'd3fc76c0f3bea69d826092baa68a094c091cd2dd',
             'catalog_counts': {'SK': 242, 'CZ': 242}}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('Unexpected source redirect')


class SourceHTTPFailure(RuntimeError):
    def __init__(self, status):
        super().__init__('Source HTTP request failed')
        self.status = status


class CommandFailure(RuntimeError):
    def __init__(self, returncode):
        super().__init__('Local command failed')
        self.returncode = returncode


def checked(phase, source, action, *args):
    try:
        return action(*args)
    except Exception as exc:
        # Phase and source are fixed call-site labels, never a URL or argument.
        detail = {'phase': phase, 'source': source}
        if isinstance(exc, SourceHTTPFailure):
            detail['http_status'] = exc.status
        if isinstance(exc, CommandFailure):
            detail['return_code'] = exc.returncode
        print('MCP prepare diagnostic: ' + json.dumps(detail), file=sys.stderr, flush=True)
        raise


def fetch(url, body=None, *, timeout=45):
    host = urlsplit(url).hostname
    if urlsplit(url).scheme != 'https' or host not in {
        'www.kupteraz.sk', 'www.svetpristroju.cz', 'api.github.com',
        'raw.githubusercontent.com', urlsplit(BASE).hostname,
    }:
        raise ValueError('Network destination not allowed')
    headers = {'User-Agent': 'VargaTrade-MCP-refresh/1', 'Cache-Control': 'no-cache'}
    if body is not None:
        headers.update({'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'})
    req = Request(url, data=json.dumps(body).encode() if body is not None else None, headers=headers)
    try:
        response = build_opener(NoRedirect).open(req, timeout=timeout)
    except HTTPError as exc:
        # Expired health is still valid baseline evidence, never fresh data.
        if exc.code == 503 and url.startswith(BASE + '/health'):
            response = exc
        else:
            raise SourceHTTPFailure(exc.code) from None
    with response:
        data = response.read(LIMIT + 1)
    if not data or len(data) > LIMIT:
        raise ValueError('Empty or oversized source')
    return data


def read_json(url, transport=fetch):
    return json.loads(transport(url))


def baseline(health):
    if 'catalog_counts' not in health:
        if any(health.get(k) != BOOTSTRAP[k] for k in ('xml_checked_at', 'source_commit')):
            raise ValueError('Unknown legacy baseline: manual review required')
        return {**health, 'catalog_counts': BOOTSTRAP['catalog_counts']}
    counts = health['catalog_counts']
    if set(counts) != {'SK', 'CZ'} or any(type(v) is not int or v < 100 for v in counts.values()):
        raise ValueError('Invalid baseline counts')
    return health


def identity(health):
    return {k: baseline(health)[k] for k in ('xml_checked_at', 'source_commit', 'catalog_counts')}


def run(args, cwd):
    # No shell and no untrusted feed content in command arguments or logs.
    env = {k:v for k,v in os.environ.items() if k not in {
        'CLOUDFLARE_API_TOKEN', 'CLOUDFLARE_API_KEY', 'CLOUDFLARE_EMAIL'}}
    env.update({'WRANGLER_SEND_METRICS':'false',
                'WRANGLER_WRITE_LOGS':'false', 'WRANGLER_LOG_SANITIZE':'true',
                'XDG_CONFIG_HOME':str(Path(cwd).resolve().parent/'wrangler-local-config')})
    result = subprocess.run(args, cwd=cwd, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if result.returncode:
        raise CommandFailure(result.returncode)


def prepare(work, repository_root, transport=fetch, command=run):
    work = Path(work).resolve()
    if work.exists():
        raise ValueError('Use a new isolated run directory; never overwrite a previous candidate')
    work.mkdir(parents=True)
    inputs, expected, candidate = (work / p for p in ('inputs', 'expected', 'candidate'))
    inputs.mkdir(); expected.mkdir(); candidate.mkdir()
    old = baseline(checked('fetch', 'production-health', read_json, BASE + '/health', transport))
    (work / 'baseline.json').write_text(json.dumps(old), encoding='utf-8')
    metadata = checked('fetch', 'github-main', read_json,
                       'https://api.github.com/repos/' + REPO + '/commits/main', transport)
    commit = metadata['sha']
    if len(commit) != 40 or any(c not in '0123456789abcdef' for c in commit):
        raise ValueError('Invalid source commit')
    captures = []
    for shop, url in SOURCES.items():
        # Record request start, so a slow download cannot make evidence younger.
        captures.append(datetime.now(timezone.utc))
        (inputs / (shop + '.xml')).write_bytes(checked('fetch-xml', shop, transport, url))
        csv_url = f'https://raw.githubusercontent.com/{REPO}/{commit}/feeds/{shop}-chatgpt.csv'
        (inputs / (shop + '.csv')).write_bytes(checked('fetch-csv', shop, transport, csv_url))
        converter = 'convert_feed.py' if shop == 'kupteraz' else 'convert_svetpristroju.py'
        checked('convert', shop, command,
                [sys.executable, str(Path(repository_root).resolve()/converter),
                 '--source', str(inputs/(shop+'.xml')), '--output', str(expected/(shop+'.csv')),
                 '--report', str(expected/(shop+'-report.json'))], repository_root)
    provenance = {'commit': commit, 'xml_checked_at': min(captures).isoformat(),
                  'fetched_at': datetime.now(timezone.utc).isoformat()}
    (inputs/'provenance.json').write_text(json.dumps(provenance), encoding='utf-8')
    checked('validate', 'catalog', build, inputs, candidate, work/'baseline.json', True, expected)
    for folder in ('src',):
        shutil.copytree(ROOT/folder, candidate/folder)
    shutil.copy2(ROOT/'wrangler.jsonc', candidate/'wrangler.jsonc')
    (candidate/'scripts').mkdir()
    shutil.copy2(ROOT/'scripts/build-tool-list.mjs', candidate/'scripts/build-tool-list.mjs')
    (candidate/'test').mkdir()
    shutil.copy2(ROOT/'test/candidate.test.mjs', candidate/'test/candidate.test.mjs')
    shutil.copy2(ROOT/'test/tool-contract.json', candidate/'test/tool-contract.json')
    checked('schema-check', 'mcp-sdk', command, ['node', 'scripts/build-tool-list.mjs'], candidate)
    checked('test', 'candidate', command, ['node', '--test', 'test/candidate.test.mjs'], candidate)
    checked('dry-build', 'wrangler', command,
            ['node', str(ROOT/'node_modules/wrangler/bin/wrangler.js'), 'deploy',
             '--dry-run', '--outdir', str(work/'bundle')], candidate)
    data = json.loads((candidate/'data/catalog.json').read_text(encoding='utf-8'))
    # Checks may take time: enforce evidence age again after building.
    checked('release-guard', 'catalog', release_guard, data, old)
    files = {str(p.relative_to(candidate)).replace('\\', '/'): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in candidate.rglob('*') if p.is_file() and '.wrangler' not in p.parts}
    manifest = {'baseline': identity(old), 'candidate_time': data['xml_checked_at'], 'files': files}
    (work/'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
    return manifest


def monitor(transport=fetch, expected_time=None, warning_hours=12, expected_contract=None):
    health = read_json(BASE+'/health', transport)
    checked = datetime.fromisoformat(health['xml_checked_at'].replace('Z', '+00:00'))
    age = (datetime.now(timezone.utc)-checked).total_seconds()
    if health.get('stale') or health.get('status') != 'ok' or not -300 <= age <= warning_hours*3600:
        raise ValueError(FRESHNESS_ERROR)
    if expected_time is not None and health['xml_checked_at'] != expected_time:
        raise ValueError('Unexpected deployed catalog')
    def rpc(method, params):
        raw = transport(BASE+'/mcp', {'jsonrpc': '2.0', 'id': 1,
                                     'method': method, 'params': params})
        if re.search(rb'(?i)(?:[A-Z]:[\\/]+Users[\\/]|BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY|cfat_[A-Za-z0-9_-]{16,}|Bearer\s+[A-Za-z0-9._-]{20,}|(?:access_token|refresh_token|client_secret)"\s*:)', raw):
            raise ValueError('Potential internal information in public MCP response')
        result = json.loads(raw)
        if 'error' in result or result.get('result', {}).get('isError'):
            raise ValueError('MCP call failed')
        return result['result']
    rpc('initialize', {'protocolVersion':'2025-03-26', 'capabilities':{},
                       'clientInfo':{'name':'varga-monitor','version':'1'}})
    tools = rpc('tools/list', {})['tools']
    if {t['name'] for t in tools} != {'search_products','get_product','get_categories'} or len(tools) != 3:
        raise ValueError('Unexpected tool list')
    if expected_contract is not None and tools != expected_contract:
        raise ValueError('Public MCP tool contract changed')
    for market, currency, domain in [('SK','EUR','kupteraz.sk'), ('CZ','CZK','svetpristroju.cz')]:
        def call(name, arguments):
            value = rpc('tools/call', {'name':name, 'arguments':arguments})['structuredContent']
            if value.get('error') or value.get('freshness', {}).get('stale'):
                raise ValueError('Invalid tool data')
            return value
        found = call('search_products', {'market':market, 'query':'Omron', 'limit':1})['products'][0]
        detail = call('get_product', {'id':found['id']})['product']
        if detail != {**found, **{k:detail[k] for k in detail if k not in found}}:
            raise ValueError('Search/detail disagreement')
        if not detail['id'].startswith(market+':') or detail['currency'] != currency:
            raise ValueError('Wrong market or currency')
        if urlsplit(detail['url']).hostname not in {domain, 'www.'+domain}:
            raise ValueError('Wrong product host')
        if not call('get_categories', {'market':market})['categories']:
            raise ValueError('Empty categories')
    return health


def alarm_fixture():
    # A 13-hour snapshot passes the serving window but must fail the monitor's 12-hour guard.
    checked = datetime.now(timezone.utc) - timedelta(hours=13)

    def fixture(url, body=None):
        if url != BASE+'/health' or body is not None:
            raise AssertionError('Alarm fixture must stop at the isolated health response')
        return json.dumps({'status': 'ok', 'stale': False, 'xml_checked_at': checked.isoformat()}).encode()

    try:
        monitor(transport=fixture)
    except ValueError as exc:
        if str(exc) != FRESHNESS_ERROR:
            raise
    else:
        raise AssertionError('Expected freshness alarm did not fire')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('mode', choices=['prepare', 'monitor', 'alarm-fixture'])
    parser.add_argument('--work', default=str(ROOT/'.build/run'))
    parser.add_argument('--repository-root', default=str(ROOT.parent))
    args = parser.parse_args()
    try:
        if args.mode == 'prepare':
            prepare(args.work, args.repository_root)
        elif args.mode == 'alarm-fixture':
            alarm_fixture()
            print('MCP_ALARM_TEST_12H', file=sys.stderr)
            sys.exit(1)
        else:
            monitor()
        print('MCP '+args.mode+': OK')
    except Exception as exc:
        # Sanitized errors: never print network response, product text or environment.
        print('MCP '+args.mode+': FAILED ('+type(exc).__name__+')', file=sys.stderr)
        sys.exit(1)
