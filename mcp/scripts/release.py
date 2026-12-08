"""Future secret-bearing release step. Never invoked by local preparation.

All deployment operations are restricted to the existing named Worker. Upload a
version first; change traffic only after a second baseline check. Do not retry an
ambiguous traffic switch blindly. GitHub concurrency plus an operational freeze
on manual deployments is required: the API has no atomic compare-and-swap.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.request import Request, build_opener
from automation import ROOT, BASE, NoRedirect, baseline, fetch, identity, read_json, monitor
from prepare_catalog import release_guard

ACCOUNT = '9ed654737a56eb9534a9eee641a04c09'
WORKER = 'varga-trade-product-mcp'
API = f'https://api.cloudflare.com/client/v4/accounts/{ACCOUNT}/workers/scripts/{WORKER}'


class Platform:
    def __init__(self):
        self.token = os.environ.get('CLOUDFLARE_API_TOKEN')
        if not self.token: raise ValueError('Deployment token missing')

    def api(self, suffix, payload=None, *, timeout=45):
        request = Request(API+suffix, data=json.dumps(payload).encode() if payload else None,
                          headers={'Authorization':'Bearer '+self.token, 'Content-Type':'application/json'})
        try:
            with build_opener(NoRedirect).open(request, timeout=timeout) as response:
                value = json.loads(response.read(2*1024*1024))
        except Exception:
            raise RuntimeError('Cloudflare request failed; response suppressed') from None
        if not value.get('success'): raise RuntimeError('Cloudflare operation rejected')
        return value['result']

    def deployments(self, *, timeout=45):
        result = self.api('/deployments', timeout=timeout)
        return result['deployments'] if isinstance(result, dict) else result

    def active(self, *, timeout=45):
        deployments = self.deployments(timeout=timeout)
        if not deployments: raise ValueError('Existing deployment required')
        # Official API contract: first item is the deployment actively serving traffic.
        return deployment_identity(deployments[0])

    def health(self, *, timeout=45):
        return baseline(read_json(BASE+'/health', lambda url: fetch(url, timeout=timeout)))

    def upload(self, candidate):
        # Token is supplied only to this step; stdout/stderr are never logged.
        env = {**os.environ, 'CLOUDFLARE_ACCOUNT_ID':ACCOUNT,
               'WRANGLER_SEND_METRICS':'false', 'CI':'true', 'NO_COLOR':'1',
               'WRANGLER_WRITE_LOGS':'false', 'WRANGLER_LOG_SANITIZE':'true',
               'XDG_CONFIG_HOME':str(Path(candidate).resolve().parent/'wrangler-release-config')}
        result = subprocess.run(['node', str(ROOT/'node_modules/wrangler/bin/wrangler.js'),
            'versions','upload','--strict','--upload-source-maps=false'], cwd=candidate,
            env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if result.returncode: raise RuntimeError('Version upload failed; production unchanged')
        found = re.findall(r'Worker Version ID:\s*([0-9a-f-]{36})', result.stdout)
        if len(found) != 1: raise ValueError('Unable to identify uploaded version; no traffic switch')
        return found[0]

    def switch(self, version):
        if not re.fullmatch(r'[0-9a-f-]{36}', version): raise ValueError('Invalid version')
        return self.api('/deployments', {'strategy':'percentage',
                  'versions':[{'version_id':version, 'percentage':100}]})

    def verify_once(self, checked, expected_contract, read_timeout):
        def transport(url, body=None):
            return fetch(url, body, timeout=read_timeout())
        return monitor(transport=transport, expected_time=checked, expected_contract=expected_contract)

    def verify(self, checked, expected_contract=None):
        last = None
        for attempt in range(3):
            try:
                return monitor(expected_time=checked, expected_contract=expected_contract)
            except Exception as exc:
                last = exc
                if attempt < 2: time.sleep(5)
        raise RuntimeError('Postdeployment checks failed') from last


def deployment_identity(deployment):
    versions = deployment['versions']
    if len(versions) != 1 or versions[0]['percentage'] != 100:
        raise ValueError('Split deployments require manual review')
    return {'deployment_id': deployment['id'], 'version_id': versions[0]['version_id']}


def verify_access(platform=None):
    """Read only the existing Worker using the Environment token; no account listing.

    A successful read proves read access, not permission to upload or roll back.
    Wrangler output is captured and discarded, never logged or saved.
    """
    platform = platform or Platform()
    active = platform.active()
    env = {**os.environ, 'CLOUDFLARE_ACCOUNT_ID':ACCOUNT,
           'WRANGLER_SEND_METRICS':'false', 'WRANGLER_WRITE_LOGS':'false',
           'WRANGLER_LOG_SANITIZE':'true', 'CI':'true', 'NO_COLOR':'1',
           'XDG_CONFIG_HOME':str(ROOT/'.build/wrangler-verify-config')}
    result = subprocess.run(['node', str(ROOT/'node_modules/wrangler/bin/wrangler.js'),
        'versions','list','--name',WORKER,'--json'], cwd=ROOT, env=env,
        text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode: raise RuntimeError('Read-only Wrangler compatibility check failed')
    versions = json.loads(result.stdout)
    if not isinstance(versions, list) or not versions:
        raise RuntimeError('Unexpected Wrangler versions response')
    return {'result':'read-only access verified', **active,
            'wrangler_versions_list':'passed', 'write_permissions':'not tested'}


def verify_files(candidate, manifest):
    for name, digest in manifest['files'].items():
        path = (candidate/name).resolve()
        if not path.is_relative_to(candidate.resolve()) or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('Candidate changed after validation')
    # Refuse new unvalidated executable/config/data files. Wrangler cache is disposable.
    actual = {str(p.relative_to(candidate)).replace('\\','/') for p in candidate.rglob('*')
              if p.is_file() and '.wrangler' not in p.parts}
    if actual != set(manifest['files']): raise ValueError('Unexpected candidate files')


def deploy(work, platform=None, file_check=verify_files):
    platform = platform or Platform()
    work = Path(work)
    manifest = json.loads((work/'manifest.json').read_text(encoding='utf-8'))
    candidate = work/'candidate'
    file_check(candidate, manifest)
    data = json.loads((candidate/'data/catalog.json').read_text(encoding='utf-8'))
    old_health = platform.health()
    release_guard(data, old_health)
    if identity(old_health) != manifest['baseline']: raise ValueError('Baseline changed during preparation')
    previous = platform.active()
    new_version = platform.upload(candidate)
    # Uploading a version is not a production deployment.
    if platform.active() != previous or identity(platform.health()) != manifest['baseline']:
        raise ValueError('Concurrent deployment detected; uploaded candidate not activated')
    release_guard(data, platform.health())
    try:
        platform.switch(new_version)
        current = platform.active()
        if current['version_id'] != new_version:
            raise RuntimeError('Another deployment owns production; do not overwrite it')
        platform.verify(data['xml_checked_at'])
        return {'result':'deployed', 'previous_version':previous['version_id'], 'version':new_version}
    except Exception:
        # Also covers a lost HTTP response after a successful traffic switch.
        # If state cannot be read, fail visibly; never blindly overwrite another release.
        current = platform.active()
        if current['version_id'] == new_version:
            platform.switch(previous['version_id'])
            if platform.active()['version_id'] != previous['version_id']:
                raise RuntimeError('CRITICAL: rollback not confirmed') from None
            # Restored timestamps must match the old snapshot, including expired data.
            if identity(platform.health()) != identity(old_health):
                raise RuntimeError('CRITICAL: restored catalog identity not confirmed') from None
            raise RuntimeError('Release failed; exact previous version restored') from None
        if current != previous:
            raise RuntimeError('Concurrent release detected; manual review required') from None
        raise RuntimeError('Release failed; previous production version preserved') from None


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--work')
    mode.add_argument('--verify-only', action='store_true')
    args = parser.parse_args()
    try:
        print(json.dumps(verify_access() if args.verify_only else deploy(args.work)))
    except Exception as exc:
        # Error strings here are fixed, never Cloudflare payloads or credentials.
        print('MCP release FAILED: '+str(exc) if isinstance(exc, RuntimeError)
              else 'MCP release FAILED: '+type(exc).__name__, file=sys.stderr)
        sys.exit(1)
