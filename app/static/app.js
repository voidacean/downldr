(() => {
  'use strict';

  const THEME_KEY = 'downldr-theme';

  const root = document.documentElement;
  const themeToggle = document.getElementById('theme-toggle');
  const form = document.getElementById('download-form');
  const input = document.getElementById('url-input');
  const submitButton = document.getElementById('submit-button');
  const submitLabel = submitButton.querySelector('.btn-label');
  const feedback = document.getElementById('feedback');

  let loading = false;

  /* Theme switch ---------------------------------------------------------- */

  function setTheme(theme, persist) {
    const normalized = theme === 'light' ? 'light' : 'dark';
    root.dataset.theme = normalized;
    themeToggle.setAttribute('aria-checked', String(normalized === 'light'));
    themeToggle.title = normalized === 'light' ? 'Switch to black theme' : 'Switch to white theme';
    if (persist) {
      try {
        window.localStorage.setItem(THEME_KEY, normalized);
      } catch (error) {
        /* Storage can be unavailable (private mode); the theme still switches. */
      }
    }
  }

  setTheme(root.dataset.theme, false);

  themeToggle.addEventListener('click', () => {
    const next = root.dataset.theme === 'light' ? 'dark' : 'light';
    setTheme(next, true);
  });

  /* Helpers --------------------------------------------------------------- */

  function formatBytes(bytes) {
    const value = Number(bytes);
    if (!Number.isFinite(value) || value <= 0) return '';
    const units = ['B', 'KB', 'MB', 'GB'];
    let amount = value;
    let index = 0;
    while (amount >= 1024 && index < units.length - 1) {
      amount /= 1024;
      index += 1;
    }
    const decimals = index === 0 || amount >= 10 ? 0 : 1;
    return `${amount.toFixed(decimals)} ${units[index]}`;
  }

  function extractError(data, status) {
    if (data && typeof data.detail === 'string' && data.detail.trim()) {
      return data.detail;
    }
    if (data && Array.isArray(data.detail) && data.detail.length) {
      const first = data.detail[0];
      if (first && typeof first.msg === 'string') return first.msg;
    }
    if (status === 429) return 'Too many requests. Wait a moment and try again.';
    if (status >= 500) return 'The server had a problem preparing that video. Try again in a moment.';
    return `That request failed (HTTP ${status}).`;
  }

  function clearFeedback() {
    feedback.replaceChildren();
  }

  function buildNotice(kind, kickerText, titleText, bodyText) {
    const notice = document.createElement('div');
    notice.className = `notice notice--${kind}`;
    if (kind === 'error') notice.setAttribute('role', 'alert');

    const icon = document.createElement('span');
    icon.className = 'notice-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = kind === 'success' ? '✓' : '!';

    const body = document.createElement('div');
    body.className = 'notice-body';

    const kicker = document.createElement('p');
    kicker.className = 'notice-kicker';
    kicker.textContent = kickerText;

    const title = document.createElement('p');
    title.className = 'notice-title';
    title.textContent = titleText;

    const text = document.createElement('p');
    text.className = kind === 'success' ? 'notice-meta' : 'notice-text';
    text.textContent = bodyText;

    body.append(kicker, title, text);
    notice.append(icon, body);
    return notice;
  }

  function showError(message) {
    clearFeedback();
    feedback.append(buildNotice('error', 'Download failed', 'Something went wrong', message));
  }

  function showSuccess(data) {
    clearFeedback();

    const filename = typeof data.filename === 'string' && data.filename ? data.filename : 'video';
    const seconds = Number(data.expires_in_seconds);
    const minutes = Number.isFinite(seconds) ? Math.max(1, Math.round(seconds / 60)) : 15;

    const meta = [];
    const size = formatBytes(data.size_bytes);
    if (size) meta.push(size);
    meta.push(`Link expires in ${minutes} min`);

    const notice = buildNotice('success', 'Ready to save', filename, meta.join(' · '));

    if (typeof data.download_url === 'string' && data.download_url.startsWith('/api/files/')) {
      const link = document.createElement('a');
      link.className = 'btn btn--primary notice-action';
      link.href = data.download_url;
      link.setAttribute('download', filename);
      link.textContent = 'Download file';
      notice.append(link);
    }

    feedback.append(notice);
  }

  function setLoading(isLoading) {
    loading = isLoading;
    form.classList.toggle('is-loading', isLoading);
    form.setAttribute('aria-busy', String(isLoading));
    input.disabled = isLoading;
    submitButton.disabled = isLoading;
    submitLabel.textContent = isLoading ? 'Fetching video…' : 'Download';
  }

  function normalizeUrl(value) {
    const trimmed = value.trim();
    if (!trimmed) return '';
    if (/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//.test(trimmed)) return trimmed;
    return `https://${trimmed}`;
  }

  /* Submit ---------------------------------------------------------------- */

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    if (loading) return;

    const raw = input.value.trim();
    if (!raw) {
      showError('Paste a video link first.');
      input.focus();
      return;
    }

    const url = normalizeUrl(raw);
    if (url !== raw) input.value = url;

    let parsed = null;
    try {
      parsed = new URL(url);
    } catch (error) {
      parsed = null;
    }
    if (!parsed || !['http:', 'https:'].includes(parsed.protocol)) {
      showError('That doesn’t look like a valid link. Use a full http:// or https:// URL.');
      input.focus();
      return;
    }

    setLoading(true);
    clearFeedback();

    try {
      const response = await fetch('/api/download', {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
        body: JSON.stringify({ url }),
      });

      let data = null;
      try {
        data = await response.json();
      } catch (error) {
        data = null;
      }

      if (!response.ok) {
        throw new Error(extractError(data, response.status));
      }
      if (!data || typeof data.download_url !== 'string') {
        throw new Error('The server returned an unexpected response.');
      }

      showSuccess(data);
    } catch (error) {
      const message =
        error instanceof TypeError
          ? 'Network error. Check your connection and try again.'
          : (error && error.message) || 'Something went wrong. Try again.';
      showError(message);
    } finally {
      setLoading(false);
    }
  });
})();
