(() => {
  const { t, tn } = irisI18n;
  const form = document.querySelector('#setup-form');
  const error = document.querySelector('#setup-error');
  const showError = (message) => {
    error.textContent = message;
    error.hidden = false;
  };

  fetch('/api/setup', { headers: { Accept: 'application/json' } })
    .then((response) => response.json())
    .then((status) => {
      if (!status.required) window.location.replace('/');
      document.querySelector('#setup-legacy').hidden = !status.legacy_library;
      const summary = status.legacy_summary;
      if (summary) {
        const parts = [t('setup.legacy_moving', { with_file: summary.with_file, items: summary.items })];
        if (summary.missing) parts.push(t('setup.legacy_missing', { count: summary.missing }));
        if (summary.outside) {
          parts.push(t('setup.legacy_outside', { count: summary.outside }));
        }
        document.querySelector('#setup-legacy-summary').textContent = parts.join('');
      }
    })
    .catch(() => {});

  // Advice only: 8 characters are accepted, 12 or more are recommended.
  const password = form?.querySelector('input[name="password"]');
  const hint = document.querySelector('#setup-password-hint');
  const advice = hint?.textContent;
  password?.addEventListener('input', () => {
    const length = password.value.length;
    if (length === 0) hint.textContent = advice;
    else if (length < 8) hint.textContent = tn('setup.password_missing', 8 - length);
    else if (length < 12) hint.textContent = t('setup.password_ok');
    else hint.textContent = t('setup.password_good');
  });

  form?.addEventListener('submit', async (event) => {
    event.preventDefault();
    error.hidden = true;
    const data = Object.fromEntries(new FormData(form));
    if (data.password !== data.confirm) {
      showError(t('setup.password_mismatch'));
      return;
    }
    const button = form.querySelector('button');
    button.disabled = true;
    try {
      const response = await fetch('/api/setup', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          code: data.code,
          username: data.username,
          display_name: data.display_name,
          password: data.password,
        }),
      });
      if (response.ok) {
        window.location.assign('/');
        return;
      }
      const body = await response.json().catch(() => ({}));
      showError(typeof body.detail === 'string' ? body.detail : t('setup.failed'));
    } catch {
      showError(t('common.no_answer'));
    } finally {
      button.disabled = false;
    }
  });
})();
