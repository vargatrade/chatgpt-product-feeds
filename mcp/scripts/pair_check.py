"""A bounded observation only. No deployment, token, external POST, or artifact."""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from automation import BASE, REPO, ROOT, SOURCES, fetch, identity
from prepare_catalog import build

ZONE = ZoneInfo('Europe/Bratislava')
UTC = timezone.utc
API = 'https://api.github.com/repos/' + REPO
SHOPS = {'kupteraz': (427994130, 23), 'svetpristroju': (428927741, -17)}
MAX_WAIT = timedelta(minutes=15)
DAY = timedelta(days=1)


class CheckFailed(ValueError):
    """Only fixed rejection codes may reach public logs."""


def require(ok, code):
    if not ok:
        raise CheckFailed(code)


def stamp(s):
    d = datetime.fromisoformat(s)
    require(d.utcoffset() == timedelta(0), 'not_utc')
    return d


def window(start, now):
    require(re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:00Z', start), 'start_format')
    return stamp(start) <= now < stamp(start) + DAY


def key(shop, row):
    """Match the SP 01:43 and KT 02:23 local schedules (then every 4 h)."""
    wid, minute = SHOPS[shop]
    require(row['repository']['full_name'] == row['head_repository']['full_name'] == REPO
            and row['path'] == '.github/workflows/update-' + shop + '.yml'
            and row['event'] == 'schedule' and row['head_branch'] == 'main'
            and row['workflow_id'] == wid and type(row['id']) is int
            and row['id'] > 0 and row['run_attempt'] == 1, 'source_identity')
    start = stamp(row['created_at'])
    local = start.astimezone(ZONE)
    day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    # The repeated or missing local 02:23 needs separate operator review.
    require(day.utcoffset() == (day + DAY).utcoffset(), 'dst_transition')
    matches = [day + timedelta(hours=h) for h in range(-2, 24, 4)
               if timedelta() <= local - (day + timedelta(hours=h, minutes=minute))
               < timedelta(hours=3)]
    require(len(matches) == 1, 'ambiguous_slot')
    return matches[0].astimezone(UTC)


def evidence(shop, row, now):
    slot = key(shop, row)
    finish = stamp(row['updated_at'])
    require(row['status'] == 'completed' and row['conclusion'] == 'success'
            and stamp(row['created_at']) <= finish <= now, 'export_failed_or_future')
    return slot, finish, row['id']


def pair(rows, trigger, now):
    require(type(trigger) is int and trigger in [r['id'] for r in rows.values()], 'superseded')
    facts = {s: evidence(s, rows[s], now) for s in SHOPS}
    require(len({x[2] for x in facts.values()}) == 2, 'duplicate_id')
    slot, last, rid = max(facts.values(), key=lambda x: (x[1], x[2]))
    if len({x[0] for x in facts.values()}) != 1:
        require(next(x[0] for x in facts.values() if x[2] == trigger)
                == max(x[0] for x in facts.values()), 'older_trigger')
        return 'WAIT_FOR_PAIR'
    if rid != trigger:
        return 'EARLIER_EXPORT'
    require(now - last < MAX_WAIT and all(now - x[1] < timedelta(hours=3)
                                        for x in facts.values()), 'too_late')
    return 'PAIR'


def age(health, now):
    identity(health)
    delta = now - stamp(health['xml_checked_at'])
    require(delta >= -timedelta(minutes=5), 'clock')
    if delta > DAY or health.get('stale') is not False or health.get('status') != 'ok':
        return 'EXPIRED_OR_UNHEALTHY'
    if delta > timedelta(hours=12):
        return 'OVER_12H'
    return 'WARN_8H' if delta >= timedelta(hours=8) else 'FRESH'


def source_rows(get):
    result = {}
    for shop in SHOPS:
        url = API + '/actions/workflows/update-' + shop + '.yml/runs?event=schedule&branch=main&per_page=3'
        recent = json.loads(get(url))['workflow_runs']
        require(len(recent) >= 2, 'missing_history')
        row, prior = sorted(recent, key=lambda x: stamp(x['created_at']), reverse=True)[:2]
        require(stamp(row['created_at']) - stamp(prior['created_at']) > timedelta(hours=3)
                or key(shop, row) != key(shop, prior), 'duplicate_in_slot')
        result[shop] = row
    return result


def compare(get, clock, sha, before):
    require(re.fullmatch('[a-f0-9]{40}', sha), 'bad_revision')
    with tempfile.TemporaryDirectory() as work:
        d = Path(work)
        expected = d / 'expected'
        expected.mkdir()
        (d / 'baseline.json').write_text(json.dumps(before))
        started = clock()
        for shop, url in SOURCES.items():
            xml = d / (shop + '.xml')
            xml.write_bytes(get(url))
            csv = 'https://raw.githubusercontent.com/' + REPO + '/' + sha + '/feeds/' + shop + '-chatgpt.csv'
            (d / (shop + '.csv')).write_bytes(get(csv))
            converter = 'convert_feed.py' if shop == 'kupteraz' else 'convert_svetpristroju.py'
            subprocess.run([sys.executable, str(ROOT.parent / converter), '--source', str(xml),
                            '--output', str(expected / (shop + '.csv')), '--report',
                            str(expected / (shop + '.json'))], check=True, capture_output=True, timeout=45)
        (d / 'provenance.json').write_text(json.dumps(dict(commit=sha, xml_checked_at=started.isoformat(),
                                                         fetched_at=clock().isoformat())))
        build(d, d / 'out', d / 'baseline.json', True, expected)
        products = json.loads((d / 'out/data/catalog.json').read_text())['products']
        require(all(p['availability'] == 'in_stock' for p in products), 'stock')
        return {m: sum(p['market'] == m for p in products) for m in ['SK', 'CZ']}


def observe(trigger, sha, start, get=fetch, clock=lambda: datetime.now(UTC)):
    if not window(start, clock()):
        return dict(result='INACTIVE')
    def head():
        return json.loads(get(API + '/git/ref/heads/main'))['object']['sha']
    def health():
        return json.loads(get(BASE + '/health'))
    rows = source_rows(get)
    decision = pair(rows, trigger, clock())
    if decision != 'PAIR':
        return dict(result=decision, trigger=trigger, at=clock().isoformat())
    later = max(stamp(row['updated_at']) for row in rows.values())
    print(json.dumps(dict(trigger=trigger, pair_completed=later.isoformat(),
                          latency_seconds=int((clock()-later).total_seconds()))))
    require(head() == sha, 'main_moved')
    old = health()
    state = age(old, clock())
    print(json.dumps(dict(production=state, checked=old['xml_checked_at'])))
    if state != 'FRESH':
        print('::warning::Production needs attention. No deployment will be made.')
    try:
        counts = compare(get, clock, sha, old)
    except (ValueError, subprocess.SubprocessError) as exc:
        raise CheckFailed('data_conversion_or_validation') from exc
    new = health()
    final = source_rows(get)
    require(head() == sha and identity(old) == identity(new), 'concurrent_change')
    require(all(evidence(s, final[s], clock()) == evidence(s, rows[s], clock()) for s in SHOPS)
            and pair(final, trigger, clock()) == 'PAIR' and window(start, clock()), 'evidence_changed')
    return dict(result='DATA_MATCH_ONLY', production=age(new, clock()), counts=counts, main=sha,
                exports={s: rows[s]['id'] for s in SHOPS}, at=clock().isoformat())


def main():
    e = os.environ
    require(e['GITHUB_EVENT_NAME'] == 'workflow_run' and e['GITHUB_RUN_ATTEMPT'] == '1'
            and e['GITHUB_REPOSITORY'] == REPO and e['GITHUB_REF'] == 'refs/heads/main'
            and e['GITHUB_WORKFLOW_REF'] == REPO + '/.github/workflows/mcp-pair-check.yml@refs/heads/main',
            'wrong_context')
    payload = json.loads(Path(e['GITHUB_EVENT_PATH']).read_text())
    require(payload['action'] == 'completed' and payload['repository']['full_name'] == REPO, 'context')
    result = observe(payload['workflow_run']['id'], e['GITHUB_SHA'], e['MCP_PAIR_START_UTC'])
    print(json.dumps(result))
    if result.get('production') in ('OVER_12H', 'EXPIRED_OR_UNHEALTHY'):
        sys.exit(1)


if __name__ == '__main__':
    try:
        main()
    except CheckFailed as exc:
        print('MCP pair check blocked: ' + str(exc), file=sys.stderr)
        sys.exit(1)
    except Exception as exc:
        # Keep network responses, environment and product strings out of shared logs.
        print('MCP pair check failed: ' + type(exc).__name__, file=sys.stderr)
        sys.exit(1)
