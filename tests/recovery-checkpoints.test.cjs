const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require.resolve('../static/js/distribution_recovery.js'), 'utf8');
const tick = () => new Promise(setImmediate);

function harness(detail, options={}) {
  function element() {
    return {children:[], listeners:new Map(), dataset:{}, value:'', disabled:false,
      textContent:'', hidden:false, open:false,
      set innerHTML(_) { throw Error('Unsafe HTML rendering'); },
      append(...children) { this.children.push(...children); },
      insertRow() {const row=element();this.children.push(row);row.insertCell=()=>{const cell=element();row.children.push(cell);return cell;};return row;},
      replaceChildren(...children) { this.children=children; },
      add(child) { this.children.push(child); },
      addEventListener(name, listener) { this.listeners.set(name,listener); },
      querySelectorAll() { return []; },querySelector() { return this.submit; },
      reset() {}, showModal() { this.open=true; }, close() { this.open=false; }};
  }
  const nodes = new Map();
  for (const id of ['distribution-admin','distribution-message','recovery-form','recovery-dialog',
    'recovery-detail','recovery-title','recovery-message','recovery-close','recovery-evidence',
    'recovery-refresh','recovery-transfer-rows','recovery-cleanup-rows','recovery-orphan-rows','recovery-remote-rows',
    'recovery-transfer-next','recovery-cleanup-next','recovery-orphan-next','recovery-remote-next']) nodes.set(id,element());
  nodes.get('distribution-admin').dataset.csrf='c'.repeat(64);
  const fields=[];
  for(const name of ['outcome','generation','file_id','share_link','resource_name','confirmation','reviewed','reason']){const field=element();field.name=name;fields.push(field);fields[name]=field;}
  nodes.get('recovery-form').elements=fields;
  nodes.get('recovery-form').submit=element();
  const requests=[];
  vm.runInNewContext(source, {document:{getElementById:id=>nodes.get(id),createElement:element},
    window:{}, AbortSignal, TextEncoder,crypto:require('node:crypto').webcrypto,sessionStorage:options.storage,
    Option:function(label,value) {return {label,value};},
    fetch:async(url,requestOptions)=>{requests.push({url,options:requestOptions});return options.respond?options.respond(url,requestOptions):{ok:true,json:async()=>({success:true,data:detail})};}});
  return {nodes,requests,async open(kind='transfer') {
    nodes.get('recovery-'+kind+'-rows').listeners.get('click')({target:{closest:()=>({dataset:{kind,identity:detail.id}})}});
    await tick();
  }};
}

function detail(changes={}) {
  return {id:'job-one',tenant_id:'agent-one',cloud_name:'Quark',account_name:'isolated',account_id:1,
    credential_generation:1,current_generation:1,account_busy:false,waiting_count:1,
    waiting_reserved_points:'1',locked_wallets:false,success_allowed:true,...changes};
}

test('MAIN detail renders durable task and file IDs as text without submitting a mutation',async()=>{
  const h=harness(detail({remote_checkpoints:[
    {phase:'save_submitted',evidence:{task_id:'save-task',share_id:null,file_ids:null}},
    {phase:'share_completed',evidence:{task_id:'share-task',share_id:'share-id',file_ids:['one','two']}}]}));
  await h.open();
  const rows=h.nodes.get('recovery-detail').children;
  assert.equal(rows.at(-3).textContent,'save-task');
  assert.equal(rows.at(-1).textContent,'share-task / share-id / one, two');
  assert.equal(h.nodes.get('recovery-dialog').open,true);
  assert.equal(h.requests.length,1);
  assert.equal(h.requests[0].options.method,undefined);
  assert.equal(h.requests[0].options.credentials,'same-origin');
  assert.equal(h.requests[0].options.cache,'no-store');
  h.nodes.get('recovery-close').listeners.get('click')();
  assert.equal(h.nodes.get('recovery-dialog').open,false);
});

test('orphan review shows protection and disables deletion without approval',async()=>{
  const h=harness(detail({id:'17',kind:'orphan',job_id:'job-one',file_id:'<b>owned</b>',provenance:'listing_candidate',
    references:[{kind:'resource',id:'5'}],reasons:['ORPHAN_NOT_DELETE_PROOF','ORPHAN_REFERENCED'],cleanup_status:null,
    cleanup_allowed:false,adopt_allowed:false,absent_allowed:false}));
  await h.open('orphan');
  assert.equal(h.nodes.get('recovery-dialog').open,true);
  const choices=h.nodes.get('recovery-form').elements.outcome.children;
  assert.equal(choices.find(c=>c.value==='cleanup').disabled,true);
  assert.equal(choices.find(c=>c.value==='adopt').disabled,true);
  assert.equal(choices.find(c=>c.value==='keep').disabled,false);
  assert.equal(h.nodes.get('recovery-form').elements.file_id.value,'<b>owned</b>');
  assert.equal(h.nodes.get('recovery-form').elements.file_id.readOnly,false);
  assert.equal(h.requests.length,1);
});

test('old cases without checkpoints retain their existing detail and close interaction',async()=>{
  const h=harness(detail());await h.open();
  assert.equal(h.nodes.get('recovery-dialog').open,true);
  assert.equal(h.nodes.get('distribution-message').textContent,'');
  assert.equal(h.nodes.get('recovery-detail').children[1].textContent,'job-one');
  assert.equal(h.nodes.get('recovery-close').disabled,false);
  assert.equal(h.requests.length,1);
});

