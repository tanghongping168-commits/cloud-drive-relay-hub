async (page) => {
  const origin=new URL(page.url()).origin,errors=[],assert=(ok,message)=>{if(!ok)throw new Error(message);};
  page.on("pageerror",error=>errors.push(error.message));
  await page.context().clearCookies();await page.setViewportSize({width:1440,height:1000});
  await page.goto(origin+"/login",{waitUntil:"domcontentloaded"});
  await page.locator("input[name=username]").fill("admin");await page.locator("input[name=password]").fill("Admin-Isolated-Review-2026");
  await page.locator("button[type=submit]").click();await page.waitForURL(url=>!url.pathname.includes("login"));
  await page.goto(origin+"/admin/distribution",{waitUntil:"domcontentloaded"});
  await page.locator("#tenant-rows tr").filter({hasText:"review.agent"}).getByRole("button",{name:"查看详情"}).click();
  await page.locator("#tenant-detail[open]").waitFor();
  const agentContext=await page.context().browser().newContext(),agent=await agentContext.newPage();
  agent.on("pageerror",error=>errors.push(error.message));
  try{
    await agent.goto(origin+"/agent",{waitUntil:"domcontentloaded"});
    await agent.locator("#auth-form input[name=login_name]").fill("review.agent");await agent.locator("#auth-form input[name=password]").fill("Agent-Isolated-Review-2026");
    await agent.locator("#auth-submit").click();await agent.waitForFunction(()=>document.querySelector("#wallet-available").textContent!=="-");
    const initial=BigInt(await agent.locator("#wallet-available").textContent()),reserved=await agent.locator("#wallet-reserved").textContent();
    const denied=await agent.request.get(origin+"/admin/api/distribution/capacity");assert(denied.status()===401,"Agent context acquired MAIN privileges");
    const tag=Date.now().toString();
    for(const amount of [7,-7]){
      await page.locator("#adjustment-form input[name=amount]").fill(String(amount));
      await page.locator("#adjustment-form textarea[name=reason]").fill("隔离同库联动验收 "+tag+" "+amount);
      await page.locator("#adjustment-form button[type=submit]").click();
      await page.locator("#detail-message").filter({hasText:"操作已完成"}).waitFor();
      await agent.reload({waitUntil:"domcontentloaded"});
      const expected=String(initial+BigInt(amount===7?7:0));
      await agent.waitForFunction(value=>document.querySelector("#wallet-available").textContent===value,expected);
      assert(await agent.locator("#wallet-reserved").textContent()===reserved,"Adjustment changed reservations");
      assert(await page.locator("#detail-data dd").nth(3).textContent()===expected,"MAIN and agent wallet mismatch");
      const first=await agent.locator("#wallet-entries tbody tr").first().textContent();assert(first.includes(String(amount)),"Agent ledger not refreshed");
    }
    assert(errors.length===0,errors.join(";"));
    return {passed:true,separateIdentityContexts:true,sameDatabase:true,adjustmentVisible:true,reservationsUnchanged:true,availableRestored:true,browserErrors:errors.length,realPayment:false};
  }finally{await agentContext.close();}
}
