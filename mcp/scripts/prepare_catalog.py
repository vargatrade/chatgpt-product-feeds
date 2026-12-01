"""Build MCP data from existing OpenAI CSV; never writes to the source repository.

Input snapshots are retained as evidence. Compare prices/stock/links to independently
downloaded XML. This is a local prototype builder, not a second feed automation.
"""
import csv
import argparse
import hashlib
import json
import re
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
G = '{http://base.google.com/ns/1.0}'
MARKETS = {'SK': ('kupteraz', 'EUR', 'kupteraz.sk'), 'CZ': ('svetpristroju', 'CZK', 'svetpristroju.cz')}


def money(value, currency):
    match = re.fullmatch(r'(\d+)(?:\.(\d{1,2}))? ' + currency, value)
    if not match:
        raise ValueError('Invalid price/currency: ' + value)
    amount = Decimal(value.split()[0])
    if amount <= 0:
        raise ValueError('Non-positive price')
    return int(amount * 100)


def safe_url(value, domain):
    url = urlsplit(value)
    if url.scheme != 'https' or url.hostname not in {domain, 'www.' + domain} or url.username or url.password or url.port not in (None, 443):
        raise ValueError('URL outside allowed shop: ' + value)
    return value


def release_guard(data, previous, now=None):
    """Fail before publication. Never relabel old source evidence as fresh."""
    now = now or datetime.now(timezone.utc)
    checked = datetime.fromisoformat(data['xml_checked_at'].replace('Z', '+00:00'))
    if checked.tzinfo is None or not -300 <= (now-checked).total_seconds() <= 3600:
        raise ValueError('Release requires XML evidence captured within the last hour')
    previous_checked = datetime.fromisoformat(previous['xml_checked_at'].replace('Z', '+00:00'))
    if checked <= previous_checked:
        raise ValueError('Candidate is not newer than the deployed catalog')
    for market in MARKETS:
        rows = [p for p in data['products'] if p['market'] == market]
        before = previous.get('catalog_counts', {}).get(market)
        if before is None:
            before = sum(p['market'] == market and p.get('xml_matches', True) for p in previous['products'])
        if not isinstance(before, int) or before < 100:
            raise ValueError('Invalid deployed count baseline')
        valid = sum(p['xml_matches'] for p in rows)
        if len(rows) < 100 or valid < 100 or valid < before * .90:
            raise ValueError('Catalog count/shrinkage guard failed for ' + market)
        if any(not p['xml_matches'] for p in rows):
            raise ValueError('Automatic release requires zero XML/CSV mismatches')


