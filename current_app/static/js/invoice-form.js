document.addEventListener('DOMContentLoaded', () => {
  const form = document.getElementById('invoice-form');
  const lines = document.getElementById('lines');
  const totals = new Map();
  let previewURL;
  let nextLineId = 0;
  const formatDate = value => {
    if (!value) return '—';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat('en-GB', {timeZone: 'UTC'}).format(date);
  };
  function updateTotals() {
    const entered = new Map();
    lines.querySelectorAll('.invoice-line').forEach(line => {
      const id = line.querySelector('.line-product').value;
      const qty = Math.max(Number(line.querySelector('.qty-inv').value) || 0, 0);
      entered.set(id, (entered.get(id) || 0) + qty);
    });
    lines.querySelectorAll('.invoice-line').forEach(line => {
      const id = line.querySelector('.line-product').value;
      line.querySelector('.line-total').textContent = totals.has(id) ? totals.get(id) + entered.get(id) : '—';
    });
  }
  function fillTable(body, rows, fields, emptyMessage) {
    body.replaceChildren();
    if (!rows.length) {
      const tr = body.insertRow(); const td = tr.insertCell();
      td.colSpan = fields.length; td.textContent = emptyMessage; return;
    }
    rows.forEach(row => {
      const tr = body.insertRow();
      fields.forEach(field => {
        const value = typeof field === 'function' ? field(row) : row[field];
        tr.insertCell().textContent = value ?? '—';
      });
    });
  }
  async function loadContext(line) {
    if (line.contextRequest) line.contextRequest.abort();
    const id = line.querySelector('.line-product').value;
    const panel = line.querySelector('.invoice-form-context');
    const status = line.querySelector('.context-status');
    const content = line.querySelector('.context-data');
    content.hidden = true; panel.hidden = !id;
    updateTotals(); if (!id) return;
    const controller = new AbortController(); line.contextRequest = controller;
    status.textContent = 'Loading receipts and purchases…';
    const params = new URLSearchParams({product_id: id});
    if (form.dataset.invoiceId) params.set('invoice_id', form.dataset.invoiceId);
    try {
      const response = await fetch(form.dataset.contextUrl + '?' + params, {signal: controller.signal});
      if (!response.ok) throw new Error('Load failed');
      const data = await response.json(); if (!data.ok) throw new Error('Load failed');
      if (!line.isConnected || controller.signal.aborted) return;
      totals.set(id, Number(data.total_invoiced_other)); updateTotals();
      fillTable(line.querySelector('.received-table tbody'), data.received_rows,
        [row => '#' + row.shipment_id, row => formatDate(row.shipment_date), row => formatDate(row.received_date), 'quantity_received', 'packing_slip_number', 'purchase_order_number'], 'No receipts recorded for this product.');
      fillTable(line.querySelector('.purchase-table tbody'), data.purchase_lines,
        ['purchase_order_number', row => formatDate(row.date_of_purchase), 'supplier_name', 'quantity_ordered', 'price_per_unit', 'currency', 'location'], 'No purchases recorded for this product.');
      line.querySelector('.total-received').textContent = data.received_rows.reduce((sum, row) => sum + Number(row.quantity_received), 0);
      status.textContent = ''; content.hidden = false;
    } catch (error) {
      if (error.name !== 'AbortError') {
        status.replaceChildren(document.createTextNode('Could not load receipts. '));
        const retry = document.createElement('button'); retry.type = 'button';
        retry.className = 'btn btn-sm btn-outline-secondary'; retry.textContent = 'Retry';
        retry.addEventListener('click', () => loadContext(line)); status.append(retry);
      }
    }
  }
  function addLine(data) {
    const line = document.getElementById('invoice-line-template').content.firstElementChild.cloneNode(true);
    lines.append(line);
    line.querySelectorAll('label').forEach(label => { label.style.width = '100%'; });
    const select = line.querySelector('select');
    const quantity = line.querySelector('.qty-inv');
    // Unique labels remain unambiguous with several product lines.
    select.id = 'line-product-' + nextLineId;
    quantity.id = 'line-quantity-' + nextLineId++;
    $(select).select2({width: '100%', placeholder: 'Search product…', minimumInputLength: 1,
      ajax: {url: form.dataset.searchUrl, dataType: 'json', delay: 200,
        data: params => ({q: params.term || ''}), processResults: data => data}});
    $(select).on('change', () => loadContext(line));
    quantity.addEventListener('input', updateTotals);
    line.querySelector('.remove-line').addEventListener('click', () => {
      if (line.contextRequest) line.contextRequest.abort();
      $(select).select2('destroy'); line.remove(); updateTotals();
    });
    if (data) {
      quantity.value = data.quantity_invoiced;
      select.append(new Option(data.ProductTitle || data.ASIN || 'Product ' + data.idProductInfo, data.idProductInfo, true, true));
      $(select).trigger('change');
    }
    return line;
  }
  document.getElementById('add-line').addEventListener('click', () => addLine());
  const existing = JSON.parse(document.getElementById('invoice-existing-lines').textContent);
  existing.forEach(addLine); if (!existing.length) addLine();
  document.getElementById('pdf-input').addEventListener('change', event => {
    if (previewURL) URL.revokeObjectURL(previewURL);
    const file = event.target.files[0];
    const panel = document.getElementById('pdf-preview-box');
    panel.hidden = !file;
    const frame = document.getElementById('pdf-preview-frame');
    frame.removeAttribute('src');
    if (file) { previewURL = URL.createObjectURL(file); frame.src = previewURL; }
  });
  form.addEventListener('submit', event => {
    if (!lines.querySelector('.invoice-line')) { event.preventDefault(); alert('Add at least one product.'); }
  });
});
