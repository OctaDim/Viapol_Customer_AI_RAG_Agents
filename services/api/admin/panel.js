const id = name => document.getElementById(name);
const content = id('content');
const dialog = id('preview');
const state = { section: 'settings', config: null, draft: null, csrf: null };
const buttons = Array.from(document.querySelectorAll('nav button'));

function element(tag, text, attributes = {}) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  for (const [name, val] of Object.entries(attributes)) node.setAttribute(name, val);
  return node;
}

function addButton(parent, text, action, kind = '') {
  const button = element('button', text, {type: 'button', class: kind});
  button.onclick = () => guarded(action, button);
  parent.append(button);
  return button;
}

function showStatus(text, error = false, area = id('status')) {
  area.textContent = text;
  area.toggleAttribute('data-error', error);
}

async function guarded(action, button) {
  if (button) button.disabled = true;
  try {
    return await action();
  } catch (error) {
    showStatus(error.message, true, dialog.open ? id('preview-status') : id('status'));
  } finally {
    if (button) button.disabled = false;
  }
}

async function api(path, data, method = data === undefined ? 'GET' : 'POST', headers = {}) {
  const protection = method !== 'GET' && state.csrf ? {'X-CSRF-Token': state.csrf} : {};
  const response = await fetch('/admin/' + path, {
    method, cache: 'no-store',
    body: data === undefined ? undefined : JSON.stringify(data),
    headers: {...headers, ...protection, ...(data === undefined ? {} : {'Content-Type': 'application/json'})},
  });
  if (response.status === 204) return null;
  let body;
  try {
    body = await response.json();
  } catch {
    throw new Error('Нет ответа от панели');
  }
  if (!response.ok) {
    if (response.status === 401 && path !== 'session') showLogin();
    const error = new Error(typeof body.detail === 'string' ? body.detail : 'Не удалось выполнить операцию');
    error.status = response.status;
    error.detail = body.detail;
    throw error;
  }
  return body;
}

function format(value) {
  return value === null || value === undefined ? '—' :
    typeof value === 'string' ? value : JSON.stringify(value);
}

const dateTime = value => value ? new Date(value).toLocaleString('ru-RU') : '—';
const actions = () => element('div', undefined, {class: 'actions'});
const card = () => element('div', undefined, {class: 'card'});
const grid = () => element('div', undefined, {class: 'grid'});
const label = (text, input, help = '', inline = false) => {
  const node = element('label', undefined, {class: inline ? 'inline' : ''});
  node.append(document.createTextNode(text), input);
  if (help) node.append(element('small', help));
  return node;
};
const input = (value, type = 'text') => {
  const node = element('input', undefined, {type});
  if (type === 'checkbox') node.checked = !!value;
  else node.value = value ?? '';
  return node;
};

function showChanges(result, request) {
  state.draft = result.can_apply && result.preview ? {...request, revision: result.revision, preview: result.preview} : null;
  id('preview-mode').textContent = ({merge: 'Обновление переданных значений', replace: 'Полная замена', restore: 'Восстановление версии'})[result.mode];
  const names = {add: 'Добавление', change: 'Изменение', same: 'Совпадает', delete: 'Удаление', conflict: 'Конфликт'};
  id('changes').replaceChildren(...result.changes.map(item => {
    const row = element('tr');
    for (const value of [item.key, names[item.action], format(item.old), format(item.new), item.reason || ''])
      row.append(element('td', value));
    return row;
  }));
  id('password-field').hidden = !state.draft;
  id('confirm').password.value = '';
  id('apply').hidden = !state.draft;
  showStatus(state.draft ? '' : 'Применение недоступно для этого сравнения.', !state.draft, id('preview-status'));
  if (!dialog.open) dialog.showModal();
}

async function compare(request) {
  showChanges(await api('preview', {revision: state.config.revision, ...request}), request);
}

id('close-preview').onclick = () => dialog.close();
id('confirm').onsubmit = event => {
  event.preventDefault();
  guarded(async () => {
    if (!state.draft) return;
    try {
      const result = await api('apply', {...state.draft, password: event.target.password.value});
      dialog.close();
      await render();
      showStatus(result.changed ? 'Сохранена версия ' + result.revision : 'Настройки уже совпадают');
    } catch (error) {
      if (error.status !== 409 || !error.detail?.changes) throw error;
      showChanges(error.detail, state.draft);
      showStatus('Данные изменились после сравнения. Проверьте текущий список.', true, id('preview-status'));
    }
  }, id('apply'));
};

