// Data-independent regression checks run against every freshly built candidate.
import test from 'node:test';
import assert from 'node:assert/strict';
import contract from './tool-contract.json' with {type:'json'};
import worker from '../src/worker.mjs';
import catalog from '../data/catalog.json' with {type:'json'};
import {searchProducts,getProduct,getCategories,freshness,catalogHealth} from '../src/catalog.mjs';
const now=Date.parse(catalog.xml_checked_at)+1000;
test('fresh candidate: both markets, exact money, IDs, URLs, GTIN and categories',()=>{
  for(const [market,currency,host] of [['SK','EUR','kupteraz.sk'],['CZ','CZK','svetpristroju.cz']]){
    const products=catalog.products.filter(p=>p.market===market);
    assert.ok(products.length>=100);
    assert.equal(new Set(products.map(p=>p.id)).size,products.length);
    for(const p of products){
      assert.match(p.id,new RegExp(`^${market}:[A-Za-z0-9_-]{1,80}$`));
      assert.equal(p.currency,currency); assert.equal(p.xml_matches,true);
      assert.ok(Number.isSafeInteger(p.price_minor)&&p.price_minor>0);
      assert.ok([host,'www.'+host].includes(new URL(p.url).hostname));
      assert.equal(new URL(p.url).protocol,'https:');
      const result=getProduct(p.id,now).product;
      assert.equal(result.price,(p.price_minor/100).toFixed(2));
      assert.equal(result.url,p.url); assert.equal(result.currency,currency);
      if(p.gtin){
        assert.match(p.gtin,/^(?:\d{8}|\d{12}|\d{13}|\d{14})$/);
        const d=[...p.gtin].map(Number).reverse();
        assert.equal(d.reduce((s,n,i)=>s+n*(i%2?3:1),0)%10,0);
      }
    }
    assert.ok(getCategories(market,now).categories.length>0);
    const r=searchProducts({market,query:'Omron',limit:1},now);
    assert.ok(r.products.length); assert.equal(r.products[0].market,market);
  }
});
test('12h alarm, 24h expiry, invalid IDs and no inference',()=>{
  assert.equal(catalogHealth(now+13*3600000,12).status,'aging');
  assert.equal(freshness(now+24*3600000).stale,true);
  assert.equal(getProduct('SK:does-not-exist',now).error,'product_not_found');
  assert.equal(getProduct(catalog.products[0].id,now).product.accessory_ids,null);
});
test('three fixed schemas, annotations and bounded malformed requests',async()=>{
  const rpc=async(method,params={})=>worker.fetch(new Request('https://example.test/mcp',{
    method:'POST',headers:{'content-type':'application/json',accept:'application/json, text/event-stream'},
    body:JSON.stringify({jsonrpc:'2.0',id:1,method,params})}),{ENABLE_MCP:'true'});
  const list=(await (await rpc('tools/list')).json()).result.tools;
  assert.deepEqual(list,contract,'Existing tool names, schemas, descriptions and annotations must be preserved');
  assert.deepEqual(list.map(t=>t.name).sort(),['get_categories','get_product','search_products']);
  for(const t of list){assert.equal(t.annotations.readOnlyHint,true);assert.equal(t.annotations.destructiveHint,false);}
  const bad=await (await rpc('tools/call',{name:'search_products',arguments:{market:'US',query:'x'}})).json();
  assert.ok(bad.error||bad.result?.isError);
});

test('cached categories cannot be changed through a previous public response',()=>{
  for (const market of ['SK','CZ']) {
    const expected=getCategories(market,now);
    const changed=getCategories(market,now);
    changed.categories[0].name='changed';
    changed.categories.push({name:'injected',products:999});
    assert.deepEqual(getCategories(market,now),expected);
  }
});
