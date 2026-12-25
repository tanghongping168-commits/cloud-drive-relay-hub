"use strict";
(() => {
  const $=id=>document.getElementById(id),dialog=$("account-qr-dialog");
  let context=null,current=null,operation=null,busy=false,timer=null,tick=null,storage=null,record=null,storageUsable=true;
  const providers={
    "夸克网盘":{app:"夸克 APP",prefix:"https://su.quark.cn/4_eMHBJ?",suffix:""},
    "UC网盘":{app:"手机 UC 浏览器",prefix:"https://su.uc.cn/1_n0ZCv?",suffix:":uc"},
    "阿里云盘":{app:"阿里云盘 APP",prefix:"https://passport.aliyundrive.com/qrcodeCheck.htm?",suffix:":aliyun"}
  };
  const labels={creating:"正在获取二维码",polling:"正在核实扫码状态",ready:"扫码已确认，请核对账号后绑定",completed:"账号已绑定",expired:"二维码或授权已过期，请重新获取",cancelled:"授权已取消",failed:"扫码授权未完成，请重试或使用手动凭证"};
  function message(value){$("account-qr-status").textContent=value;}
  function stop(){clearTimeout(timer);clearInterval(tick);timer=tick=null;}
  function storageWarning(hidden){const warning=$("account-qr-storage-warning");if(warning)warning.hidden=hidden;}
  function storageFailure(){storageUsable=false;storageWarning(false);}
  function remember(){if(storageUsable)try{sessionStorage.setItem(storage,JSON.stringify(record));}catch{storageFailure();}}
  function forget(){if(storageUsable)try{sessionStorage.removeItem(storage);}catch{storageFailure();}record=null;}
  async function api(path,data,key){
    const headers={"Content-Type":"application/json","X-Agent-CSRF":context.csrf};if(key)headers["Idempotency-Key"]=key;
    const response=await fetch("/agent-api/v1/"+path,{method:"POST",credentials:"same-origin",cache:"no-store",signal:AbortSignal.timeout(75000),headers,body:JSON.stringify(data)});
    const result=await response.json();
    if(!response.ok||!result.success){const error=new Error(result.message||"授权服务暂不可用");error.code=result.code;error.definitive=response.status>=400&&response.status<500&&response.status!==429;throw error;}
    return result.data;
  }
  function controls(){
    const pending=Boolean(operation),ready=current?.status==="ready",active=["creating","waiting","polling"].includes(current?.status);
    $("account-qr-close").disabled=busy||(pending&&operation.type!=="poll");
    $("account-qr-start").disabled=busy||pending;$("account-qr-start").textContent=current?"重新获取二维码":"获取二维码";
    $("account-qr-retry").hidden=!pending;$("account-qr-retry").disabled=busy;
    $("account-qr-confirmation").hidden=!ready;$("account-qr-confirmed").disabled=busy||pending;
    $("account-qr-commit").hidden=!ready;$("account-qr-commit").disabled=busy||pending||!$("account-qr-confirmed").checked;
    $("account-qr-code").hidden=ready||(!active&&Boolean(current));
  }
  function render(data){
    const cloud=context.data.cloud_name, provider=providers[cloud];
    if(data.cloud_name&&data.cloud_name!==cloud)throw new Error("授权平台不匹配");
    current=data;message(data.message||(data.status==="waiting"?"请使用"+provider.app+"扫码并确认":labels[data.status])||"授权状态未知");
    $("account-qr-account-name").textContent="账号备注："+data.account_name;
    if(data.qr_url){
      if(!data.qr_url.startsWith(provider.prefix))throw new Error("授权二维码地址无效");
      const qr=qrcode(0,"M");qr.addData(data.qr_url);qr.make();$("account-qr-image").src=qr.createDataURL(6,4);$("account-qr-image").hidden=false;
    }
    $("account-qr-nickname").hidden=data.status!=="ready";$("account-qr-nickname").textContent="扫码账号："+(data.nickname||"");
    if(!["creating","waiting","polling","ready"].includes(data.status)){$("account-qr-image").removeAttribute("src");$("account-qr-image").hidden=true;}
    clearInterval(tick);
    function countdown(){
      const seconds=Math.max(0,Math.ceil(data.expires_at-Date.now()/1000));
      $("account-qr-expiry").textContent=["creating","waiting","polling","ready"].includes(data.status)?"剩余 "+seconds+" 秒":"";
      if(seconds===0&&["creating","waiting","polling","ready"].includes(data.status)&&!busy&&!operation){clearInterval(tick);clearTimeout(timer);perform({type:"poll"});}
    }
    countdown();tick=setInterval(countdown,1000);controls();
  }
  function done(){stop();forget();dialog.close();current=null;document.dispatchEvent(new CustomEvent("agent:qr-completed"));}
  async function perform(next){
    if(busy)return;
    busy=true;clearTimeout(timer);operation=operation||next;controls();
    try{
      let data;
      if(operation.type==="create")data=await api("account-authorizations",record.data,record.key);
      else data=await api("account-authorizations/"+record.id+"/"+operation.type,operation.type==="commit"?{confirmed:true}:{});
      if(data.id){record.id=data.id;remember();}
      const type=operation.type;operation=null;
      if(data.status==="completed"){done();return;}
      if(type==="cancel"){
        const restart=next?.restart;forget();current=null;stop();
        if(!restart){dialog.close();return;}
        record={key:crypto.randomUUID(),data:context.data};remember();
        $("account-qr-confirmed").checked=false;busy=false;await perform({type:"create"});return;
      }
      render(data);
      if(["creating","waiting","polling"].includes(data.status))timer=setTimeout(()=>perform({type:"poll"}),data.poll_after_ms||2500);
    }catch(error){
      if(operation?.type==="cancel"&&["QR_NOT_FOUND","AUTH_REQUIRED"].includes(error.code)){stop();forget();operation=null;current=null;dialog.close();return;}
      if(error.definitive){operation=null;if(error.message.includes("登录"))stop();}
      message(error.message+(operation?"；请重试同一请求确认结果":""));
    }finally{busy=false;controls();}
  }
  document.addEventListener("agent:qr-open",async event=>{
    if(dialog.open)return;
    const {cloud_name,account_name,csrf}=event.detail;
    if(!Object.hasOwn(providers,cloud_name))return;
    const provider=providers[cloud_name];
    context={csrf,data:{cloud_name,account_name}};storage="agent-qr:"+csrf.slice(0,16)+provider.suffix;current=operation=null;stop();
    record=null;storageWarning(storageUsable);
    if(storageUsable)try{const saved=JSON.parse(sessionStorage.getItem(storage));if(saved&&/^[A-Za-z0-9_-]{16,128}$/.test(saved.key)&&saved.data?.cloud_name===cloud_name&&typeof saved.data.account_name==="string"&&(!saved.id||/^[0-9a-f]{32}$/.test(saved.id)))record=saved;}catch{storageFailure();}
    $("account-qr-title").textContent=cloud_name+"扫码授权";
    $("account-qr-explanation").textContent="使用"+provider.app+"扫码并确认后，凭证将临时交给本站。确认绑定后可用于网盘转存与分享。";
    $("account-qr-image").alt=cloud_name+"扫码登录二维码";
    $("account-qr-account-name").textContent="账号备注："+(record?.data.account_name||account_name);
    $("account-qr-image").hidden=true;$("account-qr-image").removeAttribute("src");$("account-qr-code").hidden=false;$("account-qr-expiry").textContent="";
    $("account-qr-confirmed").checked=false;$("account-qr-nickname").hidden=true;message(record?"正在恢复上次授权状态":"等待获取二维码");dialog.showModal();controls();
    if(record)await perform({type:record.id?"poll":"create"});
  });
  $("account-qr-start").addEventListener("click",async()=>{
    if(busy||operation)return;
    if(record?.id){await perform({type:"cancel",restart:true});return;}
    record={key:crypto.randomUUID(),data:context.data};remember();$("account-qr-confirmed").checked=false;await perform({type:"create"});
  });
  $("account-qr-retry").addEventListener("click",()=>perform(operation));
  $("account-qr-commit").addEventListener("click",()=>{if($("account-qr-confirmed").checked)perform({type:"commit"});});
  $("account-qr-confirmed").addEventListener("change",controls);
  async function close(){if(busy||(operation&&operation.type!=="poll"))return;operation=null;if(record?.id)await perform({type:"cancel"});else{stop();if(record)forget();dialog.close();}}
  $("account-qr-close").addEventListener("click",close);
  dialog.addEventListener("cancel",event=>{event.preventDefault();close();});
})();
