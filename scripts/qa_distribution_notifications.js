async (page) => {
  const errors = [];
  page.on("pageerror", (error) => errors.push(error.message));
  const assert = (condition,message) => { if (!condition) throw new Error(message); };
  await page.context().clearCookies();
  await page.setViewportSize({width:1440,height:1000});
  await page.goto("http://127.0.0.1:5007/agent");
  await page.getByRole("tab",{name:"注册开店"}).click();
  await page.getByRole("textbox",{name:"用户名",exact:true}).fill("notice." + Date.now());
  await page.getByRole("textbox",{name:"密码",exact:true}).fill("Notification-Review-Password-2026");
  await page.getByRole("button",{name:"注册开店",exact:true}).click();
  await page.getByRole("heading",{name:"店铺概览"}).waitFor();
  await page.locator("#notification-list").getByText("店铺已创建",{exact:true}).waitFor({timeout:25000});
  assert((await page.locator("#notification-count").textContent()).includes("1 条未读"),"Unread count missing");
  await page.getByRole("button",{name:"标记已读",exact:true}).click();
  await page.waitForFunction(() => document.querySelector("#notifications-read").disabled && document.querySelector("#notification-count").textContent === "");
  await page.reload();
  await page.locator("#notification-list").getByText("店铺已创建",{exact:true}).waitFor();
  assert(await page.locator("#notification-list [data-unread=false]").count()===1,"Read state not persisted");
  await page.screenshot({path:"output/playwright/distribution-notifications-desktop.png",fullPage:true});
  await page.setViewportSize({width:390,height:844});
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),"Mobile overflow");
  await page.screenshot({path:"output/playwright/distribution-notifications-mobile.png",fullPage:true});
  assert(errors.length===0,errors.join(";"));
  return {passed:true,inbox:true,markRead:true,persisted:true,browserErrors:errors.length};
}
