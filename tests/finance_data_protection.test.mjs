import {readFileSync} from 'node:fs';
import {webcrypto} from 'node:crypto';
import assert from 'node:assert/strict';
import {test} from 'node:test';
const html=readFileSync(new URL('../docs/finance/index.html',import.meta.url),'utf8');
const take=(start,end)=>html.slice(html.indexOf(start),html.indexOf(end,html.indexOf(start)));
const schema=take('const ST_M=', 'const arrOf=');
const ops=take('const getPath=', 'async function applyInbox(');
const save=take("const DRAFT_KEY=", "/* ========== 計算：貸款");
const identity=take('async function vaultIdentity(', 'function showRecovery(');
const shaCheck=take('async function checkedRemoteSha(', "$('#saveBtn').onclick=");
const boot=take('async function unlockWith(', "$('#lockf').addEventListener");
const fresh=()=>({actions:[],monthly:[],assets:[],settings:{l3Each:50000},policy:{funds:[]},holdings:[
  {id:'FAKE-A',name:'A',shares:100,cost:1000,src:'同步',syncAt:'2026-12-30',note:'keep'},
  {id:'FAKE-B',name:'B',shares:200,cost:2000,src:'同步',syncAt:'2026-12-30'},
  {id:'FAKE-C',name:'C',shares:300,cost:3000}]});
