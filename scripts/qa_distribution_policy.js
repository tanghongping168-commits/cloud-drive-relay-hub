async (page) => {
  const origin=new URL(page.url()).origin,errors=[];
  page.on("pageerror",error=>errors.push(error.message));
  const assert=(ok,message)=>{if(!ok)throw new Error(message);};
  await page.context().clearCookies();await page.setViewportSize({width:1440,height:1000});
  await page.goto(origin+"/login",{waitUntil:"domcontentloaded"});
  await page.locator("input[name=username]").fill("admin");
  await page.locator("input[name=password]").fill("Admin-Isolated-Review-2026");
  await page.locator("button[type=submit]").click();await page.waitForURL(url=>!url.pathname.includes("login"));
  await page.goto(origin+"/admin/distribution",{waitUntil:"domcontentloaded"});
  await page.getByRole("tab",{name:"运营策略",exact:true}).click();
  await page.locator("#policy-form input[name=depleted_notice_hours]:not([disabled])").waitFor();
  const original=Number(await page.locator("#policy-form input").inputValue());
  const version=Number((await page.locator("#policy-version").textContent()).match(/[0-9]+/)[0]);
  assert(original===168,"Default threshold changed");
  let lost=false;
  await page.route("**/admin/api/distribution/policy",async route=>{
    if(route.request().method()==="POST" && !lost){lost=true;await route.fetch();await route.abort("failed");}
    else await route.continue();
  });
  await page.locator("#policy-form input").fill("24");
  await page.locator("#policy-form textarea").fill("隔离验收修改提示时长");
  await page.getByRole("button",{name:"发布运营策略",exact:true}).click();
  await page.waitForFunction(()=>!document.querySelector("#policy-form button").disabled);
  assert(await page.locator("#policy-form input").isDisabled(),"Uncertain request payload remains editable");
  await page.getByRole("button",{name:"发布运营策略",exact:true}).click();
  await page.locator("#distribution-message").filter({hasText:"操作已完成"}).waitFor();
  assert(await page.locator("#policy-form input").inputValue()==="24","Policy not reflected");
  assert(await page.locator("#policy-version").textContent()==="当前版本 "+(version+1),"Lost response duplicated policy publication");
  await page.reload({waitUntil:"domcontentloaded"});
  await page.getByRole("tab",{name:"运营策略",exact:true}).click();
  await page.waitForFunction(()=>document.querySelector("#policy-form input").value==="24" && !document.querySelector("#policy-form input").disabled);
  const policy=await page.evaluate(async()=>await(await fetch("/admin/api/distribution/policy")).json());
  assert(policy.data.version===version+1 && policy.data.depleted_notice_hours===24,"Persisted policy incorrect");
  await page.locator("#policy-form input").fill("168");await page.locator("#policy-form textarea").fill("隔离验收恢复默认提示时长");
  await page.getByRole("button",{name:"发布运营策略",exact:true}).click();
  await page.locator("#distribution-message").filter({hasText:"操作已完成"}).waitFor();
  assert(await page.locator("#policy-form input").inputValue()==="168","Demo policy not restored to default");
  await page.screenshot({path:"output/playwright/distribution-policy-desktop.png",fullPage:true});
  await page.setViewportSize({width:390,height:844});
  await page.waitForFunction(()=>document.querySelector("#sidebar").getBoundingClientRect().right<=1);
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"Mobile policy overflow");
  await page.screenshot({path:"output/playwright/distribution-policy-mobile.png",fullPage:true});
  assert(errors.length===0,errors.join(";"));
  return {passed:true,default168:true,lostResponseReplay:true,persisted:true,defaultRestored:true,mobileOverflow:false,browserErrors:errors.length};
}
