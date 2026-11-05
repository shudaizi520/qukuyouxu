'use strict';
const {test}=require('node:test');
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {join}=require('node:path');
const source=readFileSync(join(__dirname,'../src/helper/static/daily.js'),'utf8');
function render(stats,cfg={size:100,favorite_percent:20}){
 const element={textContent:'',title:''};
 const start=source.indexOf('function renderFavoriteCount(');
 const end=source.indexOf('async function refresh(',start);
 assert.ok(start>=0&&end>start);
 const fn=new Function('$','n',source.slice(start,end)+';return renderFavoriteCount;')(
  ()=>element,value=>String(value));
 fn(stats,cfg);return element;
}
test('published legacy count is not hidden by an empty draft',()=>{
 assert.equal(render({favorite_selected_count:26,favorite_limit:20}).textContent,'26 / 20');
});
test('retained favorites above quota explain why they are not removed',()=>{
 assert.match(render({favorite_selected_count:26,favorite_limit:20}).title,/未听过.*保留/);
});
test('unknown counts are not presented as zero',()=>{
 assert.equal(render({favorite_selected_count:null,favorite_limit:20}).textContent,'— / 20');
 assert.equal(render(undefined).textContent,'— / 20');
});
test('a confirmed zero is displayed as zero',()=>{
 assert.equal(render({favorite_selected_count:0,favorite_limit:20}).textContent,'0 / 20');
});
test('current profile size determines fallback quota',()=>{
 assert.equal(render(undefined,{size:30,favorite_percent:20}).textContent,'— / 6');
});
