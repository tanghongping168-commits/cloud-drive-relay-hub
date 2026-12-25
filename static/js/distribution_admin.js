"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const root = $("distribution-admin");
  let tenants = [], nextAfter = null, currentTenant = null, priceVersion = null;
  const requests = new Map();
  const pendingActions = new Map();
  const operationPrefix = "distribution-admin-operation:" + root.dataset.csrf.slice(0,16) + ":";
  let submitting = false;
  let detailSequence = 0;
  let priceRequest = 0;
  let policyRequest = 0, policyVersion = null;
  let capacityRequest = 0, capacityVersion = null, capacityLoading = false;
  const capacityNames = {
    PENDING_PER_SHOP:"每店待处理领取上限",QUEUED_GLOBAL:"全站未完成转存上限",
    MAIN_JOBS_PER_UTC_DAY:"总站每日新转存预算（UTC）",RUNNING_GLOBAL:"全站运行并发",
    RUNNING_PER_CLOUD:"单网盘运行并发",RUNNING_PER_OWNER_CLOUD:"单租户单网盘运行并发"
  };
  const capacityFields = $("capacity-fields"),capacityForm = $("capacity-form");
  for(const [name,title] of Object.entries(capacityNames)){
    const fieldset=document.createElement("fieldset"),legend=document.createElement("legend"),label=document.createElement("label"),toggle=document.createElement("input"),input=document.createElement("input"),info=document.createElement("small");
    legend.textContent=title;label.className="capacity-override";toggle.type="checkbox";toggle.name="override_"+name;
    label.append(toggle,document.createTextNode("自定义"));input.name=name;input.type="number";input.step="1";input.required=true;input.disabled=true;
    input.min=name==="MAIN_JOBS_PER_UTC_DAY"?"0":"1";input.setAttribute("aria-label",title);info.id="capacity-info-"+name;
    fieldset.append(legend,label,input,info);capacityFields.append(fieldset);toggle.addEventListener("change",syncCapacity);
  }
  function syncCapacity(){
    const locked=submitting||capacityLoading||pendingActions.has("capacity-form")||capacityVersion===null;
    for(const control of capacityForm.elements)control.disabled=locked;
    for(const name of Object.keys(capacityNames))capacityForm.elements[name].disabled=locked||!capacityForm.elements["override_"+name].checked;
    if(pendingActions.has("capacity-form")&&!submitting&&!capacityLoading)capacityForm.querySelector("button[type=submit]").disabled=false;
  }
  syncCapacity();
  const publicAccessNames={REGISTRATIONS_PER_UTC_DAY:"每日新开店名额（UTC）",SEARCHES_PER_UTC_DAY:"全站每日搜索预算（UTC）",SEARCHES_PER_SHOP_UTC_DAY:"每店每日搜索预算（UTC）",SEARCHES_PER_5_MINUTES:"全站五分钟搜索预算"};
  const publicAccessForm=$("public-access-form");
  let publicAccessVersion=null,publicAccessLoading=false,publicAccessRequest=0;
  for(const [name,title] of Object.entries(publicAccessNames)){
    const fieldset=document.createElement("fieldset"),legend=document.createElement("legend"),label=document.createElement("label"),toggle=document.createElement("input"),input=document.createElement("input"),info=document.createElement("small");
    legend.textContent=title;label.className="capacity-override";toggle.type="checkbox";toggle.name="override_"+name;
    label.append(toggle,document.createTextNode("自定义"));input.name=name;input.type="number";input.min="0";input.step="1";input.required=true;input.disabled=true;input.setAttribute("aria-label",title);info.id="public-access-info-"+name;
    fieldset.append(legend,label,input,info);$("public-access-fields").append(fieldset);toggle.addEventListener("change",syncPublicAccess);
  }
  function syncPublicAccess(){
    const locked=submitting||publicAccessLoading||pendingActions.has("public-access-form")||publicAccessVersion===null;
    for(const control of publicAccessForm.elements)control.disabled=locked;
    for(const name of Object.keys(publicAccessNames))publicAccessForm.elements[name].disabled=locked||!publicAccessForm.elements["override_"+name].checked;
    if(pendingActions.has("public-access-form")&&!submitting&&!publicAccessLoading)publicAccessForm.querySelector("button[type=submit]").disabled=false;
  }
  syncPublicAccess();
  let quarantineNext = null;
  function message(text) { $("distribution-message").textContent = text; $("detail-message").textContent = text; }
  async function api(path, method = "GET", data) {
    const headers = {Accept:"application/json","X-Distribution-Admin-CSRF":root.dataset.csrf};
    let fingerprint;
    if (data !== undefined) {
      if (!globalThis.crypto?.randomUUID || !crypto.subtle) throw new Error("请使用 HTTPS 或本机地址管理");
      headers["Content-Type"] = "application/json";
      fingerprint = method + path + JSON.stringify(data);
      if (!requests.has(fingerprint)) {
        const bytes=await crypto.subtle.digest("SHA-256",new TextEncoder().encode(fingerprint));
        const storageKey=operationPrefix+Array.from(new Uint8Array(bytes),(n)=>n.toString(16).padStart(2,"0")).join("");
        let key=sessionStorage.getItem(storageKey);
        if(!key || !/^[A-Za-z0-9_-]{16,128}$/.test(key)){key=crypto.randomUUID();sessionStorage.setItem(storageKey,key);}
        requests.set(fingerprint,{key,storageKey});
      }
      const prior = requests.get(fingerprint);
      if (Object.hasOwn(prior,"result")) return prior.result;
      headers["Idempotency-Key"] = prior.key;
    }
    const response = await fetch("/admin/api/distribution/"+path,{method,headers,credentials:"same-origin",cache:"no-store",signal:AbortSignal.timeout(15000),body:data===undefined?undefined:JSON.stringify(data)});
    const result = await response.json();
    if (!response.ok || !result.success) {
      if (response.status >= 400 && response.status < 500 && response.status !== 429 && fingerprint) {
        sessionStorage.removeItem(requests.get(fingerprint).storageKey);requests.delete(fingerprint);
      }
      const error = new Error(result.message || "操作失败，请稍后重试");
      error.definitive = response.status >= 400 && response.status < 500 && response.status !== 429;
      throw error;
    }
    if (fingerprint) requests.get(fingerprint).result = result.data;
    return result.data;
  }
  function rows(target, values) {
    const body = $(target); body.replaceChildren();
    for (const cells of values) { const row = body.insertRow(); for (const value of cells) row.insertCell().textContent = String(value ?? "-"); }
    if (!values.length) { const cell = body.insertRow().insertCell(); cell.colSpan=8; cell.textContent="暂无记录"; }
  }
  const statuses = {active:"正常",suspended:"暂停",pending:"处理中",succeeded:"成功",failed:"失败",reconciliation:"待核对",queued:"排队",running:"运行中",remote_done:"待结算",provisioning:"HTTPS 接入中",pending_verification:"等待 DNS 验证",verified:"验证通过",detached:"已解绑"};
  const modes = {agent:"代理",platform:"总站",original:"原链"};
  const types = {recharge:"充值",reserve:"冻结",capture:"消费",release:"释放",reversal:"冲正",adjustment:"调整"};
  const date = (value) => typeof value === "number" ? new Date(value*1000).toLocaleString() : String(value || "-");
  async function refreshTenants(after = "") {
    const form = $("tenant-filter");
    const params = new URLSearchParams({q:form.elements.q.value,status:form.elements.status.value,after});
    const data = await api("tenants?"+params);
    tenants = data.items; nextAfter = data.next_after;
    rows("tenant-rows",tenants.map((t) => [t.login_name,t.hostname,statuses[t.status]||t.status,t.available,t.reserved]));
    if (tenants.length) Array.from($("tenant-rows").rows).forEach((row,index) => {
      const button=document.createElement("button"); button.type="button";button.textContent="查看详情";button.dataset.tenantId=tenants[index].id;
      row.insertCell().append(button);
    });
    $("tenant-next").hidden = !nextAfter;
  }
  async function refreshPricing() {
    const sequence=++priceRequest,controls=Array.from($("pricing-form").elements);
    controls.forEach((control)=>{control.disabled=true;});
    try {
      const data=await api("pricing"), current=data.items[0];
      if(sequence!==priceRequest)return;
      priceVersion=current.version;
      $("pricing-form").elements.points_per_yuan.value=current.points_per_yuan;
      $("pricing-form").elements.delivery_cost_points.value=current.delivery_cost_points;
      rows("pricing-rows",data.items.map((p) => [p.version,p.points_per_yuan,p.delivery_cost_points,p.created_at]));
    } finally {if(sequence===priceRequest && !submitting)controls.forEach((control)=>{control.disabled=false;});}
  }
  async function refreshOperations() {
    const data=await api("operations");
    const list=$("operations-summary");list.replaceChildren();
    for (const [label,value] of [["待消费事件",data.outbox_pending],["隔离事件",data.outbox_quarantined],["锁定钱包",data.wallets_locked],["清理待核对",data.cleanup_uncertain]]) {
      const dt=document.createElement("dt");dt.textContent=label;const dd=document.createElement("dd");dd.textContent=value;list.append(dt,dd);
    }
    rows("operations-rows",data.jobs.map((j) => [statuses[j.status]||j.status,j.count]));
    renderMonitoring(data.monitoring);
    await refreshQuarantine();
  }
  function renderMonitoring(data) {
    const roles={delivery:"转存",maintenance:"账号保活",notifications:"站内通知",domains:"域名检查",cleanup:"文件清理",reports:"后台导出",scheduler:"原站调度"};
    const states={starting:"启动中",busy:"执行中",idle:"循环正常",degraded:"循环异常",stopped:"已停止",failed:"进程异常退出",stale:"心跳过期或执行超时",missing:"尚无运行记录",unavailable:"记录不可用",not_configured:"未配置监控"};
    const alerts={WORKER_UNHEALTHY:"进程未正常运行，请检查对应服务",STORAGE_LOW:"磁盘可用空间不足",SQLITE_RUNTIME_UNSAFE:"SQLite 原生库未满足运行要求",
      TRANSFER_QUEUE_AGED:"转存队列等待超过一分钟",OUTBOX_AGED:"通知事件积压超过五分钟",EXPORT_QUEUE_AGED:"导出队列等待超过一分钟",
      TRANSFER_LEASE_EXPIRED:"转存存在过期执行租约，请核对远端结果",EXPORT_LEASE_EXPIRED:"导出存在过期租约，请检查导出进程",
      TRANSFER_REVIEW_REQUIRED:"存在待核对转存",CLEANUP_REVIEW_REQUIRED:"存在待核对清理",ORPHAN_REVIEW_REQUIRED:"存在待核对的保存文件",REMOTE_INTENT_REVIEW_REQUIRED:"存在缺少保存标识的远端操作",OUTBOX_QUARANTINED:"通知存在隔离事件",WALLET_REVIEW_REQUIRED:"存在锁定钱包，需人工核对",MONITOR_UNAVAILABLE:"监控暂不可用，请检查数据库和存储",MONITOR_CONFIGURATION_MISSING:"未取得有效运行开关，无法确认进程是否齐全"};
    const list=$("operations-alerts");list.replaceChildren();
    $("operations-health").textContent=!data?"尚未取得监控数据":({ok:"本次运行检查正常",warning:"发现需要处理的运行事项",critical:"发现运行异常，请处理后再开放业务",unavailable:"运行检查暂不可用"}[data.status]||"运行状态未知")+"；仅代表本次采样。";
    rows("worker-health-rows",(data?.workers||[]).map(w=>[roles[w.role]||"未知进程",w.expected?(states[w.status]||"未知状态"):"未要求运行",w.last_ok_at?date(w.last_ok_at):"尚无记录",w.failures??"-"]));
    for(const item of data?.alerts||[]){const li=document.createElement("li");li.textContent=(item.role?(roles[item.role]||"未知进程")+"：":"")+(alerts[item.code]||"存在未识别的运行事项");list.append(li);}
    const metrics=$("operations-metrics");metrics.replaceChildren();
    for(const [key,label] of [["transfer_queue","最旧转存等待"],["outbox_pending","最旧通知等待"],["export_queue","最旧导出等待"]]){
      if(data?.metrics?.[key]){const dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=data.metrics[key].oldest_age_seconds+" 秒（"+data.metrics[key].count+" 项）";metrics.append(dt,dd);}
    }
    if(data?.metrics?.storage_free_bytes!==undefined){const dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent="磁盘剩余";dd.textContent=(data.metrics.storage_free_bytes/1073741824).toFixed(2)+" GiB";metrics.append(dt,dd);}
  }
  async function refreshPolicy() {
    const sequence=++policyRequest,form=$("policy-form"),controls=Array.from(form.elements);
    controls.forEach((control)=>{control.disabled=true;});
    try{
      const data=await api("policy");if(sequence!==policyRequest)return;
      policyVersion=data.version;form.elements.depleted_notice_hours.value=data.depleted_notice_hours;
      $("policy-version").textContent="当前版本 "+data.version;
    }finally{if(sequence===policyRequest && !submitting)controls.forEach((control)=>{control.disabled=false;});}
  }
  async function refreshCapacity(afterWrite=false){
    if(pendingActions.has("capacity-form")&&!afterWrite)return;
    const sequence=++capacityRequest;capacityLoading=true;syncCapacity();
    try{
      const data=await api("capacity");if(sequence!==capacityRequest)return;
      capacityVersion=data.version;$("capacity-version").textContent="容量版本 "+data.version;
      for(const item of data.limits){
        const input=capacityForm.elements[item.name];input.max=String(item.ceiling);input.value=String(item.override??item.effective);
        capacityForm.elements["override_"+item.name].checked=item.override!==null;
        $("capacity-info-"+item.name).textContent="当前生效 "+item.effective+" / 部署上限 "+item.ceiling;
      }
      const list=$("capacity-usage");list.replaceChildren();
      for(const [label,value] of [["未完成转存",data.usage.queue_jobs],["有效执行租约",data.usage.leased_jobs],["总站今日新任务",data.usage.main_jobs_utc_day],["总站今日剩余预算",data.usage.main_budget_remaining],["UTC 预算起点",new Date(data.usage.day_start*1000).toISOString()],["采样时间",date(data.usage.as_of)]]){
        const dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=String(value);list.append(dt,dd);
      }
    }finally{if(sequence===capacityRequest){capacityLoading=false;syncCapacity();}}
  }
  async function refreshQuarantine(before=null) {
    const data=await api("outbox/quarantined"+(before?"?before="+before:""));
    quarantineNext=data.next_before;
    rows("quarantine-rows",data.items.map((e)=>[e.id,e.tenant_id,e.event_type,e.error_code,e.attempts]));
    const select=$("notification-retry-form").elements.event_id;select.replaceChildren();
    for(const item of data.items){const option=document.createElement("option");option.value=item.id;option.textContent=item.id;select.append(option);}
    $("notification-retry-form").hidden=!data.items.length;
    $("quarantine-next").hidden=!quarantineNext;
  }
  async function refreshActions() {
    const data=await api("actions");rows("actions-rows",data.items.map((a) => [date(a.created_at),a.actor,a.action,a.target,a.reason]));
  }
  async function refreshPublicAccess(afterWrite=false){
    if(pendingActions.has("public-access-form")&&!afterWrite)return;
    const sequence=++publicAccessRequest;publicAccessLoading=true;syncPublicAccess();
    try{
      const data=await api("public-access");if(sequence!==publicAccessRequest)return;
      publicAccessVersion=data.version;$("public-access-version").textContent="访问预算版本 "+data.version;
      for(const item of data.limits){
        const input=publicAccessForm.elements[item.name];input.max=String(item.ceiling);input.value=String(item.override??item.effective);
        publicAccessForm.elements["override_"+item.name].checked=item.override!==null;
        $("public-access-info-"+item.name).textContent="当前生效 "+item.effective+" / 部署上限 "+item.ceiling;
      }
      const list=$("public-access-usage");list.replaceChildren();
      for(const [label,value] of [["今日已开店",data.usage.registrations_utc_day],["今日已接纳搜索",data.usage.searches_utc_day],["最活跃店铺今日搜索",data.usage.busiest_shop_searches_utc_day],["本五分钟已接纳搜索",data.usage.searches_5_minutes],["UTC 日预算起点",new Date(data.usage.day_start*1000).toISOString()],["五分钟窗口结束",date(data.usage.burst_end)],["采样时间",date(data.usage.as_of)]]){
        const dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=String(value);list.append(dt,dd);
      }
    }finally{if(sequence===publicAccessRequest){publicAccessLoading=false;syncPublicAccess();}}
  }
  const loaders={tenants:refreshTenants,pricing:refreshPricing,policy:async()=>{await refreshPolicy();await refreshCapacity();await refreshPublicAccess();},operations:refreshOperations,recovery:()=>window.DistributionRecovery.refresh(),actions:refreshActions};
  async function switchView(view) {
    for (const button of root.querySelectorAll("[role=tab]")) {
      const selected=button.dataset.view===view;button.setAttribute("aria-selected",String(selected));button.tabIndex=selected?0:-1;
      $("distribution-"+button.dataset.view).hidden=!selected;
    }
    try { await loaders[view]();message(""); } catch(error) { message(error.message); }
  }
  root.querySelector("[role=tablist]").addEventListener("click",(event) => {
    const button=event.target.closest("[data-view]");if(button) switchView(button.dataset.view);
  });
  root.querySelector("[role=tablist]").addEventListener("keydown",(event) => {
    if (!["ArrowLeft","ArrowRight","Home","End"].includes(event.key)) return;
    event.preventDefault();const tabs=Array.from(root.querySelectorAll("[role=tab]"));
    const index=tabs.indexOf(document.activeElement);
    const next=event.key==="Home"?0:event.key==="End"?tabs.length-1:(index+(event.key==="ArrowLeft"?-1:1)+tabs.length)%tabs.length;
    tabs[next].focus();switchView(tabs[next].dataset.view);
  });
  $("tenant-filter").addEventListener("submit",(event) => {event.preventDefault();refreshTenants().catch((error)=>message(error.message));});
  $("tenant-reset").addEventListener("click",()=>{$("tenant-filter").reset();refreshTenants().catch((error)=>message(error.message));});
  $("tenant-next").addEventListener("click",()=>refreshTenants(nextAfter).catch((error)=>message(error.message)));
  $("operations-refresh").addEventListener("click",()=>refreshOperations().catch((error)=>message(error.message)));
  $("quarantine-next").addEventListener("click",()=>refreshQuarantine(quarantineNext).catch((error)=>message(error.message)));
  $("actions-refresh").addEventListener("click",()=>refreshActions().catch((error)=>message(error.message)));
  async function detail(id) {
    const sequence = ++detailSequence;
    const data=await api("tenants/"+id);
    if(sequence!==detailSequence)return;
    currentTenant=data;const content=$("detail-data");content.replaceChildren();
    const list=document.createElement("dl");
    for(const [label,value] of [["店铺",data.slug],["状态",statuses[data.status]],["联系方式",data.contact||"未设置"],["可用积分",data.wallet.available],["冻结积分",data.wallet.reserved],["钱包状态",data.wallet.locked_reason?"已锁定":"正常"]]) {
      const dt=document.createElement("dt");dt.textContent=label;const dd=document.createElement("dd");dd.textContent=value;list.append(dt,dd);
    }
    content.append(list);
    const history=document.createElement("a");history.href="/admin/distribution/reports?tenant_id="+encodeURIComponent(id);history.textContent="完整记录与积分报表";content.append(history);
    const domains=document.createElement("p");domains.textContent=data.domains.map((d)=>d.hostname+" · "+(statuses[d.status]||d.status)).join("\n");domains.style.whiteSpace="pre-wrap";content.append(domains);
    const requests = document.createElement("a");
    requests.href = "/admin/requests?shop=" + encodeURIComponent(data.id);
    requests.textContent = "处理店铺求片";
    content.append(requests);
    $("status-submit").textContent=data.status==="active"?"暂停店铺":"恢复店铺";
    const entries=await api("tenants/"+id+"/entries");
    if(sequence!==detailSequence)return;
    rows("detail-entries",entries.items.map((e)=>[types[e.kind]||e.kind,e.available_delta,e.reserved_delta]));
    const deliveries=await api("tenants/"+id+"/deliveries");
    if(sequence!==detailSequence)return;
    rows("detail-deliveries",deliveries.items.map((d)=>[statuses[d.status]||d.status,modes[d.mode]||"-",d.cost_points,date(d.created_at)]));
    if(!$("tenant-detail").open) $("tenant-detail").showModal();
  }
  $("tenant-rows").addEventListener("click",async(event)=>{
    const button=event.target.closest("[data-tenant-id]");if(!button)return;
    if(pendingActions.size){message("请先重试并确认当前操作结果");return;}
    button.disabled=true;try{await detail(button.dataset.tenantId);}catch(error){message(error.message);}finally{button.disabled=false;}
  });
  $("detail-close").addEventListener("click",()=>{if(submitting || pendingActions.size){message("请先重试并确认当前操作结果");return;}detailSequence++;$("tenant-detail").close();currentTenant=null;$("status-form").reset();$("adjustment-form").reset();});
  $("tenant-detail").addEventListener("cancel",(event)=>{if(submitting || pendingActions.size)event.preventDefault();else detailSequence++;});
  async function submit(event,prepare) {
    event.preventDefault();if(submitting)return;submitting=true;
    message("");
    const form=event.target;
    const controls=Array.from(root.querySelectorAll("button,input,select,textarea"));
    const states=controls.map((control)=>control.disabled);controls.forEach((control)=>{control.disabled=true;});
    try {
      if(!pendingActions.has(form.id))pendingActions.set(form.id,prepare());
      const operation=pendingActions.get(form.id);
      await api(operation.path,operation.method,operation.data);
      await operation.refresh();
      const fingerprint=operation.method+operation.path+JSON.stringify(operation.data);
      const receipt=requests.get(fingerprint);
      if(receipt)sessionStorage.removeItem(receipt.storageKey);
      requests.delete(fingerprint);pendingActions.delete(form.id);
      if(["pricing-form","policy-form","capacity-form","public-access-form"].includes(form.id))form.elements.reason.value="";else form.reset();
      message("操作已完成");
    } catch(error) {
      if(error.definitive)pendingActions.delete(form.id);
      message(error.message);
    }
    finally{
      controls.forEach((control,index)=>{control.disabled=states[index];});submitting=false;
      // An uncertain write must retain its original payload, even after a partial UI refresh.
      for(const candidate of root.querySelectorAll("form")) {
        if(["status-form","adjustment-form","pricing-form","policy-form","notification-retry-form"].includes(candidate.id)) {
          for(const field of candidate.querySelectorAll("input,textarea,select"))field.disabled=pendingActions.has(candidate.id);
        }
      }
      syncCapacity();
      syncPublicAccess();
    }
  }
  $("status-form").addEventListener("submit",(event)=>submit(event,()=>{
    if(!currentTenant)throw new Error("请重新选择店铺");
    const id=currentTenant.id;
    return {path:"tenants/"+id+"/status",method:"PATCH",data:{expected:currentTenant.status,status:currentTenant.status==="active"?"suspended":"active",reason:event.target.elements.reason.value},refresh:async()=>{await detail(id);await refreshTenants();}};
  }));
  $("adjustment-form").addEventListener("submit",(event)=>submit(event,()=>{
    if(!currentTenant)throw new Error("请重新选择店铺");
    const amount=Number(event.target.elements.amount.value),id=currentTenant.id;
    if(!Number.isSafeInteger(amount)||amount===0)throw new Error("请输入非零整数积分");
    return {path:"point-adjustments",method:"POST",data:{tenant_id:id,amount,reason:event.target.elements.reason.value},refresh:async()=>{await detail(id);await refreshTenants();}};
  }));
  $("pricing-form").addEventListener("submit",(event)=>submit(event,()=>{
    const form=event.target;
    return {path:"pricing",method:"POST",data:{expected:priceVersion,points_per_yuan:Number(form.elements.points_per_yuan.value),delivery_cost_points:Number(form.elements.delivery_cost_points.value),reason:form.elements.reason.value},refresh:refreshPricing};
  }));
  $("notification-retry-form").addEventListener("submit",(event)=>submit(event,()=>({path:"outbox/"+encodeURIComponent(event.target.elements.event_id.value)+"/retry",method:"POST",data:{reason:event.target.elements.reason.value},refresh:refreshOperations})));
  $("policy-form").addEventListener("submit",(event)=>submit(event,()=>({path:"policy",method:"POST",data:{expected:policyVersion,depleted_notice_hours:Number(event.target.elements.depleted_notice_hours.value),reason:event.target.elements.reason.value},refresh:refreshPolicy})));
  capacityForm.addEventListener("submit",event=>submit(event,()=>{
    if(capacityVersion===null)throw new Error("请先重新加载容量策略");
    const overrides={};
    for(const name of Object.keys(capacityNames)){
      const input=capacityForm.elements[name],custom=capacityForm.elements["override_"+name].checked;
      const value=custom?Number(input.value):null;
      if(custom&&(!input.value||!Number.isSafeInteger(value)||value<Number(input.min)||value>Number(input.max)))throw new Error("请核对容量限制及部署上限");
      overrides[name]=value;
    }
    return {path:"capacity",method:"POST",data:{expected:capacityVersion,overrides,reason:capacityForm.elements.reason.value},refresh:()=>refreshCapacity(true)};
  }));
  $("capacity-refresh").addEventListener("click",()=>{
    if(pendingActions.has("capacity-form")){message("请先重试并确认当前容量操作结果");return;}
    refreshCapacity().catch(error=>message(error.message));
  });
  refreshTenants().catch((error)=>message(error.message));
  publicAccessForm.addEventListener("submit",event=>submit(event,()=>{
    if(publicAccessVersion===null)throw new Error("请先重新加载访问预算");
    const overrides={};
    for(const name of Object.keys(publicAccessNames)){
      const input=publicAccessForm.elements[name],custom=publicAccessForm.elements["override_"+name].checked,value=custom?Number(input.value):null;
      if(custom&&(!input.value||!Number.isSafeInteger(value)||value<0||value>Number(input.max)))throw new Error("请核对访问预算及部署上限");
      overrides[name]=value;
    }
    return {path:"public-access",method:"POST",data:{expected:publicAccessVersion,overrides,reason:publicAccessForm.elements.reason.value},refresh:()=>refreshPublicAccess(true)};
  }));
  $("public-access-refresh").addEventListener("click",()=>{
    if(pendingActions.has("public-access-form")){message("请先重试并确认当前访问预算操作结果");return;}
    refreshPublicAccess().catch(error=>message(error.message));
  });
})();