const sectionNames = {
  transport: 'Доставка и соединения', web: 'Источники веб-интерфейсов', models: 'Модели',
  privacy: 'Обезличивание', staff: 'Сотрудники', team: 'Команда', source: 'Каталог Виаполя',
  airflow: 'Airflow', channels: 'Адреса каналов', scheduler: 'Плановые операции',
  backup: 'Резервные копии', knowledge_base: 'База знаний', itinerary: 'Подбор поездок',
  telegram_delivery: 'Повторы доставки Telegram', telegram_ingress: 'Обработка Telegram',
  conversation: 'Переписка', catalog: 'Обновление каталога', handoff: 'Передача сотруднику',
  timeouts: 'Время обработки реплики и ожидания внешних сервисов',
  generation: 'Генерация ответов моделей',
};
const fieldNames = {
  'models.primary.name': 'Имя основной модели',
  'models.primary.url': 'URL основного провайдера',
  'models.fallback.name': 'Имя резервной модели',
  'models.fallback.url': 'URL резервного провайдера',
  'models.controller.name': 'Имя контроллера приватности',
  after_hours_extra_wait_minutes: 'Прибавка к сроку после открытия',
  tourist_inactivity_minutes: 'Ожидание ответа туриста',
  inactivity_allow_phone: 'Передавать при наличии телефона туриста',
  inactivity_allow_telegram_username: 'Передавать при наличии Telegram-логина туриста',
  quoted_wait_minutes: 'Срок ответа туристу',
  telegram_ids: 'Telegram ID сотрудников',
  administrator_telegram_ids: 'Telegram ID администраторов',
  interval_minutes: 'Интервал запуска',
  retention_days: 'Хранение резервной копии',
  webhook_url: 'Публичный HTTPS-адрес webhook',
  min_gap_minutes: 'Минимальный интервал между экскурсиями',
  recommended_options: 'Максимальное число вариантов в подборке',
  dialogue_mcp_calls: 'Лимит вызовов MCP на реплику',
  dialogue_model_calls: 'Лимит обращений к диалоговой модели',
  dialogue_parallel_reads: 'Одновременные чтения для одной реплики',
  dialogue_repairs: 'Исправления одного шага',
  dialogue_repeats: 'Повторы предложения без новых данных',
  viapol_website_seconds: 'Чтение одной страницы каталога',
  dialogue_save_seconds: 'Резерв на сохранение ответа',
  dialogue_progress_seconds: 'Обновление статуса',
  dialogue_detail_seconds: 'Сообщение об этапе проверки',
  dialogue_wait_seconds: 'Сообщение о продолжении проверки',
  dialogue_finish_seconds: 'Приоритет завершения ответа',
  dialogue_turn_seconds: 'Общий срок обработки реплики',
  dialogue_data_seconds: 'Срок получения данных в пределах реплики',
  llm_primary_seconds: 'Основная модель',
  llm_fallback_seconds: 'Резервная модель',
  llm_privacy_controller_seconds: 'Проверка одного фрагмента контроллером',
  controller_max_tokens: 'Лимит токенов контроллера',
  intent_max_tokens: 'Лимит токенов разбора намерений',
  semantic_max_tokens: 'Лимит токенов смысловой проверки',
  reply_max_tokens: 'Лимит токенов ответа или перевода',
  semantic_effort: 'Уровень рассуждений при смысловой проверке',
  openai_primary_effort: 'OpenAI · основная модель',
  openai_fallback_effort: 'OpenAI · резервная модель',
  openai_controller_effort: 'OpenAI · контроллер приватности',
  photo_caption_characters: 'Максимальная длина подписи к фото в Telegram',
};
const fieldHelp = {
  'models.controller.name': 'Использует URL и ключ основного провайдера.',
  semantic_effort: 'Укажите model для уровня выбранной модели или задайте поддерживаемый уровень отдельно (none, low, medium, high).',
  openai_primary_effort: 'Уровень рассуждений (low, medium, high, xhigh).',
  openai_fallback_effort: 'Уровень рассуждений (low, medium, high, xhigh).',
  openai_controller_effort: 'Уровень рассуждений (none, low, medium, high, xhigh).',
  llm_fallback_seconds: 'Этот интервал резервируется до вызова основной модели.',
  photo_caption_characters: 'При превышении лимита бот отправляет фото с краткой подписью, затем полный текст. · символы',
};

function* entries(tree, path = []) {
  for (const [key, value] of Object.entries(tree)) {
    const current = [...path, key];
    if (value && !Array.isArray(value) && typeof value === 'object') yield* entries(value, current);
    else yield [current, value];
  }
}

