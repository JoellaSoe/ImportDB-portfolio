const {test}=require('node:test');
const assert=require('node:assert/strict');
const {planningDraftSelection}=require('../current_app/static/js/fba-planning.js');

test('a planning selection keeps full cartons and mixed boxes from several destinations together',()=>{
  const root={querySelectorAll:selector=>selector.includes('planning-row') ?
    [{dataset:{planningRow:'DE:sku'}},{dataset:{planningRow:'UK:sku'}}] :
    [{dataset:{planningBox:'german-box'}},{dataset:{planningBox:'uk-box'}}],
    querySelector:selector=>({value:selector==='#pan-destination'?'A1PA6795UKMFR9':'{"UK:ASIN":"test-sku"}'})};
  const selection=planningDraftSelection(root);
  assert.deepEqual(selection.ids,['DE:sku','UK:sku']);
  assert.deepEqual(selection.boxIds,['german-box','uk-box']);
  assert.deepEqual(selection.skuPreferences,{'UK:ASIN':'test-sku'});
  assert.equal(selection.panDestination,'A1PA6795UKMFR9');
  assert.equal(selection.destination,undefined);
});
