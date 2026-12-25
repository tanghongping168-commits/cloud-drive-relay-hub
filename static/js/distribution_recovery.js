"use strict";
(() => {
  const $=id=>document.getElementById(id),root=$("distribution-admin"),form=$("recovery-form"),dialog=$("recovery-dialog");
  const next={transfer:null,cleanup:null,orphan:null,remote:null};
  let current=null,busy=false,pending=null;
  const storagePrefix="distribution-recovery:"+root.dataset.csrf.slice(0,16)+":";
  const memoryKeys=new Map();
  function operationKey(storage){
    let key=memoryKeys.get(storage);
    try{key=sessionStorage.getItem(storage)||key;}catch{}
    if(!key){key=crypto.randomUUID();memoryKeys.set(storage,key);try{sessionStorage.setItem(storage,key);}catch{}}
    return key;
  }
  function forgetKey(storage){memoryKeys.delete(storage);try{sessionStorage.removeItem(storage);}catch{}}
  async function api(path,options={}){
    const response=await fetch("/admin/api/distribution/recovery/"+path,{credentials:"same-origin",cache:"no-store",signal:AbortSignal.timeout(15000),...options});
    const result=await response.json();
    if(!response.ok || !result.success){const error=new Error(result.message||"服务暂不可用，请稍后重试");error.definitive=response.status>=400&&response.status<500&&response.status!==429;throw error;}
    return result.data;
  }
  async function listing(kind,before=null){
    const data=await api(kind+(before?"?before="+before:"")),body=$("recovery-"+kind+"-rows");body.replaceChildren();next[kind]=data.next_before;
    for(const item of data.items){
      const labels={ORPHAN_NOT_REVIEWED:"待核对",REMOTE_IDENTIFIERS_UNKNOWN:"待补录标识",keep:"保留",absent:"未发现结果",adopt:"已登记分享",cleanup:"已审批清理",ready:"等待清理",running:"清理中",cancelled:"已撤销审批",deleted:"已确认删除",reconciliation:"删除结果待核对",not_deleted:"已确认未删除",locate:"已补录候选"};
      const state=kind==="orphan"||kind==="remote"?(labels[item.error_code]||"待核对"):item.error_code;
      const row=body.insertRow(),values=kind!=="cleanup"?[item.id,item.tenant_id,item.cloud_name,item.account_id,state,new Date(item.updated_at*1000).toLocaleString()]:[item.id,item.tenant_id,state,new Date(item.updated_at*1000).toLocaleString()];
      for(const value of values)row.insertCell().textContent=String(value??"-");
      const button=document.createElement("button");button.type="button";button.textContent="人工核对";button.dataset.kind=kind;button.dataset.identity=item.id;row.insertCell().append(button);
    }
    if(!data.items.length){const cell=body.insertRow().insertCell();cell.colSpan=7;cell.textContent="暂无待核对任务";}
    $("recovery-"+kind+"-next").hidden=!data.next_before;
  }
  async function refresh(){await listing("transfer");await listing("cleanup");await listing("orphan");await listing("remote");}
  function note(message){$("recovery-message").textContent=message;}
  function lock(disabled){for(const control of form.elements)control.disabled=disabled;$("recovery-close").disabled=busy||!!pending;}
  function evidenceFields(){
    const locating=current?.kind==="remote"&&form.elements.outcome.value==="locate";
    const show=locating||current?.kind==="transfer"&&form.elements.outcome.value==="success"||current?.kind==="orphan"&&form.elements.outcome.value==="adopt";
    $("recovery-evidence").hidden=!show;
    for(const field of $("recovery-evidence").querySelectorAll("input,textarea"))field.required=show&&field.name!=="resource_name"&&(!locating||field.name==="file_id");
  }
  async function openCase(kind,id){
    if(busy||pending)return;
    busy=true;
    try{
      const data=await api(kind+"/"+encodeURIComponent(id));current=data;form.reset();form.hidden=false;note("");
      $("recovery-title").textContent=kind==="transfer"?"转存结果人工核对":kind==="orphan"?"保存文件与孤儿核对":kind==="remote"?"缺少标识的远端操作核对":"清理结果人工核对";
      const list=$("recovery-detail");list.replaceChildren();
      for(const [label,value] of [["对象编号",data.id],["归属租户",data.tenant_id],["网盘",data.cloud_name],["账号",data.account_name+" (#"+data.account_id+")"],["任务代际",data.credential_generation],["当前代际",data.current_generation??"账号已缺失"],["账号操作",data.account_busy?"仍有有效操作租约":"未发现有效租约"],["待处理领取",data.waiting_count],["相关冻结积分",data.waiting_reserved_points],["钱包核对状态",data.locked_wallets?"存在锁定，仍需资金核对":"未发现锁定"],...(kind==="cleanup"?[["整批文件 ID",data.file_id]]:[])]){
        const dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=String(value);list.append(dt,dd);
      }
      if(kind==="transfer"){
        const labels={save_submitted:"保存任务",saved:"保存完成",share_prepared:"分享准备",share_submitted:"分享任务",share_completed:"分享完成"};
        for(const checkpoint of data.remote_checkpoints||[]){
          const dt=document.createElement("dt"),dd=document.createElement("dd"),proof=checkpoint.evidence;
          dt.textContent=labels[checkpoint.phase]||checkpoint.phase;
          dd.textContent=[proof.task_id,proof.share_id,proof.file_ids?.join(", ")].filter(Boolean).join(" / ");
          list.append(dt,dd);
        }
        if(data.aliyun_receipts){
          const proof=data.aliyun_receipts;
          const rows=[["阿里目标盘",proof.drive_id],["目标目录",proof.parent_id],
            ["阿里复制回执",proof.received+" / "+proof.planned],["阿里复制完成",proof.completed+" / "+proof.planned]];
          for(const item of proof.items){
            rows.push(["阿里复制 #"+item.request_id,[item.file_id||"未获文件回执",
              item.received?(item.task_id||"同步复制"):"未获任务回执",item.completed?"已确认完成":"未确认完成"].join(" / ")]);
          }
          rows.push(["阿里分享文件",proof.share_file_ids.join(", ")||"未登记分享计划"],
            ["阿里分享 ID",proof.share_id||"未获分享回执"]);
          for(const [label,value] of rows){
            const dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=String(value);list.append(dt,dd);
          }
        }
        if(data.remote_probe){
          for(const [label,value] of [["远端查询",data.remote_probe.status],["查询次数",data.remote_probe.attempts],
            ["查询状态码",data.remote_probe.error_code||"-"],["候选文件 ID",data.remote_probe.candidate_file_ids.join(", ")||"-"]]){
            const dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=String(value);list.append(dt,dd);
          }
        }
      }
      if(kind==="orphan"){
        const labels={ORPHAN_OWNER_UNPROVEN:"物理归属或代际未证实",ORPHAN_DUPLICATE_ACCOUNT:"存在重复物理账号绑定",ORPHAN_ACCOUNT_BUSY:"账号仍在执行操作",ORPHAN_JOB_ACTIVE:"原转存仍在运行",ORPHAN_OBLIGATIONS_PENDING:"原领取仍有待处理义务",ORPHAN_OTHER_TRANSFER_ACTIVE:"同账号有其他未完成转存",ORPHAN_NOT_DELETE_PROOF:"路径或目录观察结果不作自动删除凭证",ORPHAN_MAIN_PROTECTED:"总站文件受保护",ORPHAN_RETENTION_ACTIVE:"未满七天保留期",ORPHAN_REFERENCE_LIMIT:"引用超过本次核查上限",ORPHAN_REFERENCE_UNKNOWN:"存在格式不明的引用",ORPHAN_REFERENCED:"文件仍被其他对象引用"};
        for(const [label,value] of [["原任务",data.job_id],["文件",data.file_id],["留证来源",data.provenance],["删除任务",data.cleanup_status||"未审批"],["现有引用",data.references.map(r=>r.kind+" #"+r.id).join("、")||"未发现，仍需物理账号核实"],["保护原因",data.reasons.map(code=>labels[code]||code).join("；")||"本地条件通过，仍需核实物理文件和平台审批"]]){
          const dt=document.createElement("dt"),dd=document.createElement("dd");dt.textContent=label;dd.textContent=String(value);list.append(dt,dd);
        }
        form.elements.file_id.value=data.file_group?.length>1?JSON.stringify(data.file_group):data.file_id;
      }
      form.elements.file_id.readOnly=false;
      const select=form.elements.outcome;select.replaceChildren(new Option("选择核对结果",""));
      const choices=kind==="transfer"?[["success","确认整批转存成功"],["failure","确认远端未产生结果"]]:kind==="orphan"?(data.cleanup_status==="reconciliation"?[["deleted","确认该次删除已完成"],["not_deleted","确认该次未删除，撤销自动重试"]]:[["keep","保留文件并记录核对"],["absent","确认文件已不存在"],["adopt","登记已核实的现有分享"],["cleanup","审批七天后文件清理"]]):kind==="remote"?[["keep","保留未知操作，继续观察"],["locate","补录物理账号中找到的文件"],["absent","记录人工确认未发现结果"]]:[["deleted","确认整批已删除"],["not_deleted","确认整批均未删除"]];
      for(const [value,label] of choices){
        const option=new Option(label,value);option.disabled=value==="success"&&!data.success_allowed||value==="adopt"&&!data.adopt_allowed||value==="cleanup"&&!data.cleanup_allowed||kind==="orphan"&&value==="absent"&&!data.absent_allowed||kind==="remote"&&["locate","absent"].includes(value)&&!data.locate_allowed;select.add(option);
      }
      form.elements.generation.value=data.credential_generation;evidenceFields();lock(false);dialog.showModal();
    }catch(error){$("distribution-message").textContent=error.message;}finally{busy=false;$("recovery-close").disabled=!!pending;}
  }
  for(const kind of ["transfer","cleanup","orphan","remote"]){
    $("recovery-"+kind+"-rows").addEventListener("click",event=>{const button=event.target.closest("button[data-identity]");if(button)openCase(kind,button.dataset.identity);});
    $("recovery-"+kind+"-next").addEventListener("click",()=>listing(kind,next[kind]).catch(error=>{$("distribution-message").textContent=error.message;}));
  }
  $("recovery-refresh").addEventListener("click",()=>refresh().catch(error=>{$("distribution-message").textContent=error.message;}));
  form.elements.outcome.addEventListener("change",evidenceFields);
  $("recovery-close").addEventListener("click",()=>{if(!busy&&!pending)dialog.close();});
  dialog.addEventListener("cancel",event=>{if(busy||pending)event.preventDefault();});
  form.addEventListener("submit",async event=>{
    event.preventDefault();if(busy||!current)return;
    busy=true;lock(true);
    try{
      if(!pending){
        if(form.elements.confirmation.value!==current.id || !form.elements.reviewed.checked)throw new Error("请完整核实结果并输入当前对象编号");
        const outcome=form.elements.outcome.value;
        let located=null;
        if(outcome==="locate"){
          const raw=form.elements.file_id.value.trim();
          located={file_ids:raw.startsWith("[")?JSON.parse(raw):raw.split(/\r?\n/).map(v=>v.trim()).filter(Boolean),ref_kind:current.cloud_name==="百度网盘"?"path":"id",name:form.elements.resource_name.value};
        }
        const data={expected:current.expected,confirmation:form.elements.confirmation.value,reviewed:true,outcome,
          evidence:located||(["success","adopt"].includes(outcome)?{file_id:form.elements.file_id.value,share_link:form.elements.share_link.value,name:form.elements.resource_name.value,credential_generation:current.credential_generation}:null),reason:form.elements.reason.value};
        const hash=await crypto.subtle.digest("SHA-256",new TextEncoder().encode(JSON.stringify([current.kind,current.id,data])));
        const storage=storagePrefix+Array.from(new Uint8Array(hash),v=>v.toString(16).padStart(2,"0")).join("");
        const key=operationKey(storage);
        pending={data,storage,key,kind:current.kind,id:current.id};
      }
      if(!pending.result)pending.result=await api(pending.kind+"/"+encodeURIComponent(pending.id)+"/resolve",{method:"POST",headers:{"Content-Type":"application/json","X-Distribution-Admin-CSRF":root.dataset.csrf,"Idempotency-Key":pending.key},body:JSON.stringify(pending.data)});
      await refresh();
      const remaining=pending.result.remaining_obligations;
      forgetKey(pending.storage);pending=null;form.reset();form.hidden=true;
      note(remaining?"任务已核对，仍有 "+remaining+" 条领取需继续核对，钱包未强制解锁":"核对结果已保存");
    }catch(error){
      if(error.definitive&&pending){forgetKey(pending.storage);pending=null;}
      note(error.message);
    }finally{busy=false;lock(!!pending);$("recovery-close").disabled=!!pending;if(pending)form.querySelector("button[type=submit]").disabled=false;}
  });
  window.DistributionRecovery={refresh};
})();
