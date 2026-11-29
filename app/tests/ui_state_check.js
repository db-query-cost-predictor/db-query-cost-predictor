// Browser check for stale-state bugs (needs Node + playwright and tests/ui_server.py running):
//   node tests/ui_state_check.js http://127.0.0.1:8791
const { chromium } = require(process.env.PLAYWRIGHT_PATH || "playwright");
const base = process.argv[2] || "http://127.0.0.1:8791";
const LINE = "SELECT count(*) AS n_lines, sum(l_extendedprice) AS revenue FROM lineitem WHERE l_shipdate + 17 BETWEEN DATE '1994-04-13' AND DATE '1994-04-13' + 6";
const NATION = "SELECT n_name FROM nation WHERE n_nationkey = 3";
let failures = 0;
const check = (name, ok, extra = "") => { console.log((ok ? "PASS " : "FAIL ") + name + (ok ? "" : "  " + extra)); if (!ok) failures++; };

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1200, height: 900 } });
  const errs = []; page.on("pageerror", e => errs.push(String(e)));
  await page.goto(base); await page.waitForTimeout(800);
  const pick = async (prefix) => { const o = await page.$$eval("#example option", os => os.map(x => x.textContent)); await page.selectOption("#example", { index: o.findIndex(t => t.startsWith(prefix)) }); };
  const settle = () => page.waitForFunction(() => !document.querySelector("#result").textContent.includes("Updating"), null, { timeout: 20000 });

  // 1. an example's saved plan must not be reused for different SQL
  await pick("[v1] "); await settle();
  const examplePlan = await page.inputValue("#plan");
  check("example loads with its saved plan", examplePlan.includes('"Plan"'));
  await page.fill("#sql", NATION); await page.waitForTimeout(100);
  check("editing the SQL clears the example's plan at once", (await page.inputValue("#plan")) === "");
  check("the user is told why", (await page.textContent("#planNote")).includes("cleared"));
  await settle(); await page.waitForTimeout(500);
  const newPlan = await page.inputValue("#plan");
  check("the new plan is fetched for the NEW sql (nation), not the old one", newPlan.includes('"nation"') && newPlan !== examplePlan, newPlan.slice(0, 120));
  check("the prediction is bound to the current input", await page.evaluate(() => lastPred && lastPred._ver === inputVersion));

  // 2. changing work_mem with a stored/pasted plan clears it
  await pick("[v1] "); await settle();
  check("an example's plan is treated as not-automatic", (await page.evaluate(() => planAuto)) === false);
  await page.selectOption("#wm", "256"); await page.waitForTimeout(50);
  check("changing work_mem drops the stored plan and returns to a fresh plan from the database", (await page.evaluate(() => planAuto)) === true);
  await settle(); await page.waitForTimeout(500);
  check("the prediction after the change is bound to the new input", await page.evaluate(() => lastPred && lastPred._ver === inputVersion));

  // 3. rapid input: only the last input's result is shown
  await page.fill("#sql", ""); 
  for (const q of [LINE, NATION, LINE, NATION]) { await page.fill("#sql", q); await page.waitForTimeout(60); }
  await settle(); await page.waitForTimeout(800);
  const lp = await page.evaluate(() => ({ ok: !!lastPred, ver: lastPred && lastPred._ver, cur: inputVersion, sql: document.querySelector("#sql").value }));
  check("after rapid edits the shown prediction is for the final input", lp.ok && lp.ver === lp.cur && lp.sql === NATION);

  // 4. editing while a gated run is pending: the old answer is discarded, never shown under the new SQL
  await page.fill("#sql", LINE); await settle(); await page.waitForTimeout(600);
  await page.fill("#slowMs", "0.001");
  await page.click("#btnGate"); await page.waitForTimeout(800);   // the fake LLM now sleeps 3 s
  await page.fill("#sql", NATION);
  check("gate output cleared when the SQL changes during a run", (await page.textContent("#gateOut")).trim() === "");
  await page.waitForTimeout(16000);                                 // let the stale run finish
  check("a finished run for the OLD sql is not shown under the new sql", (await page.textContent("#gateOut")).trim() === "" , (await page.textContent("#gateOut")).slice(0, 100));
  check("the success-rate panel still updates", (await page.textContent("#gateStats")).includes("success rate"));

  // 5. a rewrite suggestion from an old input is discarded; export needs the server's own prediction
  await page.fill("#sql", LINE); await settle(); await page.waitForTimeout(500);
  await page.click("#btnRewrite"); await page.waitForTimeout(300);
  await page.fill("#sql", NATION);
  await page.waitForTimeout(5000);
  check("a late rewrite for the old sql is not shown", (await page.textContent("#rwOut")).trim() === "");
  await settle(); await page.waitForTimeout(500);
  await page.click("#btnRq2"); await page.waitForTimeout(1500);
  const txt = await page.textContent("#rq2Out");
  check("RQ2 export for an unregistered shape is refused, with a reason", txt.includes("not one of the five registered"), txt.slice(0, 120));

  check("no JavaScript errors", errs.length === 0, errs.join(" | "));
  await browser.close();
  console.log(failures ? `${failures} check(s) FAILED` : "all UI state checks passed");
  process.exit(failures ? 1 : 0);
})();
