import {createClient, operationId, pageUrl} from './client.js';
import {translator} from './locale.js';
import {browserStore} from './storage.js';
import {$, messageElement, showCases, showOptions, tag, translatePage} from './view.js';

const runtime = await (await fetch('/runtime.json', {cache: 'no-store'})).json();
const role = runtime.role;
const embedded = role === 'widget' && window.parent !== window;
const parentOrigin = (() => {
  try { return new URL(document.referrer).origin; }
  catch {
    const parent = new URLSearchParams(location.search).get('parent');
    try { return new URL(parent).origin; }
    catch { return null; }
  }
})();
const store = browserStore(role);
const api = createClient(runtime.api, () => token, role);
const reconnectDelay = 1500;
const hour = 3_600_000;
let token = store.read('token');
let activeCase = null;
let cases = [];
let lang = store.read('lang', 'ru') === 'en' ? 'en' : 'ru';
let t = translator(lang);
let settings = store.read('settings', {});
let options = [];
let selectionLang = lang;
let languageChange;
let savingLanguage;
let suggestedActions = [];
let cursor = 0;
let noticeCursor = store.read('noticeCursor', 0);
let comparing = false;
let context = null;
let currentStream;
let flash = '';
let mode;
let progress = null;
let latestRequest = 0;
let streamRevision = 0;
let switchRevision = 0;
let responseDraft;
let creatingSession;
let flushing = false;
let refreshing = false;
let reconnectTimer;
let refreshTimer;
let expiryTimer;
const notices = new Map(Object.entries(store.read('notices', {})).map(([id, value]) => [Number(id), value]));

function status(key) {
  flash = key;
  renderStatus();
}

const searchPhases = new Set(['searching', 'saved_schedule', 'checking', 'checking_program',
  'checking_catalog', 'checking_privacy', 'checking_answer', 'still_checking']);

function renderStatus() {
  const modeText = mode ? t(mode + 'Mode') : '';
  if ($('mode').textContent !== modeText) {
    $('mode').hidden = !mode;
    $('mode').textContent = modeText;
  }
  const phase = progress?.phase;
  const label = ['working', 'searching', 'saved_schedule', 'responding'].includes(phase)
    ? 'searching' : phase;
  const notice = !store.persistent ? 'storageUnavailable' : '';
  const text = t(flash || (responseDraft ? '' : label) || notice);
  const element = $('status');
  if (element.textContent !== text) {
    const content = $('content');
    const follow = content.scrollHeight - content.scrollTop - content.clientHeight < 100;
    element.textContent = text;
    if (follow) content.scrollTop = content.scrollHeight;
  }
}

function applyProgress(data) {
  const phase = data.phase === 'idle' ? '' : data.phase;
  // An old receipt must not restore a finished operation or replace a newer one.
  if (data.request != null) {
    if (data.request < latestRequest || (data.request === latestRequest && !progress?.phase)) return;
    if (progress?.phase === 'forwarded' && data.request === latestRequest && phase !== 'forwarded') return;
    latestRequest = data.request;
  }
  progress = {...data, phase};
  if (flash === 'offline') flash = '';
  if (data.operation && store.read('pending', {})[data.operation]?.case === activeCase) {
    store.patch('pending', data.operation);
    renderPending();
  }
  if (responseDraft && searchPhases.has(phase)) applyResponseDraft(null);
  else renderStatus();
  renderOptions();
}

function postToParent(message) {
  if (embedded && parentOrigin) window.parent.postMessage(message, parentOrigin);
}

function language() {
  t = translator(lang);
  document.documentElement.lang = lang;
  $('lang').value = lang;
  translatePage(t);
  for (const entry of $('history').querySelectorAll('article')) {
    entry.firstElementChild.textContent = t(entry.className);
    if (entry.className === 'tourist') entry.firstElementChild.append(' · ', t('sent'));
  }
  renderStatus();
  renderOptions();
  renderActions();
  renderNotices();
  renderPending();
  showCases(cases, activeCase, t);
  postToParent({type: 'viapol-language', lang});
}

