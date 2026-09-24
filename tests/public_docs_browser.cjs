// Run against a local preview with Playwright provided by the caller.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");
const assert = require("node:assert/strict");
const path = require("node:path");

async function main() {
  const base = process.env.DOCS_BASE_URL || "http://127.0.0.1:8765";
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.env.PLAYWRIGHT_EXECUTABLE || undefined,
  });
  try {
    const page = await browser.newPage();
    const errors = [];
    const requests = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("request", request => requests.push(request.url()));
    let total;
    for (const width of [320, 375, 414, 768, 1440]) {
      await page.setViewportSize({ width, height: 900 });
      await page.goto(`${base}/docs`);
      total = await page.locator(".command").count();
      assert.ok(total > 0);
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      if (width < 600) {
        assert.equal(await page.locator("#contents").getAttribute("open"), null);
        await page.locator("summary").click();
        assert.equal(await page.locator("#contents").getAttribute("open"), "");
        await page.locator("summary").click();
      }
      if (process.env.DOCS_SCREENSHOTS && [375, 1440].includes(width)) {
        await page.screenshot({ path: path.join(process.env.DOCS_SCREENSHOTS, `docs-${width}.png`) });
      }
      console.log(`Viewport ${width}: no overflow`);
    }
    await page.locator("#category").selectOption("MAA下载");
    await page.locator("#search").fill("linux-x64");
    await page.locator("#role").selectOption("owner");
    assert.equal(await page.locator(".command:visible").count(), 0);
    assert.ok(await page.locator("#empty").isVisible());
    await page.locator("#role").selectOption("member");
    assert.equal(await page.locator(".command:visible").count(), 1);
    await page.locator("#scope").selectOption("global");
    assert.equal(await page.locator(".command:visible").count(), 0);
    const id = await page.locator(".command").first().getAttribute("id");
    await page.evaluate(id => { location.hash = id; }, id);
    await page.waitForFunction(() => document.getElementById("search").value === "");
    assert.equal(await page.locator(".command:visible").count(), total);
    assert.deepEqual(errors, []);
    assert.ok(requests.every(url => url.startsWith(`${base}/`) && !url.includes("/api/")));
    const nojs = await browser.newPage({ javaScriptEnabled: false });
    await nojs.goto(`${base}/docs`);
    assert.equal(await nojs.locator(".command").count(), total);
    console.log("Search, category/role/scope filters, empty state, anchors, no-JS and network isolation: OK");
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