function setValue(tree, [key, ...rest], value) {
  if (!rest.length) tree[key] = value;
  else setValue(tree[key] ||= {}, rest, value);
}

function settingInput(path, value) {
  const key = path.at(-1), boolean = typeof value === 'boolean', numeric = typeof value === 'number';
  const field = input(Array.isArray(value) ? JSON.stringify(value) : value,
    boolean ? 'checkbox' : numeric ? 'number' : 'text');
  if (numeric) field.step = 'any';
  const unit = key.endsWith('_seconds') ? 'секунды' : key.endsWith('_minutes') ? 'минуты' :
    key.endsWith('_hours') ? 'часы' : key.endsWith('_days') ? 'дни' : '';
  const fullKey = path.join('.');
  const name = fieldNames[fullKey] || [...path.slice(1, -1), fieldNames[key] || key].join(' · ');
  const info = [fieldHelp[fullKey] || fieldHelp[key], unit, Array.isArray(value) ? 'список JSON' : '', fullKey]
    .filter(Boolean).join(' · ');
  const read = () => {
    if (boolean) return field.checked;
    if (Array.isArray(value)) {
      try {
        return JSON.parse(field.value);
      } catch {
        throw Error('Проверьте формат списка для ' + name);
      }
    }
    if (numeric) {
      if (!Number.isFinite(field.valueAsNumber)) throw Error('Укажите число для ' + name);
      return field.valueAsNumber;
    }
    return field.value;
  };
  return {node: label(name, field, info, boolean), read};
}

async function settings() {
  for (const [section, tree] of Object.entries(state.config.values)) {
    if (['work_calendar', 'company_facts'].includes(section)) continue;
    const details = element('details');
    details.append(element('summary', sectionNames[section] || section));
    const fields = grid(), controls = actions(), values = [];
    for (const [path, value] of entries(tree, [section])) {
      const field = settingInput(path, value);
      values.push({path, value, read: field.read});
      fields.append(field.node);
    }
    addButton(controls, 'Сравнить изменения', async () => {
      const patch = {};
      for (const {path, value, read} of values) {
        const next = read();
        if (JSON.stringify(value) !== JSON.stringify(next)) setValue(patch, path, next);
      }
      if (!Object.keys(patch).length) throw Error('Изменений нет');
      await compare({patch});
    });
    details.append(fields, controls);
    content.append(details);
  }
}

async function telegram() {
  const receiver = await api('telegram');
  const bot = element('select'), form = card(), settings = grid(), controls = actions();
  const mode = element('select'), url = input('', 'url'), status = element('p');
  const names = {public: 'Туристический бот', staff: 'Служебный бот'};
  const modes = {long_polling: 'Long polling', webhook: 'Webhook'};
  const reasons = {
    webhook_unavailable: 'Telegram подтвердил длительный сбой webhook',
    registration_failed: 'Telegram пока не подтвердил регистрацию',
    registration_lost: 'Telegram больше не подтверждает прежний адрес webhook',
    polling_applied: 'Telegram подтвердил отключение webhook',
    registered: 'Telegram подтвердил регистрацию',
  };
  for (const [key, name] of Object.entries(names)) bot.append(element('option', name, {value: key}));
  for (const [key, name] of Object.entries(modes)) mode.append(element('option', name, {value: key}));
  const load = () => {
    const saved = receiver[bot.value];
    mode.value = saved.configured.mode;
    url.value = saved.configured.webhook_url;
    const pending = saved.configured.mode !== saved.mode ||
      (saved.mode === 'webhook' && saved.active_url !== saved.configured.webhook_url);
    status.textContent = [
      names[bot.value], 'Активен ' + modes[saved.mode],
      reasons[saved.reason], saved.changed_at && dateTime(saved.changed_at),
      pending && 'Ожидается подтверждение изменений',
    ].filter(Boolean).join(' · ');
  };
  bot.onchange = load;
  load();
  settings.append(label('Бот', bot), label('Способ приёма', mode), label('Публичный HTTPS-адрес webhook', url));
  const change = (nextMode) => compare({patch: {telegram_ingress: {
    [bot.value === 'public' ? 'tourist' : 'staff']: {mode: nextMode, webhook_url: url.value.trim()},
  }}});
  addButton(controls, 'Сравнить изменения', () => change(mode.value));
  addButton(controls, 'Вернуть на webhook', () => change('webhook'), 'secondary');
  addButton(controls, 'Обновить состояние', render, 'secondary');
  form.append(status, settings, controls);
  content.append(form);
}