const clone=x=>JSON.parse(JSON.stringify(x));
const make=(D)=>new Function('D','structuredClone',schema+ops+'return {applyOps,get:()=>D}') (D,clone);
const sync=(patch={})=>({op:'sync',path:'holdings',key:'id',source:'永豐',asof:'2026-12-31',observedAt:'2026-12-31T07:00:00Z',values:[{id:'FAKE-A',name:'A',shares:90,cost:900,syncAt:'2026-12-31'}],...patch});
const add={op:'push',path:'actions',value:{text:'測試',done:false}};
test('部分同步保留缺檔股數與手動持股',()=>{
  const m=make(fresh());m.applyOps([sync()]);
  assert.equal(m.get().holdings[0].shares,90);assert.equal(m.get().holdings[0].note,'keep');
  assert.equal(m.get().holdings[1].shares,200);assert.match(m.get().holdings[1].syncStatus,/待核對/);
  assert.equal(m.get().holdings[2].shares,300);assert.equal(m.get().holdings[2].syncStatus,undefined);
});
test('較舊同步不覆蓋新版本',()=>{
  const m=make(fresh());m.applyOps([sync()]);const after=clone(m.get());
  assert.throws(()=>m.applyOps([sync({asof:'2026-12-30',observedAt:'2026-12-30T07:00:00Z',values:[{id:'FAKE-A',shares:1,cost:1,syncAt:'2026-12-30'}]})]));assert.deepEqual(m.get(),after);
});
for(const [label,patch] of Object.entries({
  '備用股數':{source:'HOLDINGS'},'無來源':{source:undefined},'空快照':{values:[]},
  '無時間':{observedAt:undefined},'無股數':{values:[{id:'FAKE-A',cost:9,syncAt:'2026-12-31'}]},
  '負股數':{values:[{id:'FAKE-A',shares:-1,cost:9,syncAt:'2026-12-31'}]},
  '重複代號':{values:[...sync().values,...sync().values]},
  '錯誤日期':{asof:'2026-12-30'},
})){
  test('拒絕'+label+'，整筆不變',()=>{const m=make(fresh()),before=clone(m.get());assert.throws(()=>m.applyOps([add,sync(patch)]));assert.deepEqual(m.get(),before);});
}
test('月底更新正常合併',()=>{const m=make(fresh());m.applyOps([{op:'upsert',path:'monthly',key:'month',value:{month:'2026-12',income:123,status:'待分類'}},{op:'upsert',path:'assets',key:'name',value:{name:'測試',amount:333}},add,{op:'set',path:'policy.value',value:42}]);assert.equal(m.get().monthly[0].income,123);assert.equal(m.get().assets[0].amount,333);assert.equal(m.get().actions.length,1);assert.equal(m.get().policy.value,42);});
for(const bad of [null,{op:'set',path:'settings.threshold',value:-1},{op:'set',path:'settings.l3Each',value:-1},{op:'set',path:'inboxApplied',value:[]},{op:'set',path:'__proto__.polluted',value:true},{op:'upsert',path:'assets',key:'name',value:{name:'測試',amount:'oops'}}]){
  test('信箱有異常操作時全部回復 '+JSON.stringify(bad),()=>{const m=make(fresh());assert.throws(()=>m.applyOps([add,bad]));assert.equal(m.get().actions.length,0);});
}
test('同 ID 清理後重現仍不應重複套用',async()=>{
  const m=fresh();m.inboxKey={priv:{}};m.inboxApplied=['old-id'];
  const fn=new Function('D','fetch','openInboxItem','applyOps',take('async function applyInbox(', 'async function boot(')+'return applyInbox')(
    m,async()=>({ok:true,json:async()=>({items:[]})}),()=>{throw Error('unexpected')},()=>{throw Error('unexpected')});
  await fn();assert.deepEqual(m.inboxApplied,['old-id']);
});
const vault=(ct)=>({v:1,kdf:'PBKDF2-SHA256',iter:310000,salt:'mock',iv:'mock',ct});
const response=(v,sha='sha-old')=>({ok:true,json:async()=>({sha,encoding:'base64',content:Buffer.from(JSON.stringify(v)).toString('base64')})});
const check=new Function('crypto','TextEncoder','TextDecoder','unb64',identity+shaCheck+'return {vaultIdentity,checkedRemoteSha}')(webcrypto,TextEncoder,TextDecoder,s=>Uint8Array.from(Buffer.from(s,'base64')));
test('相同資料才回傳已核對的 GitHub SHA',async()=>{const base=await check.vaultIdentity(vault('A'));assert.equal(await check.checkedRemoteSha(response(vault('A')),base),'sha-old');});
test('跨裝置先存 B，舊版 A 無法取得寫入 SHA',async()=>{const base=await check.vaultIdentity(vault('A'));await assert.rejects(check.checkedRemoteSha(response(vault('B'),'sha-new'),base),/版本衝突/);});
test('讀取失敗不可繼續寫入',async()=>{await assert.rejects(check.checkedRemoteSha({ok:false,status:404},'base'),/404/);});
test('雲端內容無資料拒絕儲存',async()=>{await assert.rejects(check.checkedRemoteSha({ok:true,json:async()=>({sha:'foo'})},'base'),/無法確認/);});
test('解鎖先比對草稿來源版本而不是時間戳',()=>{assert.match(boot,/dv\.base!==BASE/);assert.doesNotMatch(boot,/dd\.savedAt/);});
test('PUT 使用剛核對的 SHA，並在之前保留加密草稿',()=>{assert.ok(save.indexOf('writeDraft(v,base,repo)')<save.indexOf('await checkedRemoteSha(cur,base)'));assert.ok(save.indexOf('await checkedRemoteSha(cur,base)')<save.indexOf("method:'PUT'"));assert.match(save,/content:btoa\(body\),sha,branch:'main'/);});

