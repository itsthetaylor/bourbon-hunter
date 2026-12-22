// Phone-width screenshots of the running preview, using the installed Edge.
//   python preview/serve.py        (in one terminal)
//   node preview/screenshots.mjs [outDir]
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, writeFileSync, mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, dirname } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const OUT = process.argv[2] || join(HERE, "screenshots");
const BASE = process.env.PREVIEW_URL || "http://127.0.0.1:5055";
const WIDTH = 390, HEIGHT = 844, PORT = 9333;
const EDGE = process.env.BROWSER_PATH ||
  "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe";

// [file, path, fullPage, optional script to run first]
const PAGES = [
  ["home-first-screen", "/collection", false],
  ["home-graph-and-top5", "/collection", false, "document.getElementById('history')?.scrollIntoView()"],
  ["home-bottle-cards", "/collection", false, "document.getElementById('bottles')?.scrollIntoView()"],
  ["home-sorted-by-gain", "/collection?sort=gain", false, "document.getElementById('bottles')?.scrollIntoView()"],
  ["home-search", "/collection?q=weller", false, "document.getElementById('bottles')?.scrollIntoView()"],
  ["home-card-two-bottles", "/collection?q=texas", false,
    "document.querySelector('.grp-details').open = true; document.querySelector('.grp-details').closest('.card').scrollIntoView()"],
  ["home-card-editing", "/collection?q=antique", false,
    "document.querySelector('.btn-edit').click(); document.querySelector('.btn-edit').closest('.card').scrollIntoView()"],
  ["home-full", "/collection", true],
  ["paid-prices", "/paid", false],
  ["urls", "/urls", false],
  ["password", "/account/password", false],
  ["landing", "/?signedout", false],
  ["sign-in", "/login?signedout", false],
];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const profile = mkdtempSync(join(tmpdir(), "lmb-shot-"));
const browser = spawn(EDGE, ["--headless=new", `--remote-debugging-port=${PORT}`,
  `--user-data-dir=${profile}`, "--no-first-run", "--disable-gpu", "--hide-scrollbars", "about:blank"],
  { stdio: "ignore" });

async function main() {
  let target;
  for (let i = 0; i < 60 && !target; i++) {
    await sleep(250);
    try {
      const list = await (await fetch(`http://127.0.0.1:${PORT}/json/list`)).json();
      target = list.find((t) => t.type === "page");
    } catch {}
  }
  if (!target) throw new Error("browser did not start");
  const ws = new WebSocket(target.webSocketDebuggerUrl);
  await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
  let id = 0;
  const waiting = new Map();
  ws.onmessage = (m) => {
    const d = JSON.parse(m.data);
    if (d.id && waiting.has(d.id)) { waiting.get(d.id)(d); waiting.delete(d.id); }
  };
  const send = (method, params = {}) => new Promise((res) => {
    const n = ++id; waiting.set(n, res); ws.send(JSON.stringify({ id: n, method, params }));
    setTimeout(() => { if (waiting.delete(n)) res({ error: { message: `${method} timed out` } }); }, 30000);
  });
  const evaluate = async (expression) =>
    (await send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true })).result?.result?.value;

  await send("Page.enable");
  mkdirSync(OUT, { recursive: true });
  const problems = [];
  for (const [name, path, full, script] of PAGES) {
    // Signed-out pages: drop the cookie and send a header the preview server ignores.
    if (path.includes("signedout")) await send("Network.clearBrowserCookies");
    // Whole-page shots are very tall: capture those at 1x or Edge stalls.
    await send("Emulation.setDeviceMetricsOverride",
      { width: WIDTH, height: HEIGHT, deviceScaleFactor: full ? 1 : 2, mobile: true });
    await send("Page.navigate", { url: BASE + path });
    await sleep(900);
    await evaluate("document.fonts.ready.then(() => true)");
    if (script) { await evaluate(script); await sleep(200); }
    const overflow = await evaluate("document.documentElement.scrollWidth - window.innerWidth");
    if (overflow > 0) problems.push(`${name}: ${overflow}px wider than the screen`);
    const shot = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: !!full });
    if (!shot.result) { problems.push(`${name}: no screenshot`); continue; }
    writeFileSync(join(OUT, `${name}.png`), Buffer.from(shot.result.data, "base64"));
    console.log("saved", name);
  }
  if (!process.argv[2]) writeGallery();
  console.log(problems.length ? "PROBLEMS:\n" + problems.join("\n") : "no sideways scrolling on any page");
  ws.close();
}

// preview/index.html: every screenshot side by side, to open in a browser.
function writeGallery() {
  const card = (dir, name) => `<figure><img src="${dir}/${name}.png" alt="${name}" loading="lazy">` +
    `<figcaption>${name.replaceAll("-", " ")}</figcaption></figure>`;
  const before = ["home-first-screen", "landing", "sign-in"]
    .filter((n) => existsSync(join(OUT, "before", `${n}.png`)));
  writeFileSync(join(HERE, "index.html"), `<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Dashboard preview</title>
<style>body{background:#161310;color:#eee;font-family:system-ui,sans-serif;margin:0;padding:16px}
.g{display:flex;flex-wrap:wrap;gap:20px;align-items:flex-start}figure{margin:0;width:320px;max-width:100%}
img{width:100%;border:1px solid #555;border-radius:14px}figcaption{text-align:center;padding:6px}
a{color:#e6bd8a}code{background:#2a2520;padding:2px 6px;border-radius:4px}</style>
<h1>Dashboard preview, phone width (390px)</h1>
<p>Made from a copy of your collection. To click around: run <code>venv\\Scripts\\python preview\\serve.py</code>
and open <a href="http://127.0.0.1:5055/collection">http://127.0.0.1:5055/collection</a>. Nothing you change there is saved.</p>
<div class="g">${PAGES.map(([n]) => card("screenshots", n)).join("")}</div>
${before.length ? `<h2>Before, for comparison</h2><div class="g">${before.map((n) => card("screenshots/before", n)).join("")}</div>` : ""}`);
  console.log("gallery: preview/index.html");
}

main().catch((e) => { console.error(e); process.exitCode = 1; })
  .finally(async () => { browser.kill(); await sleep(500); try { rmSync(profile, { recursive: true, force: true }); } catch {} });
