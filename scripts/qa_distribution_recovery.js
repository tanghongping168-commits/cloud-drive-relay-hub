async (page) => {
  const origin=new URL(page.url()).origin,errors=[];
  page.on("pageerror",error=>errors.push(error.message));
  const assert=(ok,message)=>{if(!ok)throw new Error(message);};
  await page.context().clearCookies();await page.setViewportSize({width:1440,height:1000});
  await page.goto(origin+"/login",{waitUntil:"domcontentloaded"});
  await page.locator("input[name=username]").fill("admin");await page.locator("input[name=password]").fill("Admin-Isolated-Review-2026");
  await page.locator("button[type=submit]").click();await page.waitForURL(url=>!url.pathname.includes("login"));
  await page.goto(origin+"/admin/distribution",{waitUntil:"domcontentloaded"});
  await page.getByRole("tab",{name:"异常核对",exact:true}).click();
  const transferButtons=page.locator("#recovery-transfer-rows tr")
    .filter({has:page.getByRole("cell",{name:"夸克网盘",exact:true})}).getByRole("button",{name:"人工核对"});
  const orphanButton=page.locator("#recovery-orphan-rows").getByRole("button",{name:"人工核对"});
  await orphanButton.waitFor();
  assert(await transferButtons.count()===2,"Expected two synthetic Quark transfer tasks");
  assert(await page.locator("#recovery-cleanup-rows button").count()===1,"Expected one synthetic cleanup task");
  await transferButtons.first().click();
  await page.locator("#recovery-dialog[open]").waitFor();
  const id=await page.locator("#recovery-detail dd").first().textContent();
  await page.locator("#recovery-form select[name=outcome]").selectOption("failure");
  await page.locator("#recovery-form textarea[name=reason]").fill("隔离验收已核实完整无结果");
  await page.locator("#recovery-form input[name=confirmation]").fill("wrong-object");
  await page.locator("#recovery-form input[name=reviewed]").check();
  await page.locator("#recovery-form button[type=submit]").click();
  await page.locator("#recovery-message").filter({hasText:"当前对象编号"}).waitFor();
  assert(await transferButtons.count()===2,"Wrong confirmation mutated task");
  await page.locator("#recovery-form input[name=confirmation]").fill(id);
  let committed=false;
  const replayAttempts=[];
  await page.route("**/admin/api/distribution/recovery/**/resolve",async route=>{
    if(replayAttempts.length<2){
      const request=route.request();
      replayAttempts.push([request.headers()["idempotency-key"],request.postData()]);
      if(replayAttempts.length===1){committed=(await route.fetch()).ok();await route.abort("failed");return;}
    }
    await route.continue();
  });
  await page.locator("#recovery-form button[type=submit]").click();
  await page.waitForFunction(()=>!document.querySelector("#recovery-form button[type=submit]").disabled);
  assert(committed,"The response loss must occur after the first successful server submission");
  assert(await page.locator("#recovery-form input[name=confirmation]").isDisabled(),"Uncertain evidence editable");
  assert(await page.locator("#recovery-close").isDisabled(),"Uncertain operation can be abandoned without result confirmation");
  await page.locator("#recovery-form button[type=submit]").click();
  await page.getByText("核对结果已保存",{exact:true}).waitFor();await page.locator("#recovery-close").click();
  assert(replayAttempts.length===2&&replayAttempts[0][0]&&replayAttempts[0][0]===replayAttempts[1][0]
    &&replayAttempts[0][1]===replayAttempts[1][1],"Replay changed the original operation or its evidence");
  assert(await transferButtons.count()===1,"Replay did not resolve exactly one task");
  await transferButtons.click();
  await page.locator("#recovery-dialog[open]").waitFor();
  const successId=await page.locator("#recovery-detail dd").first().textContent();
  await page.locator("#recovery-form select[name=outcome]").selectOption("success");
  await page.locator("#recovery-form textarea[name=file_id]").fill("isolated-manual-file");
  await page.locator("#recovery-form input[name=share_link]").fill("https://pan.quark.cn/s/isolated-manual-result");
  await page.locator("#recovery-form input[name=resource_name]").fill("隔离手工核实结果");
  await page.locator("#recovery-form textarea[name=reason]").fill("隔离验收已核实整批成功");
  await page.locator("#recovery-form input[name=confirmation]").fill(successId);await page.locator("#recovery-form input[name=reviewed]").check();
  await page.locator("#recovery-form button[type=submit]").click();await page.getByText("核对结果已保存",{exact:true}).waitFor();await page.locator("#recovery-close").click();
  await page.locator("#recovery-cleanup-rows button").first().click();
  await page.locator("#recovery-dialog[open]").waitFor();
  const resource=await page.locator("#recovery-detail dd").first().textContent();
  await page.locator("#recovery-form select[name=outcome]").selectOption("deleted");
  await page.locator("#recovery-form textarea[name=reason]").fill("隔离验收已核实整批删除");
  await page.locator("#recovery-form input[name=confirmation]").fill(resource);await page.locator("#recovery-form input[name=reviewed]").check();
  await page.screenshot({path:"output/playwright/distribution-recovery-desktop.png",fullPage:true});
  await page.setViewportSize({width:390,height:844});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"Recovery page overflow");
  const box=await page.locator("#recovery-dialog").boundingBox();assert(box.x>=0&&box.x+box.width<=391,"Recovery dialog offscreen");
  await page.screenshot({path:"output/playwright/distribution-recovery-mobile.png",fullPage:true});
  await page.locator("#recovery-form button[type=submit]").click();await page.getByText("核对结果已保存",{exact:true}).waitFor();await page.locator("#recovery-close").click();
  const result=await page.evaluate(async()=>{
    const response=await fetch("/admin/api/distribution/operations");return (await response.json()).data;
  });
  assert(result.cleanup_uncertain===0,"Cleanup remains uncertain");
  assert(await transferButtons.count()===0,"Verified transfers remain uncertain");
  assert(await orphanButton.count()===1,"Unrelated retained file disappeared");
  assert(result.jobs.filter(item=>item.status==="reconciliation").reduce((total,item)=>total+item.count,0)===1,"Only the unrelated transfer with a retained file should remain");
  assert(errors.length===0,errors.join(";"));
  return {passed:true,wrongTargetBlocked:true,lostResponseReplay:true,transferSuccessFailure:true,cleanupConfirmed:true,browserErrors:errors.length,liveCloudAcceptance:false};
}
