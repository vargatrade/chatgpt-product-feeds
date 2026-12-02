import catalog from '../data/catalog.json' with { type: 'json' };

export const MAX_AGE_MS = 24 * 60 * 60 * 1000;
const fold = s => s.normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase();
const index = catalog.products.map(p => ({p, text: fold([p.title, p.brand, p.mpn, p.gtin, p.category].join(' '))}));
const checkedAt = Date.parse(catalog.xml_checked_at);

const byId = new Map(catalog.products.map(p => [p.id, p]));
const catalogCounts = Object.fromEntries(['SK','CZ'].map(market => [market,catalog.products.filter(p=>p.market===market && p.xml_matches).length]));

// Compute immutable snapshot categories during isolate initialization, not per request.
const categoriesByMarket = new Map(['SK', 'CZ'].map(market => {
  const counts = new Map();
  for (const p of catalog.products) if (p.market === market && p.xml_matches && p.category) counts.set(p.category, (counts.get(p.category) ?? 0)+1);
  return [market, [...counts].sort(([a],[b]) => a.localeCompare(b)).map(([name, products]) => ({name, products}))];
}));

export function catalogHealth(now = Date.now(), warningHours = 24) {
  const f = freshness(now);
  const aging = f.age_seconds > warningHours * 3600;
  return {status: f.stale ? 'stale' : aging ? 'aging' : 'ok', catalog_counts: catalogCounts, ...f};
}

export function freshness(now = Date.now()) {
  const checked = checkedAt;
  const age = now - checked;
  return {xml_checked_at: catalog.xml_checked_at, csv_fetched_at: catalog.csv_fetched_at,
    product_modified_at: null, source_commit: catalog.source_commit,
    stale: !Number.isFinite(age) || age < -300000 || age > MAX_AGE_MS,
    age_seconds: Math.max(0, Math.floor(age / 1000)),
    note: 'Snapshot verification time, not product modification time. Prices and stock may change; confirm at the shop.'};
}

function publicProduct(p, detail = false) {
  const result = {id: p.id, market: p.market, language: p.language, title: p.title,
    brand: p.brand, mpn: p.mpn, gtin: p.gtin, currency: p.currency,
    price: (p.price_minor / 100).toFixed(2), regular_price: (p.regular_price_minor / 100).toFixed(2),
    sale_price: p.sale_price_minor === null ? null : (p.sale_price_minor / 100).toFixed(2),
    availability: p.availability, category: p.category, url: p.url};
  if (detail) Object.assign(result, {description: p.description, image_url: p.image_url,
    variant_group_id: null, accessory_ids: null,
    limitations: 'Variant relationships, accessories and delivery times are not supplied by this catalog.'});
  return result;
}

export function searchProducts({query, market, limit = 5, offset = 0, in_stock_only = false, min_price, max_price}, now, testProducts) {
  const f = freshness(now);
  if (f.stale) return {error: 'catalog_stale', freshness: f, products: []};
  const tokens = fold(query.trim()).split(/\s+/);
  const candidates = testProducts ? testProducts.map(p => ({p, text: fold([p.title, p.brand, p.mpn, p.gtin, p.category].join(' '))})) : index;
  const minMinor = min_price === undefined ? undefined : Math.round(min_price*100);
  const maxMinor = max_price === undefined ? undefined : Math.round(max_price*100);
  const matching = candidates.filter(({p, text}) => p.market === market && p.xml_matches && tokens.every(t => text.includes(t)) &&
    (!in_stock_only || p.availability === 'in_stock') &&
    (min_price === undefined || p.price_minor >= minMinor) &&
    (max_price === undefined || p.price_minor <= maxMinor));
  return {market, currency: market === 'SK' ? 'EUR' : 'CZK', total: matching.length,
    products: matching.slice(offset, offset+limit).map(({p}) => publicProduct(p)),
    next_offset: offset+limit < matching.length ? offset+limit : null, freshness: f};
}

export function getProduct(id, now) {
  const f = freshness(now);
  if (f.stale) return {error: 'catalog_stale', freshness: f};
  const p = byId.get(id);
  if (!p || !p.xml_matches) return {error: 'product_not_found', freshness: f};
  return {product: publicProduct(p, true), freshness: f};
}

export function getCategories(market, now) {
  const f = freshness(now);
  if (f.stale) return {error: 'catalog_stale', freshness: f, categories: []};
  // Copy public rows so callers cannot mutate the cached catalog.
  return {market, categories: (categoriesByMarket.get(market) ?? []).map(row => ({...row})), freshness: f};
}
