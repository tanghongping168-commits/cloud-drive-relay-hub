async(page)=>{
  const origin=new URL(page.url()).origin;
  const errors=[];
  page.on("pageerror",(error)=>errors.push(error.message));
  const assert=(condition,message)=>{if(!condition)throw new Error(message);};
  await page.context().clearCookies();
  await page.setViewportSize({width:1440,height:1000});
  await page.goto(origin+"/login",{waitUntil:"domcontentloaded"});
  await page.locator("input[name=username]").fill("admin");
  await page.locator("input[name=password]").fill("Admin-Isolated-Review-2026");
  await page.locator("button[type=submit]").click();
  await page.waitForURL((url)=>!url.pathname.includes("login"));
  await page.goto(origin+"/admin/distribution",{waitUntil:"domcontentloaded"});
  await page.getByRole("heading",{name:"代理分销",exact:true}).waitFor();
  const row=page.locator("#tenant-rows tr").filter({hasText:"review.agent"});
  await row.getByRole("button",{name:"查看详情"}).click();
  await page.locator("#tenant-detail").waitFor();
  await page.locator("#adjustment-form input[name=amount]").fill("100");
  await page.locator("#adjustment-form textarea[name=reason]").fill("隔离验收充值调整");
  // Simulate a lost response after the server has committed the adjustment.
  let lost=true;
  await page.route("**/admin/api/distribution/point-adjustments",async(route)=>{
    if(lost){lost=false;await route.fetch();await route.abort("failed");}
    else await route.continue();
  });
  await page.locator("#adjustment-form button[type=submit]").click();
  await page.waitForFunction(()=>!document.querySelector("#adjustment-form button").disabled);
  await page.locator("#detail-close").click();
  await page.reload({waitUntil:"domcontentloaded"});
  await page.locator("#tenant-rows tr").filter({hasText:"review.agent"}).getByRole("button",{name:"查看详情"}).click();
  await page.locator("#adjustment-form input[name=amount]").fill("100");
  await page.locator("#adjustment-form textarea[name=reason]").fill("隔离验收充值调整");
  await page.locator("#adjustment-form button[type=submit]").click();
  await page.locator("#detail-message").filter({hasText:"操作已完成"}).waitFor();
  const walletValue=await page.locator("#detail-data dd").nth(3).textContent();
  assert(walletValue==="100","Lost response + reload duplicated adjustment: "+walletValue);
  assert(await page.locator("#detail-entries tr").count()===1,"Duplicate ledger entry");
  let failRefresh=true;
  await page.route("**/admin/api/distribution/tenants/*/entries",async(route)=>{
    if(failRefresh){failRefresh=false;await route.fulfill({status:503,contentType:"application/json",body:JSON.stringify({success:false,message:"隔离刷新故障"})});}
    else await route.continue();
  });
  await page.locator("#status-form textarea[name=reason]").fill("隔离验收暂停店铺");
  await page.locator("#status-submit").click();
  await page.locator("#detail-message").filter({hasText:"隔离刷新故障"}).waitFor();
  await page.locator("#status-submit").click();
  await page.locator("#detail-message").filter({hasText:"操作已完成"}).waitFor();
  assert(await page.locator("#detail-data dd").nth(1).textContent()==="暂停","Refresh retry reversed the status mutation");
  await page.getByRole("button",{name:"恢复店铺",exact:true}).waitFor();
  await page.locator("#status-form textarea[name=reason]").fill("隔离验收恢复店铺");
  await page.locator("#status-submit").click();
  await page.getByRole("button",{name:"暂停店铺",exact:true}).waitFor();
  await page.locator("#detail-close").click();
  await page.getByRole("tab",{name:"计费规则",exact:true}).click();
  await page.locator("#pricing-form input[name=points_per_yuan]").fill("200");
  await page.locator("#pricing-form input[name=delivery_cost_points]").fill("2");
  await page.locator("#pricing-form textarea[name=reason]").fill("隔离验收发布价格");
  await page.getByRole("button",{name:"发布新版本",exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll("#pricing-rows tr").length===2);
  assert(await page.locator("#pricing-form input[name=points_per_yuan]").inputValue()==="200","New price not reflected");
  await page.getByRole("tab",{name:"操作审计",exact:true}).click();
  await page.waitForFunction(()=>document.querySelectorAll("#actions-rows tr").length===4);
  await page.screenshot({path:"output/playwright/distribution-admin-desktop.png",fullPage:true});
  await page.setViewportSize({width:390,height:844});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"Admin mobile overflow");
  await page.getByRole("tab",{name:"代理店铺",exact:true}).click();
  await page.locator("#tenant-rows tr").filter({hasText:"review.agent"}).getByRole("button",{name:"查看详情"}).click();
  await page.locator("#tenant-detail[open]").waitFor();
  const box=await page.locator("#tenant-detail").boundingBox();
  assert(box.x>=0 && box.x+box.width<=391,"Admin dialog outside viewport");
  await page.screenshot({path:"output/playwright/distribution-admin-mobile.png",fullPage:true});
  assert(errors.length===0,errors.join(";"));
  return {passed:true,realAdminAuth:true,lossReloadIdempotency:true,pauseResume:true,versionedPricing:true,audit:true,mobileOverflow:false,browserErrors:errors.length};
}