function append(message) {
  if (!Number.isSafeInteger(message.id) || message.id <= cursor) return;
  const content = $('content');
  const follow = content.scrollHeight - content.scrollTop - content.clientHeight < 100;
  if (message.case != null && message.case !== activeCase) return;
  const element = messageElement(message, t);
  if (message.author === 'tourist') element.firstElementChild.append(' · ', t('sent'));
  $('history').insertBefore(element, $('status'));
  $('intro').hidden = true;
  cursor = message.id;
  if (follow) content.scrollTop = content.scrollHeight;
}

function applyResponseDraft(draft) {
  if (!draft || searchPhases.has(progress?.phase)) {
    responseDraft?.remove();
    responseDraft = null;
    renderStatus();
    return;
  }
  const content = $('content');
  const follow = content.scrollHeight - content.scrollTop - content.clientHeight < 100;
  if (responseDraft?.dataset.draft !== draft.id) {
    responseDraft?.remove();
    responseDraft = tag('article');
    responseDraft.className = 'ai';
    responseDraft.dataset.draft = draft.id;
    responseDraft.setAttribute('aria-live', 'off');
    responseDraft.append(tag('small', t('ai')), document.createTextNode(''));
    $('history').append(responseDraft);
    $('intro').hidden = true;
  }
  responseDraft.lastChild.textContent = draft.text;
  renderStatus();
  if (follow) content.scrollTop = content.scrollHeight;
}

function renderNotices() {
  $('notices').replaceChildren();
  if (activeCase == null) return;
  for (const [id] of notices) {
    if (id === activeCase) continue;
    const button = tag('button', t('staffReply') + id);
    button.className = 'secondary';
    button.onclick = () => switchCase(id);
    $('notices').append(button);
  }
}

function renderOptions() {
  const searching = searchPhases.has(progress?.phase);
  showOptions(searching ? [] : options, comparing, settings, selectionLang, translator(selectionLang),
    option => submit(`pick:${option.key}`, t('pick')), t);
}

function renderActions() {
  $('suggested-actions').replaceChildren();
  for (const item of suggestedActions) {
    if (typeof item.text !== 'string' || typeof item.action !== 'string') continue;
    const button = tag('button', item.text);
    button.className = 'secondary';
    const destination = /^\/switch ([1-9]\d*)$/.exec(item.action);
    button.onclick = destination
      ? () => switchCase(Number(destination[1]))
      : () => submit(item.action, item.text);
    $('suggested-actions').append(button);
  }
}

function caseQuery(id) {
  return id == null ? '' : `case=${encodeURIComponent(id)}`;
}

function historyUrl(id, after = 0) {
  return `/v1/history?after=${after}${id == null ? '' : '&' + caseQuery(id)}`;
}

function applySettings(values) {
  if (!values) return;
  settings = {...settings, ...values};
  store.write('settings', settings);
}

function applyHistory(history) {
  applySettings(history.settings);
  if (JSON.stringify(suggestedActions) !== JSON.stringify(history.actions || [])) {
    suggestedActions = history.actions || [];
    renderActions();
  }
  for (const message of history.messages) append(message);
  if (JSON.stringify(options) !== JSON.stringify(history.options || []) ||
      (history.selection_lang && selectionLang !== history.selection_lang)) {
    selectionLang = history.selection_lang || history.lang || lang;
    options = history.options || [];
    renderOptions();
  }
}

function stopStream() {
  clearTimeout(reconnectTimer);
  clearTimeout(refreshTimer);
  refreshTimer = null;
  currentStream?.abort();
  currentStream = null;
  applyResponseDraft(null);
}

