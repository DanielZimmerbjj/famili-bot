(() => {
  'use strict';

  const $ = selector => document.querySelector(selector);
  const main = $('main');
  const dialog = $('dialog');
  const nav = $('nav');
  const notice = $('#notice');
  const telegram = window.Telegram?.WebApp;
  const back = telegram?.BackButton;
  const pages = { overview: 'Обзор', history: 'История', goals: 'Цели', chat: 'Помощник' };
  const kinds = { expense: 'Расходы', refund: 'Возвраты', income: 'Доходы', saving: 'Накопления', goal_expense: 'Траты из накоплений' };
  const kindLabel = { expense: 'Расход', refund: 'Возврат', income: 'Доход', saving: 'Пополнение цели', goal_expense: 'Трата из накоплений' };
  const units = { KZT: '₸', THB: '฿', RUB: '₽', VND: '₫', USD: '$', EUR: '€' };
  let state;
  let page = 'overview';
  let draft = '';
  let request;
  let selected;
  let recording;
  let audioDraft;
  let refreshSequence = 0;
  const history = { q: '', kind: '', entries: [], more: false, sequence: 0 };
  let searchTimer;

  // All pictograms use a 24-unit grid and the same rounded pen.
  const icons = {
    overview: 'M3 5q0-2 2-2h4a1 1 0 0 1 1 1v8a1 1 0 0 1-1 1H4a1 1 0 0 1-1-1ZM3 17h7v4H5q-2 0-2-2Zm11-13a1 1 0 0 1 1-1h4q2 0 2 2v2h-7Zm0 8a1 1 0 0 1 1-1h5a1 1 0 0 1 1 1v7q0 2-2 2h-4a1 1 0 0 1-1-1Z',
    history: 'M3 4v5h5M3.2 9a9 9 0 1 1 .6 7M12 7v5l3.4 2',
    goals: 'M21 12a9 9 0 1 1-9-9M16 12a4 4 0 1 1-4-4M12 12l5-5m0 0V4l3-2v3h3l-2 2Z',
    chat: 'M13 4H8a5 5 0 0 0-5 5v5q0 3 3 4v4l5-3h5q5 0 5-5v-3M8 10h5m-5 4h7M19 2q.3 3.7 3.5 4Q19.3 6.3 19 10q-.3-3.7-3.5-4Q18.7 5.7 19 2Z',
    refresh: 'M20 4v6h-6M4 20v-6h6M4 9a8.5 8.5 0 0 1 16 1M20 15a8.5 8.5 0 0 1-16-1',
    calendar: 'M7 3v4m10-4v4M3 10h18M6 5h12q3 0 3 3v10q0 3-3 3H6q-3 0-3-3V8q0-3 3-3Zm1 9h1m3 0h1m3 0h1M7 17h1m3 0h1',
    edit: 'M4 15 16 3a2 2 0 0 1 3 0l2 2a2 2 0 0 1 0 3L9 20l-6 1Zm10-10 5 5',
    mic: 'M8.4 6a3.6 3.6 0 1 1 7.2 0v5a3.6 3.6 0 1 1-7.2 0ZM5 10v1a7 7 0 0 0 14 0v-1m-7 8v4m-3 0h6',
    keyboard: 'M4 5h16q2 0 2 2v10q0 2-2 2H4q-2 0-2-2V7q0-2 2-2ZM6 9h.1M10 9h.1M14 9h.1M18 9h.1M6 12h.1M10 12h.1M14 12h.1M18 12h.1M8 15h8',
    next: 'm9 6 6 6-6 6',
    close: 'M6 6l12 12M18 6 6 18',
    plus: 'M12 4v16M4 12h16',
    send: 'M12 20V4m-7 7 7-7 7 7',
    stop: 'M6 6h12v12H6Z',
    search: 'M17 10.5a6.5 6.5 0 1 1-13 0 6.5 6.5 0 0 1 13 0ZM15 15l6 6',
    income: 'M12 2v12m-4-4 4 4 4-4M4 13v5q0 3 3 3h10q3 0 3-3v-5',
    saving: 'M5 9Q9 5 16 8l4-2-1 5 3 1v4l-3 1-1 4h-3v-2h-5v2H7l-1-4Q2 14 5 9ZM4 12q-3 0-2-3m14 3h.1M9 11h3M9 4h4',
    refund: 'M8 4 3 9l5 5M3 9h12a5.5 5.5 0 0 1 0 11H9',
    expense: 'M5 3l3 2 4-2 4 2 3-2v18l-3-2-4 2-4-2-3 2ZM9 10h6m-6 4h4',
    goal_expense: 'M4 13v5q0 3 3 3h10q3 0 3-3v-5M12 14V3m-4 4 4-4 4 4',
    cart: 'M2 4h3l3 12h10l3-9H6m4 13a.7.7 0 1 0-1.4 0 .7.7 0 1 0 1.4 0m9 0a.7.7 0 1 0-1.4 0 .7.7 0 1 0 1.4 0',
    home: 'M3 11l9-8 9 8v9q0 1-1 1h-5v-7H9v7H4q-1 0-1-1Z',
    cafe: 'M3 8h14v4a7 7 0 0 1-14 0Zm14 1h1a3 3 0 0 1 0 6h-1M6 3v1m4-1v1m4-1v1M4 21h14',
    car: 'M4 10 6 5q.4-1 2-1h8q1.6 0 2 1l2 5 1 2v6H3v-6ZM4 10h16M6 14h2m8 0h2M5 18v2m14-2v2',
    health: 'M9 3h6v6h6v6h-6v6H9v-6H3V9h6Z',
    phone: 'M8 2h8q2 0 2 2v16q0 2-2 2H8q-2 0-2-2V4q0-2 2-2Zm3 16h2',
    heart: 'M12 21C6 16 2 13 2 8a5.5 5.5 0 0 1 10-2 5.5 5.5 0 0 1 10 2c0 5-4 8-10 13Z',
    sport: 'M5 6v12m3-10v8M2 10v4m6-2h8m3-6v12m-3-10v8m6-6v4',
    bag: 'M5 8h14l1 13H4Zm4 2V6a3 3 0 0 1 6 0v4',
  };

  const icon = (name, size = 22) => `<svg width="${size}" height="${size}" viewBox="0 0 24 24" aria-hidden="true" fill="${name === 'stop' ? 'currentColor' : 'none'}" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="${icons[name]}"/></svg>`;
  const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[ch]));
  const square = (action, image, label, extra = '') =>
    `<button type="button" class="square" data-action="${action}" aria-label="${label}" title="${label}" ${extra}>${icon(image, 20)}</button>`;
  const numbers = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 });
  const unit = currency => units[currency] || esc(currency);
  const money = (amount, currency = 'KZT') => `${numbers.format(Number(amount))} ${unit(currency)}`;
  const isoDate = date => new Date(date + 'T00:00:00Z');
  const day = date => isoDate(date).getTime() / 86400000;
  const dateText = (date, year = false) => isoDate(date).toLocaleDateString('ru-RU', {
    day: 'numeric', month: year ? 'long' : 'short', year: year ? 'numeric' : undefined, timeZone: 'UTC',
  }).replace(/\.$/, '');
  const ratio = (part, whole) => Number(whole) > 0 ? Math.max(0, Math.min(1, Number(part) / Number(whole))) : 0;

  function operationIcon(entry) {
    if (entry.kind !== 'expense') return entry.kind;
    const category = entry.category || entry.title;
    return [
      [/кафе|кофе|рестора|завтрак|обед|ужин/i, 'cafe'],
      [/такси|транспор|бензин|машин/i, 'car'],
      [/фрукт|продукт|мясо|маркет|закуп|eleven/i, 'cart'],
      [/квартир|коммунал|жиль|аренд/i, 'home'],
      [/аптек|лекарств|врач|здоров|бад/i, 'health'],
      [/сим|связь|sim|телефон/i, 'phone'],
      [/трениров|спорт/i, 'sport'],
      [/младен|дет|реб[её]н/i, 'heart'],
      [/одежд|вещи|магазин|покупк/i, 'bag'],
    ].find(([match]) => match.test(category))?.[1] || 'expense';
  }

  function backVisibility() {
    if (telegram?.isVersionAtLeast?.('6.1')) {
      if (page !== 'overview' || dialog.open) back.show();
      else back.hide();
    }
  }

  function showNotice(message, { error = false, retry = false } = {}) {
    notice.classList.toggle('error', error);
    notice.innerHTML = `<span>${esc(message)}</span>${retry ? '<button data-action="refresh" class="link">Обновить</button>' : ''}${square('dismiss', 'close', 'Скрыть сообщение')}`;
    notice.hidden = false;
    notice.scrollIntoView({ block: 'nearest' });
  }

  function openDialog(title, contents) {
    dialog.innerHTML = `<div class="row"><h2 id="dialog-title">${esc(title)}</h2>${square('close', 'close', 'Закрыть')}</div>${contents}`;
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
    (dialog.querySelector('[autofocus]') || dialog.querySelector('button')).focus({ preventScroll: true });
    backVisibility();
  }

  function closeDialog() {
    if (request?.sending) return;
    discardRecording();
    audioDraft = null;
    request = null;
    dialog.close();
    dialog.replaceChildren();
    backVisibility();
  }

  function go(target, write = false) {
    if (!state || dialog.open) return;
    notice.hidden = true;
    page = target;
    render();
    window.scrollTo(0, 0);
    if (write) $('#message').focus();
    else main.focus({ preventScroll: true });
  }

  // Calendar ticks compare the share of money spent with today's position in the period.
  function periodStatus() {
    if (state.status === 'closed') return 'Период закрыт';
    if (state.today > state.end) return 'Срок истёк, период ещё открыт';
    if (state.today < state.start) return 'Период ещё не начался';
    return '';
  }

  function ruler(spentLabel) {
    const days = Math.max(1, day(state.end) - day(state.start) + 1);
    const today = day(state.today) - day(state.start);
    const used = ratio(state.spent, state.budget);
    const position = Math.min(100, Math.max(0, 100 * (today + 0.5) / days));
    const ticks = Array.from({ length: days }, (_, index) =>
      `<rect x="${index * 10 + 1.6}" y="0" width="6.8" height="24" rx="2.5"/>`).join('');
    const status = periodStatus();
    const marker = status
      ? `<span class="period-status">${status}</span>`
      : `<span class="today" style="left:${position}%"></span><span class="today-label" style="left:clamp(30px, ${position}%, 100% - 30px)">Сегодня</span>`;
    return `<div class="ruler" role="img" aria-label="${spentLabel} бюджета. ${status || esc(dateText(state.today))}">
      <svg viewBox="0 0 ${days * 10} 24" preserveAspectRatio="none" aria-hidden="true">
        <defs><g id="days">${ticks}</g><clipPath id="used"><rect width="${days * 10 * used}" height="24"/></clipPath></defs>
        <use href="#days" fill="#41695f"/>
        <use href="#days" fill="${Number(state.remaining) < 0 ? '#ffbf98' : '#9ce9bf'}" clip-path="url(#used)"/>
      </svg>${marker}</div>`;
  }

  function budget() {
    const set = state.budget != null;
    const closed = state.status === 'closed';
    const spentLabel = set && Number(state.budget) > 0
      ? `Потрачено ${Math.round(100 * Number(state.spent) / Number(state.budget))}%` : 'Потратили';
    const over = Number(state.remaining) < 0;
    const amount = money(Math.abs(Number(state.remaining)));
    const lines = Array.from({length: 16}, (_, i) =>
      `<path d="M0 ${i * 4}C70 ${-36 + i * 4} 99 ${160 - i * 8} 203 ${26 + i * 5}"/>`).join('');
    return `<section class="budget" aria-label="Бюджет на период">
      <svg class="engraving" viewBox="0 0 200 130" aria-hidden="true" fill="none" stroke="currentColor" stroke-width=".9">${lines}</svg>
      <div class="row">
        <span class="period">${icon('calendar', 18)}${esc(dateText(state.start))} — ${esc(dateText(state.end))}</span>
        ${set && !closed ? square('budget', 'edit', 'Изменить бюджет') : ''}
      </div>
      ${set ? `<p>${over ? 'Перерасход' : 'Осталось на расходы'}</p>
        <strong class="balance${over ? ' over' : ''}${amount.length > 12 ? ' long' : ''}">${amount}</strong>
        ${ruler(spentLabel)}` : `${periodStatus() ? `<p>${periodStatus()}</p>` : ''}
        ${closed ? '<h2>Бюджет не задан</h2>' : `<h2>Сколько можно потратить за период?</h2>
        <button class="mint" data-action="budget">${icon('plus')}Установить бюджет</button>`}`}
      <div class="budget-details row">
        <div><span class="${set ? 'spent-label' : ''}">${spentLabel}</span><strong>${money(state.spent)}</strong></div>
        ${set ? `<div>Бюджет<strong>${money(state.budget)}</strong></div>` : ''}
      </div>
    </section>`;
  }

  function overview() {
    return `<div class="overview">
      <div class="capture">
        ${budget()}
        <div class="actions">
          <button class="primary" data-action="voice" aria-label="Записать голосом">${icon('mic', 25)}Записать</button>
          <button data-action="write" class="secondary">${icon('keyboard')}Текстом</button>
        </div>
      </div>
      <section class="panel journal">
        <div class="row"><h2>Последние операции</h2><button class="link" data-page="history">Все ${icon('next', 16)}</button></div>
        ${journal(state.entries.slice(0, 6))}
      </section>
      <section class="income-summary panel">
        <div class="row"><h2>За период</h2><button class="link" data-page="goals">Цели ${icon('next', 16)}</button></div>
        <dl>
          ${state.planned_income != null ? `<div><dt>План доходов</dt><dd>${money(state.planned_income)}</dd></div>` : ''}
          <div><dt>Доходы</dt><dd>${money(state.income)}</dd></div>
          <div><dt>Отложили</dt><dd>${money(state.saved)}</dd></div>
        </dl>
      </section>
    </div>`;
  }

  function entryPrice(entry) {
    const positive = ['income', 'refund'].includes(entry.kind);
    const sign = positive ? '+' : entry.kind === 'saving' ? '' : '−';
    const original = entry.currency !== 'KZT' ? `<small>${money(entry.amount, entry.currency)}</small>` : '';
    return `<span class="price ${positive ? 'positive' : ''}">${sign}${money(entry.kzt)}${original}</span>`;
  }

  function entryRow(entry) {
    const pic = operationIcon(entry);
    const goalName = entry.kind === 'saving' && entry.title?.match(/^Пополнение цели «(.+)»$/u)?.[1];
    const title = goalName || entry.title || entry.category || kindLabel[entry.kind];
    const subtitle = entry.kind === 'expense' && entry.category && entry.category !== title ? entry.category : kindLabel[entry.kind];
    return `<li><button class="operation" data-action="entry" data-id="${esc(entry.id)}">
      <span class="pic ${pic}">${icon(pic, 21)}</span>
      <span class="description"><b>${esc(title)}</b><small>${esc(subtitle)}</small></span>
      ${entryPrice(entry)}
      ${icon('next', 15)}
    </button></li>`;
  }

  function journal(entries) {
    if (!entries.length) {
      if (page === 'history' && (history.kind || history.q)) {
        return `<div class="empty">${icon('search', 32)}<h3>Ничего не нашли</h3>
          <button class="link" data-action="reset">Сбросить фильтры</button></div>`;
      }
      return `<div class="empty">${icon('expense', 34)}<h3>Пока нет операций</h3>
        <p>Запишите первую трату голосом или текстом. Укажите сумму и валюту.</p>
        <button class="link" data-action="write">Добавить операцию</button></div>`;
    }
    const groups = new Map();
    for (const entry of entries) {
      if (!groups.has(entry.date)) groups.set(entry.date, []);
      groups.get(entry.date).push(entry);
    }
    return Array.from(groups, ([date, items]) => {
      const diff = day(state.today) - day(date);
      const relative = diff === 0 ? 'Сегодня, ' : diff === 1 ? 'Вчера, ' : '';
      return `<h3 class="day">${relative}${esc(dateText(date, state.today.slice(0, 4) !== date.slice(0, 4)))}</h3>
        <ul>${items.map(entryRow).join('')}</ul>`;
    }).join('');
  }

  function historyScreen() {
    const options = Object.entries(kinds).map(([value, name]) =>
      `<option value="${value}" ${history.kind === value ? 'selected' : ''}>${name}</option>`).join('');
    return `<section class="panel journal expanded">
      <h2>История операций</h2>
      <p class="total">Расходы за всё время <strong>${money(state.all_spent)}</strong></p>
      <div class="filters">
        <label class="search">${icon('search', 19)}<input type="search" id="query" maxlength="100" value="${esc(history.q)}" aria-label="Поиск по операциям" placeholder="Найти операцию"></label>
        <select id="kind" aria-label="Вид операции"><option value="">Все операции</option>${options}</select>
      </div>
      <div id="results" aria-live="polite"></div>
    </section>`;
  }

  async function search(append = false) {
    clearTimeout(searchTimer);
    const results = $('#results');
    const seq = ++history.sequence;
    const offset = append ? history.entries.length : 0;
    const params = new URLSearchParams({ q: history.q.trim(), offset });
    if (history.kind) params.set('kind', history.kind);
    results.setAttribute('aria-busy', 'true');
    if (append) $('#more').disabled = true;
    else results.innerHTML = '<div role="status" class="skeleton"><span class="visually-hidden">Загружаем операции</span></div>';
    try {
      const response = await api(`/history?${params}`);
      if (seq !== history.sequence) return;
      history.entries = append ? history.entries.concat(response.entries) : response.entries;
      history.more = response.more;
      results.innerHTML = journal(history.entries) + (history.more ?
        '<button class="secondary wide" id="more" data-action="more">Показать ещё</button>' : '');
      if (append) results.querySelectorAll('.operation')[offset]?.focus({ preventScroll: true });
    } catch (error) {
      if (seq !== history.sequence) return;
      results.innerHTML = (append ? journal(history.entries) : '') +
        `<p class="error" role="alert">${esc(error.message)}</p><button class="link" id="more" data-action="${append ? 'more' : 'search'}">Повторить</button>`;
    } finally {
      if (seq === history.sequence) results.removeAttribute('aria-busy');
    }
  }

  function progress(title, saved, target, currency = 'KZT') {
    const part = ratio(saved, target);
    return `<div class="progress-line">
      <span>${money(saved, currency)}${Number(target) > 0 ? ` <span class="muted">из ${money(target, currency)}</span>` : ''}</span>
      ${Number(target) > 0 ? `<b>${Math.floor(part * 100)}%</b><progress value="${part}" max="1" aria-label="${esc(title)}"></progress>` : ''}
    </div>`;
  }

  const goalGroups = { purchase: 'Покупки и поездки', capital: 'Капитал', other: 'Другие цели' };
  const paid = goal => goal.group === 'purchase' ? Number(goal.paid || 0) : 0;
  const achieved = goal => Number(goal.saved) + paid(goal);

  function goalRow(goal) {
    return `<li data-id="${esc(goal.id)}">
      <div class="row">
        <h3>${esc(goal.name)}</h3>
        ${square('goal', 'edit', 'Изменить цель')}
      </div>
      ${goal.due ? `<p class="muted">До ${esc(dateText(goal.due))}</p>` : ''}
      ${progress(goal.name, achieved(goal), goal.target, goal.currency)}
      ${paid(goal) > 0 ? `<p class="paid">Оплачено ${money(paid(goal), goal.currency)} · Осталось на цели ${money(goal.saved, goal.currency)}</p>` : ''}
      <div class="actions">
        <button class="secondary" data-action="contribute">${icon('plus', 18)}Пополнить</button>
        ${Number(goal.saved) > 0 ? '<button class="link" data-action="spend_goal">Потратить</button>' : ''}
      </div>
    </li>`;
  }

  function goalMonths(goals) {
    const months = new Map();
    for (const goal of goals) {
      const month = goal.due?.slice(0, 7) || '';
      if (!months.has(month)) months.set(month, []);
      months.get(month).push(goal);
    }
    return Array.from(months, ([month, items]) => {
      const title = month && isoDate(month + '-01').toLocaleDateString('ru-RU', {
        month: 'long', year: 'numeric', timeZone: 'UTC',
      }).replace(/\s*г\.$/u, '');
      return `${title ? `<h3 class="month">${esc(title)}</h3>` : ''}
        <ul>${items.map(goalRow).join('')}</ul>`;
    }).join('');
  }

  function goalYear(year, items) {
    const summaries = [];
    const lists = [];
    for (const [key, label] of Object.entries(goalGroups)) {
      const goals = items.filter(goal => (goal.group || 'other') === key);
      if (!goals.length) continue;
      const id = `goals-${esc(year)}-${key}`;
      const planned = goals.filter(g => Number(g.target) > 0);
      if (year && planned.length && planned.every(g => g.currency === 'KZT')) {
        const total = planned.reduce((sum, g) => sum + Number(g.target), 0);
        const done = planned.reduce((sum, g) => sum + Math.min(achieved(g), Number(g.target)), 0);
        summaries.push(`<div><button class="link" data-action="jump" data-target="${id}">${label} ${icon('next', 16)}</button>
          ${progress(label, done, total)}</div>`);
      }
      lists.push(`<section class="goal-group panel" id="${id}" tabindex="-1">
        <h2>${label}${year ? '' : ' без срока'}</h2>${goalMonths(goals)}
      </section>`);
    }
    return `${summaries.length ? `<section class="goal-summary panel">
      <h2>План на ${esc(year)} год</h2>${summaries.join('')}</section>` : ''}${lists.join('')}`;
  }

  function goalsScreen() {
    const years = new Map();
    for (const goal of [...state.goals].sort((a, b) => (a.due || 'z').localeCompare(b.due || 'z'))) {
      const year = goal.due?.slice(0, 4) || '';
      if (!years.has(year)) years.set(year, []);
      years.get(year).push(goal);
    }
    const groups = Array.from(years, ([year, goals]) => goalYear(year, goals)).join('');
    return `<div class="expanded goals">
      <div class="row"><h2>Цели</h2><button class="primary" data-action="goal">${icon('plus', 18)}Новая цель</button></div>
      ${groups || `<div class="panel empty">${icon('goals', 36)}<h3>На что хотите накопить?</h3>
        <p>Задайте сумму и срок. Каждое пополнение будет видно в истории.</p></div>`}
      ${state.owner ? '<input type="file" id="plan" accept=".json,application/json" hidden><button class="link wide" data-action="plan">Загрузить план</button>' : ''}
    </div>`;
  }

  function chatScreen() {
    const messages = (state.messages || []).map(m =>
      `<li class="${m.role === 'user' ? 'user' : 'assistant'}"><span class="visually-hidden">${m.role === 'user' ? 'Вы' : 'Помощник'}</span>${esc(m.text)}</li>`).join('');
    return `<section class="chat expanded panel">
      <h2>Помощник</h2>
      <div class="messages">
        ${messages ? `<ol role="log" aria-label="Диалог с помощником">${messages}</ol>` :
        `<div class="empty">${icon('chat', 36)}<h3>Что записать или проверить?</h3>
          <p>Укажите покупку, сумму и валюту. Или спросите, сколько осталось до конца периода.</p></div>`}
      </div>
      <form id="composer">
        <textarea id="message" name="text" aria-label="Сообщение помощнику" rows="1" maxlength="4000" placeholder="Расход, доход или вопрос" required>${esc(draft)}</textarea>
        ${square('voice', 'mic', 'Записать голосом')}
        <button type="submit" aria-label="Отправить сообщение" class="primary square" ${draft.trim() ? '' : 'disabled'}>${icon('send')}</button>
      </form>
    </section>`;
  }

  function render() {
    history.sequence++;
    clearTimeout(searchTimer);
    nav.hidden = false;
    for (const item of nav.children) {
      if (item.dataset.page === page) item.setAttribute('aria-current', 'page');
      else item.removeAttribute('aria-current');
    }
    main.innerHTML = { overview, history: historyScreen, goals: goalsScreen, chat: chatScreen }[page]();
    if (page === 'history') search();
    if (page === 'chat') {
      const messages = $('.messages');
      messages.scrollTop = messages.scrollHeight;
      resizeComposer();
    }
    backVisibility();
  }

  function details(entry) {
    selected = entry;
    const refundable = Number(entry.refundable) > 0;
    const title = entry.title || entry.category;
    openDialog(kindLabel[entry.kind], `
      <div class="entry-details">
        <h3>${esc(title)}</h3>
        <p>${esc(dateText(entry.date, true))}${entry.category && entry.category !== title ? ` · ${esc(entry.category)}` : ''}</p>
        ${entryPrice(entry)}
        ${refundable && Number(entry.refundable) < Number(entry.amount) ? `<p>Можно вернуть ещё ${money(entry.refundable, entry.currency)}</p>` : ''}
      </div>
      ${entry.editable ? `<button class="primary wide" data-action="edit">${icon('edit', 18)}Изменить</button>` : ''}
      ${refundable ? `<button class="secondary wide" data-action="refund">${icon('refund', 19)}Оформить возврат</button>` : ''}`);
  }

  function editForm(action, item) {
    selected = item;
    const config = {
      edit: ['Изменить операцию', 'Сохранить'],
      refund: ['Возврат по покупке', 'Записать возврат'],
      contribute: ['Пополнить цель', 'Пополнить'],
      spend_goal: ['Потратить из накоплений', 'Записать трату'],
      goal: item ? ['Изменить цель', 'Сохранить'] : ['Новая цель', 'Создать цель'],
      budget: ['Бюджет на период', 'Сохранить бюджет'],
    };
    const [title, submit] = config[action];
    const goal = action === 'goal';
    const edit = action === 'edit';
    const refund = action === 'refund';
    const spend = action === 'spend_goal';
    const currency = edit || refund || goal || spend ? (item?.currency || 'KZT') : 'KZT';
    const preset = { budget: state.budget, edit: item?.amount, goal: item?.target, refund: item?.refundable }[action];
    const max = refund ? item.refundable : spend ? item.saved : null;
    let info = '';
    if (refund) info = `${esc(item.title)} · ${money(item.amount, currency)}<br>Введите часть суммы или верните всё.`;
    if (spend) info = `${esc(item.name)} · доступно ${money(max, currency)}<br>Бюджет на повседневные расходы не изменится.`;
    if (action === 'contribute') info = esc(item.name);
    if (action === 'budget') info = `${esc(dateText(state.start, true))} — ${esc(dateText(state.end, true))}`;

    const category = edit && item.kind === 'expense' ? `<label>Категория
      <select name="category" required>
        <option disabled value="" selected>Выберите категорию</option>
        ${state.categories.map(c => `<option value="${esc(c.key)}" ${c.name === item.category ? 'selected' : ''}>${esc(c.name)}</option>`).join('')}
      </select></label>` : '';
    openDialog(title, `<form id="change" data-action="${action}">
      ${info ? `<p>${info}</p>` : ''}
      ${edit || goal ? `<label>Название<input name="text" value="${esc(goal ? item?.name : item?.title)}" maxlength="120" required autofocus></label>` : ''}
      <label>${goal ? 'Сумма цели' : refund ? 'Сумма возврата' : 'Сумма'}, ${unit(currency)}
        <input name="amount" type="text" inputmode="decimal" autocomplete="off" maxlength="18" required
           placeholder="0" value="${esc(preset)}" aria-describedby="form-error" ${max != null ? `data-max="${esc(max)}"` : ''} ${edit || goal ? '' : 'autofocus'}>
      </label>
      ${refund ? `<button type="button" class="link" data-action="full">Вернуть всё · ${money(max, currency)}</button>` : ''}
      ${action === 'budget' && state.next_budget != null && Number(state.next_budget) !== Number(state.budget)
        ? `<button type="button" class="link" data-action="next-budget">После покупки машины · ${money(state.next_budget)}</button>` : ''}
      ${category}
      ${goal ? `<label>Срок <span class="muted">(необязательно)</span><input type="date" name="due" value="${esc(item?.due)}"></label>` : ''}
      <span id="form-error" class="error" role="alert"></span>
      <button class="primary wide" type="submit">${submit}</button></form>`);
  }

  function submitChange(form) {
    const data = Object.fromEntries(new FormData(form));
    const amount = data.amount.replace(/\s+/gu, '').replace(',', '.');
    const field = form.elements.amount;
    let error = '';
    if (!/^\d+(\.\d{1,2})?$/.test(amount) || Number(amount) <= 0) {
      error = 'Введите сумму больше нуля, до двух знаков после запятой.';
    } else if (field.dataset.max && Number(amount) > Number(field.dataset.max)) {
      error = `Максимальная сумма — ${numbers.format(Number(field.dataset.max))}.`;
    }
    if (error) {
      $('#form-error').textContent = error;
      field.setAttribute('aria-invalid', 'true');
      field.focus();
      return;
    }
    if ('text' in data) {
      data.text = data.text.trim();
      if (!data.text) {
        form.elements.text.focus();
        $('#form-error').textContent = 'Введите название.';
        return;
      }
    }
    if ('due' in data) data.due ||= null;
    submit({ ...data, amount, action: form.dataset.action, id: selected?.id });
  }

  async function preview(file) {
    if (!file || !state.owner) return;
    try {
      if (file.size > 512 * 1024) throw new Error();
      const plan = JSON.parse(await file.text());
      if (!plan || !Array.isArray(plan.goals) || !(Number(plan.budget) > 0) ||
          !(Number(plan.income) > 0) || !plan.goals.length ||
          plan.goals.some(item => !item.name || !(Number(item.target) > 0) || !item.due)) throw new Error();
      const list = plan.goals.map(item =>
        `<li>${esc(item.name)} · ${money(item.target)}${item.due ? ` · до ${esc(dateText(item.due, true))}` : ''}</li>`).join('');
      selected = plan;
      openDialog('Загрузить план', `<p>Проверьте данные перед сохранением.</p>
        <dl><div><dt>Бюджет</dt><dd>${money(plan.budget)}</dd></div>
          ${plan.next_budget ? `<div><dt>После покупки машины</dt><dd>${money(plan.next_budget)}</dd></div>` : ''}
          <div><dt>План доходов</dt><dd>${money(plan.income)}</dd></div>
          ${plan.first_month_income ? `<div><dt>Доход за ${esc(plan.first_month)}</dt><dd>${money(plan.first_month_income)}</dd></div>` : ''}
          ${plan.opening_estimate ? `<div><dt>Оценка на начало</dt><dd>${money(plan.opening_estimate)}</dd></div>` : ''}
        </dl>
        <h3>Цели</h3><ul class="import-list">${list}</ul>
        <button class="primary wide" data-action="import">Сохранить план</button>
        <button class="link wide" data-action="close">Отмена</button>`);
    } catch {
      showNotice('Не удалось прочитать план. Проверьте формат JSON и размер файла (до 512 КБ).', { error: true });
    }
  }

  async function api(path, payload) {
    const form = payload instanceof FormData;
    const headers = { 'X-Telegram-Init-Data': telegram?.initData || '' };
    if (payload && !form) headers['Content-Type'] = 'application/json';
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), payload ? 95000 : 20000);
    try {
      const response = await fetch('/api/mini' + path, {
        method: payload ? 'POST' : 'GET',
        headers, cache: 'no-store', signal: controller.signal,
        body: form ? payload : JSON.stringify(payload),
      });
      const result = await response.json();
      if (!response.ok) {
        const error = new Error(typeof result.detail === 'string' ? result.detail : 'Не удалось выполнить запрос.');
        error.rejected = response.status >= 400 && response.status < 500 && response.status !== 408;
        throw error;
      }
      return result;
    } catch (error) {
      if (error.name === 'AbortError' || error instanceof TypeError || error instanceof SyntaxError) {
        throw new Error('Нет ответа от сервера. Проверьте соединение и повторите запрос.');
      }
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }

  async function refresh(answer = '') {
    const sequence = ++refreshSequence;
    const button = $('.refresh');
    button.disabled = true;
    button.setAttribute('aria-busy', 'true');
    notice.hidden = true;
    try {
      const latest = await api('/state');
      if (sequence !== refreshSequence) return;
      state = latest;
      render();
      if (answer && (page !== 'chat' || state.messages?.at(-1)?.text !== answer)) showNotice(answer);
    } catch (error) {
      if (sequence !== refreshSequence) return;
      if (!state) {
        main.innerHTML = `<section class="empty panel expanded" role="alert">${icon('overview', 36)}
          <h2>Не удалось открыть бюджет</h2><p>${esc(error.message)}</p>
          <button class="primary" data-action="refresh">Повторить</button></section>`;
      } else {
        showNotice(`${answer ? answer + '\n' : ''}Данные не обновились. ${error.message}`, { error: true, retry: true });
      }
    } finally {
      if (sequence === refreshSequence) {
        button.disabled = false;
        button.removeAttribute('aria-busy');
      }
    }
  }

  function submit(data) {
    if (request) return;
    const requestId = crypto.randomUUID();
    if (data instanceof FormData) {
      data.set('request_id', requestId);
      request = { path: '/voice', data };
    } else {
      request = { path: '/action', data: { ...data, request_id: requestId } };
    }
    send();
  }

  // Keep the exact payload, including request_id and audio, if the outcome is unknown.
  async function send() {
    if (!request || request.sending) return;
    const voice = request.path === '/voice';
    const message = request.data.action === 'message';
    const originalForm = dialog.open && $('#change');
    request.sending = true;
    if (!originalForm) {
      openDialog(voice ? 'Обрабатываем запись' : message ? 'Помощник' : 'Загружаем план', '');
    }
    dialog.querySelector('#feedback')?.remove();
    dialog.insertAdjacentHTML('beforeend', '<div id="feedback" role="status">Секунду…</div>');
    dialog.querySelectorAll('button, input, select').forEach(el => el.disabled = true);
    try {
      const response = await api(request.path, request.data);
      if (message) {
        draft = '';
        $('#message').value = '';
        resizeComposer();
      }
      $('#feedback').textContent = 'Обновляем данные…';
      await refresh(response.answer || 'Сохранено');
      request.sending = false;
      closeDialog();
      if (page === 'chat' && message) $('#message').focus({ preventScroll: true });
    } catch (error) {
      request.sending = false;
      dialog.querySelector('[data-action="close"]').disabled = false;
      if (error.rejected && originalForm) {
        request = null;
        dialog.querySelectorAll('button, input, select').forEach(el => el.disabled = false);
        $('#feedback').remove();
        $('#form-error').textContent = error.message;
        return;
      }
      const feedback = $('#feedback');
      feedback.innerHTML = `<span class="error">${esc(error.message)}</span>
        ${error.rejected ? '' : '<button class="primary wide" data-action="retry">Повторить</button>'}
        <button class="secondary wide" data-action="close">Вернуться</button>`;
      feedback.querySelector('button').focus();
    }
  }

  function release(session) {
    clearInterval(session.timer);
    cancelAnimationFrame(session.frame);
    session.stream?.getTracks().forEach(track => track.stop());
    session.context?.close().catch(() => {});
  }

  function discardRecording() {
    const session = recording;
    recording = null;
    if (!session) return;
    if (session.recorder?.state === 'recording') session.recorder.stop();
    release(session);
  }

  function voiceError(text) {
    discardRecording();
    openDialog('Голосовая запись', `<p role="alert">${esc(text)}</p>
      <button class="primary wide" data-action="write">${icon('keyboard')}Ввести текстом</button>
      <button class="secondary wide" data-action="voice">Попробовать снова</button>`);
  }

  function showLevel(session) {
    const context = session.context;
    if (!context) return;
    const analyser = context.createAnalyser();
    context.createMediaStreamSource(session.stream).connect(analyser);
    const samples = new Uint8Array(analyser.fftSize);
    const bars = Array.from($('.levels').children);
    const levels = bars.map(() => .09);
    let last = 0;
    const animate = time => {
      if (recording !== session) return;
      if (time - last > 70) {
        analyser.getByteTimeDomainData(samples);
        let peak = 0;
        for (const sample of samples) peak = Math.max(peak, Math.abs(sample - 128));
        levels.shift();
        levels.push(Math.min(1, .09 + peak / 48));
        bars.forEach((bar, i) => bar.style.transform = `scaleY(${levels[i]})`);
        last = time;
      }
      session.frame = requestAnimationFrame(animate);
    };
    session.frame = requestAnimationFrame(animate);
  }

  async function startVoice() {
    if (recording) return;
    if (!navigator.mediaDevices?.getUserMedia || !window.MediaRecorder) {
      voiceError('В этом окне микрофон недоступен. Введите сумму и описание текстом.');
      return;
    }
    const session = recording = {};
    openDialog('Голосовая запись', '<p>Разрешите доступ к микрофону.</p><button class="link wide" data-action="close">Отмена</button>');
    try {
      if (window.AudioContext) {
        try { session.context = new AudioContext(); } catch { /* The timer works without level metering. */ }
      }
      session.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      if (recording !== session) {
        release(session);
        return;
      }
      const types = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/ogg;codecs=opus', 'audio/webm'];
      const mimeType = types.find(type => MediaRecorder.isTypeSupported?.(type));
      const recorder = session.recorder = new MediaRecorder(session.stream, mimeType ? { mimeType } : {});
      const chunks = [];
      recorder.ondataavailable = event => { if (event.data.size) chunks.push(event.data); };
      recorder.onerror = () => {
        if (recording === session) voiceError('Запись прервалась. Проверьте доступ к микрофону.');
      };
      recorder.onstop = () => {
        if (recording !== session) return;
        recording = null;
        release(session);
        if (!chunks.length || (!session.send && !session.limit)) {
          voiceError('Запись не сохранилась. Попробуйте ещё раз.');
          return;
        }
        const type = chunks[0].type || recorder.mimeType || mimeType;
        const ext = type.includes('mp4') ? 'm4a' : type.includes('ogg') ? 'ogg' : 'webm';
        const form = new FormData();
        form.set('audio', new Blob(chunks, { type }), `voice.${ext}`);
        if (session.limit) {
          audioDraft = form;
          openDialog('Записана одна минута', `<p>Достигнута максимальная длительность записи.</p>
            <button class="primary wide" data-action="send-recording">${icon('send')}Отправить запись</button>
            <button class="link wide" data-action="close">Отмена</button>`);
        } else {
          submit(form);
        }
      };
      recorder.start();
      const start = performance.now();
      openDialog('Идёт запись', `<div id="timer" role="timer">0:00</div>
        <div class="levels" aria-hidden="true">${'<i></i>'.repeat(31)}</div>
        <p>Назовите покупку, сумму и валюту или задайте вопрос.</p>
        <button class="primary wide" data-action="stop" autofocus>${icon('stop')}Остановить и отправить</button>
        <button class="link wide" data-action="close">Отмена</button>`);
      showLevel(session);
      session.timer = setInterval(() => {
        const elapsed = Math.floor((performance.now() - start) / 1000);
        if (elapsed >= 60) stopVoice(true);
        else $('#timer').textContent = `0:${String(elapsed).padStart(2, '0')}`;
      }, 200);
    } catch (error) {
      if (recording === session) {
        voiceError(error.name === 'NotAllowedError' ?
          'Нет доступа к микрофону. Разрешите запись в настройках устройства или введите текст.' :
          'Не удалось включить микрофон. Проверьте, не занят ли он другим приложением.');
      }
    }
  }

  function stopVoice(limit = false) {
    if (recording?.recorder?.state !== 'recording') return;
    recording.limit = limit;
    recording.send = !limit;
    clearInterval(recording.timer);
    recording.recorder.stop();
  }

  function resizeComposer() {
    const input = $('#message');
    input.style.height = 'auto';
    input.style.height = `${input.scrollHeight + 2}px`;
    $('#composer [type="submit"]').disabled = !draft.trim();
  }

  document.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.dataset.page) {
      go(button.dataset.page);
      return;
    }
    const id = button.closest('[data-id]')?.dataset.id;
    const action = button.dataset.action;
    switch (action) {
      case 'refresh': refresh(); break;
      case 'dismiss': notice.hidden = true; break;
      case 'voice': startVoice(); break;
      case 'stop': stopVoice(); break;
      case 'send-recording': if (audioDraft) submit(audioDraft); break;
      case 'write':
        if (dialog.open) closeDialog();
        go('chat', true);
        break;
      case 'close': closeDialog(); break;
      case 'retry': send(); break;
      case 'more': search(true); break;
      case 'search': search(); break;
      case 'reset':
        history.kind = history.q = '';
        go('history');
        break;
      case 'entry':
        details((page === 'history' ? history.entries : state.entries).find(item => String(item.id) === id));
        break;
      case 'budget': editForm('budget'); break;
      case 'jump': {
        const group = document.getElementById(button.dataset.target);
        group.focus({ preventScroll: true });
        group.scrollIntoView({ block: 'start' });
        break;
      }
      case 'next-budget': $('#change [name="amount"]').value = state.next_budget; break;
      case 'edit':
      case 'refund': editForm(action, selected); break;
      case 'full': $('#change [name="amount"]').value = selected.refundable; break;
      case 'contribute':
      case 'spend_goal':
      case 'goal': editForm(action, state.goals.find(goal => String(goal.id) === id)); break;
      case 'plan': $('#plan').click(); break;
      case 'import': if (state.owner) submit({ action: 'plan', plan: selected }); break;
    }
  });

  document.addEventListener('input', event => {
    const field = event.target;
    if (field.id === 'query') {
      history.q = field.value;
      history.sequence++;
      clearTimeout(searchTimer);
      searchTimer = setTimeout(() => search(), 250);
    }
    if (field.id === 'message') {
      draft = field.value;
      resizeComposer();
    }
    if (field.form?.id === 'change') {
      field.removeAttribute('aria-invalid');
      $('#form-error').textContent = '';
    }
  });

  document.addEventListener('change', event => {
    const field = event.target;
    if (field.id === 'kind') {
      history.kind = field.value;
      search();
    }
    if (field.id === 'plan') {
      preview(field.files[0]);
      field.value = '';
    }
  });

  document.addEventListener('submit', event => {
    event.preventDefault();
    if (event.target.id === 'composer' && draft.trim()) submit({ action: 'message', text: draft.trim() });
    if (event.target.id === 'change') submitChange(event.target);
  });

  document.addEventListener('keydown', event => {
    if (event.target.id === 'message' && event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      $('#composer').requestSubmit();
    }
  });
  dialog.addEventListener('cancel', event => {
    event.preventDefault();
    closeDialog();
  });
  window.addEventListener('pagehide', () => { if (recording) closeDialog(); });

  nav.innerHTML = Object.entries(pages).map(([key, label]) =>
    `<button data-page="${key}">${icon(key)}${label}</button>`).join('');
  $('.refresh').innerHTML = icon('refresh', 20);
  if (telegram?.isVersionAtLeast?.('6.1')) {
    back.onClick(() => dialog.open ? closeDialog() : go('overview'));
    if (telegram.isVersionAtLeast('6.9')) {
      telegram.setHeaderColor('#f3f6f4');
      telegram.setBackgroundColor('#f3f6f4');
    }
  }
  telegram?.ready();
  telegram?.expand();
  refresh();
})();
