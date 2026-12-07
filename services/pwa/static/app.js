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
const api = createClient(runtime.api, () => token);
const reconnectDelay = 1500;
const hour = 3_600_000;
let token = store.read('token');
let activeCase = null;
let cases = [];
let lang = store.read('lang', 'ru') === 'en' ? 'en' : 'ru';
let t = translator(lang);
let settings = store.read('settings', {});
let options = [];
let manualMode = false;
let suggestedActions = [];
let cursor = 0;
let noticeCursor = store.read('noticeCursor', 0);
let comparing = false;
let visible = !embedded;
let context = null;
let currentStream;
let pendingLink;
let flash = '';
let progress = null;
let responseDraft;
let creatingSession;
let sending = false;
let flushing = false;
let refreshing = false;
let reconnectTimer;
let refreshTimer;
let receiptTimer;
let checkingLink = false;
const notices = new Map(Object.entries(store.read('notices', {})).map(([id, value]) => [Number(id), value]));

function status(key) {
  flash = key;
  renderStatus();
}

function renderStatus() {
  const notice = !store.persistent ? 'storageUnavailable' : '';
  const combineResult = ['combinedCases', 'combinedConflict', 'combineUnavailable'].includes(flash);
  const label = (combineResult && progress?.phase) || flash || progress?.phase || notice;
  $('status').textContent = label ? t(label) : '';
}

function applyProgress(data) {
  const phase = data.phase === 'idle' ? '' : data.phase;
  progress = {...data, phase};
  if (flash === 'offline' || (flash === 'sent' && phase && phase !== 'queued')) flash = '';
  renderStatus();
}

function postToParent(message) {
  if (embedded && parentOrigin) window.parent.postMessage(message, parentOrigin);
}

function language() {
  t = translator(lang);
  document.documentElement.lang = lang;
  $('lang').value = lang;
  translatePage(t);
  const selectedTarget = $('target').value;
  $('target').replaceChildren();
  for (const target of ['telegram', 'pwa', 'widget'].filter(value => value !== role)) {
    const option = tag('option', t(target));
    option.value = target;
    $('target').append(option);
  }
  if (selectedTarget) $('target').value = selectedTarget;
  for (const entry of $('history').children) entry.firstElementChild.textContent = t(entry.className);
  renderStatus();
  renderOptions();
  renderActions();
  renderNotices();
  renderPending();
  showCases(cases, activeCase, t);
  postToParent({type: 'viapol-language', lang});
}

function setPanel(button, panel, open) {
  $(panel).hidden = !open;
  $(button).setAttribute('aria-expanded', String(open));
}

function showLinkPanel() {
  setPanel('manual', 'params', false);
  setPanel('links', 'channel-panel', true);
}

function append(message) {
  if (!Number.isSafeInteger(message.id) || message.id <= cursor) return;
  const content = $('content');
  const follow = content.scrollHeight - content.scrollTop - content.clientHeight < 100;
  const element = messageElement(message, t);
  $('history').insertBefore(element, responseDraft || null);
  $('intro').hidden = true;
  cursor = message.id;
  if (['staff', 'admin'].includes(message.author)) observer.observe(element);
  if (follow) content.scrollTop = content.scrollHeight;
}

