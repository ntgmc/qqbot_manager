// Run against a local preview with Playwright provided by the caller.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");
const assert = require("node:assert/strict");
const path = require("node:path");

async function checkContrast(page) {
  const results = await page.evaluate(() => {
    const canvas = document.createElement("canvas");
    canvas.width = canvas.height = 1;
    const context = canvas.getContext("2d", { willReadFrequently: true });
    const tokens = getComputedStyle(document.documentElement);
    function luminance(token) {
      context.clearRect(0, 0, 1, 1);
      context.fillStyle = tokens.getPropertyValue(`--color-${token}`).trim();
      context.fillRect(0, 0, 1, 1);
      const channels = [...context.getImageData(0, 0, 1, 1).data].slice(0, 3).map(value => {
        const channel = value / 255;
        return channel <= .04045 ? channel / 12.92 : ((channel + .055) / 1.055) ** 2.4;
      });
      return channels[0] * .2126 + channels[1] * .7152 + channels[2] * .0722;
    }
    return [
      ["ink", "paper", 4.5], ["ink", "paper-2", 4.5], ["ink", "raised", 4.5],
      ["muted", "paper", 4.5], ["muted", "paper-2", 4.5], ["muted", "raised", 4.5],
      ["accent", "paper", 4.5], ["accent", "paper-2", 4.5], ["accent", "accent-soft", 4.5],
      ["accent-hover", "paper", 4.5],
      ["success", "raised", 4.5], ["error", "raised", 4.5],
      ["focus", "paper", 3], ["focus", "paper-2", 3], ["focus", "raised", 3], ["focus", "accent-soft", 3],
      ["control-rule", "raised", 3],
    ].map(([foreground, background, minimum]) => {
      const a = luminance(foreground), b = luminance(background);
      return { pair: `${foreground}/${background}`, ratio: (Math.max(a, b) + .05) / (Math.min(a, b) + .05), minimum };
    });
  });
  for (const { pair, ratio, minimum } of results) {
    assert.ok(ratio >= minimum, `${pair}: ${ratio.toFixed(2)} < ${minimum}`);
  }
}

