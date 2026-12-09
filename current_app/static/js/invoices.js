document.addEventListener('DOMContentLoaded', () => {
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  document.querySelectorAll('.invoice-preview-toggle').forEach(button => {
    button.addEventListener('click', () => {
      const panel = document.getElementById(button.getAttribute('aria-controls'));
      panel.hidden = !panel.hidden;
      button.setAttribute('aria-expanded', String(!panel.hidden));
      button.textContent = panel.hidden ? 'View PDF' : 'Hide PDF';
      const frame = panel.querySelector('iframe');
      if (!panel.hidden && !frame.hasAttribute('src')) frame.src = frame.dataset.src;
    });
  });
  document.querySelectorAll('.save-invoice-comment').forEach(button => {
    const container = button.closest('.invoice-comment');
    const textarea = container.querySelector('textarea');
    const status = container.querySelector('[role="status"]');
    textarea.addEventListener('input', () => { status.textContent = 'Unsaved'; });
    button.addEventListener('click', async () => {
      button.disabled = true;
      const value = textarea.value;
      status.textContent = 'Savingâ€¦';
      try {
        const data = new FormData(); data.append('comment', value);
        const response = await fetch(button.dataset.url, {method: 'POST', headers: {'X-CSRFToken': csrf}, body: data});
        if (!response.ok || !(await response.json()).ok) throw new Error('Save failed');
        status.textContent = textarea.value === value ? 'Saved' : 'Unsaved';
      } catch (error) { status.textContent = 'Save failed. Please retry.'; }
      finally { button.disabled = false; }
    });
  });
  document.querySelectorAll('.complete-checkbox').forEach(checkbox => {
    checkbox.addEventListener('change', async () => {
      const status = checkbox.closest('.invoice-complete').querySelector('[role="status"]');
      checkbox.disabled = true; status.textContent = 'Savingâ€¦';
      try {
        const data = new FormData(); data.append('completed', checkbox.checked ? '1' : '0');
        const response = await fetch(checkbox.dataset.toggleUrl, {method: 'POST', headers: {'X-CSRFToken': csrf}, body: data});
        if (!response.ok || (await response.json()).status !== 'ok') throw new Error('Save failed');
        status.textContent = 'Saved';
      } catch (error) {
        checkbox.checked = !checkbox.checked;
        status.textContent = 'Save failed. Reload to verify.';
      } finally { checkbox.disabled = false; }
    });
  });
});