const days = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'];
const dayNames = ['Понедельник', 'Вторник', 'Среда', 'Четверг', 'Пятница', 'Суббота', 'Воскресенье'];
const slots = value => value.split(',').map(x => x.trim()).filter(Boolean);

async function calendar() {
  const settings = state.config.values.work_calendar;
  const weekly = card(), fields = grid(), controls = actions(), timezone = input(settings.timezone);
  const lead = input(settings.staff_check_lead_minutes, 'number');
  const grace = input(settings.previous_owner_check_grace_minutes, 'number');
  const intervals = days.map(day => input(settings.weekly[day].join(', ')));
  fields.append(label('Часовой пояс', timezone, 'Например, Europe/Minsk'),
    label('Проверка сотрудников до открытия', lead, 'Минуты'),
    label('Срок для отметки вчерашнего ведущего', grace, 'Минуты'));
  intervals.forEach((field, i) => fields.append(label(dayNames[i], field, '09:00-18:00, пусто для выходного')));
  addButton(controls, 'Сравнить график', () => compare({patch: {work_calendar: {
    timezone: timezone.value, staff_check_lead_minutes: lead.valueAsNumber,
    previous_owner_check_grace_minutes: grace.valueAsNumber,
    weekly: Object.fromEntries(intervals.map((field, i) => [days[i], slots(field.value)])),
  }}}));
  weekly.append(element('h2', 'График по дням недели'), fields, controls);
  content.append(weekly, element('h2', 'Исключения'));
  function exception(day = '', record = {}) {
    if (Array.isArray(record)) record = {hours: record};
    const row = card(), form = grid(), commands = actions();
    const date = input(day, 'date'), name = input(record.label || ''), hours = input((record.hours || []).join(', '));
    date.disabled = !!day;
    const kind = element('select');
    for (const [value, title] of Object.entries({holiday: 'Праздник', closed: 'Нерабочий день', special: 'Особый график'}))
      kind.append(element('option', title, {value}));
    kind.value = record.kind || 'special';
    const hoursLabel = label('Часы работы', hours, 'Например, 10:00-14:00');
    kind.onchange = () => hoursLabel.hidden = kind.value !== 'special';
    kind.onchange();
    form.append(label('Дата', date), label('Тип дня', kind), label('Название', name), hoursLabel);
    addButton(commands, day ? 'Сравнить исключение' : 'Добавить дату', () => {
      if (!date.value) throw Error('Укажите дату');
      return compare({patch: {work_calendar: {exceptions: {
        [date.value]: {kind: kind.value, label: name.value, hours: kind.value === 'special' ? slots(hours.value) : []},
      }}}});
    });
    if (day) addButton(commands, 'Удалить исключение', () => compare({delete_exception: day}), 'danger');
    row.append(form, commands);
    content.append(row);
  }
  for (const [date, record] of Object.entries(settings.exceptions).sort()) exception(date, record);
  exception();
}

async function facts() {
  const values = state.config.values.company_facts;
  for (const [key, record] of [...Object.entries(values), ['', {}]]) {
    const wrapper = element('details');
    wrapper.append(element('summary', key ? record.text_ru : 'Добавить факт'));
    const fields = grid(), controls = actions();
    const name = input(key);
    name.disabled = !!key;
    const ru = element('textarea'), en = element('textarea');
    ru.value = record.text_ru || '';
    en.value = record.text_en || '';
    const source = input(record.source || '', 'url'), scope = input(record.scope || 'company');
    const enabled = input(record.approved_for_tourists, 'checkbox');
    fields.append(label('Постоянный ключ', name), label('Источник', source), label('Область применения', scope),
      label('Формулировка на русском', ru), label('Формулировка на английском', en),
      label('Разрешить показ туристам', enabled, '', true));
    addButton(controls, 'Сравнить факт', () => {
      const identifier = name.value.trim();
      if (!identifier) throw Error('Введите постоянный ключ');
      return compare({patch: {company_facts: {[identifier]: {
        text_ru: ru.value, text_en: en.value, source: source.value,
        scope: scope.value, approved_for_tourists: enabled.checked,
      }}}});
    });
    wrapper.append(fields, controls);
    content.append(wrapper);
  }
}