function setActive(history) {
  const changed = activeCase !== history.case;
  if (changed) {
    stopStream();
    const previous = activeCase ?? store.read('activeCase');
    if (previous != null && previous !== history.case) $('text').value = '';
    activeCase = history.case;
    languageChange = null;
    if (history.lang && history.lang !== lang) saveLanguage();
    cursor = 0;
    options = [];
    suggestedActions = [];
    renderActions();
    comparing = false;
    progress = null;
    mode = null;
    latestRequest = 0;
    flash = '';
    $('history').replaceChildren($('status'));
    $('intro').hidden = false;
    notices.delete(activeCase);
    store.patch('notices', activeCase);
    store.write('activeCase', activeCase);
    renderOptions();
  }
  applyHistory(history);
  if (!currentStream) {
    mode = history.mode;
    if (history.progress) applyProgress(history.progress);
    applyResponseDraft(history.draft);
  }
  if (changed) {
    renderStatus();
    renderPending();
    renderNotices();
  }
  if (activeCase != null && !cases.includes(activeCase)) cases = [...cases, activeCase].sort((a,b) => a - b);
  showCases(cases, activeCase, t);
  if (activeCase != null && !currentStream && navigator.onLine) listen();
}

async function reloadCases() {
  if (!token) return;
  cases = await api.json('/v1/cases');
  showCases(cases, activeCase, t);
}

async function switchCase(id) {
  const revision = ++switchRevision;
  status('switching');
  try {
    await api.json(`/v1/cases/${id}`, {});
    const history = await api.json(historyUrl(id));
    if (revision !== switchRevision) return;
    setActive(history);
    status('');
    await reloadCases();
    await flushPending();
  } catch (error) {
    if (revision !== switchRevision) return;
    showCases(cases, activeCase, t);
    status([403, 404, 410].includes(error.status) ? 'unavailable' : 'offline');
  }
}

function deadline(item) {
  const hours = settings.pending_message_ttl_hours;
  return item.expiresAt ?? (item.createdAt + (Number.isFinite(hours) ? hours : 24) * hour);
}

function renderPending() {
  $('pending').replaceChildren();
  for (const item of Object.values(store.read('pending', {}))) {
    const visibleCase = activeCase ?? (token ? store.read('activeCase') : null);
    if ((item.case ?? null) !== visibleCase || !item.text) continue;
    const element = tag('article');
    element.append(tag('small', t('waiting')), document.createTextNode(item.label || item.text));
    $('pending').append(element);
  }
}

function expireLocalText() {
  clearTimeout(expiryTimer);
  let nextExpiry = Infinity;
  const now = Date.now();
  for (const [operation, item] of Object.entries(store.read('pending', {}))) {
    if (!item.text) continue;
    const remaining = deadline(item) - now;
    if (remaining > 0) {
      nextExpiry = Math.min(nextExpiry, remaining);
      continue;
    }
    const {text, label, ...receipt} = item;
    if (item.case == null) {
      // A message cannot have been sent before its case is assigned.
      store.patch('pending', operation);
      if (activeCase == null) status('expired');
    } else {
      store.patch('pending', operation, receipt);
    }
  }
  if (Number.isFinite(nextExpiry)) {
    expiryTimer = setTimeout(expireLocalText, Math.min(nextExpiry, 2_147_483_647));
  }
  renderPending();
}

