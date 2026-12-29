(() => {
  'use strict';

  const THEME_KEY = 'downldr-theme';
  const POLL_INTERVAL_MS = 1000;
  const MAX_POLL_ERRORS = 4;

  const root = document.documentElement;
  const themeToggle = document.getElementById('theme-toggle');
  const form = document.getElementById('download-form');
  const input = document.getElementById('url-input');
  const submitButton = document.getElementById('submit-button');
  const submitLabel = submitButton.querySelector('.btn-label');
  const btnTimer = document.getElementById('btn-timer');
  const feedback = document.getElementById('feedback');
  const qualityInputs = Array.from(form.querySelectorAll('input[name="quality"]'));
  const autoDownload = document.getElementById('auto-download');
  const maxWaitMs = (Number(form.dataset.maxWaitSeconds) || 285) * 1000;

  let loading = false;
  let currentJob = null;
  let lastJob = null;
  let jobGeneration = 0;
  let pollTimer = null;
  let tickTimer = null;
  let startedAt = 0;
  let pollErrors = 0;
  let cancelPending = false;
  let progressUI = null;
  let lastShownStage = '';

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

  function formatDuration(seconds) {
    const value = Number(seconds);
    if (!Number.isFinite(value) || value <= 0) return '';
    const total = Math.round(value);
    const hours = Math.floor(total / 3600);
    const minutes = Math.floor((total % 3600) / 60);
    const secs = total % 60;
    const paddedSecs = String(secs).padStart(2, '0');
    if (hours > 0) {
      return `${hours}:${String(minutes).padStart(2, '0')}:${paddedSecs}`;
    }
    return `${minutes}:${paddedSecs}`;
  }

  function currentElapsedMs() {
    return startedAt ? Math.max(0, performance.now() - startedAt) : 0;
  }

  function formatElapsed(ms) {
    const total = Math.max(0, Math.floor(ms / 1000));
    const minutes = Math.floor(total / 60);
    const secs = total % 60;
    return `${minutes}:${String(secs).padStart(2, '0')}`;
  }

  function qualityLabel(value) {
    const selected = qualityInputs.find((item) => item.value === value);
    if (selected && selected.nextElementSibling) {
      return selected.nextElementSibling.textContent || value;
    }
    return typeof value === 'string' && value ? value : 'video';
  }

  function safeThumbnail(value) {
    if (typeof value !== 'string' || !value.trim()) return '';
    try {
      const parsed = new URL(value, window.location.origin);
      if (!['http:', 'https:'].includes(parsed.protocol)) return '';
      return parsed.href;
    } catch (error) {
      return '';
    }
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
    if (status === 404) return 'That download job is invalid or has expired.';
    if (status >= 500) return 'The server had a problem preparing that video. Try again in a moment.';
    return `That request failed (HTTP ${status}).`;
  }

  function clearFeedback() {
    feedback.replaceChildren();
    progressUI = null;
  }

  function buildNotice(kind, kickerText, titleText, bodyText) {
    const notice = document.createElement('div');
    notice.className = `notice notice--${kind}`;
    if (kind === 'error') notice.setAttribute('role', 'alert');

    const icon = document.createElement('span');
    icon.className = 'notice-icon';
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = kind === 'success' ? '✓' : kind === 'cancelled' ? '×' : '!';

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

  function showCancelled(message) {
    clearFeedback();
    feedback.append(
      buildNotice('cancelled', 'Download cancelled', 'Nothing was saved', message || 'Paste a link to try again.')
    );
  }

  function showSuccess(data, preview, autoStart) {
    clearFeedback();

    const filename = typeof data.filename === 'string' && data.filename ? data.filename : 'video';
    const seconds = Number(data.expires_in_seconds);
    const minutes = Number.isFinite(seconds) ? Math.max(1, Math.round(seconds / 60)) : 15;

    const meta = [];
    const size = formatBytes(data.size_bytes);
    if (size) meta.push(size);
    meta.push(`Link expires in ${minutes} min`);

    const notice = buildNotice('success', 'Ready to save', filename, meta.join(' · '));

    let link = null;
    if (typeof data.download_url === 'string' && data.download_url.startsWith('/api/files/')) {
      link = document.createElement('a');
      link.className = 'btn btn--primary notice-action';
      link.href = data.download_url;
      link.setAttribute('download', filename);
      link.textContent = 'Download file';
      notice.append(link);
    }

    feedback.append(notice);

    if (autoStart && link) {
      try {
        const trigger = document.createElement('a');
        trigger.href = link.href;
        trigger.download = filename;
        trigger.hidden = true;
        document.body.append(trigger);
        trigger.click();
        trigger.remove();
      } catch (error) {
        /* Browsers can block automatic downloads; the link stays available. */
      }
    }
  }

  /* Loading state and timer ----------------------------------------------- */

  function setLoading(isLoading) {
    loading = isLoading;
    form.classList.toggle('is-loading', isLoading);
    form.setAttribute('aria-busy', String(isLoading));
    input.disabled = isLoading;
    for (const quality of qualityInputs) quality.disabled = isLoading;
    autoDownload.disabled = isLoading;
    submitButton.disabled = isLoading;
    if (!isLoading) {
      submitLabel.textContent = 'Download';
      btnTimer.hidden = true;
      btnTimer.textContent = '';
    }
  }

  function setStageLabel(label) {
    if (!loading) return;
    submitLabel.textContent = label;
  }

  function updateElapsed() {
    if (!loading) return;
    const text = formatElapsed(currentElapsedMs());
    btnTimer.textContent = text;
    if (progressUI && progressUI.elapsed) {
      progressUI.elapsed.textContent = `Elapsed ${text}`;
    }
  }

  function startTimer() {
    stopTimer();
    startedAt = performance.now();
    btnTimer.hidden = false;
    updateElapsed();
    tickTimer = window.setInterval(updateElapsed, 250);
  }

  function stopTimer() {
    if (tickTimer !== null) {
      window.clearInterval(tickTimer);
      tickTimer = null;
    }
    btnTimer.hidden = true;
    btnTimer.textContent = '';
  }

  /* Progress UI ----------------------------------------------------------- */

  function createProgressNotice(job) {
    const notice = document.createElement('div');
    notice.className = 'notice notice--progress';
    notice.setAttribute('aria-live', 'off');

    const top = document.createElement('div');
    top.className = 'progress-top';

    const status = document.createElement('div');
    status.className = 'progress-status';

    const kicker = document.createElement('p');
    kicker.className = 'notice-kicker';
    kicker.textContent = `Preparing · ${qualityLabel(job.quality)}`;

    const title = document.createElement('p');
    title.className = 'notice-title';

    const line = document.createElement('p');
    line.className = 'notice-meta progress-line';

    const elapsed = document.createElement('span');
    elapsed.setAttribute('aria-hidden', 'true');
    const stats = document.createElement('span');

    line.append(elapsed, stats);
    status.append(kicker, title, line);

    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'btn btn--ghost progress-cancel';
    cancelBtn.textContent = 'Cancel';
    cancelBtn.hidden = true;
    cancelBtn.addEventListener('click', requestCancel);

    top.append(status, cancelBtn);

    const previewBox = document.createElement('div');
    previewBox.className = 'preview';
    previewBox.hidden = true;

    const previewImg = document.createElement('img');
    previewImg.className = 'preview-thumb';
    previewImg.alt = '';
    previewImg.loading = 'lazy';
    previewImg.referrerPolicy = 'no-referrer';
    previewImg.hidden = true;
    previewImg.addEventListener('error', () => {
      previewImg.hidden = true;
    });

    const previewInfo = document.createElement('div');
    previewInfo.className = 'preview-info';

    const previewTitle = document.createElement('p');
    previewTitle.className = 'preview-title';

    const previewMeta = document.createElement('p');
    previewMeta.className = 'preview-meta';

    previewInfo.append(previewTitle, previewMeta);
    previewBox.append(previewImg, previewInfo);

    const cancelError = document.createElement('p');
    cancelError.className = 'progress-cancel-error';
    cancelError.setAttribute('role', 'status');
    cancelError.hidden = true;

    const bar = document.createElement('div');
    bar.className = 'progress-bar is-indeterminate';
    bar.setAttribute('role', 'progressbar');
    bar.setAttribute('aria-label', 'Download progress');
    bar.setAttribute('aria-valuemin', '0');
    bar.setAttribute('aria-valuemax', '100');

    const fill = document.createElement('span');
    fill.className = 'progress-bar-fill';
    bar.append(fill);

    notice.append(top, previewBox, cancelError, bar);

    clearFeedback();
    feedback.append(notice);
    progressUI = {
      notice,
      kicker,
      title,
      elapsed,
      stats,
      cancelBtn,
      cancelError,
      previewBox,
      previewImg,
      previewTitle,
      previewMeta,
      previewThumbUrl: '',
      bar,
      fill,
    };
    updateElapsed();
  }

  function stageLabel(job) {
    if (cancelPending || job.cancel_requested || job.message === 'Cancelling…') {
      return 'Cancelling…';
    }
    switch (job.status) {
      case 'queued':
      case 'fetching':
        return 'Fetching video…';
      case 'finishing':
        return 'Finishing up…';
      case 'ready':
        return 'Ready';
      case 'cancelled':
        return 'Cancelled';
      case 'error':
        return 'Download failed';
      default:
        return typeof job.message === 'string' && job.message ? job.message : 'Fetching video…';
    }
  }

  function updatePreview(job) {
    if (!progressUI) return;
    const preview = job.preview;
    if (!preview || typeof preview !== 'object') {
      progressUI.previewBox.hidden = true;
      return;
    }

    const title =
      typeof preview.title === 'string' && preview.title.trim() ? preview.title.trim() : 'Untitled video';
    progressUI.previewTitle.textContent = title;

    const meta = [];
    const duration = formatDuration(preview.duration_seconds);
    if (duration) meta.push(duration);
    if (typeof preview.uploader === 'string' && preview.uploader.trim()) {
      meta.push(preview.uploader.trim());
    }
    if (typeof preview.site === 'string' && preview.site.trim()) {
      meta.push(preview.site.trim());
    }
    const estimate = formatBytes(preview.estimated_bytes);
    if (estimate) meta.push(`~${estimate}`);
    progressUI.previewMeta.textContent = meta.join(' · ');

    const thumbnail = safeThumbnail(preview.thumbnail);
    if (thumbnail) {
      if (progressUI.previewThumbUrl !== thumbnail) {
        progressUI.previewThumbUrl = thumbnail;
        progressUI.previewImg.hidden = false;
        progressUI.previewImg.src = thumbnail;
      }
    } else {
      progressUI.previewThumbUrl = '';
      progressUI.previewImg.removeAttribute('src');
      progressUI.previewImg.hidden = true;
    }

    progressUI.previewBox.hidden = false;
  }

  function updateProgress(job) {
    if (!progressUI) return;
    const status = job.status;
    const progress = job.progress && typeof job.progress === 'object' ? job.progress : null;
    const rawPercent = progress ? Number(progress.percent) : NaN;
    const percent = Number.isFinite(rawPercent)
      ? Math.max(0, Math.min(100, rawPercent))
      : null;

    const parts = [];
    if (percent !== null) parts.push(`${Math.round(percent)}%`);
    if (progress) {
      const downloaded = Number(progress.downloaded_bytes);
      const total = Number(progress.total_bytes);
      if (Number.isFinite(total) && total > 0 && Number.isFinite(downloaded) && downloaded > 0) {
        parts.push(`${formatBytes(downloaded)} / ${formatBytes(total)}`);
      } else if (Number.isFinite(downloaded) && downloaded > 0) {
        parts.push(formatBytes(downloaded));
      }
      const speed = Number(progress.speed_bps);
      if (Number.isFinite(speed) && speed > 0) {
        parts.push(`${formatBytes(speed)}/s`);
      }
    }
    progressUI.stats.textContent = parts.length ? ` · ${parts.join(' · ')}` : '';

    if (status === 'finishing') {
      progressUI.bar.classList.remove('is-indeterminate');
      progressUI.fill.style.width = '100%';
      progressUI.bar.setAttribute('aria-valuenow', '100');
      progressUI.bar.setAttribute('aria-valuetext', 'Finishing up');
    } else if (percent !== null) {
      progressUI.bar.classList.remove('is-indeterminate');
      progressUI.fill.style.width = `${percent}%`;
      progressUI.bar.setAttribute('aria-valuenow', String(Math.round(percent)));
      progressUI.bar.setAttribute('aria-valuetext', `${Math.round(percent)}%`);
    } else {
      progressUI.bar.classList.add('is-indeterminate');
      progressUI.fill.style.width = '';
      progressUI.bar.removeAttribute('aria-valuenow');
      progressUI.bar.setAttribute('aria-valuetext', stageLabel(job));
    }
  }

  function updateCancelUI(job) {
    if (!progressUI) return;
    const cancelling =
      cancelPending || job.cancel_requested || job.message === 'Cancelling…';
    const show = cancelling || job.can_cancel;
    progressUI.cancelBtn.hidden = !show;
    if (!show) {
      progressUI.cancelBtn.disabled = true;
      return;
    }
    progressUI.cancelBtn.disabled = cancelling;
    progressUI.cancelBtn.textContent = cancelling ? 'Cancelling…' : 'Cancel';
  }

  function kickerText(job) {
    if (cancelPending || job.cancel_requested || job.message === 'Cancelling…') {
      return `Cancelling · ${qualityLabel(job.quality)}`;
    }
    if (job.status === 'finishing') {
      return `Finishing · ${qualityLabel(job.quality)}`;
    }
    return `Preparing · ${qualityLabel(job.quality)}`;
  }

  function applyJob(job) {
    lastJob = job;
    lastShownStage = job.status;
    if (!progressUI) createProgressNotice(job);
    const label = stageLabel(job);
    progressUI.title.textContent = label;
    progressUI.kicker.textContent = kickerText(job);
    setStageLabel(label);
    updatePreview(job);
    updateProgress(job);
    updateCancelUI(job);
  }

  /* Polling and cancellation ---------------------------------------------- */

  function stopPolling() {
    if (pollTimer !== null) {
      window.clearTimeout(pollTimer);
      pollTimer = null;
    }
  }

  function schedulePoll(generation) {
    stopPolling();
    if (generation !== jobGeneration) return;
    pollTimer = window.setTimeout(() => {
      pollTimer = null;
      pollJob(generation);
    }, POLL_INTERVAL_MS);
  }

  function completeReady(job, autoStart) {
    stopPolling();
    stopTimer();
    jobGeneration += 1;
    currentJob = null;
    lastJob = null;
    lastShownStage = '';
    cancelPending = false;
    pollErrors = 0;
    setLoading(false);
    showSuccess(job.result, job.preview, autoStart);
  }

  function finishReady(job) {
    const result = job.result;
    if (!result || typeof result.download_url !== 'string') {
      finishError('The server returned an unexpected response.');
      return;
    }
    const autoStart = Boolean(autoDownload.checked);
    stopPolling();
    const generation = jobGeneration;

    // Very short or local downloads can finish between polls. Keep the
    // "Finishing up…" stage visible briefly before revealing the download.
    if (progressUI && lastShownStage !== 'finishing' && !cancelPending) {
      lastShownStage = 'finishing';
      cancelPending = false;
      progressUI.title.textContent = 'Finishing up…';
      progressUI.kicker.textContent = `Finishing · ${qualityLabel(job.quality)}`;
      setStageLabel('Finishing up…');
      updateProgress({
        ...job,
        status: 'finishing',
        message: 'Finishing up…',
        progress: null,
        cancel_requested: false,
        can_cancel: false,
      });
      updateCancelUI({
        ...job,
        status: 'finishing',
        message: 'Finishing up…',
        cancel_requested: false,
        can_cancel: false,
      });
      window.setTimeout(() => {
        if (generation !== jobGeneration || !loading) return;
        completeReady(job, autoStart);
      }, 300);
      return;
    }
    completeReady(job, autoStart);
  }

  function finishError(message) {
    stopPolling();
    stopTimer();
    jobGeneration += 1;
    currentJob = null;
    lastJob = null;
    cancelPending = false;
    pollErrors = 0;
    setLoading(false);
    showError(message);
  }

  function finishCancelled() {
    stopPolling();
    stopTimer();
    jobGeneration += 1;
    currentJob = null;
    lastJob = null;
    cancelPending = false;
    pollErrors = 0;
    setLoading(false);
    showCancelled();
  }

  function handleJobState(job, generation) {
    if (generation !== jobGeneration) return;
    if (job.status === 'ready') {
      finishReady(job);
      return;
    }
    if (job.status === 'error') {
      const detail =
        (job.error && typeof job.error.detail === 'string' && job.error.detail) ||
        (typeof job.message === 'string' && job.message) ||
        'Could not download that video.';
      finishError(detail);
      return;
    }
    if (job.status === 'cancelled') {
      finishCancelled();
      return;
    }
    applyJob(job);
    schedulePoll(generation);
  }

  async function pollJob(generation) {
    if (!loading || generation !== jobGeneration || !currentJob) return;
    if (currentElapsedMs() > maxWaitMs) {
      finishError('That download took too long. Try again with a shorter video.');
      return;
    }

    try {
      const response = await fetch(`/api/downloads/${encodeURIComponent(currentJob)}`, {
        headers: { Accept: 'application/json' },
        cache: 'no-store',
      });

      let data = null;
      try {
        data = await response.json();
      } catch (error) {
        data = null;
      }

      if (generation !== jobGeneration || !loading) return;

      if (response.status === 404) {
        finishError(extractError(data, 404));
        return;
      }
      if (!response.ok) {
        if (response.status >= 500) {
          throw new Error(extractError(data, response.status));
        }
        finishError(extractError(data, response.status));
        return;
      }
      if (!data || typeof data.status !== 'string') {
        throw new Error('The server returned an unexpected response.');
      }

      pollErrors = 0;
      if (progressUI && progressUI.cancelError) {
        progressUI.cancelError.hidden = true;
      }
      handleJobState(data, generation);
    } catch (error) {
      if (generation !== jobGeneration || !loading) return;
      pollErrors += 1;
      if (pollErrors >= MAX_POLL_ERRORS || currentElapsedMs() > maxWaitMs) {
        const message =
          error instanceof TypeError
            ? 'Network error. Check your connection and try again.'
            : (error && error.message) || 'Lost connection while checking the download.';
        finishError(message);
        return;
      }
      schedulePoll(generation);
    }
  }

  async function requestCancel() {
    if (!loading || !currentJob || cancelPending) return;
    const generation = jobGeneration;
    cancelPending = true;
    if (progressUI) {
      progressUI.cancelBtn.disabled = true;
      progressUI.cancelBtn.textContent = 'Cancelling…';
      progressUI.title.textContent = 'Cancelling…';
      progressUI.cancelError.hidden = true;
    }
    setStageLabel('Cancelling…');

    try {
      const response = await fetch(`/api/downloads/${encodeURIComponent(currentJob)}/cancel`, {
        method: 'POST',
        headers: { Accept: 'application/json' },
        cache: 'no-store',
      });

      let data = null;
      try {
        data = await response.json();
      } catch (error) {
        data = null;
      }

      if (generation !== jobGeneration || !loading) return;

      if (!response.ok) {
        cancelPending = false;
        if (response.status === 404) {
          finishError(extractError(data, 404));
          return;
        }
        if (progressUI) {
          progressUI.cancelError.textContent = extractError(data, response.status);
          progressUI.cancelError.hidden = false;
        }
        if (lastJob) applyJob(lastJob);
        return;
      }

      if (!data || typeof data.status !== 'string') {
        cancelPending = false;
        if (progressUI) {
          progressUI.cancelError.textContent = 'The server returned an unexpected response.';
          progressUI.cancelError.hidden = false;
        }
        if (lastJob) applyJob(lastJob);
        return;
      }

      cancelPending = Boolean(data.cancel_requested || data.message === 'Cancelling…');
      if (data.status === 'ready' || data.status === 'error' || data.status === 'cancelled') {
        handleJobState(data, generation);
      } else {
        applyJob(data);
      }
    } catch (error) {
      if (generation !== jobGeneration || !loading) return;
      cancelPending = false;
      const message =
        error instanceof TypeError
          ? 'Network error. Check your connection and try again.'
          : (error && error.message) || 'Could not cancel that download.';
      if (progressUI) {
        progressUI.cancelError.textContent = message;
        progressUI.cancelError.hidden = false;
      }
      if (lastJob) applyJob(lastJob);
    }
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

    const selectedQuality = qualityInputs.find((item) => item.checked);
    const quality = selectedQuality ? selectedQuality.value : '';
    jobGeneration += 1;
    const generation = jobGeneration;
    currentJob = null;
    lastJob = null;
    lastShownStage = '';
    pollErrors = 0;
    cancelPending = false;
    clearFeedback();
    setLoading(true);
    setStageLabel('Fetching video…');
    startTimer();

    try {
      const response = await fetch('/api/downloads', {
        method: 'POST',
        headers: { Accept: 'application/json', 'Content-Type': 'application/json' },
        body: JSON.stringify({ url, quality }),
      });

      let data = null;
      try {
        data = await response.json();
      } catch (error) {
        data = null;
      }

      if (generation !== jobGeneration) return;
      if (!response.ok) {
        throw new Error(extractError(data, response.status));
      }
      if (!data || typeof data.job_id !== 'string') {
        throw new Error('The server returned an unexpected response.');
      }

      currentJob = data.job_id;
      lastJob = data;
      if (data.status === 'ready' || data.status === 'error' || data.status === 'cancelled') {
        handleJobState(data, generation);
        return;
      }
      applyJob(data);
      schedulePoll(generation);
    } catch (error) {
      if (generation !== jobGeneration) return;
      const message =
        error instanceof TypeError
          ? 'Network error. Check your connection and try again.'
          : (error && error.message) || 'Something went wrong. Try again.';
      finishError(message);
    }
  });
})();
