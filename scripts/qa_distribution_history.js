async(page)=>{
  const errors=[];page.on("pageerror",(error)=>errors.push(error.message));
  const assert=(condition,message)=>{if(!condition)throw new Error(message);};
  await page.context().clearCookies();await page.setViewportSize({width:1440,height:1000});
  await page.goto("http://127.0.0.1:5007/agent");
  await page.locator("#auth-form input[name=login_name]").fill("history.review");
  await page.locator("#auth-form input[name=password]").fill("History-Isolated-Review-2026");
  await page.locator("#auth-submit").click();
  await page.waitForFunction(()=>document.querySelectorAll("#delivery-history tbody tr").length===30);
  const first=await page.locator("#delivery-history tbody tr").first().textContent();
  await page.locator("#deliveries-older").click();
  await page.waitForFunction(()=>document.querySelectorAll("#delivery-history tbody tr").length===5);
  assert(!(await page.locator("#delivery-history tbody").textContent()).includes(first),"Pagination repeated latest records");
  await page.locator("#deliveries-latest").click();
  await page.waitForFunction(()=>document.querySelectorAll("#delivery-history tbody tr").length===30);
  assert(await page.locator("#delivery-history tbody tr").first().textContent()===first,"Latest history not restored");
  const data=await page.evaluate(async()=>{
    const history=await(await fetch("/agent-api/v1/deliveries")).json();
    const wallet=await(await fetch("/agent-api/v1/wallet")).json();return {history,wallet};
  });
  assert(data.wallet.data.available===0 && data.wallet.data.reserved===0,"Reading history changed balance");
  assert(!/source_url|result_url|visitor_ref|idempotency_key|demo-source-only/.test(JSON.stringify(data.history)),"Private link metadata leaked");
  await page.locator(".delivery-history-table").evaluate((el)=>el.scrollIntoView({block:"start",behavior:"instant"}));
  await page.waitForFunction(()=>document.getAnimations().every((animation)=>animation.playState!=="running"));
  await page.screenshot({path:"output/playwright/distribution-history-desktop.png"});
  await page.setViewportSize({width:390,height:844});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),"Mobile history overflow");
  const columns=await page.locator("#delivery-history th").evaluateAll((cells)=>cells.map((cell)=>{
    const box=cell.getBoundingClientRect();return {left:box.left,right:box.right};
  }));
  assert(columns.every((box)=>box.left>=0 && box.right<=390),"History columns require horizontal scrolling");
  await page.locator(".delivery-history-table").evaluate((el)=>el.scrollIntoView({block:"start",behavior:"instant"}));
  await page.waitForFunction(()=>document.getAnimations().every((animation)=>animation.playState!=="running"));
  await page.screenshot({path:"output/playwright/distribution-history-mobile.png"});
  assert(errors.length===0,errors.join(";"));
  return {passed:true,realHttp:true,pagination:true,readOnlyBalance:true,privateFieldsHidden:true,browserErrors:errors.length};
}