async function imports() {
  const draft = card(), controls = actions();
  const file = element('input', undefined, {type: 'file', accept: '.toml,application/toml'});
  const textarea = element('textarea', undefined, {id: 'toml', spellcheck: 'false'});
  const full = input(false, 'checkbox');
  file.onchange = () => guarded(async () => {
    if (file.files[0]) textarea.value = await file.files[0].text();
  });
  draft.append(label('Импорт файла TOML', file),
    label('Текст файла для импорта', textarea),
    label('Полная замена', full, '', true));
  addButton(controls, 'Сравнить с базой', () => compare({text: textarea.value, replace: full.checked}));
  addButton(controls, 'Посмотреть состав экспорта', async () => {
    const summary = element('details');
    summary.open = true;
    summary.append(element('summary', 'Экспорт из текущей версии'),
      element('pre', state.config.toml), element('a', 'Скачать settings.toml', {href: '/admin/export', download: 'settings.toml'}));
    content.append(summary);
  }, 'secondary');
  draft.append(controls);
  content.append(draft);
}

async function history() {
  const versions = await api('settings-history');
  for (const version of versions) {
    const row = element('details');
    row.append(element('summary', 'Версия ' + version.revision + ' · ' + version.actor + ' · ' + dateTime(version.created_at)));
    if (version.restored_from) row.append(element('p', 'Восстановлена из версии ' + version.restored_from));
    for (const change of version.changes)
      row.append(element('p', change.key + ' · ' + format(change.old) + ' → ' + format(change.new)));
    addButton(row, 'Сравнить с текущей версией', () => compare({restore_revision: version.revision}), 'secondary');
    content.append(row);
  }
}

const sections = {settings, calendar, facts, imports, history, telegram};

async function showCase(ident, position) {
  const data = await api('cases/' + ident);
  const c = data.case;
  const pane = card();
  pane.append(element('h2', 'Обращение №' + c.id));
  if (data.booked) pane.append(element('p', 'Бронь оформлена'));
  if (data.transfers.at(-1)?.outcome === 'phone') pane.append(element('p', 'Переведено в звонок'));
  const formatDate = value => value ? new Date(value).toLocaleString('ru-RU', {
    timeZone: state.config.values.work_calendar.timezone,
  }) : '—';
  for (const transfer of data.transfers) {
    const section = element('details');
    section.append(element('summary', 'Передача от ' + formatDate(transfer.opened)),
      element('p', transfer.requested), element('p', 'Версия настроек ' + transfer.revision),
      element('p', 'Срок, сообщённый туристу: ' + formatDate(transfer.due_at)));
    if (transfer.basis_at && transfer.wait_minutes !== null) {
      const basis = {handoff: 'Начало передачи', opening: 'Ближайшее открытие', clarification: 'Исходный срок'};
      section.append(element('p', basis[transfer.deadline_basis] + ' · ' + formatDate(transfer.basis_at) +
        ' + ' + transfer.wait_minutes + ' мин'));
    }
    for (const delivery of data.deliveries.filter(row => row.transfer === transfer.id)) {
      section.append(element('p', 'Чат ' + delivery.target + ' · ' +
        (delivery.sent_at ? 'Доставлено ' + dateTime(delivery.sent_at) : 'Ожидается подтверждение') +
        (delivery.attempts ? ' · Повторов: ' + delivery.attempts : '')));
    }
    pane.append(section);
  }
  const history = element('details');
  history.append(element('summary', 'Переписка'));
  const authors = {tourist: 'Турист', ai: 'Помощник', staff: 'Сотрудник Виаполя',
    admin: 'Администратор Виаполя', system: 'Служебное сообщение', note: 'Заметка',
    staff_note: 'Служебное сообщение'};
  for (const entry of data.messages) {
    const message = element('div', undefined, {class: 'dialog-message'});
    const actor = entry.author === 'staff_note' && entry.actor ? ' · ' + entry.actor : '';
    message.append(element('small', (authors[entry.author] || entry.author) + actor + ' · ' + dateTime(entry.created_at) +
      (entry.public ? '' : ' · Только команда')), document.createTextNode(entry.body));
    history.append(message);
  }
  pane.append(history);
  position.replaceChildren(pane);
}

sections.cases = async () => {
  const list = element('ul', undefined, {class: 'dialog-list'}), position = element('div');
  const rows = await api('cases');
  if (!rows.length) list.append(element('li', 'Пока нет обращений'));
  for (const c of rows) {
    const li = element('li');
    const status = c.outcome === 'phone' ? 'Переведено в звонок' :
      c.outcome === 'booked' ? 'Бронь оформлена' :
      c.answered ? 'Ожидание завершено' : c.delivery_alerted_at ? 'Требует внимания · доставка' : 'Ожидает ответа';
    addButton(li, '№' + c.id + ' · ' + (c.route || 'Подбор') + ' · ' + status,
      () => showCase(c.id, position), 'secondary');
    list.append(li);
  }
  content.append(list, position);
};