function saveHarness({remote,putStatus=200}){
  const elements=new Map(), store=new Map([['fin.token','fake']]), calls=[];
  const $=s=>{if(!elements.has(s))elements.set(s,{});return elements.get(s)};
  const ls={get:k=>store.get(k)||null,del:k=>store.delete(k)};
  const localStorage={getItem:k=>store.get(k)||null,setItem:(k,v)=>store.set(k,v)};
  const fetch=async (url,options)=>{
    calls.push({url,options});
    return options.method==='PUT'?{ok:putStatus===200,status:putStatus}:response(remote,'checked-sha');
  };
  const fn=new Function('$','ls','localStorage','fetch','crypto','TextEncoder','TextDecoder','unb64','btoa','window','setTimeout','clearTimeout',
    "let D={},VAULT=null,dirty=true; const repoName=()=> 'test/repo';const upsertSnap=()=>false;const showBanner=()=>{};const encryptData=async()=>({v:1,kdf:'PBKDF2-SHA256',iter:310000,salt:'mock',iv:'mock',ct:'new'});"+
    save+"return {init:async v=>{VAULT=v;BASE=await vaultIdentity(v)},save:()=>$('#saveBtn').onclick(),status:()=>$('#savest').textContent};");
  const h=fn($,ls,localStorage,fetch,webcrypto,TextEncoder,TextDecoder,s=>Uint8Array.from(Buffer.from(s,'base64')),s=>Buffer.from(s).toString('base64'),{addEventListener(){}},setTimeout,clearTimeout);
  return {...h,store,calls};
}
test('儲存按鈕：不同版本只讀取，不送 PUT，草稿仍在',async()=>{
  const h=saveHarness({remote:vault('B')});await h.init(vault('A'));await h.save();
  assert.equal(h.calls.length,1);assert.match(h.status(),/未覆寫/);assert.ok(h.store.get('fin.draft.v2'));
});
test('儲存按鈕：核對成功後才使用 SHA 同步並清理草稿',async()=>{
  const h=saveHarness({remote:vault('A')});await h.init(vault('A'));await h.save();
  assert.equal(h.calls.length,2);assert.equal(JSON.parse(h.calls[1].options.body).sha,'checked-sha');assert.match(h.status(),/已同步/);assert.equal(h.store.has('fin.draft.v2'),false);
});
test('儲存按鈕：核對後另一裝置搶先寫入，409 保留草稿',async()=>{
  const h=saveHarness({remote:vault('A'),putStatus:409});await h.init(vault('A'));await h.save();
  assert.equal(h.calls.length,2);assert.match(h.status(),/未覆寫/);assert.ok(h.store.get('fin.draft.v2'));
});

test('舊草稿差異僅比較財務欄位，不洩露私鑰且不變動資料',()=>{
  const diff=new Function(take('function draftDifferences(', "$('#draftPreview').onclick=")+'return draftDifferences')();
  const a={assets:[{name:'fake',amount:100}],inboxKey:{priv:'mock-private-old'}};
  const b={assets:[{name:'fake',amount:200}],inboxKey:{priv:'mock-private-new'}};
  const before=JSON.stringify([a,b]),result=diff(a,b);
  assert.equal(result.count,1);assert.match(result.changes[0],/100.*200/);
  assert.doesNotMatch(JSON.stringify(result),/mock-private/);assert.equal(JSON.stringify([a,b]),before);
});
test('以舊版 ECDH 更新格式加解密月報，且無來源同步整筆略過',async()=>{
  const {sealItem}=await import('../tools/finance_inbox.mjs');
  const kp=await webcrypto.subtle.generateKey({name:'ECDH',namedCurve:'P-256'},true,['deriveKey']);
  const pub=await webcrypto.subtle.exportKey('jwk',kp.publicKey);
  const priv=await webcrypto.subtle.exportKey('jwk',kp.privateKey);
  const good=await sealItem(pub,{summary:'測試月報',ops:[{op:'upsert',path:'monthly',key:'month',value:{month:'2026-12',income:123}},{op:'upsert',path:'assets',key:'name',value:{name:'測試帳戶',amount:456}},{op:'push',path:'actions',value:{text:'測試事項',done:false}}]});
  const bad=await sealItem(pub,{summary:'測試舊同步',ops:[{op:'push',path:'actions',value:{text:'不應加入'}},{op:'sync',path:'holdings',key:'id',values:[]}]});
  const model=fresh();model.inboxKey={pub,priv};model.inboxApplied=[];
  const f=new Function('D','crypto','TextDecoder','unb64','fetch','structuredClone',
    schema+take('const EC=', 'async function boot(')+'return {applyInbox,get:()=>D}')(
    model,webcrypto,TextDecoder,s=>Uint8Array.from(Buffer.from(s,'base64')),async()=>({ok:true,json:async()=>({items:[good,bad]})}),clone);
  assert.match(await f.applyInbox(),/1 筆/);assert.equal(f.get().monthly[0].income,123);assert.equal(f.get().assets[0].amount,456);assert.equal(f.get().actions.length,1);assert.deepEqual(f.get().inboxApplied,[good.id]);
  await f.applyInbox();assert.equal(f.get().actions.length,1);
});
