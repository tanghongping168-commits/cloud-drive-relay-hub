async (page) => {
  const errors=[],assert=(ok,message)=>{if(!ok)throw new Error(message);};
  page.on("pageerror",(error)=>errors.push(error.message));
  const origin=new URL(page.url()).origin,admin=new URL(page.url()).pathname.startsWith("/admin");
  await page.context().clearCookies();await page.setViewportSize({width:1440,height:1000});
  await page.goto(origin+(admin?"/login":"/agent"),{waitUntil:"domcontentloaded"});
  if(admin){
    await page.locator("input[name=username]").fill("admin");
    await page.locator("input[name=password]").fill("Admin-Isolated-Review-2026");
    await page.locator("button[type=submit]").click();await page.waitForURL((url)=>!url.pathname.includes("login"));
  }else{
    await page.locator("#auth-form input[name=login_name]").fill("history.review");
    await page.locator("#auth-form input[name=password]").fill("History-Isolated-Review-2026");
    await page.locator("#auth-submit").click();await page.locator("#shop:not([hidden])").waitFor();
  }
  await page.goto(origin+(admin?"/admin/distribution/reports":"/agent/reports"),{waitUntil:"domcontentloaded"});
  await page.waitForFunction(()=>document.querySelectorAll("#report-rows tr").length===30 && document.querySelector("#distribution-reports").getAttribute("aria-busy")==="false");
  const original=await page.locator("#report-rows tr").first().textContent();
  await page.locator("#report-next").click();
  await page.waitForFunction(()=>document.querySelectorAll("#report-rows tr").length===5);
  assert(await page.locator("#report-next").isDisabled(),"Last page still offers next");
  assert(!(await page.locator("#report-rows").textContent()).includes(original),"Duplicate page");
  await page.locator("#report-previous").click();
  await page.waitForFunction(()=>document.querySelectorAll("#report-rows tr").length===30);
  assert(await page.locator("#report-rows tr").first().textContent()===original,"Previous page not restored");
  await page.locator("#report-filter select[name=status]").selectOption("failed");
  await page.locator("#report-filter button[type=submit]").click();
  await page.getByText("暂无记录",{exact:true}).waitFor();
  await page.locator("#report-reset").click();
  await page.waitForFunction(()=>document.querySelectorAll("#report-rows tr").length===30);
  const downloadPromise=page.waitForEvent("download");await page.locator("#report-export").click();const download=await downloadPromise;
  assert(download.suggestedFilename()==="distribution-deliveries.csv","CSV filename incorrect");
  await page.getByText("导出完成",{exact:true}).waitFor();
  const base=admin?"/admin/api/distribution/reports/":"/agent-api/v1/reports/";
  const data=await page.evaluate(async(base)=>{
    const [csv,summary]=await Promise.all([fetch(base+"deliveries/export"),fetch(base+"summary")]);
    return {csv:await csv.text(),type:csv.headers.get("content-type"),summary:await summary.json()};
  },base);
  assert(data.type.includes("text/csv"),"CSV content type incorrect");
  assert(data.csv.trim().split("\n").length===36,"Export silently truncated to current page");
  assert(!/source_url|result_url|visitor_ref|idempotency_key|demo-source-only/.test(data.csv),"Export leaked private source");
  assert(data.summary.data.captured_points==="0","Fallback/adjustment was counted as consumption");
  await page.locator("#report-filter select[name=dataset]").selectOption("ledger");
  await page.locator("#report-filter button[type=submit]").click();
  await page.waitForFunction(()=>document.querySelector("#report-columns").textContent.includes("冻结变动") && document.querySelector("#distribution-reports").getAttribute("aria-busy")==="false");
  if(admin){
    assert(await page.locator("#report-rows tr").count()===30,"Ledger pagination missing");
    await page.locator("#report-filter select[name=kind]").selectOption("capture");
    await page.locator("#report-filter button[type=submit]").click();await page.getByText("暂无记录",{exact:true}).waitFor();
    await page.locator("#report-filter select[name=dataset]").selectOption("actions");
    await page.locator("#report-filter button[type=submit]").click();
    await page.waitForFunction(()=>document.querySelectorAll("#report-rows tr").length===30 && document.querySelector("#report-columns").textContent.includes("原因"));
  }else{
    assert(!(await page.locator("#report-filter select[name=dataset]").innerHTML()).includes("actions"),"Agent has admin audit option");
    const override=await page.request.get(origin+base+"ledger?tenant_id=MAIN");assert(override.status()===400,"Scope override accepted");
  }
  await page.screenshot({path:`output/playwright/distribution-reports-${admin?"admin":"agent"}-desktop.png`,fullPage:true});
  await page.setViewportSize({width:390,height:844});
  if(admin)await page.waitForFunction(()=>document.querySelector("#sidebar").getBoundingClientRect().right<=1);
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"Mobile page overflow");
  await page.screenshot({path:`output/playwright/distribution-reports-${admin?"admin":"agent"}-mobile.png`,fullPage:true});
  assert(errors.length===0,errors.join(";"));
  return {passed:true,admin,realHttp:true,pagination:true,filtered:true,fullCsv:true,privateFieldsHidden:true,browserErrors:errors.length};
}
