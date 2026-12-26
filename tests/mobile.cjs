// Run only against a disposable Flask test instance on loopback.
// The test runner initializes a new schema before launching this script.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const path = require('node:path');
const base = 'http://127.0.0.1:5117';

async function test(browser) {
  const page = await browser.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true,serviceWorkers:'block'});
  page.setDefaultTimeout(6000);
  const errors = [], dialogs = [];
  page.on('pageerror', e => { errors.push(e.message); console.log(e.message); });
  page.on('dialog', async d => { dialogs.push(d.message()); await d.accept(); });
  await page.route('**/*', r => r.request().url().startsWith(base + '/') ? r.continue() : r.abort());
  const click = s => page.locator(s).first().click();
  const fill = (s,v) => page.locator(s).fill(v);
  const wait = s => page.locator(s).first().waitFor();
  const select = (s,v) => page.selectOption(s,v);
  const capture = async name => {
    await page.waitForTimeout(300);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth <= innerWidth),true);
    if (process.env.PREVIEW_DIR) await page.screenshot({path:path.join(process.env.PREVIEW_DIR,name+'.png')});
  };
  const post = async (route,data) => {
    const r = await page.request.post(base + route,{data});
    assert.equal(r.status(),200,await r.text());
    return r.json();
  };
  const today = await page.evaluate(() => new Date().toLocaleDateString('sv-SE'));
  const tx = (amount,bucket,category,description) => post('/api/add_transaction',
    {amount,bucket,category,description,date:today,time:'10:20'});
  await page.goto(base+'/dashboard');
  await wait('#bars .empty');
  await wait('#transactionList .empty');
  await post('/api/pools',{kind:'snapshot',bank:'450000',household:'300000'});
  await tx('45000','household','Rent / Maintenance');
  await tx('15000','household','Electricity');
  await tx('60000','household','School Fees');
  await tx('3000','personal','Others','Train tickets');
  await tx('4000','personal','Entertainment');
  await tx('5000','personal','Groceries');
  await tx('8000','personal','Food');
  await page.goto(base+'/dashboard');
  await wait('#available:has-text("130,000")');
  await wait('.bar:has-text("40%")');
  await capture('personal');
  await click('.bar'); await wait('.bar small:has-text("8,000")');
  // A delayed Personal response must not replace Household after switching.
  let release;
  const hold = new Promise(resolve => { release = resolve; });
  await page.route('**/api/spending?days=28&bucket=personal', async route => {
    await hold;
    await route.continue();
  });
  const slow = page.waitForRequest('**/api/spending?days=28&bucket=personal');
  await click('[data-days="28"]');
  await slow;
  await click('[data-pool=household]');
  await wait('#available:has-text("180,000")');
  await wait('#totalAmount:has-text("120,000")');
  await wait('[data-days="28"].active');
  const late = page.waitForResponse('**/api/spending?days=28&bucket=personal');
  release();
  await late;
  await capture('household');
  await wait('#totalAmount:has-text("120,000")');
  await click('[data-view=insights]');
  await wait('#breakdown:has-text("300,000")');
  await click('#fundingDetail summary');
  await wait('#fundingList .tx-row');
  await click('#account');
  await select('#source','personal');
  await fill('#move input','8000');
  await click('#move button:has-text("Move to Household")');
  await wait('#poolSummary:has-text("188,000")');
  await wait('#move button:has-text("Move to Personal")');
  await click('#poolActions details:last-child summary');
  await click('#poolLog button');
  await wait('#poolSummary:has-text("180,000")');
  assert.ok(dialogs.includes('Return Rs 8,000 to Personal?'));
  await click('#settingsClose');
  await click('[data-view=transactions]');
  await click('#addBtn'); await fill('#mAmount','12.50');
  await select('#mPool','personal');
  assert.equal(await page.locator('#manualCategory option:has-text("Fuel")').count(),0);
  await select('#mPool','household');
  await select('#manualCategory select','Others');
  await fill('#manualCategory input','Birthday gift'); await click('#sheetSave');
  await click('.tx-row:has-text("Birthday gift")');
  await fill('#editCategory input','Gift wrap'); await click('#saveEdit');
  await wait('.tx-row:has-text("Gift wrap")');
  const pending = await post('/api/add_transaction',{date:today,time:'10:05',direction:'credit',amount:'20000.01',bucket:'auto'});
  assert.equal(pending.bucket,null);
  await click('#inboxBtn'); await wait('.pending-hint:has-text("Choose pool")');
  await click('.pending-main');
  await wait('#choices.unassigned');
  await click('[data-bucket=personal]'); await click('#success a');
  await wait('#available:has-text("150,000.01")');
  await wait('#totalAmount:has-text("20,000")');
  const debit = await tx('5',null,null);
  await page.goto(base+'/categorize?id='+debit.id);
  await click('[data-bucket=household]'); await select('#catGrid select','Others');
  await fill('#catGrid input','Repairs'); await click('#saveCategory');
  await click('#success a');
  await page.setViewportSize({width:320,height:650});
  await click('[data-pool=household]');
  await wait('.tx-row:has-text("Repairs")');
  await capture('narrow');
  await page.emulateMedia({reducedMotion:'reduce'});
  await click('[data-pool=personal]');
  await wait('.tx-row:has-text("Credit")');
  assert.equal(await page.locator('#poolTabs').evaluate(el=>getComputedStyle(el,'::before').transitionDuration),'0s');
  await click('.tx-row:has-text("Credit")');
  await click('#switchPool');
  await wait('#available:has-text("130,000")');
  await click('.tx-row:has-text("Food")');
  await click('#switchPool');
  await select('#catGrid select','Fuel');
  await click('#saveCategory');
  await click('#success a');
  await wait('#available:has-text("138,000")');
  assert.deepEqual(errors,[]);
  console.log('PASS mobile dashboard, funding, moves, review, Others and history');
}
(async () => {
  const browser = await chromium.launch({channel:'chrome', headless:true});
  try { await test(browser); } finally { await browser.close(); }
})().catch(e=>{console.error(e); process.exitCode=1;});