function operationKey() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), x => x.toString(16).padStart(2, '0')).join('');
}

sections.jobs = async () => {
  const controls = actions(), list = element('div');
  const url = new URL(state.config.values.airflow.url, window.location.href);
  if (['http:', 'https:'].includes(url.protocol))
    controls.append(element('a', 'Открыть Airflow', {href: url.href, target: '_blank', rel: 'noopener noreferrer'}));
  const names = {queued: 'В очереди', running: 'Выполняется', success: 'Выполнено', failed: 'С ошибкой'};
  async function load() {
    const jobs = await api('jobs');
    const unavailable = jobs.some(job => job.unavailable);
    list.replaceChildren();
    if (unavailable) list.append(element('p', 'Airflow недоступен'));
    for (const job of jobs) {
      const row = card(), operations = actions();
      row.append(element('h2', job.name),
        element('p', (job.paused ? 'Расписание приостановлено' : 'По расписанию') + ' · ' +
          (names[job.latest] || job.latest || 'Ещё не запускалось')));
      if (job.run_id) row.append(element('p', 'Запуск ' + job.run_id));
      if (unavailable) row.append(element('p', 'Последняя проверка · ' + dateTime(job.checked_at)));
      let operation = operationKey();
      addButton(operations, 'Запустить сейчас', async () => {
        const run = await api('jobs/' + job.name, {}, 'POST', {'Idempotency-Key': operation});
        showStatus('Запуск ' + run.dag_run_id + ' · ' + (names[run.state] || run.state));
        operation = operationKey();
        await load();
      });
      row.append(operations);
      list.append(row);
    }
    if (!jobs.length && !unavailable) list.append(element('p', 'Задания Виаполя не найдены'));
  }
  addButton(controls, 'Обновить статусы', load, 'secondary');
  content.append(controls, list);
  await load();
};

sections.failures = async () => {
  const controls = actions(), list = element('div');
  async function load() {
    const rows = await api('event-failures');
    list.replaceChildren();
    if (!rows.length) list.append(element('p', 'Необработанных событий нет'));
    for (const event of rows) {
      const row = card();
      const result = event.completed ? 'Завершено' : event.actor ? 'Обрабатывается' : 'Требует внимания';
      row.append(element('p', event.bot + ' · событие ' + event.seq + ' · ' + result));
      if (event.actor) row.append(element('small', 'Повтор запустил ' + event.actor));
      else addButton(row, 'Повторить обработку', async () => {
        await api('event-failures/' + event.id + '/retry', {});
        await load();
      });
      list.append(row);
    }
  }
  addButton(controls, 'Обновить события', load, 'secondary');
  content.append(controls, list);
  await load();
};

sections.accounts = async () => {
  const accounts = await api('accounts');
  const create = card(), fields = grid(), controls = actions();
  const login = input(''), name = input(''), password = input('', 'password');
  password.autocomplete = 'new-password';
  fields.append(label('Логин', login), label('Отображаемое имя', name), label('Пароль', password));
  addButton(controls, 'Создать администратора', async () => {
    await api('accounts', {login: login.value, password: password.value, display_name: name.value});
    password.value = '';
    await render();
    showStatus('Администратор создан');
  });
  create.append(element('h2', 'Новый администратор'), fields, controls);
  content.append(create);

  for (const account of accounts) {
    const row = element('details');
    const role = account.role === 'super' ? 'Супер-администратор' : 'Администратор';
    const status = account.deleted ? 'Удалён' : account.enabled ? 'Доступ открыт' : 'Отключён';
    row.append(element('summary', account.login + ' · ' + role + ' · ' + status),
      element('p', 'Создан: ' + dateTime(account.created_at) + ' · Обновлён: ' + dateTime(account.updated_at)),
      element('p', 'Включён: ' + dateTime(account.enabled_at) + ' · Отключён: ' + dateTime(account.disabled_at) +
        ' · Удалён: ' + dateTime(account.deleted_at)));
    if (account.deleted) {
      content.append(row);
      continue;
    }
    const fields = grid(), operations = actions();
    const display = input(account.display_name), enabled = input(account.enabled, 'checkbox');
    const telegram = input(account.telegram_chat || '');
    fields.append(label('Отображаемое имя', display), label('Telegram ID', telegram),
      label('Доступ открыт', enabled, '', true));
    const replace = input(account.can_replace, 'checkbox'), restore = input(account.can_restore, 'checkbox');
    if (account.role !== 'super') fields.append(
      label('Разрешить полную замену из TOML', replace, '', true),
      label('Разрешить восстановление из истории', restore, '', true));
    addButton(operations, 'Сохранить', async () => {
      const number = telegram.value.trim();
      if (number && !/^\d+$/.test(number)) throw Error('Проверьте Telegram ID');
      const changes = {display_name: display.value, enabled: enabled.checked,
        telegram_chat: number ? Number(number) : null};
      if (account.role !== 'super') Object.assign(changes, {can_replace: replace.checked, can_restore: restore.checked});
      await api('accounts/' + account.id, changes, 'PATCH');
      await render();
      showStatus('Учётная запись обновлена');
    });
    if (state.config.login !== account.login)
      addButton(operations, 'Отозвать доступ и удалить', async () => {
        if (!window.confirm('Удалить учётную запись «' + account.login + '»?')) return;
        await api('accounts/' + account.id, undefined, 'DELETE');
        await render();
        showStatus('Учётная запись удалена');
      }, 'danger');
    row.append(fields, operations);
    content.append(row);
  }
};

