const fs = require('fs');
const { JSDOM } = require('jsdom');
// Run: npm i jsdom && node tests/billdesk.test.js   (from ~/workspace/billdesk-update)
const html = fs.readFileSync(__dirname + '/../docs/index.html', 'utf8');

let pass = 0, fail = 0; const failures = [];
function check(name, cond, extra = '') {
  if (cond) { pass++; console.log('PASS', name); }
  else { fail++; failures.push(name); console.log('FAIL', name, extra); }
}
const tick = () => new Promise(r => setTimeout(r, 20));
const todayIST = () => new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' });

class SharedStorage {
  constructor(seed = {}) { this.map = new Map(Object.entries(seed)); this.failKeys = new Set(); }
  getItem(k) { return this.map.has(k) ? this.map.get(k) : null; }
  setItem(k, v) { if (this.failKeys.has(k)) { const e = new Error('quota'); e.name = 'QuotaExceededError'; throw e; } this.map.set(k, String(v)); }
  removeItem(k) { this.map.delete(k); }
  json(k) { const v = this.getItem(k); return v ? JSON.parse(v) : null; }
}

function load(storage, opts = {}) {
  const alerts = [], confirms = [], prints = [];
  let capturedBlob = null;
  let confirmAnswer = opts.confirm !== false;
  const dom = new JSDOM(html, {
    url: 'https://example.test/billdesk/', runScripts: 'dangerously',
    beforeParse(window) {
      Object.defineProperty(window, 'localStorage', { value: storage });
      window.alert = m => alerts.push(String(m));
      window.confirm = m => { confirms.push(String(m)); return confirmAnswer; };
      window.print = () => prints.push(1);
      window.URL.createObjectURL = b => { capturedBlob = b; return 'blob:mock'; };
      window.URL.revokeObjectURL = () => {};
      window.HTMLElement.prototype.scrollIntoView = function () {};
    }
  });
  return { dom, w: dom.window, d: dom.window.document, alerts, confirms, prints,
           setConfirm: v => { confirmAnswer = v; }, blob: () => capturedBlob };
}
const item = (id, name, price, stock) => ({ id, name, category: 'Food', price, stock });
function setQty(ctx, id, qty) {
  const q = ctx.d.querySelector(`#bill-table .qty[data-id="${id}"]`);
  q.value = qty; q.dispatchEvent(new ctx.w.Event('input', { bubbles: true }));
}
async function createBill(ctx) { ctx.d.getElementById('create-bill').click(); await tick(); }

