async(page)=>{
  const origin=new URL(page.url()).origin,errors=[],assert=(ok,message)=>{if(!ok)throw new Error(message);};
  page.on("pageerror",error=>errors.push(error.message));
  await page.context().clearCookies();await page.setViewportSize({width:1440,height:1000});
  await page.goto(origin+"/login",{waitUntil:"domcontentloaded"});
  await page.locator("input[name=username]").fill("admin");await page.locator("input[name=password]").fill("Admin-Isolated-Review-2026");
  await page.locator("button[type=submit]").click();await page.waitForURL(url=>!url.pathname.includes("login"));
  await page.goto(origin+"/admin/distribution",{waitUntil:"domcontentloaded"});
  await page.getByRole("tab",{name:"运营策略",exact:true}).click();
  const form=page.locator("#public-access-form"),custom=form.locator("input[name=override_REGISTRATIONS_PER_UTC_DAY]"),daily=form.locator("input[name=REGISTRATIONS_PER_UTC_DAY]");
  await custom.waitFor({state:"visible"});await page.waitForFunction(()=>!document.querySelector("#public-access-form input[type=checkbox]").disabled);
  const initial=await page.evaluate(async()=>await(await fetch("/admin/api/distribution/public-access")).json());
  assert(initial.data.limits.every(item=>item.override===null),"Acceptance database must start with deployment budgets");
  assert(await page.locator("#public-access-fields legend").evaluateAll(xs=>xs.length===4&&xs.every(x=>x.getBoundingClientRect().height>0)),"Public budget legends are hidden");
  assert(await daily.isDisabled(),"Deployment budget editable without custom switch");
  let lost=false,failRefresh=false,posts=0;
  const keys=[];
  await page.route("**/admin/api/distribution/public-access",async route=>{
    if(route.request().method()==="POST"){
      posts++;keys.push(route.request().headers()["idempotency-key"]);
      if(!lost){lost=true;await route.fetch();await route.abort("failed");}else await route.continue();
    }else if(failRefresh){
      failRefresh=false;await route.fulfill({status:503,contentType:"application/json",body:JSON.stringify({success:false,message:"隔离注入访问预算刷新失败"})});
    }else await route.continue();
  });
  const waitVersion=async version=>page.waitForFunction(version=>document.querySelector("#public-access-version").textContent==="访问预算版本 "+version&&!document.querySelector("#public-access-form button[type=submit]").disabled,version);
  await custom.check();await daily.fill("0");await form.locator("textarea[name=reason]").fill("隔离验收关闭今日新开店预算");
  await form.getByRole("button",{name:"发布访问预算",exact:true}).click();
  await page.waitForFunction(()=>!document.querySelector("#public-access-form button[type=submit]").disabled);
  assert(await daily.isDisabled()&&await custom.isDisabled(),"Uncertain budget can be edited");
  await form.getByRole("button",{name:"发布访问预算",exact:true}).click();await waitVersion(initial.data.version+1);
  assert(keys[0]===keys[1],"Unknown budget result retried with another key");
  const saved=await page.evaluate(async()=>await(await fetch("/admin/api/distribution/public-access")).json());
  assert(saved.data.version===initial.data.version+1&&saved.data.limits.find(x=>x.name==="REGISTRATIONS_PER_UTC_DAY").effective===0,"Lost response duplicated or failed zero budget");
  const agent=await page.context().newPage();agent.on("pageerror",error=>errors.push(error.message));
  try{
    await agent.goto(origin+"/agent",{waitUntil:"domcontentloaded"});await agent.locator("#mode-register").click();
    await agent.locator("#auth-form input[name=login_name]").fill("budget.review."+Date.now().toString(36));
    await agent.locator("#auth-form input[name=password]").fill("Synthetic-Budget-Review-2026");
    const refused=agent.waitForResponse(response=>response.url().endsWith("/agent-api/v1/registrations"));
    await agent.locator("#auth-submit").click();const rejection=await refused;
    assert(rejection.status()===429&&Number(rejection.headers()["retry-after"])>0,"Registration did not honor daily zero budget");
    await agent.locator("#notice").filter({hasText:"今日开店名额已用尽"}).waitFor();
    assert(await agent.locator("#shop").isHidden(),"Refused signup still opened a shop");
    await page.reload({waitUntil:"domcontentloaded"});await page.getByRole("tab",{name:"运营策略",exact:true}).click();await waitVersion(initial.data.version+1);
    assert(await daily.inputValue()==="0","Public budget did not persist across reload");
    await custom.uncheck();await form.locator("textarea[name=reason]").fill("隔离验收恢复开店预算并检查刷新故障");failRefresh=true;
    await form.getByRole("button",{name:"发布访问预算",exact:true}).click();
    await page.locator("#distribution-message").filter({hasText:"隔离注入访问预算刷新失败"}).waitFor();const postCount=posts;
    await form.getByRole("button",{name:"发布访问预算",exact:true}).click();await waitVersion(initial.data.version+2);
    assert(posts===postCount,"Refresh failure resubmitted successful public policy mutation");
    await agent.locator("#auth-submit:not([disabled])").click();await agent.locator("#shop:not([hidden])").waitFor();
    await agent.locator("#shop-host").filter({hasText:"shops.test"}).waitFor();
    await page.locator("#public-access-refresh").click();await waitVersion(initial.data.version+2);
    const final=await page.evaluate(async()=>await(await fetch("/admin/api/distribution/public-access")).json());
    assert(final.data.limits.every(x=>x.override===null&&x.effective===x.ceiling),"Acceptance public budgets not restored");
    assert(BigInt(final.data.usage.registrations_utc_day)===BigInt(initial.data.usage.registrations_utc_day)+1n,"Rejected/retried signup consumed more than one daily slot");
    assert(final.data.usage.searches_utc_day===initial.data.usage.searches_utc_day,"Budget publishing mutated search usage");
    await page.locator("#public-access-version").scrollIntoViewIfNeeded();await page.screenshot({path:"output/playwright/distribution-public-access-desktop.png",fullPage:true});
    await page.setViewportSize({width:390,height:844});await page.waitForFunction(()=>document.querySelector("#sidebar").getBoundingClientRect().right<=1);
    await page.locator("#public-access-version").scrollIntoViewIfNeeded();
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"Public budget mobile overflow");
    await page.screenshot({path:"output/playwright/distribution-public-access-mobile.png",fullPage:true});
    const burstCustom=form.locator("input[name=override_SEARCHES_PER_5_MINUTES]"),burst=form.locator("input[name=SEARCHES_PER_5_MINUTES]");
    await burstCustom.check();await burst.fill("1");await form.locator("textarea[name=reason]").fill("手机验收收紧短时搜索预算");
    await form.getByRole("button",{name:"发布访问预算",exact:true}).click();await waitVersion(initial.data.version+3);
    await form.scrollIntoViewIfNeeded();await form.screenshot({path:"output/playwright/distribution-public-access-fields-mobile.png"});
    await burstCustom.uncheck();await form.locator("textarea[name=reason]").fill("手机验收恢复部署访问预算");
    await form.getByRole("button",{name:"发布访问预算",exact:true}).click();await waitVersion(initial.data.version+4);
    const mobileRestored=await page.evaluate(async()=>await(await fetch("/admin/api/distribution/public-access")).json());
    assert(mobileRestored.data.limits.every(x=>x.override===null),"Mobile policy test did not restore defaults");
  }finally{await agent.close();}
  assert(errors.length===0,errors.join(";"));
  return {passed:true,lostResponseReplay:true,persisted:true,zeroRegistrationBudget:true,registrationAfterRestore:true,refreshFailureNoRepeat:true,mobilePublish:true,defaultsRestored:true,mobileOverflow:false,browserErrors:errors.length,productionAbuseAcceptance:false};
}