def build(input_dir=None, output_dir=None, previous_catalog=None, release=False, expected_dir=None):
    inputs = Path(input_dir) if input_dir else ROOT / 'inputs'
    destination = Path(output_dir) if output_dir else ROOT
    provenance = json.loads((inputs / 'provenance.json').read_text(encoding='utf-8-sig'))
    products, stats, mismatches, hashes = [], {}, [], {}
    for market, (shop, currency, domain) in MARKETS.items():
        csv_path, xml_path = inputs / f'{shop}.csv', inputs / f'{shop}.xml'
        hashes[shop] = {p.suffix[1:]: hashlib.sha256(p.read_bytes()).hexdigest() for p in (csv_path, xml_path)}
        xml_items = ET.fromstring(xml_path.read_bytes()).findall('./channel/item')
        xml_by_id = {i.findtext(G + 'id'): i for i in xml_items}
        if len(xml_by_id) != len(xml_items):
            raise ValueError('Duplicate source XML IDs')
        with csv_path.open(encoding='utf-8-sig', newline='') as f:
            rows = list(csv.DictReader(f))
        if release:
            if not expected_dir:
                raise ValueError('Release requires CSV independently re-derived with the existing trusted converters')
            with (Path(expected_dir)/f'{shop}.csv').open(encoding='utf-8-sig', newline='') as f:
                expected = list(csv.DictReader(f))
            if sorted(rows, key=lambda r:r['item_id']) != sorted(expected, key=lambda r:r['item_id']):
                raise ValueError('Existing CSV differs from current XML-derived CSV; wait for feed refresh')
        seen, stock = set(), Counter()
        for row in rows:
            pid = row['item_id']
            if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', pid) or pid in seen or row['store_country'] != market or json.loads(row['target_countries']) != [market]:
                raise ValueError('Duplicate ID or wrong market: ' + pid)
            if not all(row[field].strip() for field in ('title', 'description', 'brand')):
                raise ValueError('Missing required public product content')
            gtin = row['gtin']
            if gtin and (not re.fullmatch(r'(?:\d{8}|\d{12}|\d{13}|\d{14})', gtin)
                         or sum(int(d)*(3 if i % 2 else 1) for i,d in enumerate(reversed(gtin))) % 10):
                raise ValueError('Invalid GTIN')
            seen.add(pid)
            regular = money(row['price'], currency)
            sale = money(row['sale_price'], currency) if row['sale_price'] else None
            if sale is not None and sale >= regular:
                raise ValueError('Invalid sale price: ' + pid)
            availability = row['availability']
            if availability not in {'in_stock', 'out_of_stock', 'pre_order', 'backorder', 'unknown'}:
                raise ValueError('Invalid stock: ' + pid)
            source = xml_by_id.get(pid)
            errors = []
            if source is None:
                errors.append('absent_in_xml')
            else:
                checks = {'price': source.findtext(G+'price', '').replace(',', '.'),
                          'availability': source.findtext(G+'availability', ''),
                          'url': source.findtext('link', '')}
                for field, value in checks.items():
                    if field == 'price':
                        agrees = money(value, currency) == regular
                    else:
                        agrees = value == row[field]
                    if not agrees:
                        errors.append(field)
                source_sale = source.findtext(G+'sale_price', '')
                source_sale = money(source_sale.replace(',', '.'), currency) if source_sale else None
                # Existing converter deliberately omits sales >= regular price.
                source_sale = source_sale if source_sale and source_sale < regular else None
                if source_sale != sale:
                    errors.append('sale_price')
            if errors:
                mismatches.append({'id': market+':'+pid, 'fields': errors})
            stock[availability] += 1
            products.append({
                'id': market+':'+pid, 'source_id': pid, 'market': market,
                'language': 'sk' if market == 'SK' else 'cs', 'currency': currency,
                'title': row['title'][:300], 'description': row['description'][:2200],
                'brand': row['brand'][:150], 'gtin': row['gtin'], 'mpn': row['mpn'][:150],
                'category': row['product_category'][:500],
                'url': safe_url(row['url'], domain), 'image_url': safe_url(row['image_url'], domain),
                'regular_price_minor': regular, 'sale_price_minor': sale,
                'price_minor': sale if sale is not None else regular, 'availability': availability,
                'variant_group_id': None, 'accessory_ids': None,
                'xml_matches': not errors,
            })
        if len(rows) < 100:
            raise ValueError('Suspiciously small catalog')
        stats[market] = {'products': len(rows), 'source_xml_products': len(xml_items), 'stock': dict(stock),
                         'xml_variant_groups': sum(bool(i.findtext(G+'item_group_id')) for i in xml_items)}
    # XML download times are local evidence capture times, not product update dates.
    xml_captured = provenance.get('xml_checked_at') or min(datetime.fromtimestamp((inputs/f'{s}.xml').stat().st_mtime, timezone.utc) for s, _, _ in MARKETS.values()).isoformat()
    data = {'schema_version': 1, 'built_at': datetime.now(timezone.utc).isoformat(),
            'csv_fetched_at': provenance['fetched_at'], 'xml_checked_at': xml_captured,
            'product_modified_at': None, 'source_commit': provenance['commit'],
            'products': products}
    report = {'markets': stats, 'mismatches': mismatches, 'sha256': hashes,
              'source_commit': provenance['commit'], 'xml_checked_at': xml_captured,
              'variant_policy': 'No grouping or accessory inference; source CSV omits item_group_id.',
              'freshness_policy': 'Evidence capture time only, not product modified time. Fail closed beyond 24h.'}
    if release:
        if not previous_catalog:
            raise ValueError('Automatic release requires last valid catalog baseline')
        release_guard(data, json.loads(Path(previous_catalog).read_text(encoding='utf-8')))
    (destination/'data').mkdir(parents=True, exist_ok=True)
    # Publication is a single Cloudflare version switch, never these local files individually.
    # Write only after every market and guard passes; current deployed data are never touched.
    (destination/'data/catalog.json').write_text(json.dumps(data, ensure_ascii=False, separators=(',', ':'))+'\n', encoding='utf-8')
    (destination/'VALIDATION.json').write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(json.dumps({'markets': stats, 'mismatches': len(mismatches)}, ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--input-dir')
    parser.add_argument('--output-dir')
    parser.add_argument('--previous-catalog')
    parser.add_argument('--release', action='store_true')
    parser.add_argument('--expected-dir')
    args = parser.parse_args()
    build(args.input_dir, args.output_dir, args.previous_catalog, args.release, args.expected_dir)
