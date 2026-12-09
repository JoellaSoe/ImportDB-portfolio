(() => {
  const config = JSON.parse(document.getElementById('sales-euro-config').textContent);
  const value = document.getElementById('sales-euro-total');
  const note = document.getElementById('sales-euro-note');
  fetch(config.url, {
    method: 'POST', credentials: 'same-origin',
    headers: {'Content-Type': 'application/json', 'X-CSRFToken': config.csrf},
    body: JSON.stringify(config.amounts)
  }).then(async response => {
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Exchange rates are temporarily unavailable.');
    value.textContent = new Intl.NumberFormat('nl-NL', {style: 'currency', currency: 'EUR'}).format(Number(result.total));
    note.textContent = result.date
      ? 'ECB rates: ' + result.date + '. Latest rates, not historical rates.' + (result.cached_fallback ? ' Using saved rates; refresh unavailable.' : '')
      : 'All matching revenue is already in euros.';
  }).catch(error => {
    value.textContent = '—';
    note.textContent = error.message || 'Euro total unavailable. Original currency totals remain available.';
  });
})();
