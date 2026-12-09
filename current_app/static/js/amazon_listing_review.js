const marketplaces = document.querySelector('#listing-review-marketplaces');
if (marketplaces) {
  const checkboxes = [...marketplaces.querySelectorAll('input[name="market"]')];
  const summary = marketplaces.querySelector('#listing-review-marketplace-summary');
  const clear = marketplaces.querySelector('[data-clear-marketplaces]');
  const updateSummary = () => {
    const selected = checkboxes.filter((checkbox) => checkbox.checked);
    summary.textContent = selected.length === 1 ? selected[0].labels[0].textContent.trim()
      : selected.length ? `${selected.length} selected` : 'All marketplaces';
    clear.disabled = selected.length === 0;
  };
  marketplaces.addEventListener('change', updateSummary);
  clear.addEventListener('click', () => {
    checkboxes.forEach((checkbox) => { checkbox.checked = false; });
    updateSummary();
    checkboxes[0].focus();
  });
  updateSummary();
}

const review = document.querySelector('[data-review-status]');
if (review) {
  const progress = document.querySelector('#listing-review-progress');
  const poll = async () => {
    try {
      const response = await fetch(review.dataset.reviewStatus, {cache: 'no-store'});
      if (!response.ok || response.redirected) throw new Error('Status unavailable');
      const state = await response.json();
      if (!['queued', 'running'].includes(state.status)) {
        window.location.reload();
        return;
      }
      progress.textContent = state.message;
    } catch {
      progress.textContent = 'Could not read progress. The scan can continue in the background.';
    }
    window.setTimeout(poll, 7000);
  };
  window.setTimeout(poll, 5000);
}
