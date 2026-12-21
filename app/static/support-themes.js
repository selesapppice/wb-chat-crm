// Reuse the selection applied by the CRM, including keyboard changes and role checks.
(() => {
  const panel = document.querySelector('#settingsModal');
  if (!panel) return;
  // Keep the entire focused tile clear of the fixed footer, even on a short screen.
  panel.addEventListener('focusin', event => {
    const button = event.target.closest('[data-theme-choice]');
    if (button && button.matches(':focus-visible')) {
      button.scrollIntoView({block: 'nearest', inline: 'nearest'});
    }
  });
  const observer = new MutationObserver(changes => {
    for (const {target} of changes) reflect(target);
  });
  const reflect = button => button.setAttribute('aria-pressed', String(button.classList.contains('active')));
  for (const button of panel.querySelectorAll('[data-theme-choice],[data-settings-tab]')) {
    reflect(button);
    observer.observe(button, {attributes: true, attributeFilter: ['class']});
  }
})();
