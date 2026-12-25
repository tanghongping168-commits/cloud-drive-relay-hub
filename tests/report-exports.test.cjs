const {test} = require('node:test');
const assert = require('node:assert/strict');
const {readFileSync} = require('node:fs');
const vm = require('node:vm');
const source = readFileSync(require.resolve('../static/js/report_exports.js'), 'utf8');
const tick = () => new Promise(setImmediate);
const job = (changes = {}) => ({id:'a'.repeat(32), dataset:'ledger', tenant_id:'agent-a', status:'queued',
  filters:{kind:'capture'}, snapshot:'9007199254740993', rows:0, created_at:1000, expires_at:null, error_code:'', ...changes});

function harness({admin=false, storage=new Map(), storageFails=false, initial=[], owner='creator-a'} = {}) {
  const nodes = new Map(), requests = [], responses = [], timers = new Map(), listeners = new Map();
  let serial = 0, form = {dataset:'ledger', params:new URLSearchParams({kind:'capture'})};
  function element() {
    return {children:[], listeners:new Map(), dataset:{}, hidden:false, disabled:false, textContent:'',
      setAttribute(name, value) { this[name] = value; },
      append(...values) { this.children.push(...values); },
      replaceChildren(...values) { this.children = values; },
      insertRow() { const row = element(); this.children.push(row); return row; },
      insertCell() { const cell = element(); this.children.push(cell); return cell; },
      addEventListener(name, callback) { this.listeners.set(name, callback); }};
  }
  for (const id of ['report-exports','export-message','export-create','export-abandon','export-refresh','export-older','export-rows']) nodes.set(id, element());
  const root = element();
  root.dataset = {admin:String(admin), exportOwner:owner, exportCsrf:'c'.repeat(64)};
  const document = {hidden:false, getElementById:id=>nodes.get(id), createElement:element,
    addEventListener(name, callback) { listeners.set(name, callback); }};
  const context = {module:{exports:{}}, document, AbortSignal, URLSearchParams,
    crypto:{randomUUID:()=>`export-request-${++serial}`.padEnd(32,'x')},
    sessionStorage:{getItem(key) { if(storageFails)throw Error('blocked'); return storage.get(key)||null; },
      setItem(key,value) { if(storageFails)throw Error('blocked'); storage.set(key,value); },
      removeItem(key) { if(storageFails)throw Error('blocked'); storage.delete(key); }},
    setTimeout(fn,ms) { const id=++serial;timers.set(id,{fn,ms});return id; },
    clearTimeout(id) { timers.delete(id); },
    addEventListener(name,fn) { listeners.set(name,fn); }};
  vm.runInNewContext(source, context);
  let first = true;
  const controller = context.module.exports.mount({root, base:'/reports/exports', selection:()=>form,
    async fetcher(url, options) {
      requests.push({url,options});
      let value;
      if(first) {first=false;value={items:initial,next_before:null};}
      else value=responses.length?responses.shift():{items:[],next_before:null};
      if(value instanceof Error)throw value;
      value=await value;
      return {ok:true,json:async()=>({success:true,data:value})};
    }});
  return {controller,nodes,requests,responses,timers,storage,document,listeners,
    setForm(value) {form=value;},
    posts() {return requests.filter(r=>r.options.method==='POST');},
    rows() {return nodes.get('export-rows').children;}};
}

test('large export queues with CSRF and renders a normal authenticated download, not a blob', async()=>{
  const h=harness();await tick();
  h.responses.push(job(),{items:[job({status:'ready',rows:10001,expires_at:90000})],next_before:null});
  await h.controller.submit();
  assert.equal(h.posts().length,1);
  assert.equal(h.posts()[0].options.headers['X-Agent-CSRF'],'c'.repeat(64));
  assert.equal(h.posts()[0].options.credentials,'same-origin');
  assert.equal(h.storage.size,0);
  const link=h.rows()[0].children[5].children[0];
  assert.equal(link.href,'/reports/exports/'+'a'.repeat(32)+'/download');
  assert.equal(h.rows()[0].children[3].textContent,'10001');
  h.controller.close();
});

test('lost response retries the original key and body even after filters change',async()=>{
  const h=harness();await tick();
  h.responses.push(Error('lost response'));
  await h.controller.submit();
  assert.equal(h.storage.size,1);
  h.setForm({dataset:'deliveries',params:new URLSearchParams({mode:'platform'})});
  h.responses.push(job());
  await h.controller.submit();
  const [a,b]=h.posts();
  assert.equal(a.options.headers['Idempotency-Key'],b.options.headers['Idempotency-Key']);
  assert.equal(a.options.body,b.options.body);
  assert.equal(h.storage.size,0);
  h.controller.close();
});