async function render() {
  for (const button of buttons) button.disabled = true;
  try {
    state.config = await api('config');
    for (const button of buttons) {
      const current = button.dataset.section === state.section;
      if (current) button.setAttribute('aria-current', 'page');
      else button.removeAttribute('aria-current');
      if (button.dataset.section === 'accounts') button.hidden = state.config.role !== 'super';
    }
    const tab = buttons.find(button => button.dataset.section === state.section);
    content.replaceChildren(element('h1', tab.textContent, {id: 'section-title'}));
    await sections[state.section]();
  } finally {
    for (const button of buttons) button.disabled = false;
  }
}

for (const button of buttons) {
  button.onclick = () => guarded(async () => {
    state.section = button.dataset.section;
    showStatus('');
    await render();
    id('main').focus();
  });
}
const signIn = id('sign-in');

function showLogin() {
  state.csrf = null;
  state.config = null;
  state.draft = null;
  state.section = 'settings';
  if (dialog.open) dialog.close();
  content.replaceChildren();
  id('panel-shell').hidden = true;
  id('sign-out').hidden = true;
  signIn.hidden = false;
  signIn.elements.login.focus();
}

async function openPanel(session) {
  state.csrf = session.csrf;
  id('sign-in-status').textContent = '';
  signIn.reset();
  signIn.hidden = true;
  id('panel-shell').hidden = false;
  id('sign-out').hidden = !session.csrf;
  await guarded(render);
}

