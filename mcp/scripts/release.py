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
from pilot_guard import PilotDenied, require_permit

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

    def upload(self, candidate, *, timeout=None):
        # Token is supplied only to this step; stdout/stderr are never logged.
        env = {**os.environ, 'CLOUDFLARE_ACCOUNT_ID':ACCOUNT,
               'WRANGLER_SEND_METRICS':'false', 'CI':'true', 'NO_COLOR':'1',
               'WRANGLER_WRITE_LOGS':'false', 'WRANGLER_LOG_SANITIZE':'true',
               'XDG_CONFIG_HOME':str(Path(candidate).resolve().parent/'wrangler-release-config')}
        result = subprocess.run(['node', str(ROOT/'node_modules/wrangler/bin/wrangler.js'),
            'versions','upload','--strict','--upload-source-maps=false'], cwd=candidate,
            env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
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

    def verify(self, checked, expected_contract=None, *, timeout=None):
        deadline = time.monotonic() + timeout if timeout is not None else None

        def remaining():
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError('Pilot postcheck window exceeded')
            return min(5, left)

        last = None
        for attempt in range(3):
            try:
                if deadline is not None:
                    result = self.verify_once(checked, expected_contract, remaining)
                    remaining()
                    return result
                return monitor(expected_time=checked, expected_contract=expected_contract)
            except Exception as exc:
                last = exc
                if attempt < 2:
                    if deadline is None:
                        time.sleep(5)
                    elif time.monotonic() < deadline:
                        time.sleep(min(5, max(0, deadline - time.monotonic())))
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


def require_active(platform, expected, *, timeout=45):
    try:
        active = platform.active(timeout=timeout)
    except Exception:
        raise RuntimeError('Cannot confirm exact active deployment; no further writes') from None
    if active != expected:
        raise RuntimeError('Active deployment changed; no further writes')


def switch_owned(platform, current, version, *, before_switch=None):
    require_active(platform, current)
    if before_switch is not None:
        before_switch()
    try:
        created_id = platform.switch(version)['id']
    except Exception:
        raise RuntimeError('Switch result unknown; inspect active deployment before any further write') from None
    if (not isinstance(created_id, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', created_id)
            or created_id == current['deployment_id']):
        raise RuntimeError('Switch did not provide a new deployment ID; no further writes')
    deployed = {'deployment_id': created_id, 'version_id': version}
    require_active(platform, deployed)
    return deployed


def verify_restored(platform, restored, old_health, *, clock=time.monotonic, pause=time.sleep):
    deadline = clock() + 30
    old_identity = identity(old_health)

    def read_timeout():
        remaining = deadline - clock()
        if remaining <= 0:
            raise RuntimeError('CRITICAL: restored catalog identity not confirmed before deadline')
        return min(5, remaining)

    for attempt in range(3):
        require_active(platform, restored, timeout=read_timeout())
        try:
            restored_identity = identity(platform.health(timeout=read_timeout()))
        except Exception:
            restored_identity = None
        if restored_identity == old_identity:
            require_active(platform, restored, timeout=read_timeout())
            read_timeout()  # A late response cannot confirm the restored state.
            return
        if attempt < 2 and clock() < deadline:
            pause(min(5, deadline - clock()))
    raise RuntimeError('CRITICAL: restored catalog identity not confirmed')


def deploy(work, platform=None, file_check=verify_files, *, pilot=None):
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
    if pilot is not None:
        pilot.check_baseline(previous, old_health)
        new_version = platform.upload(candidate, timeout=120)
    else:
        new_version = platform.upload(candidate)
    # Uploading a version is not a production deployment.
    if platform.active() != previous or identity(platform.health()) != manifest['baseline']:
        raise ValueError('Concurrent deployment detected; uploaded candidate not activated')
    release_guard(data, platform.health())
    current = switch_owned(platform, previous, new_version,
                           before_switch=pilot.check_time if pilot is not None else None)
    try:
        if pilot is not None:
            platform.verify(data['xml_checked_at'], timeout=60)
        else:
            platform.verify(data['xml_checked_at'])
    except Exception:
        restored = switch_owned(platform, current, previous['version_id'])
        # Restored timestamps must match the old snapshot, including expired data.
        verify_restored(platform, restored, old_health)
        raise RuntimeError('Release failed; exact previous version restored') from None
    require_active(platform, current)
    result = {'result':'deployed', 'previous_version':previous['version_id'], 'version':new_version}
    if pilot is not None:
        result['deployment_id'] = current['deployment_id']
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--work')
    mode.add_argument('--verify-only', action='store_true')
    args = parser.parse_args()
    try:
        if args.verify_only:
            result = verify_access()
        else:
            pilot = require_permit() if os.environ.get('GITHUB_EVENT_NAME') == 'schedule' else None
            result = deploy(args.work, pilot=pilot)
        print(json.dumps(result))
    except Exception as exc:
        # Error strings here are fixed, never Cloudflare payloads or credentials.
        print('MCP release FAILED: '+str(exc) if isinstance(exc, (RuntimeError, PilotDenied))
              else 'MCP release FAILED: '+type(exc).__name__, file=sys.stderr)
        sys.exit(1)
