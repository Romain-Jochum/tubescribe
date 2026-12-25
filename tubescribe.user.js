// ==UserScript==
// @name         Tubescribe
// @namespace    https://github.com/Romain-Jochum/tubescribe
// @version      1.0.0
// @description  Download YouTube videos at any definition from a native player button, and transcribe them to Markdown with TypeWhisper. Needs the Tubescribe helper (macOS).
// @author       Romain Jochum
// @license      MIT
// @homepageURL  https://github.com/Romain-Jochum/tubescribe
// @supportURL   https://github.com/Romain-Jochum/tubescribe/issues
// @updateURL    https://raw.githubusercontent.com/Romain-Jochum/tubescribe/main/tubescribe.user.js
// @downloadURL  https://raw.githubusercontent.com/Romain-Jochum/tubescribe/main/tubescribe.user.js
// @match        https://www.youtube.com/*
// @run-at       document-idle
// @inject-into  content
// @noframes
// @grant        GM.xmlHttpRequest
// @grant        GM.getValue
// @grant        GM.setValue
// @connect      127.0.0.1
// ==/UserScript==

(() => {
  'use strict';

  const HELPER = 'http://127.0.0.1:8977';
  const INSTALL_HINT = 'Install the helper once: uv run --no-project --python 3.12 helper/tubescribe.py install';
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const BUTTON_ID = 'ytp-tw-button';
  const MENU_ID = 'ytp-tw-menu';
  const EDGE_PX = 12; // gap between the menu and the player / window edges
  const POLL_MS = 1000;
  const MAX_POLL_RETRIES = 5;
  const VIDEO_ID_RE = /^[A-Za-z0-9_-]{11}$/;
  // Must match DEFINITIONS in helper/tubescribe.py.
  const DEFINITIONS = [2160, 1440, 1080, 720, 480, 360, 240, 144];
  const DEFINITION_LABELS = { 2160: '2160p (4K)', 1440: '1440p (2K)' };
  const LANGUAGES = [
    { value: 'auto', label: 'Auto-detect' },
    { value: 'en', label: 'English' },
    { value: 'fr', label: 'French' },
    { value: 'translate', label: 'Translate → English' },
  ];
  const ACTIVE_STATES = new Set(['queued', 'downloading', 'processing', 'transcribing']);
  // Download arrow drawn on a 24-unit grid, the grid of YouTube's current player icons.
  const ICON_PATH_24 = 'M11 4h2v9.17l3.59-3.58L18 11l-6 6-6-6 1.41-1.41L11 13.17V4zM5 18h14v2H5v-2z';

  const prefs = { mode: '1080', transcribe: true, model: null, language: 'auto' };
  const view = {
    panel: 'main',
    videoId: null,
    definitions: null, // null = loading
    sizes: {}, // definition or 'audio' -> estimated bytes
    models: null,
    modelsError: null,
    job: null, // helper job dict, or a local { state: 'error', error } before the helper accepted it
  };
  const playerInfoCache = new Map();
  const jobsByVideo = new Map();
  const startingVideos = new Set();
  let pollToken = 0;
  let retryTimer = null;
  let playerObserver = null;
  let observedPlayer = null;
  let observerQueued = false;

  // ------------------------------------------------------------ helper HTTP

  function helper(method, path, body) {
    return new Promise((resolve, reject) => {
      const maybePromise = GM.xmlHttpRequest({
        method,
        url: HELPER + path,
        headers: body === undefined ? { 'X-Tubescribe': '1' } : { 'X-Tubescribe': '1', 'Content-Type': 'application/json' },
        data: body === undefined ? undefined : JSON.stringify(body),
        timeout: 30000,
        onload: (resp) => {
          if (resp.status === 0) {
            reject(Object.assign(new Error(`Helper not reachable. ${INSTALL_HINT}`), { status: 0, transient: true }));
            return;
          }
          let data;
          try {
            data = JSON.parse(resp.responseText);
          } catch {
            reject(new Error(`Helper sent non-JSON (HTTP ${resp.status})`));
            return;
          }
          if (resp.status >= 400) reject(Object.assign(new Error(data?.error || `HTTP ${resp.status}`), { status: resp.status }));
          else resolve(data);
        },
        onerror: (resp) => {
          const detail = resp?.error || resp?.statusText;
          const message = detail ? `Helper request failed: ${detail}` : `Helper not reachable. ${INSTALL_HINT}`;
          reject(Object.assign(new Error(message), { status: 0, transient: true }));
        },
        ontimeout: () => reject(Object.assign(new Error('Helper timed out'), { transient: true })),
        onabort: () => reject(Object.assign(new Error('Helper request aborted'), { transient: true })),
      });
      // Newer quoid/userscripts versions also return a Promise; the callbacks above already handle errors.
      if (maybePromise && typeof maybePromise.catch === 'function') maybePromise.catch(() => {});
    });
  }

  // ------------------------------------------------------------ definitions + sizes, read from the page (no yt-dlp)

  /** The ytInitialPlayerResponse object embedded in a watch page, if it belongs to videoId. */
  function extractPlayerResponse(source, videoId) {
    const marker = /ytInitialPlayerResponse\s*=\s*\{/g;
    let match;
    while ((match = marker.exec(source)) !== null) {
      const start = match.index + match[0].length - 1;
      let depth = 0;
      let inString = false;
      let escaped = false;
      for (let i = start; i < source.length; i++) {
        const c = source[i];
        if (inString) {
          if (escaped) escaped = false;
          else if (c === '\\') escaped = true;
          else if (c === '"') inString = false;
        } else if (c === '"') {
          inString = true;
        } else if (c === '{') {
          depth++;
        } else if (c === '}' && --depth === 0) {
          try {
            const response = JSON.parse(source.slice(start, i + 1));
            if (response?.videoDetails?.videoId === videoId) return response;
          } catch {
            // Try subsequent assignments in the same script.
          }
          break;
        }
      }
    }
    return null;
  }

  const qualityOf = (format) => Number(/^(\d+)p/.exec(format.qualityLabel || '')?.[1]) || null;

  /** Estimated file size per choice, mirroring the helper's yt-dlp sort: H.264, then VP9, then AV1, plus best AAC. */
  function streamSizes(playerResponse) {
    const data = playerResponse?.streamingData;
    if (!data) return {};
    const durationMs = Number(playerResponse.videoDetails?.lengthSeconds || 0) * 1000;
    const bytes = (f) =>
      Number(f.contentLength) ||
      Math.round(((f.averageBitrate || f.bitrate || 0) * Number(f.approxDurationMs || durationMs)) / 8000);
    const adaptive = data.adaptiveFormats || [];
    const audio = Math.max(0, ...adaptive.filter((f) => f.mimeType?.startsWith('audio/mp4')).map(bytes));
    const codecRank = (mime) => (/avc1/.test(mime) ? 0 : /vp0?9/.test(mime) ? 1 : 2);
    const best = new Map();
    for (const f of adaptive) {
      const quality = qualityOf(f);
      if (!quality || !f.mimeType?.startsWith('video/')) continue;
      const candidate = { rank: codecRank(f.mimeType), size: bytes(f) };
      const current = best.get(quality);
      if (!current || candidate.rank < current.rank || (candidate.rank === current.rank && candidate.size > current.size)) {
        best.set(quality, candidate);
      }
    }
    const sizes = audio ? { audio } : {};
    for (const [quality, { size }] of best) sizes[quality] = size + audio;
    for (const f of data.formats || []) {
      const quality = qualityOf(f);
      if (!quality || sizes[quality] !== undefined) continue;
      const size = bytes(f);
      if (size > 0) sizes[quality] = size;
    }
    return sizes;
  }

  /** Decimal units with one decimal, like Finder. */
  function formatBytes(bytes) {
    if (!bytes) return null;
    return bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${(bytes / 1e6).toFixed(1)} MB`;
  }

  function playerInfo(playerResponse) {
    const data = playerResponse?.streamingData || {};
    const labels = new Set([...(data.formats || []), ...(data.adaptiveFormats || [])].map(qualityOf));
    return { definitions: DEFINITIONS.filter((d) => labels.has(d)), sizes: streamSizes(playerResponse) };
  }

  async function readPlayerInfo(videoId) {
    // A full page load already holds this video's player response; after in-app navigation it is stale.
    for (const script of document.scripts) {
      if (!script.textContent.includes('ytInitialPlayerResponse')) continue;
      const response = extractPlayerResponse(script.textContent, videoId);
      if (response) return playerInfo(response);
    }
    const resp = await fetch(`/watch?v=${videoId}`, { credentials: 'include' });
    if (!resp.ok) throw new Error(`HTTP ${resp.status} fetching /watch`);
    return playerInfo(extractPlayerResponse(await resp.text(), videoId));
  }

  async function loadDefinitions() {
    const videoId = view.videoId;
    if (!videoId) return;
    let info = playerInfoCache.get(videoId);
    if (!info) {
      try {
        info = await readPlayerInfo(videoId);
        if (info.definitions.length > 0) playerInfoCache.set(videoId, info);
      } catch (error) {
        console.error('[tubescribe] reading the player response failed', error);
        info = { definitions: [], sizes: {} };
      }
    }
    if (view.videoId !== videoId) return;
    ({ definitions: view.definitions, sizes: view.sizes } = info);
    render();
  }

  // ------------------------------------------------------------ models, via the helper
  // TypeWhisper answers 403 to any request carrying a web page's Origin, which Safari adds to userscript requests.

  async function loadModels() {
    try {
      view.models = (await helper('GET', '/models')).models;
      view.modelsError = null;
    } catch (error) {
      view.models = null;
      view.modelsError = error.message;
      console.error('[tubescribe] loading models failed:', error.message);
    }
    render();
  }

  // ------------------------------------------------------------ DOM helpers (no innerHTML: TrustedHTML CSP)

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (value === undefined || value === null) continue;
      if (key === 'text') node.textContent = value;
      else node.setAttribute(key, value);
    }
    node.append(...children);
    return node;
  }

  function activate(node, handler) {
    node.addEventListener('click', handler);
    node.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        handler(event);
      }
    });
    return node;
  }

  const item = (attrs, children) => el('div', { class: 'ytp-menuitem', tabindex: '0', ...attrs }, children);

  function selectorRow(label, value, onOpen, tooltip) {
    return activate(
      item({ role: 'menuitem', 'aria-haspopup': 'true', title: tooltip }, [
        el('div', { class: 'ytp-menuitem-icon' }),
        el('div', { class: 'ytp-menuitem-label', text: label }),
        el('div', { class: 'ytp-menuitem-content', text: value }),
      ]),
      onOpen,
    );
  }

  function toggleRow(label, checked, onToggle) {
    return activate(
      item({ role: 'menuitemcheckbox', 'aria-checked': String(checked) }, [
        el('div', { class: 'ytp-menuitem-icon' }),
        el('div', { class: 'ytp-menuitem-label', text: label }),
        el('div', { class: 'ytp-menuitem-content' }, [el('div', { class: 'ytp-menuitem-toggle-checkbox' })]),
      ]),
      onToggle,
    );
  }

  function radioRow(label, checked, onSelect, detail) {
    const cells = [el('div', { class: 'ytp-menuitem-label', text: label })];
    if (detail) cells.push(el('div', { class: 'ytp-menuitem-content', text: detail }));
    return activate(item({ role: 'menuitemradio', 'aria-checked': String(checked) }, cells), onSelect);
  }

  const infoRow = (text) =>
    el('div', { class: 'ytp-menuitem', 'aria-disabled': 'true' }, [el('div', { class: 'ytp-menuitem-label', text })]);

  // ------------------------------------------------------------ labels

  function parseVideoId(pathname, search) {
    if (pathname === '/watch') {
      const id = new URLSearchParams(search).get('v');
      return id && VIDEO_ID_RE.test(id) ? id : null;
    }
    const live = /^\/live\/([A-Za-z0-9_-]{11})\/?$/.exec(pathname || '');
    return live ? live[1] : null;
  }

  function parseActiveJob(stored) {
    if (typeof stored === 'string' && stored.length > 0) return { id: stored, videoId: null };
    if (stored && typeof stored === 'object' && typeof stored.id === 'string' && stored.id.length > 0) {
      const videoId = typeof stored.videoId === 'string' && VIDEO_ID_RE.test(stored.videoId) ? stored.videoId : null;
      return { id: stored.id, videoId };
    }
    return null;
  }

  function shouldRetryPoll(error, attempts) {
    if (attempts >= MAX_POLL_RETRIES) return false;
    if (error?.status === 404) return false;
    if (typeof error?.status === 'number' && error.status >= 400 && error.status < 500) {
      return error.status === 408 || error.status === 429;
    }
    return true;
  }

  function currentVideoId() {
    return parseVideoId(location.pathname, location.search);
  }

  const definitionLabel = (value) =>
    value === 'audio' ? 'Audio (M4A)' : DEFINITION_LABELS[value] || `${value}p`;

  /** The mode actually sent: the saved one if this video has it, else the best definition below it. */
  function effectiveMode() {
    const defs = view.definitions;
    if (prefs.mode === 'audio' || !defs || defs.length === 0 || defs.includes(Number(prefs.mode))) return prefs.mode;
    return String(defs.find((d) => d <= Number(prefs.mode)) ?? defs[defs.length - 1]);
  }

  function definitionValue() {
    if (!view.definitions) return 'Loading…';
    const mode = effectiveMode();
    const size = formatBytes(view.sizes[mode]);
    return size ? `${definitionLabel(mode)} · ${size}` : definitionLabel(mode);
  }

  /** Saved model if TypeWhisper still has it, else the model selected in TypeWhisper. */
  function effectiveModel() {
    const models = view.models || [];
    return (models.find((m) => m.id === prefs.model) || models.find((m) => m.selected) || models[0])?.id ?? null;
  }

  function modelLabel() {
    if (view.modelsError) return 'Unavailable (hover)';
    if (!view.models) return 'Loading…';
    return view.models.find((m) => m.id === effectiveModel())?.name ?? 'None';
  }

  function jobLabel(job) {
    if (!job) return 'Start';
    const pct = job.progress == null ? '' : ` ${Math.floor(job.progress * 100)}%`;
    switch (job.state) {
      case 'queued':
        return 'Starting…';
      case 'downloading':
        return job.part > 1 ? `Downloading (${job.part})${pct}` : `Downloading${pct}`;
      case 'processing':
        return 'Processing…';
      case 'transcribing':
        return 'Transcribing…';
      case 'done':
        return job.transcript ? 'Saved + .md ✓' : 'Saved ✓';
      default:
        return 'Failed (hover)';
    }
  }

  function jobTooltip(job) {
    if (!job) return 'Saves to ~/Downloads. Keeps running if you close the tab or Safari.';
    if (job.state === 'error') return job.error;
    return [job.file, job.transcript].filter(Boolean).join('\n') || undefined;
  }

  // ------------------------------------------------------------ menu rendering

  const getMenu = () => document.getElementById(MENU_ID);

  function render() {
    const menu = getMenu();
    if (!menu || menu.style.display === 'none') return;
    const panel = el('div', { class: 'ytp-panel' });
    const list = el('div', { class: 'ytp-panel-menu', role: 'menu' });
    if (view.panel === 'main') {
      list.append(...mainRows());
    } else {
      panel.append(subHeader(view.panel));
      list.append(...subRows(view.panel));
    }
    panel.append(list);
    menu.replaceChildren(panel);
    layoutMenu(menu, panel, list);
  }

  function mainRows() {
    const job = view.job;
    const action = activate(
      item({ role: 'menuitem', title: jobTooltip(job) }, [
        el('div', { class: 'ytp-menuitem-icon' }),
        el('div', { class: 'ytp-menuitem-label', text: 'Download' }),
        el('div', { class: 'ytp-menuitem-content', text: jobLabel(job) }),
      ]),
      startJob,
    );
    const rows = [
      selectorRow('Definition', definitionValue(), () => openPanel('mode')),
      toggleRow('Transcribe (.md)', prefs.transcribe, () => setPref('transcribe', !prefs.transcribe)),
      selectorRow('Model', modelLabel(), () => openPanel('model'), view.modelsError ?? undefined),
      selectorRow('Language', LANGUAGES.find((l) => l.value === prefs.language).label, () => openPanel('language')),
      action,
    ];
    if (job?.state === 'error' && job.error) {
      const errRow = infoRow(job.error);
      errRow.style.height = 'auto';
      errRow.style.lineHeight = '1.35';
      errRow.style.padding = '6px 16px';
      errRow.style.whiteSpace = 'normal';
      errRow.style.overflowWrap = 'anywhere';
      errRow.style.color = '#ff8a80';
      rows.push(errRow);
    }
    return rows;
  }

  function subHeader(kind) {
    const titles = { mode: 'Definition', model: 'Model', language: 'Language' };
    return activate(
      el('div', { class: 'ytp-panel-header' }, [
        el('button', { class: 'ytp-button ytp-panel-back-button', 'aria-label': 'Back' }),
        el('span', { class: 'ytp-panel-title', text: titles[kind] }),
      ]),
      () => openPanel('main'),
    );
  }

  function subRows(kind) {
    const choose = (key, value) => () => {
      setPref(key, value);
      openPanel('main');
    };
    if (kind === 'mode') {
      if (!view.definitions) return [infoRow('Loading…')];
      const mode = effectiveMode();
      return ['audio', ...view.definitions.map(String)].map((v) =>
        radioRow(definitionLabel(v), v === mode, choose('mode', v), formatBytes(view.sizes[v])),
      );
    }
    if (kind === 'model') {
      if (view.modelsError) return [infoRow(view.modelsError)];
      if (!view.models) return [infoRow('Loading…')];
      const model = effectiveModel();
      return view.models.map((m) =>
        radioRow(m.name, m.id === model, choose('model', m.id), m.engine_name || undefined),
      );
    }
    return LANGUAGES.map((l) => radioRow(l.label, l.value === prefs.language, choose('language', l.value)));
  }

  /**
   * Sizes the menu to its content and keeps it inside the player and the window. The final position is corrected
   * from the measured rectangle, so it holds whatever YouTube's CSS or containing block does.
   */
  function layoutMenu(menu, panel, list) {
    const player = document.getElementById('movie_player');
    const chrome = player?.querySelector('.ytp-chrome-bottom');
    if (!player || !chrome) return;
    menu.style.left = 'auto';
    for (const node of [menu, panel]) {
      node.style.width = 'auto';
      node.style.height = 'auto';
    }
    list.style.width = 'max-content';
    list.style.maxHeight = '';
    list.style.overflowY = 'auto';
    list.style.overflowX = 'hidden';
    requestAnimationFrame(() => {
      if (!isOpen() || !panel.isConnected) return;
      const playerRect = player.getBoundingClientRect();
      const minLeft = Math.max(playerRect.left, 0) + EDGE_PX;
      const maxRight = Math.min(playerRect.right, document.documentElement.clientWidth) - EDGE_PX;
      const maxTop = Math.max(playerRect.top, 0) + EDGE_PX;
      const header = panel.querySelector('.ytp-panel-header');
      const headerHeight = header ? header.offsetHeight : 0;

      const width = Math.min(Math.max(list.scrollWidth, 260), maxRight - minLeft);
      list.style.width = `${width}px`;
      const height = Math.min(panel.scrollHeight, chrome.getBoundingClientRect().top - maxTop);
      list.style.maxHeight = `${height - headerHeight}px`;
      for (const node of [menu, panel]) {
        node.style.width = `${width}px`;
        node.style.height = `${height}px`;
      }

      const rect = menu.getBoundingClientRect();
      let right = parseFloat(menu.style.right) || EDGE_PX;
      if (rect.right > maxRight) right += rect.right - maxRight;
      else if (rect.left < minLeft) right -= minLeft - rect.left;
      menu.style.right = `${right}px`;
      list.querySelector('[aria-checked="true"]')?.scrollIntoView({ block: 'nearest' });
    });
  }

  function positionMenu(menu) {
    const player = document.getElementById('movie_player');
    const chrome = player?.querySelector('.ytp-chrome-bottom');
    if (!player || !chrome) return;
    const gap = player.getBoundingClientRect().bottom - chrome.getBoundingClientRect().top;
    menu.style.bottom = `${Math.max(49, Math.round(gap + 1))}px`;
    menu.style.right = `${EDGE_PX}px`;
  }

  // ------------------------------------------------------------ state changes

  function setPref(key, value) {
    prefs[key] = value;
    Promise.resolve(GM.setValue(key, value)).catch((error) => {
      console.error(`[tubescribe] saving preference ${key} failed:`, error);
    });
    render();
  }

  function openPanel(name) {
    view.panel = name;
    render();
    getMenu()?.querySelector('[tabindex="0"]')?.focus({ preventScroll: true });
  }

  const isOpen = () => {
    const menu = getMenu();
    return Boolean(menu && menu.style.display !== 'none');
  };

  function openMenu() {
    const menu = getMenu();
    if (!menu) return;
    view.panel = 'main';
    positionMenu(menu);
    menu.style.display = '';
    document.getElementById(BUTTON_ID)?.setAttribute('aria-expanded', 'true');
    render();
    loadDefinitions();
    loadModels();
  }

  function closeMenu() {
    const menu = getMenu();
    if (menu) menu.style.display = 'none';
    document.getElementById(BUTTON_ID)?.setAttribute('aria-expanded', 'false');
  }

  async function startJob() {
    const videoId = view.videoId;
    if (!videoId || startingVideos.has(videoId)) return;
    const existing = jobsByVideo.get(videoId) || view.job;
    if (existing && ACTIVE_STATES.has(existing.state)) return;
    const mode = effectiveMode();
    startingVideos.add(videoId);
    try {
      if (prefs.transcribe && !view.models && !view.modelsError) await loadModels();
      const model = prefs.transcribe ? effectiveModel() : null;
      if (prefs.transcribe && !model) {
        const errJob = { state: 'error', error: view.modelsError || 'No TypeWhisper model available' };
        jobsByVideo.set(videoId, errJob);
        if (view.videoId === videoId) view.job = errJob;
        render();
        return;
      }
      const queued = { state: 'queued', progress: null, part: 1 };
      jobsByVideo.set(videoId, queued);
      if (view.videoId === videoId) view.job = queued;
      render();
      const { id } = await helper('POST', '/jobs', {
        video_id: videoId,
        mode,
        transcribe: prefs.transcribe,
        model,
        language: prefs.language,
      });
      await GM.setValue('activeJob', { id, videoId });
      pollJob(id, videoId).catch((error) => console.error('[tubescribe] polling failed:', error));
    } catch (error) {
      const errJob = { state: 'error', error: error.message };
      jobsByVideo.set(videoId, errJob);
      if (view.videoId === videoId) view.job = errJob;
      render();
    } finally {
      startingVideos.delete(videoId);
    }
  }

  /** Follows a job until it ends; also resumes after a reload or a Safari restart via the stored job id. */
  async function pollJob(id, initialVideoId = null) {
    const token = ++pollToken;
    let videoId = initialVideoId;
    let retries = 0;
    const setJob = (next) => {
      if (videoId) {
        if (next) jobsByVideo.set(videoId, next);
        else jobsByVideo.delete(videoId);
      }
      if (view.videoId === videoId && videoId !== null) view.job = next;
    };
    const clearStored = async () => {
      try {
        const stored = parseActiveJob(await GM.getValue('activeJob', null));
        if (stored?.id === id) await GM.setValue('activeJob', null);
      } catch (error) {
        console.error('[tubescribe] clearing activeJob failed:', error);
      }
    };
    const initial = (videoId && jobsByVideo.get(videoId)) || { state: 'queued', progress: null, part: 1 };
    setJob({ ...initial, id });
    while (token === pollToken) {
      let data = null;
      let pollError = null;
      try {
        data = await helper('GET', `/jobs/${id}`);
        retries = 0;
      } catch (error) {
        pollError = error;
      }
      if (token !== pollToken) return;
      if (pollError) {
        if (shouldRetryPoll(pollError, retries)) {
          retries++;
          await new Promise((resolve) => setTimeout(resolve, Math.min(5000, 1000 * retries)));
          continue;
        }
        const finalJob = pollError.status === 404 ? null : { id, state: 'error', error: pollError.message };
        setJob(finalJob);
        if (finalJob?.state === 'error') console.error('[tubescribe]', finalJob.error);
        render();
        await clearStored();
        return;
      }
      if (!videoId && typeof data?.spec?.video_id === 'string' && VIDEO_ID_RE.test(data.spec.video_id)) {
        videoId = data.spec.video_id;
      }
      setJob(data);
      render();
      if (!data || !ACTIVE_STATES.has(data.state)) {
        if (data?.state === 'error') console.error('[tubescribe]', data.error);
        await clearStored();
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    }
  }

  // ------------------------------------------------------------ injection + SPA lifecycle

  /** Our button is a copy of the Settings button, so its size, padding and icon grid match the player exactly. */
  function buildButton(settings) {
    const button = settings ? settings.cloneNode(true) : el('button');
    for (const attr of [...button.attributes]) button.removeAttribute(attr.name);
    const attrs = {
      class: 'ytp-button',
      id: BUTTON_ID,
      'data-tooltip-target-id': BUTTON_ID,
      title: 'Download / Transcribe',
      'aria-label': 'Download / Transcribe',
      'aria-haspopup': 'true',
      'aria-controls': MENU_ID,
      'aria-expanded': 'false',
    };
    for (const [key, value] of Object.entries(attrs)) button.setAttribute(key, value);
    button.querySelectorAll('[id]').forEach((node) => node.removeAttribute('id'));

    let svg = button.querySelector('svg');
    if (svg) {
      // Keep only the wrappers leading to the icon (drops badges such as "HD").
      for (let node = svg; node !== button; node = node.parentElement) {
        for (const sibling of [...node.parentElement.children]) if (sibling !== node) sibling.remove();
      }
    } else {
      svg = document.createElementNS(SVG_NS, 'svg');
      svg.setAttribute('viewBox', '0 0 36 36');
      svg.setAttribute('width', '100%');
      svg.setAttribute('height', '100%');
      button.replaceChildren(svg);
    }
    const reference = svg.querySelector('path');
    const path = document.createElementNS(SVG_NS, 'path');
    for (const attr of reference ? [...reference.attributes] : []) {
      if (attr.name !== 'd' && attr.name !== 'id') path.setAttribute(attr.name, attr.value);
    }
    if (!path.getAttribute('class') && !path.getAttribute('fill')) path.setAttribute('class', 'ytp-svg-fill');
    path.setAttribute('d', ICON_PATH_24);
    const grid = svg.viewBox.baseVal?.width || 24;
    if (grid !== 24) path.setAttribute('transform', `translate(${(grid - 24) / 2} ${(grid - 24) / 2})`);
    svg.replaceChildren(path);

    button.addEventListener('click', (event) => {
      event.stopPropagation();
      if (isOpen()) closeMenu();
      else openMenu();
    });
    return button;
  }

  function buildMenu() {
    const menu = el('div', {
      class: 'ytp-popup ytp-settings-menu',
      id: MENU_ID,
      role: 'dialog',
      'aria-label': 'Download / Transcribe',
    });
    menu.style.cssText = `width: 290px; height: auto; bottom: 49px; right: ${EDGE_PX}px; display: none;`;
    // Keep clicks and shortcut keys inside our menu from reaching the player (play/pause, seek, fullscreen).
    for (const type of ['click', 'dblclick', 'keydown']) {
      menu.addEventListener(type, (event) => {
        if (type === 'keydown' && event.key === 'Escape') closeMenu();
        event.stopPropagation();
      });
    }
    return menu;
  }

  function bindPlayerObserver(player) {
    if (observedPlayer === player && playerObserver) return;
    playerObserver?.disconnect();
    observedPlayer = player;
    playerObserver = new MutationObserver(() => {
      if (!player.isConnected) {
        playerObserver?.disconnect();
        playerObserver = null;
        observedPlayer = null;
        return;
      }
      if (observerQueued) return;
      observerQueued = true;
      requestAnimationFrame(() => {
        observerQueued = false;
        if (!player.isConnected) return;
        const controls = player.querySelector('.ytp-chrome-bottom .ytp-chrome-controls .ytp-right-controls');
        const button = document.getElementById(BUTTON_ID);
        const menu = getMenu();
        const missingButton = Boolean(controls && (!button || !controls.contains(button)));
        const missingMenu = !menu || !player.contains(menu);
        if (missingButton || missingMenu) ensureUi();
      });
    });
    playerObserver.observe(player, { childList: true, subtree: true });
  }

  function ensureUi() {
    const player = document.getElementById('movie_player');
    const controls = player?.querySelector('.ytp-chrome-bottom .ytp-chrome-controls .ytp-right-controls');
    const videoId = currentVideoId();
    if (videoId !== view.videoId) {
      view.videoId = videoId;
      view.definitions = null;
      view.sizes = {};
      view.job = videoId ? jobsByVideo.get(videoId) || null : null;
      if (isOpen()) loadDefinitions();
    }
    if (!player || !controls) return false;

    let button = document.getElementById(BUTTON_ID);
    if (!button || !controls.contains(button)) {
      button?.remove();
      const settings = controls.querySelector('.ytp-settings-button');
      button = buildButton(settings);
      if (settings) settings.before(button);
      else controls.prepend(button);
    }
    button.style.display = videoId ? '' : 'none';

    let menu = getMenu();
    if (!menu || !player.contains(menu)) {
      menu?.remove();
      menu = buildMenu();
      player.append(menu);
    }
    if (!videoId) closeMenu();
    bindPlayerObserver(player);
    return true;
  }

  function ensureUiWithRetry(attempts = 40) {
    if (retryTimer !== null) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    if (ensureUi() || attempts <= 0) return;
    retryTimer = setTimeout(() => {
      retryTimer = null;
      ensureUiWithRetry(attempts - 1);
    }, 250);
  }

  async function init() {
    for (const key of Object.keys(prefs)) prefs[key] = await GM.getValue(key, prefs[key]);
    document.addEventListener('yt-navigate-finish', () => {
      playerObserver?.disconnect();
      playerObserver = null;
      observedPlayer = null;
      ensureUiWithRetry();
    });
    document.addEventListener(
      'click',
      (event) => {
        if (!isOpen()) return;
        if (!getMenu().contains(event.target) && !document.getElementById(BUTTON_ID)?.contains(event.target)) {
          closeMenu();
        }
      },
      true,
    );
    window.addEventListener('resize', () => isOpen() && render());
    ensureUiWithRetry();
    const activeJob = parseActiveJob(await GM.getValue('activeJob', null));
    if (activeJob) {
      pollJob(activeJob.id, activeJob.videoId).catch((error) => console.error('[tubescribe] polling failed:', error));
    }
  }

  if (typeof module === 'object' && module.exports) {
    module.exports = {
      extractPlayerResponse,
      streamSizes,
      formatBytes,
      parseVideoId,
      parseActiveJob,
      shouldRetryPoll,
    }; // unit tests: node --test tests/*.test.js
    return;
  }
  init();
})();