test('pending submission survives reload but is isolated by creator',async()=>{
  const h=harness();await tick();h.responses.push(Error('unknown'));await h.controller.submit();h.controller.close();
  const restored=harness({storage:h.storage});await tick();
  restored.responses.push(job());await restored.controller.submit();
  assert.equal(restored.posts()[0].options.headers['Idempotency-Key'],h.posts()[0].options.headers['Idempotency-Key']);
  const foreign=harness({storage:new Map(h.storage),owner:'creator-b'});await tick();
  assert.equal(foreign.nodes.get('export-create').textContent,'后台导出');
  restored.controller.close();foreign.controller.close();
});

test('double clicks cannot submit another job while the first request is unresolved',async()=>{
  const h=harness();await tick();
  let resolve;h.responses.push(new Promise(done=>{resolve=done;}));
  const first=h.controller.submit();await tick();await h.controller.submit();
  assert.equal(h.posts().length,1);
  assert.equal(h.nodes.get('export-create').disabled,true);
  resolve(job());await first;
  assert.equal(h.nodes.get('export-create').disabled,false);h.controller.close();
});

test('expired retry preserves snapshot precision and admin scope with a new explicit request',async()=>{
  const h=harness({admin:true,initial:[job({status:'expired',expires_at:1})]});await tick();
  h.responses.push(job());
  h.rows()[0].children[5].children[0].listeners.get('click')();await tick();
  const request=h.posts()[0];
  assert.equal(request.options.headers['X-Distribution-Admin-CSRF'],'c'.repeat(64));
  const data=JSON.parse(request.options.body);
  assert.equal(data.filters.snapshot,'9007199254740993');
  assert.equal(data.filters.tenant_id,'agent-a');
  assert.equal(data.filters.kind,'capture');h.controller.close();
});

test('cancel uses authenticated CSRF endpoint and never creates a replacement',async()=>{
  const h=harness({initial:[job()]});await tick();
  h.responses.push(job({status:'cancelled'}));
  await h.rows()[0].children[5].children[0].listeners.get('click')();await tick();
  assert.equal(h.posts().length,1);
  assert.ok(h.posts()[0].url.endsWith('/cancel'));
  assert.equal(h.posts()[0].options.body,'{}');h.controller.close();
});

test('polling is bounded, pauses while hidden and stops on page exit',async()=>{
  const h=harness({initial:[job()]});await tick();
  assert.equal(h.timers.size,1);
  assert.equal([...h.timers.values()][0].ms,5000);
  h.document.hidden=true;h.listeners.get('visibilitychange')();
  assert.equal(h.timers.size,0);
  h.document.hidden=false;h.responses.push({items:[job()],next_before:null});
  h.listeners.get('visibilitychange')();await tick();assert.equal(h.timers.size,1);
  h.listeners.get('pagehide')();assert.equal(h.timers.size,0);
  const count=h.requests.length;await h.controller.load();assert.equal(h.requests.length,count);
});

test('storage failure keeps in-page idempotency and unsafe response IDs never become links',async()=>{
  const h=harness({storageFails:true});await tick();
  h.responses.push(Error('unknown'));await h.controller.submit();
  h.responses.push(job(),{items:[job({id:'../../private',status:'ready'})],next_before:null});
  await h.controller.submit();
  assert.equal(h.posts()[0].options.headers['Idempotency-Key'],h.posts()[1].options.headers['Idempotency-Key']);
  assert.match(h.nodes.get('export-message').textContent,/响应无效/);
  assert.equal(h.rows().length,0);h.controller.close();
});

test('browser back-forward restoration resumes a closed task panel',async()=>{
  const h=harness({initial:[job()]});await tick();
  h.listeners.get('pagehide')();assert.equal(h.timers.size,0);
  h.responses.push({items:[job()],next_before:null});
  h.listeners.get('pageshow')();await tick();
  assert.equal(h.requests.length,2);
  assert.equal(h.timers.size,1);h.controller.close();
});

test('failed jobs show an actionable reason and can be explicitly regenerated',async()=>{
  const h=harness({initial:[job({status:'failed',error_code:'EXPORT_STORAGE_FULL'})]});await tick();
  assert.match(h.rows()[0].children[2].textContent,/存储空间不足/);
  assert.equal(h.rows()[0].children[5].children[0]['aria-label'],'重新生成');
  h.controller.close();
});