(async () => {
  // ---------- 1. GST math ----------
  {
    const s = new SharedStorage();
    const c = load(s);
    const t = c.w.BillDesk.computeTotals([{ price: 100, qty: 2 }, { price: 49.99, qty: 3 }], 10);
    check('GST: subtotal 349.97', t.subtotal === 349.97, JSON.stringify(t));
    check('GST: discount before tax (taxable 314.97)', t.taxable === 314.97);
    check('GST: cgst+sgst = 5% of taxable', Math.abs(t.cgst + t.sgst - 15.75) < 0.001 && t.cgst === 7.88 && t.sgst === 7.87, JSON.stringify(t));
    check('GST: grand = taxable + gst', t.grandTotal === 330.72);
    check('GST: clampDiscount 150->100, -50->0, NaN->0',
      c.w.BillDesk.clampDiscount(150) === 100 && c.w.BillDesk.clampDiscount(-50) === 0 && c.w.BillDesk.clampDiscount('x') === 0);
    const t2 = c.w.BillDesk.computeTotals([{ price: 100, qty: 1 }], 150);
    check('GST: 150% discount totals never negative', t2.grandTotal === 0 && t2.discountAmt === 100);
  }

  // ---------- 2. Old-format data loads + seq continues ----------
  {
    const today = todayIST();
    const s = new SharedStorage({
      billdesk_items: JSON.stringify([{ id: 1, name: 'Old Tea', price: 20 }]), // no category/stock
      billdesk_bills: JSON.stringify([{ billNo: today.replaceAll('-', '') + '-007', date: today,
        createdAt: today + ' 10:00:00', lines: [{ name: 'Old Tea', price: 20, qty: 1, amount: 20 }],
        discountPct: 0, subtotal: 20, discountAmt: 0, taxable: 20, cgst: 0.5, sgst: 0.5, grandTotal: 21 }]),
      billdesk_business: JSON.stringify({})
    });
    const c = load(s);
    check('Old data: item renders', c.d.querySelector('#items-table tbody').textContent.includes('Old Tea'));
    check('Old data: no data warning', c.d.getElementById('data-warning').classList.contains('hidden'));
    setQty(c, 1, 1); await createBill(c);
    const bills = s.json('billdesk_bills');
    check('Old data: new bill seq continues 007 -> 008', bills.length === 2 && bills[1].billNo.endsWith('-008'), JSON.stringify(bills.map(b => b.billNo)));
    check('Old data: untracked stock not deducted (null/undefined)', s.json('billdesk_items')[0].stock == null);
  }

  // ---------- 3. Multi-tab: no duplicate numbers, no lost bills/stock ----------
  {
    const s = new SharedStorage({ billdesk_items: JSON.stringify([item(1, 'Coffee', 100, 10)]) });
    const tabA = load(s), tabB = load(s); // both loaded before either bills
    setQty(tabA, 1, 2); await createBill(tabA);
    setQty(tabB, 1, 3); await createBill(tabB); // stale tab
    let bills = s.json('billdesk_bills');
    check('Multi-tab: both bills kept', bills.length === 2);
    check('Multi-tab: distinct sequential numbers', bills[0].billNo.endsWith('-001') && bills[1].billNo.endsWith('-002'),
      JSON.stringify(bills.map(b => b.billNo)));
    check('Multi-tab: stock deducted by both (10-2-3=5)', s.json('billdesk_items')[0].stock === 5,
      'stock=' + s.json('billdesk_items')[0].stock);
    // void latest in tab A, then bill again in stale tab B: number not reused
    tabA.w.BillDesk.voidBill(bills[1].billNo); await tick();
    setQty(tabB, 1, 1); await createBill(tabB);
    bills = s.json('billdesk_bills');
    check('Seq: voided number never reused (next -003)', bills.length === 3 && bills[2].billNo.endsWith('-003'),
      JSON.stringify(bills.map(b => b.billNo)));
    // simulate bill deletion from storage, then create: counter still prevents reuse
    s.setItem('billdesk_bills', JSON.stringify(bills.slice(0, 2)));
    setQty(tabA, 1, 1); await createBill(tabA);
    bills = s.json('billdesk_bills');
    check('Seq: deleted number never reused (next -004)', bills[bills.length - 1].billNo.endsWith('-004'),
      JSON.stringify(bills.map(b => b.billNo)));
  }

  // ---------- 4. Void: stock restore, totals exclusion, double-void ----------
  {
    const s = new SharedStorage({ billdesk_items: JSON.stringify([item(1, 'Pizza', 200, 5)]) });
    const c = load(s);
    c.d.getElementById('customer-name').value = 'Asha';
    c.d.getElementById('customer-phone').value = '9999999999';
    setQty(c, 1, 2); await createBill(c);
    check('Void setup: stock 5->3, bill saved', s.json('billdesk_items')[0].stock === 3 && s.json('billdesk_bills').length === 1);
    const billNo = s.json('billdesk_bills')[0].billNo;
    c.w.BillDesk.voidBill(billNo); await tick();
    check('Void: cancelled flag set', s.json('billdesk_bills')[0].cancelled === true);
    check('Void: stock restored 3->5', s.json('billdesk_items')[0].stock === 5);
    check('Void: receipt shows CANCELLED stamp', c.d.getElementById('hist-receipt').textContent.includes('CANCELLED'));
    // sales + customers + history
    c.d.querySelector('[data-view="sales"]').click(); await tick();
    check('Void: sales today/overall exclude voided', c.d.getElementById('sales-today').textContent === '₹0.00' &&
      c.d.getElementById('sales-overall').textContent === '₹0.00', c.d.getElementById('sales-today').textContent);
    c.d.querySelector('[data-view="customers"]').click(); await tick();
    const cust = c.d.getElementById('customers-list').textContent;
    check('Void: customer total excludes voided + labelled', cust.includes('₹0.00') && cust.includes('CANCELLED'), cust.slice(0, 200));
    c.d.querySelector('[data-view="history"]').click(); await tick();
    const hist = c.d.querySelector('#hist-table tbody').textContent;
    check('Void: history shows CANCELLED, total excludes', hist.includes('CANCELLED') &&
      c.d.getElementById('hist-total').textContent.includes('₹0.00'), c.d.getElementById('hist-total').textContent);
    check('Void: no Void button on cancelled bill', ![...c.d.querySelectorAll('#hist-table button')].some(b => b.textContent === 'Void'));
    // double void
    c.w.BillDesk.voidBill(billNo); await tick();
    check('Void: double-void does not double-restore stock', s.json('billdesk_items')[0].stock === 5);
    check('Void: double-void alerts already cancelled', c.alerts.some(a => a.includes('already cancelled')));
  }

  // ---------- 5. Export / import round-trip + reminder ----------
  {
    const s = new SharedStorage({
      billdesk_items: JSON.stringify([item(1, 'Burger', 150, 8)]),
      billdesk_business: JSON.stringify({ name: 'Cafe Test', address: 'Addr', phone: '123', gstin: 'GST1', logo: '' })
    });
    const c = load(s);
    check('Backup: reminder shown when never backed up', !c.d.getElementById('backup-reminder').classList.contains('hidden'));
    setQty(c, 1, 2); await createBill(c);
    c.d.getElementById('export-backup').click(); await tick();
    const blob = c.blob();
    check('Backup: export produced a file blob', !!blob);
    const text = await blob.text();
    const parsed = JSON.parse(text);
    check('Backup: export contains items/bills/business/seq',
      parsed.items.length === 1 && parsed.bills.length === 1 && parsed.business.name === 'Cafe Test' && !!parsed.billSeq);
    check('Backup: last-backup timestamp stored + reminder hidden',
      !!s.getItem('billdesk_last_backup') && c.d.getElementById('backup-reminder').classList.contains('hidden'));
    check('Backup: last backup label updated', c.d.getElementById('last-backup').textContent.startsWith('Last backup: ') &&
      !c.d.getElementById('last-backup').textContent.includes('never'));
    // import into a fresh browser
    const s2 = new SharedStorage();
    const c2 = load(s2);
    const ok = await c2.w.BillDesk.importBackupText(text); await tick();
    check('Import: round-trip restores items/bills/business',
      ok === true && s2.json('billdesk_items')[0].name === 'Burger' &&
      s2.json('billdesk_bills').length === 1 && s2.json('billdesk_business').name === 'Cafe Test');
    setQty(c2, 1, 1); await createBill(c2);
    check('Import: bill numbering continues, no reuse', s2.json('billdesk_bills')[1].billNo.endsWith('-002'),
      JSON.stringify(s2.json('billdesk_bills').map(b => b.billNo)));
    // re-importing the older backup must not move the counter backwards
    await c2.w.BillDesk.importBackupText(text); await tick();
    setQty(c2, 1, 1); await createBill(c2);
    check('Import: older backup does not reuse bill numbers (-003)',
      s2.json('billdesk_bills').at(-1).billNo.endsWith('-003'),
      JSON.stringify(s2.json('billdesk_bills').map(b => b.billNo)));
    // invalid imports rejected, data untouched
    const before = s2.getItem('billdesk_bills');
    const bad1 = await c2.w.BillDesk.importBackupText('{not json'); await tick();
    const bad2 = await c2.w.BillDesk.importBackupText(JSON.stringify({ items: [{ name: 'X', price: -5 }], bills: [] })); await tick();
    const bad3 = await c2.w.BillDesk.importBackupText(JSON.stringify({ hello: 1 })); await tick();
    check('Import: invalid JSON / damaged item / wrong shape all rejected, data untouched',
      bad1 === false && bad2 === false && bad3 === false && s2.getItem('billdesk_bills') === before);
    // stale reminder
    const s3 = new SharedStorage({
      billdesk_items: JSON.stringify([item(1, 'Tea', 10, null)]),
      billdesk_last_backup: new Date(Date.now() - 30 * 864e5).toISOString()
    });
    const c3 = load(s3);
    check('Backup: reminder shown when last backup >7 days old',
      !c3.d.getElementById('backup-reminder').classList.contains('hidden'));
    // confirm declined -> no overwrite
    const s4 = new SharedStorage({ billdesk_items: JSON.stringify([item(9, 'Keep', 10, null)]) });
    const c4 = load(s4, { confirm: false });
    const declined = await c4.w.BillDesk.importBackupText(text); await tick();
    check('Import: declining confirm keeps current data',
      declined === false && s4.json('billdesk_items')[0].name === 'Keep');
  }

  // ---------- 6. Discount validation ----------
  {
    const s = new SharedStorage({ billdesk_items: JSON.stringify([item(1, 'Tea', 100, null)]) });
    const c = load(s);
    for (const bad of ['150', '-50']) {
      setQty(c, 1, 1);
      const dEl = c.d.getElementById('discount');
      dEl.value = bad; dEl.dispatchEvent(new c.w.Event('input', { bubbles: true }));
      check(`Discount ${bad}%: preview never negative/inflated beyond clamp`,
        !c.d.getElementById('t-grand').textContent.includes('-'), c.d.getElementById('t-grand').textContent);
      await createBill(c);
      check(`Discount ${bad}%: bill rejected, nothing saved`,
        !s.getItem('billdesk_bills') && c.alerts.some(a => a.includes('between 0% and 100%')));
      c.alerts.length = 0;
    }
    setQty(c, 1, 1);
    c.d.getElementById('discount').value = '10';
    await createBill(c);
    const b = s.json('billdesk_bills')[0];
    check('Discount 10% valid: grand 94.50', b.grandTotal === 94.5 && b.discountPct === 10, JSON.stringify(b));
  }

  // ---------- 7. Price validation ----------
  {
    const s = new SharedStorage();
    const c = load(s);
    const submit = () => c.d.getElementById('item-form').dispatchEvent(new c.w.Event('submit', { bubbles: true, cancelable: true }));
    for (const bad of ['-50', '0', '1e999', '']) {
      c.d.getElementById('item-name').value = 'Bad';
      c.d.getElementById('item-price').value = bad;
      submit(); await tick();
      check(`Price "${bad}": rejected`, !s.getItem('billdesk_items') && c.alerts.some(a => a.includes('more than ₹0')),
        JSON.stringify(c.alerts));
      c.alerts.length = 0;
    }
    c.d.getElementById('item-name').value = 'Good';
    c.d.getElementById('item-price').value = '49.50';
    c.d.getElementById('item-stock').value = '-3';
    submit(); await tick();
    check('Stock -3: rejected', !s.getItem('billdesk_items'));
    c.d.getElementById('item-stock').value = '4';
    submit(); await tick();
    check('Valid item saves', s.json('billdesk_items').length === 1 && s.json('billdesk_items')[0].stock === 4);
  }

  // ---------- 8. Oversell: warn + confirm override (plus button) ----------
  {
    const s = new SharedStorage({ billdesk_items: JSON.stringify([item(1, 'Coke', 40, 3)]) });
    const c = load(s);
    const plus = () => c.d.querySelector('#bill-table .step-btn.plus').click();
    const qty = () => c.d.querySelector('#bill-table .qty').value;
    c.setConfirm(false);
    plus(); plus(); plus(); await tick();
    check('Oversell plus: qty up to stock (3) with no warning', qty() === '3' && c.confirms.length === 0);
    plus(); await tick(); // 4th press would exceed stock 3 -> warn, declined
    check('Oversell plus: warn at stock+1 mentions only 3 in stock / inventory nahi hai / proceed',
      c.confirms.length === 1 && c.confirms[0].includes('Only 3 in stock') &&
      c.confirms[0].includes('inventory nahi hai') && c.confirms[0].includes('proceed'),
      JSON.stringify(c.confirms));
    check('Oversell plus: cancel keeps qty at stock level (3)', qty() === '3');
    c.setConfirm(true);
    plus(); await tick();
    check('Oversell plus: confirm allows qty 4 beyond stock 3', qty() === '4');
    plus(); await tick();
    check('Oversell plus: qty 5 reached, not re-asked in same bill (ask once per item)',
      qty() === '5' && c.confirms.length === 2, 'confirms=' + c.confirms.length);
    await createBill(c);
    const bills = s.json('billdesk_bills');
    check('Oversell bill: created with qty 5, stock clamps to 0 (never negative)',
      bills.length === 1 && bills[0].lines[0].qty === 5 && s.json('billdesk_items')[0].stock === 0,
      JSON.stringify(bills[0]?.lines));
    check('Oversell bill: line records actual stock deducted (3 of 5)',
      bills[0].lines[0].stockDeducted === 3);
    check('Oversell bill: no extra confirm at creation (already confirmed)',
      c.confirms.length === 2, 'confirms=' + c.confirms.length);
    // Void restores only what was actually deducted: 0 + 3 = 3, not 5.
    c.w.BillDesk.voidBill(bills[0].billNo); await tick();
    check('Oversell void: restores actual deducted (stock back to 3, not 5)',
      s.json('billdesk_items')[0].stock === 3, 'stock=' + s.json('billdesk_items')[0].stock);
    // qty == stock never warns
    const s2 = new SharedStorage({ billdesk_items: JSON.stringify([item(1, 'Cake', 300, 2)]) });
    const c2 = load(s2);
    setQty(c2, 1, 2); await createBill(c2);
    check('Oversell: qty == stock allowed without warning, stock -> 0',
      c2.confirms.length === 0 && s2.json('billdesk_bills').length === 1 &&
      s2.json('billdesk_items')[0].stock === 0);
  }

  // ---------- 8b. Oversell: manual qty entry + untracked + create-path ----------
  {
    const s = new SharedStorage({ billdesk_items: JSON.stringify([
      item(1, 'Cake', 300, 2), item(2, 'Service Charge', 50, null)]) });
    const c = load(s);
    c.setConfirm(false);
    setQty(c, 1, 5); await tick();
    check('Oversell manual: typing 5 with stock 2 warns, cancel clamps qty to 2',
      c.confirms.length === 1 && c.confirms[0].includes('Only 2 in stock') &&
      c.d.querySelector('#bill-table .qty[data-id="1"]').value === '2',
      JSON.stringify(c.confirms));
    c.setConfirm(true);
    setQty(c, 1, 5); await tick();
    check('Oversell manual: confirm allows qty 5', c.d.querySelector('#bill-table .qty[data-id="1"]').value === '5');
    setQty(c, 2, 99); await tick();
    check('Oversell untracked: qty 99 on untracked item never warns', c.confirms.length === 2,
      'confirms=' + c.confirms.length);
    await createBill(c);
    check('Oversell manual bill: stock 2 -> 0, untracked untouched',
      s.json('billdesk_items')[0].stock === 0 && s.json('billdesk_items')[1].stock === null &&
      s.json('billdesk_bills')[0].lines.find(l => l.id === 2).stockDeducted === 0);
    // Create-path guard: qty set without an input event (e.g. stock dropped
    // in another tab after entry) is asked at bill creation, not hard-blocked.
    const s2 = new SharedStorage({ billdesk_items: JSON.stringify([item(1, 'Coke', 40, 3)]) });
    const c2 = load(s2);
    const q = c2.d.querySelector('#bill-table .qty');
    q.value = 5; // bypasses the input handler on purpose
    c2.setConfirm(false);
    await createBill(c2);
    check('Oversell create-path: declined -> no bill, qty clamped to stock 3',
      !s2.getItem('billdesk_bills') && q.value === '3' &&
      c2.confirms.some(m => m.includes('Only 3 in stock') && m.includes('proceed')),
      JSON.stringify(c2.confirms));
    q.value = 5;
    c2.setConfirm(true);
    await createBill(c2);
    check('Oversell create-path: confirmed -> bill qty 5, stock 0',
      s2.json('billdesk_bills')[0].lines[0].qty === 5 && s2.json('billdesk_items')[0].stock === 0);
    // Stock 0: plus warns, cancel stays 0, confirm allows 1.
    const s3 = new SharedStorage({ billdesk_items: JSON.stringify([item(1, 'Coke', 40, 0)]) });
    const c3 = load(s3);
    c3.setConfirm(false);
    c3.d.querySelector('#bill-table .step-btn.plus').click(); await tick();
    check('Oversell stock 0: plus warns "Only 0 in stock", cancel keeps qty 0',
      c3.confirms[0]?.includes('Only 0 in stock') && c3.d.querySelector('#bill-table .qty').value === '0');
    c3.setConfirm(true);
    c3.d.querySelector('#bill-table .step-btn.plus').click(); await tick();
    check('Oversell stock 0: confirm allows qty 1', c3.d.querySelector('#bill-table .qty').value === '1');
  }

  // ---------- 9. Corrupt / partial data startup ----------
  {
    const s = new SharedStorage({
      billdesk_items: JSON.stringify([item(1, 'Tea', 10, 3)]),
      billdesk_bills: '{broken json!!!'
    });
    const c = load(s);
    check('Corrupt bills: warning banner shown', !c.d.getElementById('data-warning').classList.contains('hidden') &&
      c.d.getElementById('data-warning').textContent.includes('NOT deleted'));
    check('Corrupt bills: raw preserved under backup key',
      (s.json('billdesk_corrupt_backup') || {}).billdesk_bills?.raw === '{broken json!!!');
    check('Corrupt bills: original key not wiped on startup', s.getItem('billdesk_bills') === '{broken json!!!');
    check('Corrupt bills: items still load/render', c.d.querySelector('#items-table tbody').textContent.includes('Tea'));

    const today = todayIST();
    const good = { billNo: 'X-001', date: today, createdAt: today + ' 09:00:00',
      lines: [{ name: 'Tea', price: 10, qty: 1, amount: 10 }], subtotal: 10, cgst: .25, sgst: .25, grandTotal: 10.5 };
    const s2 = new SharedStorage({ billdesk_bills: JSON.stringify([good, { nope: true }, 'junk']) });
    const c2 = load(s2);
    check('Partial bills: valid record kept, warning shown',
      c2.w.BillDesk.getState().bills.length === 1 &&
      !c2.d.getElementById('data-warning').classList.contains('hidden'));
    check('Partial bills: raw preserved', !!s2.json('billdesk_corrupt_backup')?.billdesk_bills?.raw);

    const s3 = new SharedStorage({ billdesk_items: JSON.stringify({ not: 'array' }) });
    const c3 = load(s3);
    check('Wrong-shape items: fallback + preserved + warning',
      c3.w.BillDesk.getState().items.length === 0 &&
      !!s3.json('billdesk_corrupt_backup')?.billdesk_items &&
      !c3.d.getElementById('data-warning').classList.contains('hidden'));
  }

  // ---------- 10. Save failure (storage full) ----------
  {
    const s = new SharedStorage({ billdesk_items: JSON.stringify([item(1, 'Tea', 100, 5)]) });
    const c = load(s);
    s.failKeys.add('billdesk_bills');
    setQty(c, 1, 2); await createBill(c);
    check('Save failure: alert shown', c.alerts.some(a => a.includes('storage may be full')), JSON.stringify(c.alerts));
    check('Save failure: no receipt shown', c.d.getElementById('receipt-wrap').classList.contains('hidden'));
    check('Save failure: stock rolled back, no bill stored',
      s.json('billdesk_items')[0].stock === 5 && !s.getItem('billdesk_bills'));
    s.failKeys.clear();
    await createBill(c); // qty still in the form
    const bills = s.json('billdesk_bills');
    check('Save failure: retry succeeds, burned number not reused (-002)',
      bills.length === 1 && bills[0].billNo.endsWith('-002'), JSON.stringify(bills.map(b => b.billNo)));
  }

  // ---------- 11. Print CSS (static check of the stylesheet) ----------
  check('Print CSS: @page 80mm', /@page\s*\{\s*size:\s*80mm/.test(html));
  check('Print CSS: only receipt visible', html.includes('body * { visibility: hidden; }') &&
    html.includes('.receipt, .receipt * { visibility: visible; }'));

  // ---------- 12. Existing features still work ----------
  {
    const s = new SharedStorage({
      billdesk_items: JSON.stringify([item(1, 'Dosa', 120, 10)]),
      billdesk_business: JSON.stringify({ name: 'Cafe WB', address: 'Durgapur', phone: '555', gstin: '19ABCDE1234F1Z5',
        logo: 'data:image/png;base64,iVBORw0KGgo=' })
    });
    const c = load(s);
    const plus = c.d.querySelector('#bill-table .step-btn.plus');
    plus.click(); plus.click(); await tick();
    check('Stepper: plus twice -> qty 2, total updates',
      c.d.querySelector('#bill-table .qty').value === '2' && c.d.getElementById('t-grand').textContent === '₹252.00',
      c.d.getElementById('t-grand').textContent);
    c.d.querySelector('#bill-table .step-btn.minus').click(); await tick();
    check('Stepper: minus -> qty 1', c.d.querySelector('#bill-table .qty').value === '1');
    await createBill(c);
    const receipt = c.d.getElementById('receipt-wrap').textContent;
    check('Receipt: business name/address/phone/GSTIN on invoice',
      receipt.includes('Cafe WB') && receipt.includes('Durgapur') && receipt.includes('555') && receipt.includes('19ABCDE1234F1Z5'));
    check('Receipt: logo img present', !!c.d.querySelector('#receipt-wrap img.logo'));
    check('Receipt: CGST/SGST lines', receipt.includes('CGST (2.5%)') && receipt.includes('SGST (2.5%)'));
    c.d.querySelector('[data-view="sales"]').click(); await tick();
    check('Sales: today = overall = ₹126.00, 7-day table has 7 rows',
      c.d.getElementById('sales-today').textContent === '₹126.00' &&
      c.d.querySelectorAll('#sales-table tbody tr').length === 7);
    // XSS still escaped
    const s2 = new SharedStorage({ billdesk_items: JSON.stringify([item(1, '<img src=x onerror=alert(1)>', 10, null)]) });
    const c2 = load(s2);
    check('XSS: item name escaped in render', !c2.d.querySelector('#items-table img') &&
      c2.d.querySelector('#items-table tbody').textContent.includes('<img'));
  }

  // ---------- 13. Reprint from Bill History + Customers ----------
  {
    const s = new SharedStorage({
      billdesk_items: JSON.stringify([item(1, 'Dosa', 120, 10)]),
      billdesk_business: JSON.stringify({ name: 'Cafe Test', address: 'MG Road', phone: '555', gstin: 'GST1', logo: '' })
    });
    const c = load(s);
    c.d.getElementById('customer-name').value = 'Asha';
    c.d.getElementById('customer-phone').value = '9999999999';
    setQty(c, 1, 2); await createBill(c); // 240 + 5% GST = 252.00, stock 10 -> 8
    const bill = s.json('billdesk_bills')[0];
    check('Reprint setup: bill created, total ₹252.00', bill.grandTotal === 252 && s.json('billdesk_items')[0].stock === 8);
    // Business renamed after the bill: reprint must still show the original.
    const biz = s.json('billdesk_business'); biz.name = 'Renamed Cafe';
    s.setItem('billdesk_business', JSON.stringify(biz));
    const billsBefore = s.getItem('billdesk_bills'), itemsBefore = s.getItem('billdesk_items');
    // --- History Print button ---
    c.d.querySelector('[data-view="history"]').click(); await tick();
    const printBtn = [...c.d.querySelectorAll('#hist-table button')].find(b => b.textContent === 'Print');
    check('Reprint: Print button on bill in Bill History', !!printBtn);
    printBtn.click(); await tick();
    const receipt = c.d.getElementById('hist-receipt');
    check('Reprint history: print dialog invoked once', c.prints.length === 1);
    check('Reprint history: same bill number, total, business name, customer, GST breakup',
      receipt.textContent.includes(bill.billNo) && receipt.textContent.includes('₹252.00') &&
      receipt.textContent.includes('Cafe Test') && !receipt.textContent.includes('Renamed Cafe') &&
      receipt.textContent.includes('Asha') && receipt.textContent.includes('CGST (2.5%)') &&
      receipt.textContent.includes('SGST (2.5%)'), receipt.textContent.slice(0, 300));
    check('Reprint history: no new bill, stock and stored data untouched',
      s.getItem('billdesk_bills') === billsBefore && s.getItem('billdesk_items') === itemsBefore &&
      s.json('billdesk_bills').length === 1 && s.json('billdesk_items')[0].stock === 8);
    c.d.querySelector('[data-view="sales"]').click(); await tick();
    check('Reprint: sales totals unchanged (₹252.00)', c.d.getElementById('sales-overall').textContent === '₹252.00',
      c.d.getElementById('sales-overall').textContent);
    // --- Customers Print button ---
    c.d.querySelector('[data-view="customers"]').click(); await tick();
    c.d.querySelector('.customer-head').click(); await tick(); // expand purchase history
    const custPrint = [...c.d.querySelectorAll('#customers-list button')].find(b => b.textContent === 'Print');
    check('Reprint: Print button in customer purchase history', !!custPrint);
    custPrint.click(); await tick();
    const custReceipt = c.d.getElementById('customers-receipt');
    check('Reprint customers: same bill number/total/business, print invoked',
      c.prints.length === 2 && custReceipt.textContent.includes(bill.billNo) &&
      custReceipt.textContent.includes('₹252.00') && custReceipt.textContent.includes('Cafe Test'));
    check('Reprint customers: bills/stock still untouched',
      s.getItem('billdesk_bills') === billsBefore && s.json('billdesk_items')[0].stock === 8);
    // --- Cancelled bill reprint shows CANCELLED ---
    c.w.BillDesk.voidBill(bill.billNo); await tick();
    const billsAfterVoid = s.getItem('billdesk_bills'), stockAfterVoid = s.json('billdesk_items')[0].stock;
    c.d.querySelector('[data-view="history"]').click(); await tick();
    const printBtn2 = [...c.d.querySelectorAll('#hist-table button')].find(b => b.textContent === 'Print');
    check('Reprint: Print button also on cancelled bill', !!printBtn2);
    printBtn2.click(); await tick();
    const cancelledReceipt = c.d.getElementById('hist-receipt');
    check('Reprint cancelled: receipt shows CANCELLED stamp + same bill number',
      cancelledReceipt.textContent.includes('CANCELLED') &&
      cancelledReceipt.textContent.includes(bill.billNo) && c.prints.length === 3);
    check('Reprint cancelled: no new bill, stock unchanged by reprint',
      s.getItem('billdesk_bills') === billsAfterVoid &&
      s.json('billdesk_items')[0].stock === stockAfterVoid && s.json('billdesk_bills').length === 1);
  }

  console.log(`\nTOTAL: ${pass} passed, ${fail} failed`);
  if (failures.length) console.log('FAILURES:', failures.join(' | '));
  process.exit(fail ? 1 : 0);
})().catch(e => { console.error('TEST CRASH', e); process.exit(2); });