async function main() {
  const base = process.env.DOCS_BASE_URL || "http://127.0.0.1:8765";
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.env.PLAYWRIGHT_EXECUTABLE || undefined,
  });
  try {
    const context = await browser.newContext({ permissions: ["clipboard-read", "clipboard-write"] });
    const page = await context.newPage();
    const errors = [];
    const requests = [];
    page.on("pageerror", error => errors.push(error.message));
    page.on("request", request => requests.push(request.url()));
    let total;
    for (const theme of ["light", "dark"]) {
      await page.goto(`${base}/docs`);
      await page.evaluate(theme => localStorage.setItem("qqbot-admin-theme", theme), theme);
      for (const width of [320, 375, 414, 768, 1024, 1280, 1440]) {
        await page.setViewportSize({ width, height: 900 });
        await page.goto(`${base}/docs`);
        assert.equal(await page.locator("html").getAttribute("data-theme"), theme);
        total = await page.locator(".command").count();
        assert.ok(total > 0);
        assert.equal(await page.locator(".command[open]").count(), 0);
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
        assert.ok(await page.locator("main").evaluate(element => {
          const box = element.getBoundingClientRect();
          return box.left >= 0 && box.right <= innerWidth;
        }), `Reading column outside viewport at ${width}`);
        assert.ok(await page.locator("#guide > p").evaluateAll(elements =>
          elements.every(element => element.getBoundingClientRect().right <= innerWidth)));
        if (width < 640) {
          assert.equal(await page.locator("#contents").getAttribute("open"), null);
          await page.locator("#contents > summary").click();
          assert.equal(await page.locator("#contents").getAttribute("open"), "");
          await page.locator(".sidebar a[href='#guide-快速开始']").click();
          assert.equal(await page.locator("#contents").getAttribute("open"), null);
          await page.waitForFunction(() => document.querySelector(".sidebar a[href='#guide-快速开始']").getAttribute("aria-current") === "location");
          await page.goto(`${base}/docs`);
        }
        const wrapped = await page.locator(".header-actions a:visible, .brand, .footer-index a, button:visible").evaluateAll(elements =>
          elements.filter(element => getComputedStyle(element).whiteSpace !== "nowrap").map(element => element.textContent.trim()));
        assert.deepEqual(wrapped, []);
        if (width < 640) {
          const table = page.locator(".table-scroll").first();
          assert.ok(await table.evaluate(element => element.scrollWidth > element.clientWidth));
          await table.evaluate(element => { element.scrollLeft = 120; });
          assert.ok(await table.evaluate(element => element.scrollLeft > 0));
          await table.evaluate(element => { element.scrollLeft = 0; });
        }
        await checkContrast(page);
        if (process.env.DOCS_SCREENSHOTS) {
          await page.screenshot({ path: path.join(process.env.DOCS_SCREENSHOTS, `docs-${theme}-${width}.png`) });
        }
        console.log(`Viewport ${width}, ${theme}: no overflow, single-line controls, contrast OK`);
      }
    }
    await page.locator("#theme-toggle").click();
    assert.equal(await page.locator("html").getAttribute("data-theme"), "light");
    await page.reload();
    assert.equal(await page.locator("html").getAttribute("data-theme"), "light");
    await page.evaluate(() => localStorage.removeItem("qqbot-admin-theme"));
    await page.emulateMedia({ colorScheme: "dark", reducedMotion: "reduce" });
    await page.reload();
    assert.equal(await page.locator("html").getAttribute("data-theme"), "dark");
    await page.emulateMedia({ colorScheme: "light", reducedMotion: "reduce" });
    await page.waitForFunction(() => document.documentElement.dataset.theme === "light");
    await page.setViewportSize({ width: 375, height: 900 });
    assert.equal(await page.locator("#contents").getAttribute("open"), null);
    await page.setViewportSize({ width: 1440, height: 900 });
    assert.equal(await page.locator("#contents").getAttribute("open"), "");

    await page.locator(".sidebar a[href='#manager']").click();
    await page.waitForFunction(() => document.getElementById("reading-label").textContent === "管理套件");
    assert.ok(await page.locator("#on-this-page a[href='#manager-权限体系']").isVisible());
    await page.locator("#on-this-page a[href='#manager-权限体系']").click();
    await page.waitForFunction(() => document.querySelector("#on-this-page a[href='#manager-权限体系']").getAttribute("aria-current") === "location");
    await page.locator(".back-top").click();
    await page.waitForFunction(() => document.getElementById("reading-label").textContent === "入门与使用");
    await page.evaluate(() => document.getElementById("guide-权限体系").scrollIntoView());
    await page.waitForFunction(() => document.querySelector("#on-this-page a[href='#guide-权限体系']").getAttribute("aria-current") === "location");
    assert.equal(await page.evaluate(() => location.hash), "#main");

    const code = page.locator("#guide pre").first();
    const copy = page.locator("#guide .copy-code").first();
    const text = await code.textContent();
    await copy.click();
    assert.equal(await page.evaluate(() => navigator.clipboard.readText()), text);
    await page.goto(`${base}/docs`);

    // Start keyboard navigation on a fresh page, without a restored hash/focus.
    const keyboard = await context.newPage();
    await keyboard.goto(`${base}/docs`);
    await keyboard.keyboard.press("Tab");
    assert.equal(await keyboard.locator(".skip-link").evaluate(element => element === document.activeElement), true);
    await keyboard.keyboard.press("Enter");
    assert.equal(await keyboard.locator("#main").evaluate(element => element === document.activeElement), true);
    await keyboard.close();
    await page.locator(".sidebar a[href='#command-reference']").click();
    await page.locator("#category").selectOption("MAA下载");
    await page.locator("#search").fill("linux-x64");
    await page.locator("#role").selectOption("owner");
    assert.equal(await page.locator(".command:visible").count(), 0);
    assert.ok(await page.locator("#empty").isVisible());
    assert.ok(await page.locator("#clear-filters").isVisible());
    await page.locator("#role").selectOption("member");
    assert.equal(await page.locator(".command:visible").count(), 1);
    await page.locator("#scope").selectOption("global");
    assert.equal(await page.locator(".command:visible").count(), 0);
    await page.locator("#scope").selectOption("");
    await page.locator("#search").fill("linux-x64");
    assert.ok(await page.locator(".command:visible").first().evaluate(element => element.open));
    const id = await page.locator(".command").first().getAttribute("id");
    await page.evaluate(id => { location.hash = id; }, id);
    await page.waitForFunction(() => document.getElementById("search").value === "");
    assert.equal(await page.locator(".command:visible").count(), total);
    assert.ok(await page.locator(`.command[id="${id}"]`).evaluate(element => element.open));
    await page.locator("#search").fill("no-such-command");
    await page.locator("#clear-filters").click();
    assert.equal(await page.locator(".command:visible").count(), total);
    assert.ok(await page.locator("#clear-filters").isHidden());
    assert.equal(await page.locator("#search").evaluate(element => element === document.activeElement), true);
    if (process.env.DOCS_SCREENSHOTS) {
      await page.locator("#search").fill("禁言");
      await page.evaluate(() => document.getElementById("command-reference").scrollIntoView());
      await page.screenshot({ path: path.join(process.env.DOCS_SCREENSHOTS, "docs-command-search.png") });
      await page.locator("#clear-filters").click();
    }
    await page.goto(`${base}/docs#${encodeURIComponent(id)}`);
    assert.ok(await page.locator(`.command[id="${id}"]`).evaluate(element => element.open));
    assert.deepEqual(errors, []);
    assert.ok(requests.every(url => url.startsWith(`${base}/`) && !url.includes("/api/")));
    const nojs = await browser.newPage({ javaScriptEnabled: false });
    await nojs.goto(`${base}/docs`);
    assert.equal(await nojs.locator(".command").count(), total);
    assert.ok(await nojs.locator("#command-filters").isHidden());
    assert.ok(await nojs.locator("#theme-toggle").isHidden());
    assert.equal(await nojs.locator(".copy-code").count(), 0);
    await nojs.locator(".command summary").first().click();
    assert.ok(await nojs.locator(".command").first().evaluate(element => element.open));
    for (const width of [320, 375, 414, 768]) {
      await nojs.setViewportSize({ width, height: 900 });
      assert.ok(await nojs.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    }
    console.log("Themes, system preference, responsive contents, reading navigation, clipboard, keyboard, search, filters, anchors, no-JS and network isolation: OK");
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