async function flushPending() {
  expireLocalText();
  if (!navigator.onLine || flushing) return;
  if (!Object.keys(store.read('pending', {})).length) {
    if (languageChange) syncLanguage();
    return;
  }
  flushing = true;
  let id = activeCase;
  let sending;
  try {
    await ensureSession();
    id = activeCase;
    const records = Object.entries(store.read('pending', {}))
      .filter(([, item]) => item.case === id)
      .sort(([, a], [, b]) => a.createdAt - b.createdAt);
    for (const [operation] of records) {
      sending = operation;
      const receipt = () => api.json(`/v1/messages/${operation}?${caseQuery(id)}`);
      let {accepted} = await receipt();
      if (!accepted && languageChange) await syncLanguage();
      // The queued message may have expired or been acknowledged during either request.
      expireLocalText();
      const live = store.read('pending', {})[operation];
      if (!live || live.case !== id) continue;
      const sendable = live.text && Date.now() < deadline(live);
      if (!accepted && sendable) {
        if (activeCase !== id || languageChange || !navigator.onLine) return;
        try {
          accepted = (await api.json('/v1/messages', {
            text: live.text, lang: live.lang, separate_language: true, operation, case: id, context: live.context,
          })).accepted;
        } catch (error) {
          // The server may have accepted the message before the connection failed.
          if (error.status || !navigator.onLine || activeCase !== id) throw error;
          accepted = (await receipt()).accepted;
          if (!accepted) throw error;
        }
      }
      if (accepted || !sendable) {
        store.patch('pending', operation);
        if (!accepted && activeCase === id) status('expired');
        if (accepted && activeCase === id) scheduleRefresh();
      }
    }
  } catch (error) {
    if (error.status === 401) resetSession();
    else if (activeCase === id && (!sending || store.read('pending', {})[sending])) status('offline');
  } finally {
    flushing = false;
    renderPending();
    scheduleRefresh();
  }
}

async function ensureSession() {
  if (token && activeCase != null) return;
  if (!creatingSession) {
    creatingSession = (async () => {
      if (!token) {
        const session = await api.json('/v1/sessions', {lang, channel: role});
        token = session.token;
        store.write('token', token);
      }
      const history = await api.json(historyUrl(null));
      for (const [operation, item] of Object.entries(store.read('pending', {}))) {
        if (item.case == null) store.patch('pending', operation, {...item, case: history.case});
      }
      setActive(history);
    })().finally(() => { creatingSession = null; });
  }
  await creatingSession;
}

function submit(value, label, fromComposer = false) {
  const text = value.trim();
  if (!text) return;
  const id = activeCase ?? (token ? store.read('activeCase') : null);
  const createdAt = Date.now();
  store.patch('pending', operationId(), {text, label, lang, case: id, context, createdAt, expiresAt: deadline({createdAt})});
  if (fromComposer) $('text').value = '';
  status('');
  expireLocalText();
  $('content').scrollTop = $('content').scrollHeight;
  flushPending();
}

function scheduleRefresh() {
  if (refreshTimer || !token || activeCase == null) return;
  refreshTimer = setTimeout(() => {
    refreshTimer = null;
    refresh();
  }, 100);
}

async function refresh() {
  if (refreshing || !navigator.onLine || activeCase == null) return;
  const id = activeCase;
  const revision = streamRevision;
  refreshing = true;
  try {
    const history = await api.json(historyUrl(id, cursor));
    if (activeCase !== id || history.case !== id) return;
    if (revision !== streamRevision) {
      scheduleRefresh();
      return;
    }
    applyHistory(history);
    mode = history.mode;
    if (history.progress) applyProgress(history.progress);
    applyResponseDraft(history.draft);
  } catch {}
  finally { refreshing = false; }
}

function handleEvent(event, data) {
  streamRevision++;
  if (event === 'mode') {
    mode = data.mode;
    renderStatus();
  } else if (event === 'progress') {
    applyProgress(data);
  } else if (event === 'draft') {
    applyResponseDraft(data);
  } else if (event === 'notice') {
    noticeCursor = Math.max(noticeCursor, data.id);
    store.write('noticeCursor', noticeCursor);
    if (data.case !== activeCase && data.id > (notices.get(data.case) || 0)) {
      notices.set(data.case, data.id);
      store.patch('notices', data.case, data.id);
      renderNotices();
      reloadCases().catch(() => {});
    }
  } else if (event === 'message') {
    append(data);
    scheduleRefresh();
  } else if (event === 'expired') {
    stopStream();
    api.json(historyUrl(null)).then(setActive).catch(error => {
      if ([401, 410].includes(error.status)) resetSession();
    });
  }
}

