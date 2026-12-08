// Headless browser check of one generated HTML file (called by html_files.py).
// node html_check.js <playwright module path> <file.html>  ->  one JSON line:
// {"errors": [...], "clicked": "Start" | null, "covered": "#loading-screen (\"...\")" | null, "canvas": true|false}
const { pathToFileURL } = require('url');
const [, , pwPath, file] = process.argv;
const { chromium } = require(pwPath);

const START_RE = /\b(start|begin|play|enter|launch|explore|commencer|entrer|jouer|lancer|d[ée]marrer|explorer)\b/i;

const waitFrames = (page, n) => page.evaluate((count) => new Promise((resolve) => {
  let done = false;
  const finish = () => { if (!done) { done = true; resolve(); } };
  const timer = setTimeout(finish, Math.max(250, count * 100));
  let left = Math.max(1, count | 0);
  const step = () => {
    if (--left <= 0) { clearTimeout(timer); finish(); }
    else if (typeof requestAnimationFrame === 'function') requestAnimationFrame(step);
    else { clearTimeout(timer); finish(); }
  };
  if (typeof requestAnimationFrame === 'function') requestAnimationFrame(step);
  else { clearTimeout(timer); finish(); }
}), n).catch(() => {});

(async () => {
  const out = { errors: [], clicked: null, covered: null, canvas: false };
  const add = (msg) => {        // one short line: shader logs are long multi-line dumps
    msg = String(msg).replace(/\s+/g, ' ').replace(/Program Info Log: |FRAGMENT |VERTEX /g, '').trim();
    if (msg.length > 260) msg = msg.slice(0, 257) + '...';
    if (!out.errors.includes(msg) && out.errors.length < 8) out.errors.push(msg);
  };
  // where it failed AND who called it: the failing line is often a helper (box(parent...)), the bug is in the caller
  const line = (stack) => {
    const nums = [...new Set([...(stack || '').matchAll(/\.html:(\d+):\d+/g)].map((m) => m[1]))];
    if (!nums.length) return '';
    return nums.length > 1 ? ` (line ${nums[0]}, called from line ${nums[1]})` : ` (line ${nums[0]})`;
  };
  const hasSyntaxError = () => out.errors.some((e) => /SyntaxError/.test(e));

  let browser;
  try {
    browser = await chromium.launch({ channel: 'chrome', headless: true,
      args: ['--use-angle=swiftshader', '--enable-unsafe-swiftshader'] });   // software WebGL: works without the GPU
    const page = await browser.newPage({ viewport: { width: 1280, height: 800 } });
    const activeReqs = new Set();
    const isHttpReq = (r) => /^https?:/i.test(r.url());

    page.on('pageerror', (e) => add(`${e.name || 'Error'}: ${e.message}${line(e.stack)}`));
    page.on('console', (m) => {
      if (m.type() !== 'error') return;
      const loc = m.location() || {};
      add(m.text().slice(0, 300) + (typeof loc.lineNumber === 'number' && /\.html(?:[?#].*)?$/i.test(loc.url || '') ? ` (line ${loc.lineNumber + 1})` : ''));
    });
    page.on('request', (r) => { if (isHttpReq(r)) activeReqs.add(r); });
    page.on('requestfinished', (r) => { activeReqs.delete(r); });
    page.on('requestfailed', (r) => {
      activeReqs.delete(r);
      add(`could not load ${r.url()} (${(r.failure() || {}).errorText})`);
    });

    const start = page.locator('button, a, [role=button]').filter({ hasText: START_RE }).first();
    const isStartVisible = async () => {
      try {
        return (await start.count()) > 0 && (await start.isVisible());
      } catch {
        return false;
      }
    };

    const inspectPage = () => page.evaluate(() => {
      const canvas = document.querySelector('canvas');
      const hasCanvas = Boolean(canvas);
      let looks3d = hasCanvas || Boolean(document.querySelector('script[type="importmap"]'));
      if (!looks3d) {
        const scripts = document.querySelectorAll('script');
        for (let i = 0; i < scripts.length; i++) {
          const s = scripts[i];
          const hay = (s.src || '') + '\n' + (s.textContent || '').slice(0, 12000);
          if (/\b(three|webgl|babylon|pixi|playcanvas|aframe)\b|createElement\s*\(\s*['"]canvas['"]\s*\)|getContext\s*\(\s*['"](?:webgl2?|2d)['"]\s*\)/i.test(hay)) {
            looks3d = true;
            break;
          }
        }
      }
      const isHiddenOrTransparent = (node) => {
        let cur = node;
        while (cur && cur.nodeType === 1) {
          const cs = getComputedStyle(cur);
          if (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0') return true;
          const op = parseFloat(cs.opacity);
          if (!Number.isNaN(op) && op < 0.05) return true;
          cur = cur.parentElement;
        }
        return false;
      };
      let covered = null;
      if (hasCanvas) {
        const el = document.elementFromPoint(innerWidth / 2, innerHeight / 2);
        if (el && el.tagName !== 'CANVAS') {
          let e = el, big = null;
          while (e && e !== document.body && e !== document.documentElement) {
            const r = e.getBoundingClientRect();
            if (r.width >= innerWidth * 0.8 && r.height >= innerHeight * 0.8 && !isHiddenOrTransparent(e)) {
              big = e;
            }
            e = e.parentElement;
          }
          if (big) {
            const name = big.id ? '#' + big.id
              : big.tagName.toLowerCase() + (typeof big.className === 'string' && big.className.trim() ? '.' + big.className.trim().split(/\s+/)[0] : '');
            const text = (big.innerText || '').trim().replace(/\s+/g, ' ').slice(0, 70);
            covered = name + (text ? ` ("${text}")` : '');
          }
        }
      }
      return { hasCanvas, covered, looks3d };
    });

    await page.goto(pathToFileURL(file).href, { waitUntil: 'load', timeout: 30000 });

    if (!hasSyntaxError()) {
      // Adaptive post-load settle: fast-exit on errors (>= 400 ms), wait >= 1500 ms before declaring clean
      const loadStart = Date.now();
      let st = await inspectPage();
      while (true) {
        if (hasSyntaxError()) break;
        const elapsed = Date.now() - loadStart;
        const inflight = activeReqs.size;
        st = await inspectPage();
        const isCanvasOr3d = st.hasCanvas || st.looks3d;
        const maxCap = isCanvasOr3d ? 6000 : 3000;
        if (out.errors.length > 0 && elapsed >= 400 && inflight === 0) {
          await waitFrames(page, 2);
          break;
        }
        if (!isCanvasOr3d) {
          if (elapsed >= 1500 && inflight === 0) {
            await waitFrames(page, 2);
            break;
          }
        } else {
          const hasStartVisible = await isStartVisible();
          if (
            elapsed >= 1500 &&
            inflight === 0 &&
            (st.hasCanvas || elapsed >= 2500) &&
            (!st.covered || hasStartVisible)
          ) {
            await waitFrames(page, 3);
            break;
          }
        }
        if (elapsed >= maxCap) break;
        await page.waitForTimeout(Math.min(150, Math.max(10, maxCap - elapsed)));
      }

      // an obvious start control (welcome screens): click it like a user would
      if (!hasSyntaxError() && await isStartVisible()) {
        out.clicked = (await start.innerText()).trim().replace(/\s+/g, ' ').slice(0, 60);
        await start.click({ timeout: 5000 }).catch(() => add(`the "${out.clicked}" button cannot be clicked: something is covering it`));

        // Adaptive post-click settle: fast-exit on errors (>= 600 ms), wait >= 1500 ms before declaring clean
        const clickStart = Date.now();
        while (true) {
          if (hasSyntaxError()) break;
          const elapsed = Date.now() - clickStart;
          const inflight = activeReqs.size;
          st = await inspectPage();
          const isCanvasOr3d = st.hasCanvas || st.looks3d;
          const maxCap = isCanvasOr3d ? 5000 : 3000;
          if (out.errors.length > 0 && elapsed >= 600 && inflight === 0) {
            await waitFrames(page, 2);
            break;
          }
          if (!isCanvasOr3d) {
            if (elapsed >= 1500 && inflight === 0) {
              await waitFrames(page, 2);
              break;
            }
          } else if (elapsed >= 1500 && inflight === 0 && (st.hasCanvas || elapsed >= 2000) && !st.covered) {
            await waitFrames(page, 3);
            break;
          }
          if (elapsed >= maxCap) break;
          await page.waitForTimeout(Math.min(150, Math.max(10, maxCap - elapsed)));
        }
      }
    }

    // Final view state: is the canvas visible in the middle of the screen, or still covered by an opaque full-screen element?
    const view = await inspectPage();
    out.canvas = view.hasCanvas;
    out.covered = view.covered || null;
  } catch (e) {
    add(`the check itself failed: ${e.message.split('\n')[0]}`);
  } finally {
    if (browser) await browser.close().catch(() => {});
  }
  console.log(JSON.stringify(out));
})();
