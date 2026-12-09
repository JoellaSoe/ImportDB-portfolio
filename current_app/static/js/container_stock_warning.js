const containerTableDutch = {
  emptyTable: 'Geen gegevens beschikbaar',
  info: '_START_ tot _END_ van _TOTAL_ regels',
  infoEmpty: '0 regels',
  infoFiltered: '(gefilterd uit _MAX_ regels)',
  lengthMenu: '_MENU_ regels tonen',
  loadingRecords: 'Laden...',
  processing: 'Bezig...',
  search: 'Zoeken:',
  zeroRecords: 'Geen overeenkomende regels gevonden',
  paginate: { first: 'Eerste', last: 'Laatste', next: 'Volgende', previous: 'Vorige' },
  aria: { orderable: 'Sorteren op deze kolom', orderableReverse: 'Sortering omkeren', orderableRemove: 'Sortering verwijderen' },
  buttons: {
    copy: 'Kopiëren', copyTitle: 'Naar klembord gekopieerd',
    copySuccess: { 1: '1 regel gekopieerd', _: '%d regels gekopieerd' },
    copyKeys: 'Druk op Ctrl+C of ⌘+C om de gegevens te kopiëren. Klik op deze melding of druk op Escape om te sluiten.',
    colvis: 'Kolommen tonen', print: 'Printen',
    pageLength: { '-1': 'Alle regels tonen', _: '%d regels tonen' }
  }
};

/* Reuse the original request only after the user explicitly accepts a shortage. */
async function fetchWithContainerStockWarning(url, options = {}) {
  const { stockWarningTarget, ...fetchOptions } = options;
  const origin = stockWarningTarget || document.activeElement;
  document.getElementById('containerStockChangeNotice')?.remove();
  const response = await fetch(url, fetchOptions);
  if (response.status !== 409 || options.method?.toUpperCase() !== 'POST') return response;
  const data = await response.clone().json().catch(() => null);
  if (data?.code !== 'IMPORTTOYS_SHORTAGE') return response;
  const confirmed = await new Promise(resolve => {
    const dialog = document.createElement('dialog');
    dialog.style.cssText = 'max-width:560px;width:90%;border:0;border-radius:8px;padding:24px;box-shadow:0 8px 32px #0005';
    const heading = document.createElement('h4');
    heading.textContent = 'Onvoldoende Importtoys-voorraad';
    const details = document.createElement('p');
    details.style.whiteSpace = 'pre-line';
    details.textContent = (data.items || []).map(item => {
      const names = (item.products || []).map(product => product.asin || product.title || 'Product').join(', ');
      return `${names}\nBenodigd: ${item.needed_units} stuks · Beschikbaar: ${item.available_units} stuks`;
    }).join('\n\n') + '\n\nPas het aantal aan, of negeer de waarschuwing en behoud het opgegeven aantal voor de container. Als je de waarschuwing negeert, wordt de resterende Importtoys-voorraad op 0 gezet.';
    const change = document.createElement('button');
    change.className = 'btn btn-secondary me-2';
    change.textContent = 'Aantal aanpassen';
    const ignore = document.createElement('button');
    ignore.className = 'btn btn-warning';
    ignore.textContent = 'Waarschuwing negeren';
    function finish(value) { dialog.close(); dialog.remove(); resolve(value); }
    change.addEventListener('click', () => finish(false));
    ignore.addEventListener('click', () => finish(true));
    dialog.addEventListener('cancel', event => { event.preventDefault(); finish(false); });
    dialog.append(heading, details, change, ignore);
    document.body.appendChild(dialog);
    dialog.showModal();
  });
  if (!confirmed) {
    response.stockWarningCancelled = true;
    const row = origin?.closest('tr, .staged-grid') || origin;
    const quantity = row?.querySelector?.('[data-field="items"], [data-field="cartons"]');
    const notice = document.createElement('div');
    notice.id = 'containerStockChangeNotice';
    notice.className = 'alert alert-info mt-2';
    notice.setAttribute('role', 'status');
    notice.textContent = options.body instanceof FormData
      ? 'Er is niets geïmporteerd. Pas de aantallen in je Excel-bestand aan en upload het opnieuw.'
      : 'Deze wijziging is niet opgeslagen. Pas het aantal aan en sla opnieuw op.';
    if (quantity) {
      quantity.insertAdjacentElement('afterend', notice);
      quantity.focus();
      quantity.select?.();
    } else {
      (document.querySelector('main') || document.body).prepend(notice);
      notice.scrollIntoView({ block: 'nearest' });
    }
    return response;
  }
  let body;
  if (options.body instanceof FormData) {
    body = new FormData();
    options.body.forEach((value, key) => body.append(key, value));
    body.set('confirm_importtoys_shortage', 'true');
  } else {
    const payload = JSON.parse(options.body || '{}');
    payload.confirm_importtoys_shortage = true;
    body = JSON.stringify(payload);
  }
  return fetch(url, { ...fetchOptions, body });
}