function applyResponseDraft(draft) {
  if (!draft) {
    responseDraft?.remove();
    responseDraft = null;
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
  showOptions(options, comparing, settings, lang, t, option => submit(`pick:${option.key}`));
}

function renderActions() {
  $('suggested-actions').replaceChildren();
  for (const item of suggestedActions) {
    if (typeof item.text !== 'string' || typeof item.action !== 'string') continue;
    const button = tag('button', item.text);
    button.className = 'secondary';
    button.onclick = () => submit(item.action, item.text);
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
  $('manual').hidden = settings.allow_mode_switch === false;
  if ($('manual').hidden) setPanel('manual', 'params', false);
  $('assistant-mode').hidden = !manualMode || $('manual').hidden;
}

function applyHistory(history) {
  if (typeof history.manual === 'boolean') manualMode = history.manual;
  applySettings(history.settings);
  if (JSON.stringify(suggestedActions) !== JSON.stringify(history.actions || [])) {
    suggestedActions = history.actions || [];
    renderActions();
  }
  for (const message of history.messages) append(message);
  if (JSON.stringify(options) !== JSON.stringify(history.options || [])) {
    options = history.options || [];
    renderOptions();
  }
}

function stopStream() {
  clearTimeout(reconnectTimer);
  clearTimeout(refreshTimer);
  currentStream?.abort();
  currentStream = null;
  applyResponseDraft(null);
}

function setActive(history) {
  const changed = activeCase !== history.case;
  if (changed) {
    stopStream();
    activeCase = history.case;
    cursor = 0;
    options = [];
    suggestedActions = [];
    renderActions();
    comparing = false;
    progress = null;
    observer.disconnect();
    $('history').replaceChildren();
    $('intro').hidden = false;
    notices.delete(activeCase);
    store.patch('notices', activeCase);
    store.write('activeCase', activeCase);
    renderOptions();
  }
  applyHistory(history);
  if (!currentStream) {
    if (history.progress) applyProgress(history.progress);
    applyResponseDraft(history.draft);
  }
  if (changed) {
    renderStatus();
    restoreDraft();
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
  try {
    await api.json(`/v1/cases/${id}`, {});
    setActive(await api.json(historyUrl(id)));
    status('');
    await reloadCases();
    await flushPending();
  } catch { status('offline'); }
}

function expired(item, key) {
  const hours = settings[key];
  return Date.now() - item.createdAt >= (Number.isFinite(hours) ? hours : 24) * hour;
}

function draftKey() { return activeCase == null ? 'new' : String(activeCase); }

function restoreDraft() {
  const key = draftKey();
  const draft = store.read('drafts', {})[key];
  $('text').value = draft && !expired(draft, 'draft_ttl_hours') ? draft.text : '';
  if (draft && !$('text').value) store.patch('drafts', key);
}

function draftChanged() {
  const text = $('text').value;
  store.patch('drafts', draftKey(), text ? {text, createdAt: Date.now()} : undefined);
}

function renderPending() {
  $('pending').replaceChildren();
  for (const item of Object.values(store.read('pending', {}))) {
    if (item.case !== activeCase || !item.text) continue;
    const element = tag('article');
    element.append(tag('small', t('waiting')), document.createTextNode(item.label || item.text));
    $('pending').append(element);
  }
}

function expireLocalText() {
  for (const [id, item] of Object.entries(store.read('pending', {}))) {
    if (!item.text || !expired(item, 'pending_message_ttl_hours')) continue;
    const {text, label, ...receipt} = item;
    store.patch('pending', id, receipt);
  }
  for (const [id, draft] of Object.entries(store.read('drafts', {}))) {
    if (expired(draft, 'draft_ttl_hours')) {
      store.patch('drafts', id);
      if (id === draftKey() && $('text').value === draft.text) $('text').value = '';
    }
  }
  renderPending();
}

async function flushPending() {
  expireLocalText();
  if (!token || !navigator.onLine || activeCase == null || flushing) return;
  const id = activeCase;
  const records = Object.entries(store.read('pending', {}))
    .filter(([, item]) => item.case === id)
    .sort(([, a], [, b]) => a.createdAt - b.createdAt);
  if (!records.length) return;
  flushing = true;
  try {
    for (const [operation, item] of records) {
      // Check expiry again after a preceding network request.
      const live = store.read('pending', {})[operation];
      if (!live) continue;
      let accepted = (await api.json(`/v1/messages/${operation}?${caseQuery(id)}`)).accepted;
      const sendable = live.text && !expired(live, 'pending_message_ttl_hours');
      if (!accepted && sendable) {
        accepted = (await api.json('/v1/messages', {
          text: live.text, lang: live.lang, operation, case: id, context: live.context, mode: live.mode,
        })).accepted;
      }
      if (accepted || !sendable) {
        store.patch('pending', operation);
        if (!accepted && activeCase === id) status('expired');
        if (accepted && activeCase === id && (!progress?.phase || progress.phase === 'queued')) {
          status('sent');
          setTimeout(() => { if (flash === 'sent') status(''); }, reconnectDelay);
        }
      }
    }
  } catch {
    if (activeCase === id) status('waiting');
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
      setActive(await api.json(historyUrl(null)));
    })().finally(() => { creatingSession = null; });
  }
  await creatingSession;
}

async function submit(value, label, fromComposer = false, mode) {
  const text = value.trim();
  if (!text || sending) return;
  if (!navigator.onLine) {
    if (fromComposer) draftChanged();
    status('draft');
    return;
  }
  const initialDraft = draftKey();
  sending = true;
  $('send').disabled = true;
  try {
    await ensureSession();
    const operation = operationId();
    // Persist before transmission: retries stay in the original case.
    store.patch('pending', operation, {text, label, lang, case: activeCase, context, mode, createdAt: Date.now()});
    if (fromComposer) {
      store.patch('drafts', initialDraft);
      store.patch('drafts', draftKey());
      $('text').value = '';
    }
    status('');
    renderPending();
    $('content').scrollTop = $('content').scrollHeight;
    await flushPending();
  } catch {
    if (fromComposer) {
      $('text').value = value;
      draftChanged();
    }
    status(fromComposer ? 'draft' : 'offline');
  } finally {
    sending = false;
    $('send').disabled = false;
  }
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
  const previousProgress = progress;
  refreshing = true;
  try {
    const history = await api.json(historyUrl(id, cursor));
    if (activeCase === id) {
      applyHistory(history);
      if (!currentStream && progress === previousProgress) {
        if (history.progress) applyProgress(history.progress);
        applyResponseDraft(history.draft);
      }
    }
  } catch {}
  finally { refreshing = false; }
}

function handleEvent(event, data) {
  if (event === 'progress') {
    applyProgress(data);
  } else if (event === 'draft') {
    applyResponseDraft(data);
  } else if (event === 'notice') {
    noticeCursor = Math.max(noticeCursor, data.id);
    store.write('noticeCursor', noticeCursor);
    if (data.case !== activeCase && data.id > (notices.get(data.case) || 0)
        && !store.read('receipts', {})[data.id] && !store.read('seen', {})[data.id]) {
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
    api.json(historyUrl(null)).then(setActive).catch(resetSession);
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
  stopStream();
  store.write('token', null);
  store.write('activeCase', null);
  store.write('pending', {});
  store.write('drafts', {});
  store.write('receipts', {});
  store.write('noticeCursor', 0);
  store.write('notices', {});
  clearLinkClaim();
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
  if (token) {
    try {
      if (activeCase == null) {
        // Active case in the API may have changed via Telegram while this tab was closed.
        setActive(await api.json(historyUrl(null)));
      } else {
        await refresh();
      }
      if (flash === 'offline' || flash === 'waiting') status('');
      await flushPending();
      flushReceipts();
      reloadCases().catch(() => {});
      listen();
    } catch (error) {
      if (error.status === 401) resetSession();
      else {
        status('offline');
        clearTimeout(reconnectTimer);
        reconnectTimer = setTimeout(resume, reconnectDelay);
      }
    }
  }
  checkForConfirmation();
}

function verifyVisibility(element) {
  if (!visible || document.visibilityState !== 'visible' || !element.isConnected || activeCase == null) return;
  const id = Number(element.dataset.id);
  const records = store.read('receipts', {});
  if (records[id] || store.read('seen', {})[id]) {
    observer.unobserve(element);
    return;
  }
  const now = new Date();
  store.patch('receipts', id, {
    case: activeCase, channel: role, shown_at: now.toISOString(), offset_minutes: -now.getTimezoneOffset(),
  });
  observer.unobserve(element);
  flushReceipts();
}

const observer = new IntersectionObserver(entries => {
  for (const entry of entries) {
    if (entry.isIntersecting && entry.intersectionRatio > 0) verifyVisibility(entry.target);
  }
}, {root: $('content'), threshold: [0, .001]});

function observeVisibleMessages() {
  if (!visible || document.visibilityState !== 'visible') return;
  for (const element of $('history').querySelectorAll('.staff, .admin')) {
    observer.unobserve(element);
    observer.observe(element);
  }
}

function flushReceipts() {
  if (!navigator.onLine || !token || receiptTimer) return;
  receiptTimer = setTimeout(async () => {
    try {
      for (const [id, payload] of Object.entries(store.read('receipts', {}))) {
        try {
          await api.json(`/v1/messages/${id}/seen`, payload);
          store.patch('seen', id, true);
          store.patch('receipts', id);
        } catch (error) {
          if ([403, 404, 410].includes(error.status)) store.patch('receipts', id);
        }
      }
    } finally { receiptTimer = null; }
  }, 100);
}

function clearLinkClaim() {
  pendingLink = null;
  $('claim-details').hidden = true;
  $('claim-code').value = '';
}

async function checkForConfirmation() {
  if (!navigator.onLine || !token || !pendingLink || checkingLink) return;
  const link = pendingLink;
  checkingLink = true;
  try {
    const result = await api.json('/v1/links/status', {token: link, target: role});
    if (!result.confirmed || pendingLink !== link) return;
    const nextHistory = await api.json(historyUrl(result.case));
    if (pendingLink !== link) return;
    clearLinkClaim();
    setActive(nextHistory);
    status('linked');
    reloadCases().catch(() => {});
  } catch (error) {
    if (pendingLink === link && error.status === 410) {
      clearLinkClaim();
      status('linkInvalid');
    }
  } finally {
    checkingLink = false;
  }
}

async function claimIncoming(raw) {
  if (!raw) return;
  try {
    await ensureSession();
    const result = await api.json('/v1/links/claim', {token: raw, target: role});
    pendingLink = raw;
    $('claim-code').value = result.code;
    $('claim-details').hidden = false;
    showLinkPanel();
    history.replaceState(null, '', location.pathname + location.search);
  } catch (error) {
    status(error.status === 410 ? 'linkInvalid' : 'offline');
  }
}

$('lang').onchange = () => {
  lang = $('lang').value;
  store.write('lang', lang);
  language();
};
$('case-switch').onchange = async () => {
  const choice = $('case-switch').value;
  if (!choice.startsWith('combine:')) {
    await switchCase(Number(choice));
    return;
  }
  const original = activeCase;
  const target = Number(choice.slice('combine:'.length));
  showCases(cases, activeCase, t);
  try {
    const result = await api.json(`/v1/cases/${target}/combine?source=${original}`, {});
    if (activeCase !== original || result.case !== original) return;
    const history = await api.json(historyUrl(original));
    if (activeCase !== original) return;
    setActive(history);
    status(history.actions.some(action => action.action.startsWith('keep:')) ? 'combinedConflict' : 'combinedCases');
  } catch {
    if (activeCase === original) status('combineUnavailable');
  }
};
$('text').oninput = draftChanged;
$('compose').onsubmit = event => {
  event.preventDefault();
  submit($('text').value, undefined, true);
};
$('manual').onclick = () => {
  setPanel('links', 'channel-panel', false);
  setPanel('manual', 'params', $('params').hidden);
};
$('params').onsubmit = event => {
  event.preventDefault();
  const size = $('size').value;
  const group = lang === 'en' ? `${size} people` : `нас ${size}`;
  submit(`[${group}] ${$('day').value} ${$('wishes').value}`, undefined, false, 'manual');
  setPanel('manual', 'params', false);
};
$('assistant-mode').onclick = () => submit(t('resumeAssistant'), undefined, false, 'ai');
$('call').onclick = () => submit(t('askStaff'));
$('links').onclick = () => {
  if ($('channel-panel').hidden) showLinkPanel();
  else setPanel('links', 'channel-panel', false);
};
$('link-create').onsubmit = async event => {
  event.preventDefault();
  const target = $('target').value;
  const anchor = $('target-link');
  anchor.hidden = true;
  try {
    await ensureSession();
    const result = await api.json('/v1/links', {target, case: activeCase});
    const url = new URL(result.url);
    if (!['https:', 'http:'].includes(url.protocol)) throw new Error('Invalid channel URL');
    anchor.href = url.href;
    anchor.hidden = false;
    status('linkPending');
    anchor.focus();
  } catch (error) { status(error.status === 422 ? 'linkUnavailable' : 'offline'); }
};
$('link-confirm').onsubmit = async event => {
  event.preventDefault();
  try {
    await ensureSession();
    await api.json('/v1/links/confirm', {code: $('confirm-code').value.trim()});
    $('confirm-code').value = '';
    $('target-link').hidden = true;
    status('linked');
  } catch (error) { status(error.status === 410 ? 'linkInvalid' : 'offline'); }
};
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
    visible = event.data.open === true;
    const officialPage = pageUrl(event.data.context);
    if (officialPage) {
      const url = new URL(officialPage);
      context = url.origin + url.pathname;
    } else context = null;
    if (visible) {
      $('text').focus();
      observeVisibleMessages();
    }
  }
});
document.addEventListener('visibilitychange', observeVisibleMessages);
window.addEventListener('online', resume);
window.addEventListener('offline', () => {
  stopStream();
  status('offline');
});

applySettings(settings);
language();
$('lang').disabled = false;
restoreDraft();
expireLocalText();
document.body.dataset.ready = '';
postToParent({type: 'viapol-ready'});
const incoming = new URLSearchParams(location.hash.slice(1)).get('continue');
if (incoming) claimIncoming(incoming);
else if (token) resume();
setInterval(() => {
  expireLocalText();
  if (navigator.onLine) {
    checkForConfirmation();
    flushPending();
    flushReceipts();
  }
}, 3000);

if (isSecureContext && 'serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(() => {});
}