test('Aliyun native receipts distinguish unknown sync async and completed without filling evidence',async()=>{
  const h=harness(detail({aliyun_receipts:{drive_id:'original-drive',parent_id:'root',planned:3,received:2,completed:1,
    items:[{request_id:'0',file_id:'sync-file',task_id:null,received:true,completed:true},
      {request_id:'1',file_id:'async-file',task_id:'real-task',received:true,completed:false},
      {request_id:'2',file_id:null,task_id:null,received:false,completed:false}],share_file_ids:[],share_id:null}}));
  await h.open();
  const text=h.nodes.get('recovery-detail').children.map(node=>node.textContent);
  assert.ok(text.includes('original-drive'));
  assert.ok(text.includes('2 / 3'));
  assert.ok(text.includes('sync-file / 同步复制 / 已确认完成'));
  assert.ok(text.includes('async-file / real-task / 未确认完成'));
  assert.ok(text.includes('未获文件回执 / 未获任务回执 / 未确认完成'));
  assert.equal(h.nodes.get('recovery-form').elements.file_id.value,'');
  assert.equal(h.nodes.get('recovery-form').elements.share_link.value,'');
  assert.equal(h.requests.length,1);
  assert.equal(h.requests[0].options.method,undefined);
});

test('Aliyun native identifiers and share evidence are inert text not HTML or download links',async()=>{
  const bad='<img src=x onerror=alert(1)>';
  const h=harness(detail({aliyun_receipts:{drive_id:bad,parent_id:'root',planned:1,received:1,completed:1,
    items:[{request_id:bad,file_id:bad,task_id:bad,received:true,completed:true}],share_file_ids:[bad],share_id:bad}}));
  await h.open();
  const text=h.nodes.get('recovery-detail').children.map(node=>node.textContent);
  assert.ok(text.includes(bad));
  assert.ok(text.includes('阿里复制 #'+bad));
  assert.equal(h.nodes.get('recovery-dialog').open,true);
  assert.equal(h.requests.length,1);
});

test('unexpected markup in receipt identifiers remains inert text',async()=>{
  const task='<img src=x onerror=alert(1)>', phase='<script>bad()</script>';
  const h=harness(detail({remote_checkpoints:[{phase,evidence:{task_id:task,file_ids:['<b>file</b>']}}]}));
  await h.open();
  const rows=h.nodes.get('recovery-detail').children;
  assert.equal(rows.at(-2).textContent,phase);
  assert.equal(rows.at(-1).textContent,task+' / <b>file</b>');
  assert.equal(h.nodes.get('recovery-dialog').open,true);
});

test('query outcome and candidate IDs are read-only data, not automatic evidence submission',async()=>{
  const h=harness(detail({remote_probe:{status:'manual',attempts:3,error_code:'QUERY_SHARE_UNKNOWN',candidate_file_ids:['file-one','<b>two</b>']}}));
  await h.open();
  const rows=h.nodes.get('recovery-detail').children;
  assert.equal(rows.at(-7).textContent,'manual');
  assert.equal(rows.at(-5).textContent,'3');
  assert.equal(rows.at(-3).textContent,'QUERY_SHARE_UNKNOWN');
  assert.equal(rows.at(-1).textContent,'file-one, <b>two</b>');
  assert.equal(h.requests.length,1);
  assert.equal(h.requests[0].options.method,undefined);
});

test('blocked session storage and a lost response retry the same review key',async()=>{
  let posts=0;
  const h=harness(detail({id:'17',kind:'orphan',job_id:'job-one',file_id:'owned',provenance:'provider_response',references:[],reasons:[],cleanup_status:null,cleanup_allowed:true,adopt_allowed:true,absent_allowed:true,expected:'e'.repeat(64)}),{
    storage:{getItem(){throw Error('blocked');},setItem(){throw Error('blocked');},removeItem(){throw Error('blocked');}},
    respond(url,options){
      if(options.method==='POST'){
        posts++;return posts===1?{ok:false,status:503,json:async()=>({message:'response unavailable'})}:{ok:true,json:async()=>({success:true,data:{remaining_obligations:0}})};
      }
      if(url.endsWith('/17'))return {ok:true,json:async()=>({success:true,data:{id:'17',kind:'orphan',job_id:'job-one',file_id:'owned',provenance:'provider_response',references:[],reasons:[],cleanup_status:null,credential_generation:1,expected:'e'.repeat(64)}})};
      return {ok:true,json:async()=>({success:true,data:{items:[],next_before:null}})};
    }});
  await h.open('orphan');
  const form=h.nodes.get('recovery-form');
  form.elements.outcome.value='keep';form.elements.confirmation.value='17';form.elements.reviewed.checked=true;form.elements.reason.value='verified physical file';
  await form.listeners.get('submit')({preventDefault(){}});
  assert.equal(h.nodes.get('recovery-close').disabled,true);
  await form.listeners.get('submit')({preventDefault(){}});
  const mutations=h.requests.filter(r=>r.options.method==='POST');
  assert.equal(mutations.length,2);
  assert.equal(mutations[0].options.headers['Idempotency-Key'],mutations[1].options.headers['Idempotency-Key']);
  assert.equal(mutations[0].options.body,mutations[1].options.body);
  assert.equal(form.hidden,true);
  assert.equal(h.nodes.get('recovery-message').textContent,'核对结果已保存');
});
