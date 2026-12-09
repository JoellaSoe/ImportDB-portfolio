const fs = require('fs'), vm = require('vm'), assert = require('assert');
const source = fs.readFileSync('current_app/templates/container_import_view.html', 'utf8');
const slice = (start, end) => source.slice(source.indexOf(start), source.indexOf(end));
let dialog, focused = 0, posted = 0;
const node = tag => ({ tag, listeners: {}, children: [], style: {},
  setAttribute() {}, addEventListener(name, fn) { this.listeners[name] = fn; },
  append(...children) { this.children.push(...children); },
  showModal() { dialog = this; }, close() {}, remove() {}
});
const current = { ASIN: 'TEST', palletletter: 'A(4) B(6)', cartons: 10 };
const fields = [
  { field: 'palletletter', orig: 'A(4) B(6)', value: 'A(4) B(6)' },
  { field: 'cartons', orig: '10', value: '8' }
].map(field => ({ ...field, getAttribute(name) { return name === 'data-field' ? this.field : this.orig; },
  focus() { focused++; }, select() {} }));
const tr = { querySelector(selector) { return fields.find(field => selector.includes(`"${field.field}"`)); },
  querySelectorAll() { return fields; } };
const context = { document: { createElement: node, body: { appendChild() {} } },
  rowHasDirtyInputs: () => true, table: { row: () => ({ data: () => current }) },
  uploadId: 1, csrfToken: 'test', fetchWithContainerStockWarning: () => { posted++; throw Error('Unexpected request'); }
};
vm.createContext(context);
vm.runInContext(
  slice('function parsePalletPieces(', 'function dozenPerPalletValue(') +
  slice('function palletCartonMismatch(', 'function getLiveRowValue(') +
  slice('function getLiveRowValue(', 'function buildPalletSummary(') +
  slice('async function saveSingleDirtyRow(', 'function reloadTableRows('), context);
const mismatch = (pallet, boxes) => context.palletCartonMismatch(pallet, boxes);
assert.equal(mismatch('A(4) B(6)', 10), null);
assert.equal(mismatch('a-4 b:6', 8).palletCartons, 10);
assert.equal(mismatch('A=4 B(6)', '8').cartons, 8);
assert.equal(mismatch('A(0)', 0), null);
assert.equal(mismatch('A(0)', 1).palletCartons, 0);
assert.equal(mismatch('A(4) A(6)', 10), null);
assert.equal(mismatch('A', 10), null);
assert.equal(mismatch('', 10), null);
assert.equal(mismatch('A(4) B', 10), null);
assert.equal(mismatch('A(4)', 'invalid'), null);
(async () => {
  const save = context.saveSingleDirtyRow(tr);
  assert(dialog.children[1].textContent.includes('Pallet: 10 dozen in totaal'));
  assert(dialog.children[1].textContent.includes('Dozen: 8'));
  dialog.children[2].listeners.click();
  assert.equal(await save, false);
  assert.equal(posted, 0);
  assert.equal(fields[1].value, '8');
  assert.equal(focused, 1);
  const proceed = context.confirmPalletCartonCounts(tr, current);
  dialog.children[3].listeners.click();
  assert.equal(await proceed, true);
  const escape = context.confirmPalletCartonCounts(tr, current);
  dialog.listeners.cancel({ preventDefault() {} });
  assert.equal(await escape, false);
  assert.equal(await context.confirmPalletCartonCounts(tr, { row_type: 'mix_child' }), true);
  console.log('PASS carton sums, supported formats, matching/bare pallets, zero, cancel prevents save, accept, Escape and mixed children');
})().catch(error => { console.error(error); process.exitCode = 1; });
