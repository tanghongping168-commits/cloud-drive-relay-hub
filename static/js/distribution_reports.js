"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const root = $("distribution-reports"), form = $("report-filter");
  const admin = root.dataset.admin === "true";
  const base = admin ? "/admin/api/distribution/reports/" : "/agent-api/v1/reports/";
  const states = {pending:"处理中",succeeded:"成功",failed:"失败",reconciliation:"待核对"};
  const modes = {agent:"代理",platform:"总站",original:"原链"};
  const kinds = {recharge:"充值",reserve:"冻结",capture:"消费",release:"释放",reversal:"冲正",adjustment:"调整"};
  const fields = {
    deliveries:[["created_at","时间（UTC）"],["id","领取编号"],...(admin?[["tenant_id","代理标识"]]:[]),["status","状态"],["mode","归属"],["cost_points","订单积分"]],
    ledger:[["created_at","时间（UTC）"],["id","流水编号"],...(admin?[["tenant_id","代理标识"]]:[]),["kind","类型"],["available_delta","可用变动"],["reserved_delta","冻结变动"],["price_version","价格版本"]],
    actions:[["created_at","时间（UTC）"],["actor","管理员"],["action","操作"],["target","对象"],["reason","原因"]]
  };
  let active, result, pages = [null], pageIndex = 0, busy = false;
  const note = (message) => { $("report-message").textContent = message; };
  function controls(disabled) {
    for(const control of form.querySelectorAll("button,input,select"))control.disabled=disabled;
    for(const id of ["report-latest","report-previous","report-next"])$(id).disabled=disabled;
    if(!disabled){$("report-previous").disabled=pageIndex===0;$("report-next").disabled=!result?.next_before;}
    root.setAttribute("aria-busy",String(disabled));
  }
  function table(target, data, columns) {
    const body=$(target);body.replaceChildren();
    for(const item of data){const row=body.insertRow();for(const [field] of columns){let value=item[field];
      if(field.endsWith("_at") && typeof value==="number")value=new Date(value*1000).toISOString().replace("T"," ").slice(0,19);
      if(field==="status")value=states[value]||value;if(field==="mode")value=modes[value]||value;if(field==="kind")value=kinds[value]||value;
      row.insertCell().textContent=String(value??"-");
    }}
    if(!data.length){const cell=body.insertRow().insertCell();cell.colSpan=columns.length;cell.textContent="暂无记录";}
  }
  async function json(path) {
    const response=await fetch(base+path,{credentials:"same-origin",cache:"no-store",headers:{Accept:"application/json"},signal:AbortSignal.timeout(15000)});
    const payload=await response.json();
    if(!response.ok || !payload.success)throw new Error(payload.message||"查询暂不可用，请稍后重试");
    return payload.data;
  }
  function selection() {
    const data=new FormData(form),dataset=data.get("dataset"),params=new URLSearchParams();
    for(const name of ["start","end",...(admin && dataset!=="actions"?["tenant_id"]:[]),...(dataset==="deliveries"?["status","mode"]:dataset==="ledger"?["kind"]:[])]){
      const value=data.get(name);if(value)params.set(name,value);
    }
    return {dataset,params};
  }
  function updateFields(){
    const dataset=form.elements.dataset.value;
    $("report-status-field").hidden=$("report-mode-field").hidden=dataset!=="deliveries";
    $("report-kind-field").hidden=dataset!=="ledger";
    if(admin)$("report-tenant-field").hidden=dataset==="actions";
  }
  async function load(index=0, reset=false) {
    if(busy)return;
    const selected=reset||!active?selection():active;
    busy=true;controls(true);note("");
    try {
      const params=new URLSearchParams(selected.params);
      if(!reset && result?.snapshot)params.set("snapshot",result.snapshot);
      if(!reset && pages[index])params.set("before",pages[index]);
      const next=await json(selected.dataset+"?"+params);
      let totals;
      if(reset||!active){
        const summaryParams=new URLSearchParams();
        for(const name of ["start","end","tenant_id"]){if(selected.params.has(name))summaryParams.set(name,selected.params.get(name));}
        totals=await json("summary?"+summaryParams);
      }
      active=selected;result=next;pageIndex=reset?0:index;
      if(reset)pages=[null];
      pages[pageIndex+1]=result.next_before;
      const columns=fields[active.dataset],head=$("report-columns");head.replaceChildren();const row=head.insertRow();
      for(const [,label] of columns){const cell=document.createElement("th");cell.scope="col";cell.textContent=label;row.append(cell);}
      table("report-rows",result.items,columns);$("report-page").textContent="第 "+(pageIndex+1)+" 页";
      if(totals){
        $("report-period").textContent=totals.start+" 至 "+totals.end+"（UTC）";
        const list=$("report-summary");list.replaceChildren();
        for(const [label,value] of [["期间实扣积分",totals.captured_points],["期间冲正积分",totals.reversed_points],["期间净消费积分",totals.net_consumed_points],["期间充值积分",totals.credited_points],["期间人工调整",totals.adjustment_points],["当前可用积分",totals.available_now],["当前冻结积分",totals.reserved_now],["当前锁定钱包",totals.locked_wallets_now]]){
          const wrap=document.createElement("div"),dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=value;wrap.append(dt,dd);list.append(wrap);
        }
        table("report-groups",totals.deliveries,[["status"],["mode"],["count"]]);
      }
    } catch(error){note(error.message);} finally{busy=false;controls(false);}
  }
  form.addEventListener("submit",(event)=>{event.preventDefault();load(0,true);});
  form.elements.dataset.addEventListener("change",updateFields);
  $("report-latest").addEventListener("click",()=>load(0,true));
  $("report-reset").addEventListener("click",()=>{form.elements.start.value="";form.elements.end.value="";form.elements.status.value="";form.elements.mode.value="";form.elements.kind.value="";if(admin)form.elements.tenant_id.value="";load(0,true);});
  $("report-previous").addEventListener("click",()=>{if(pageIndex>0)load(pageIndex-1);});
  $("report-next").addEventListener("click",()=>{if(result?.next_before)load(pageIndex+1);});
  $("report-export").addEventListener("click",async()=>{
    if(busy)return;
    const selected=selection();
    busy=true;controls(true);note("");
    try {
      const params=selected.params;
      if(active && selected.dataset===active.dataset && params.toString()===active.params.toString() && result)params.set("snapshot",result.snapshot);
      const response=await fetch(base+selected.dataset+"/export?"+params,{credentials:"same-origin",cache:"no-store",signal:AbortSignal.timeout(15000)});
      if(!response.ok){const payload=await response.json();throw new Error(payload.message||"导出失败，请稍后重试");}
      const blob=await response.blob(),url=URL.createObjectURL(blob),link=document.createElement("a");link.href=url;link.download="distribution-"+selected.dataset+".csv";link.hidden=true;document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
      note("导出完成");
    }catch(error){note(error.message);}finally{busy=false;controls(false);}
  });
  if(admin){const tenant=new URL(location.href).searchParams.get("tenant_id");if(tenant)form.elements.tenant_id.value=tenant;}
  if (typeof window.mountReportExports === "function") window.mountReportExports({root, base:base+"exports", selection});
  updateFields();load(0,true);
})();