async function listen() {
  if (currentStream || !token || activeCase == null || !navigator.onLine) return;
  const controller = new AbortController();
  const id = activeCase;
  currentStream = controller;
  try {
    const path = `/v1/events?${caseQuery(id)}&after=${cursor}&notice_after=${noticeCursor}`;
    await api.stream(path, controller.signal, (event, data) => {
      if (activeCase === id && currentStream === controller) handleEvent(event, data);
    });
  } catch (error) {
    if (!controller.signal.aborted) {
      if (error.status === 401) {
        resetSession();
        return;
      }
      status('offline');
    }
  } finally {
    if (currentStream === controller) {
      currentStream = null;
      applyResponseDraft(null);
      if (navigator.onLine) reconnectTimer = setTimeout(resume, reconnectDelay);
    }
  }
}

function resetSession() {
  switchRevision++;
  stopStream();
  $('text').value = '';
  store.write('token', null);
  store.write('activeCase', null);
  store.write('pending', {});
  store.write('noticeCursor', 0);
  store.write('notices', {});
  token = null;
  cases = [];
  options = [];
  notices.clear();
  noticeCursor = 0;
  setActive({case: null, messages: [], options: []});
  status('sessionEnded');
}

async function resume() {
  if (!navigator.onLine) return;
  try {
    if (token && activeCase == null) await ensureSession();
    else if (activeCase != null) await refresh();
    if (flash === 'offline') status('');
    await flushPending();
    if (token) reloadCases().catch(() => {});
    listen();
  } catch (error) {
    if ([401, 410].includes(error.status)) resetSession();
    else {
      status('offline');
      clearTimeout(reconnectTimer);
      reconnectTimer = setTimeout(resume, reconnectDelay);
    }
  }
}

function saveLanguage() {
  if (activeCase != null && token) {
    languageChange = {lang, case: activeCase};
    syncLanguage();
  }
}

function syncLanguage() {
  if (savingLanguage) return savingLanguage;
  savingLanguage = (async () => {
    while (languageChange && navigator.onLine) {
      const change = languageChange;
      try {
        const receipt = await api.json('/v1/language', change);
        if (receipt?.case !== change.case || receipt.lang !== change.lang) throw new Error('Invalid language receipt');
        if (change === languageChange) {
          languageChange = null;
          scheduleRefresh();
        }
      } catch {
        if (change !== languageChange) continue;
        // Keep the choice pending. A later flush will retry before sending text.
        status('offline');
        break;
      }
    }
  })().finally(() => { savingLanguage = null; });
  return savingLanguage;
}

$('lang').onchange = () => {
  lang = $('lang').value;
  store.write('lang', lang);
  language();
  saveLanguage();
};
$('case-switch').onchange = () => switchCase(Number($('case-switch').value));
$('compose').onsubmit = event => {
  event.preventDefault();
  submit($('text').value, undefined, true);
};
$('call').onclick = () => submit(t('askStaff'));
$('comparison-toggle').onclick = () => {
  comparing = !comparing;
  renderOptions();
};
$('minimize').hidden = !embedded;
$('minimize').onclick = () => postToParent({type: 'viapol-close'});
document.addEventListener('keydown', event => {
  if (embedded && event.key === 'Escape') postToParent({type: 'viapol-close'});
});
window.addEventListener('message', event => {
  if (!embedded || !parentOrigin || event.origin !== parentOrigin || event.source !== window.parent) return;
  if (event.data?.type === 'viapol-embed-state') {
    const officialPage = pageUrl(event.data.context);
    if (officialPage) {
      const url = new URL(officialPage);
      context = url.origin + url.pathname;
    } else context = null;
    if (event.data.open === true) $('text').focus();
    else $('text').value = '';
  }
});
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') resume();
});
window.addEventListener('online', () => {
  saveLanguage();
  resume();
});
window.addEventListener('offline', () => {
  stopStream();
  status('offline');
});

applySettings(settings);
language();
$('lang').disabled = false;
expireLocalText();
document.body.dataset.ready = '';
postToParent({type: 'viapol-ready'});
if (token || Object.keys(store.read('pending', {})).length) resume();
setInterval(() => {
  if (navigator.onLine) flushPending();
}, 3000);

if (isSecureContext && 'serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
