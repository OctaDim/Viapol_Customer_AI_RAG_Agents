import {formatDate, pageUrl} from './client.js';

export const $ = id => document.getElementById(id);

export function tag(name, content) {
  const element = document.createElement(name);
  if (content !== undefined) element.textContent = content;
  return element;
}

export function translatePage(t) {
  for (const element of document.querySelectorAll('[data-copy]')) {
    element.textContent = t(element.dataset.copy);
  }
  document.title = `${t('title')} · ${t('brand')}`;
  $('text').placeholder = t('placeholder');
  $('history').setAttribute('aria-label', t('history'));
  $('notices').setAttribute('aria-label', t('notices'));
  $('case-switch').setAttribute('aria-label', t('cases'));
  $('comparison').setAttribute('aria-label', t('compare'));
}

export function messageElement(message, t) {
  const element = tag('article');
  element.className = message.author;
  element.dataset.id = message.id;
  element.append(tag('small', t(message.author)), document.createTextNode(message.body));
  return element;
}

export function showCases(cases, activeCase, t) {
  const control = $('case-switch');
  control.hidden = cases.length < 2;
  control.replaceChildren();
  for (const id of cases) {
    const option = tag('option', t('case') + id);
    option.value = id;
    control.append(option);
  }
  control.value = activeCase ?? '';
}

function fareDetails(estimate, t) {
  if (!estimate) return '';
  const messages = {unknown: 'fareUnknown', above_budget: 'fareAboveBudget', within_budget: 'fareWithinBudget'};
  const basis = estimate.basis === 'person' ? 'farePerson' : 'fareGroup';
  return [
    estimate.amount && estimate.basis && `${t(basis)} ${estimate.amount} ${estimate.currency}`,
    estimate.budget && `${t('fareBudget')} ${estimate.budget.amount} ${estimate.budget.currency}`,
    (estimate.budget || !estimate.amount) && messages[estimate.status] && t(messages[estimate.status]),
  ].filter(Boolean).join(' · ');
}

function partyAvailability(option, t) {
  const labels = {available: 'partyAvailable', unavailable: 'partyUnavailable', unknown: 'partyUnknown'};
  return (option.party_availability || []).map(group =>
    `${t('partyFor')} ${group.people}: ${t(labels[group.status])}`);
}

function fareRows(option, t) {
  const groups = option.party_availability || [];
  if (!groups.length) return [fareDetails(option.cost_estimate, t)].filter(Boolean);
  return groups.filter(group => group.cost_estimate).map(group =>
    `${t('partyFor')} ${group.people}: ${fareDetails(group.cost_estimate, t)}`);
}

export function showOptions(options, compare, settings, lang, t, pick, ui = t) {
  const list = $('options');
  $('choices').hidden = !options.length;
  $('comparison-toggle').hidden = options.length < 2;
  $('comparison-toggle').setAttribute('aria-pressed', String(compare));
  const comparison = $('comparison');
  comparison.hidden = !compare || options.length < 2;
  comparison.replaceChildren();
  if (!comparison.hidden) {
    const table = tag('table');
    const titles = tag('tr');
    titles.append(tag('th', t('compare')));
    for (const option of options) {
      const title = tag('th', option.title);
      title.scope = 'col';
      titles.append(title);
    }
    table.append(titles);
    const columns = [
      ['itinerary', option => option.route],
      ['date', option => formatDate(option.date, lang)],
      ['duration', option => option.duration_days],
      ['price', option => [option.price, ...fareRows(option, t)].filter(Boolean).join(' · ')],
      ['seats', option => [option.seats, ...partyAvailability(option, t)].filter(Boolean).join(' · ')],
    ];
    for (const [key, value] of columns) {
      const row = tag('tr');
      const label = tag('th', t(key));
      label.scope = 'row';
      row.append(label);
      for (const option of options) row.append(tag('td', value(option) || t('unknown')));
      table.append(row);
    }
    comparison.append(table);
  }
  list.replaceChildren();
  for (const option of options) {
    const card = tag('article');
    const photo = pageUrl(option.photo);
    if (photo) {
      const img = tag('img');
      img.alt = '';
      img.loading = 'lazy';
      img.src = photo;
      img.onerror = () => img.remove();
      card.append(img);
    }
    card.append(tag('h3', option.title), tag('p', option.route),
      tag('p', [formatDate(option.date, lang), option.price || t('unknown')].filter(Boolean).join(' · ')));
    if (option.seats || option.checked) {
      card.append(tag('small', [
        option.seats ? `${t('seats')}: ${option.seats}` : '',
        option.checked ? `${t('checked')}: ${formatDate(option.checked, lang)}` : '',
      ].filter(Boolean).join(' · ')));
    }
    for (const group of partyAvailability(option, t)) card.append(tag('p', group));
    for (const fare of fareRows(option, t)) card.append(tag('p', fare));
    const select = tag('button', ui('pick'));
    select.type = 'button';
    select.addEventListener('click', () => pick(option));
    card.append(select);
    const url = pageUrl(option.url);
    if (settings.show_website_link && url) {
      const link = tag('a', ui('original'));
      link.href = url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      card.append(' ', link);
    }
    for (const advantage of option.advantages || []) card.append(tag('p', advantage));
    list.append(card);
    for (const fact of option.after_cards || []) list.append(tag('p', fact));
  }
}