signIn.addEventListener('submit', async event => {
  event.preventDefault();
  const button = signIn.querySelector('button');
  button.disabled = true;
  try {
    const fields = new FormData(signIn);
    const session = await api('session', {login: fields.get('login'), password: fields.get('password')});
    await openPanel(session);
  } catch (error) {
    id('sign-in-status').textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

id('sign-out').onclick = () => guarded(async () => {
  await api('session', undefined, 'DELETE');
  showLogin();
}, id('sign-out'));

api('session').then(openPanel).catch(error => {
  showLogin();
  if (error.status !== 401) id('sign-in-status').textContent = error.message;
});

const diagnosticLabels = {
  intent: 'Разбор запроса', controller: 'Контроллер приватности', question: 'Уточнение',
  semantic: 'Проверка смысла', public_reply: 'Поток ответа', reply: 'Подготовка ответа',
  privacy: 'Обезличивание', delivery: 'Доставка', publication: 'Публикация', queue: 'Очередь',
  graph: 'Планирование', read_program: 'Чтение программы', read_catalog: 'Расписание',
  read_case_context: 'Чтение обращения', update_case_context: 'Сохранение обращения',
  read_comparison: 'Сравнение', read_facts: 'Факты', search_knowledge: 'База знаний',
  refresh_programs: 'Обновление программ', probe_knowledge: 'Проверка базы знаний',
  recheck_departure: 'Перепроверка выезда', handoff_case: 'Передача обращения',
  rate_limit: 'Ограничение частоты', timeout: 'Тайм-аут', network_error: 'Сеть',
  provider_unavailable: 'Провайдер недоступен', provider_rejected: 'Запрос отклонён провайдером',
  model_limit: 'Лимит вызовов моделей', tool_limit: 'Лимит вызовов MCP', deadline: 'Общий срок',
  repair_limit: 'Лимит исправлений', repeat_limit: 'Лимит повторов', insufficient_time: 'Недостаточно времени',
  invalid_json: 'Синтаксис JSON', wrong_type: 'Неверный тип', extra_field: 'Лишнее поле',
  missing_field: 'Пропущено поле', invalid_value: 'Недопустимое значение', configured: 'Другая настроенная модель',
  controller_refused: 'Запрет контроллера', controller_timeout: 'Тайм-аут контроллера',
  local_failure: 'Ошибка обезличивания', unsupported_claim: 'Нет подтверждения', source_conflict: 'Противоречие источнику',
  incomplete_answer: 'Неполный ответ', promise: 'Необоснованное обещание', lost_condition: 'Потеря условия',
  altered_meaning: 'Изменён смысл пожелания', omitted_need: 'Пропущено пожелание',
  unsafe_wording: 'Небезопасная формулировка', wrong_language: 'Неверный язык формулировки',
  ambiguous_polarity: 'Неясное требование или исключение', unsupported_change: 'Необоснованное изменение',
  wrong_program: 'Ошибочный выбор программы', unknown: 'Неизвестная причина', delivery_failed: 'Сбой доставки',
};

function diagnosticResults(data) {
  const view = element('div');
  if (!data.turns) {
    view.append(element('p', 'Нет реплик по выбранным условиям'));
    return view;
  }
  const counts = grid();
  const number = value => value == null ? '—' : value.toLocaleString('ru-RU', {maximumFractionDigits: 2});
  const ratio = number(100 * data.unavailable_cases / data.cases) + ' %';
  for (const [caption, value] of [
    ['Реплики', data.turns], ['Обращения', data.cases],
    ['Итоговое уведомление о недоступности', ratio + ' (' + data.unavailable_cases + ' из ' + data.cases + ')'],
    ['Вызовы основной модели', data.calls.primary], ['Вызовы резервной модели', data.calls.fallback],
    ['Вызовы контроллера', data.calls.controller], ['Успешные исправления', data.repairs.successful],
    ['Неудачные исправления', data.repairs.failed], ['Отказы обезличивания', data.privacy_failures],
    ['Среднее число диалоговых вызовов на реплику', number(data.mean_calls)],
    ['Максимум вызовов на реплику', data.max_calls], ['Содержательные ответы с замером', data.response_count],
    ['Медиана времени ответа, с', number(data.median)], ['95-й процентиль времени ответа, с', number(data.p95)],
  ]) {
    const item = card();
    item.append(element('small', caption), element('strong', value));
    counts.append(item);
  }
  view.append(counts, element('p', 'Время от начала обработки до публикации содержательного ответа. Ожидание в очереди и доставка учитываются отдельно.'));
  for (const [title, values] of [['Переключения на резерв', data.switches], ['Исчерпание лимитов', data.limits],
                                 ['Ошибки по категориям', data.errors]]) {
    const block = card();
    const total = Object.values(values).reduce((sum, n) => sum + n, 0);
    block.append(element('h2', title + ' · ' + total));
    for (const [code, count] of Object.entries(values)) {
      block.append(element('p', (diagnosticLabels[code] || code) + ' — ' + count));
    }
    view.append(block);
  }
  return view;
}

sections.diagnostics = async () => {
  const data = await api('diagnostics');
  const form = element('form', undefined, {class: 'card'});
  const fields = grid();
  const output = element('div', undefined, {'aria-live': 'polite'});
  for (const [key, name] of [['start', 'С даты'], ['end', 'По дату включительно']]) {
    const date = input(data[key], 'date');
    date.required = true;
    date.name = key;
    fields.append(label(name, date));
  }
  for (const [key, name, values] of [['stage', 'Этап обработки', data.stages], ['model', 'Модель', data.models]]) {
    const select = element('select', undefined, {name: key});
    select.add(new Option('Все', ''));
    for (const value of values) select.add(new Option(diagnosticLabels[value] || value, value));
    fields.append(label(name, select));
  }
  const apply = element('button', 'Показать показатели', {type: 'submit'});
  form.append(fields, element('p', 'Даты приёма реплик по часовому поясу ' + state.config.values.work_calendar.timezone), apply);
  form.onsubmit = event => {
    event.preventDefault();
    const params = new URLSearchParams();
    for (const [key, value] of new FormData(form)) if (value) params.set(key, value);
    output.replaceChildren();
    showStatus('');
    guarded(async () => output.replaceChildren(diagnosticResults(await api('diagnostics?' + params))), apply);
  };
  output.append(diagnosticResults(data));
  content.append(form, output);
};
