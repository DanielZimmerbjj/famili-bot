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
  let transferEntry;
  let recording;
  let audioDraft;
  let photo;
  let refreshSequence = 0;
  let sessionKey = '';
  // Telegram can restore the same WebView after iOS discarded its JS context.
  // A session works only alongside the signed launch that opened this tab.
  try { sessionKey = sessionStorage.getItem('budget-session') || ''; } catch {}
  const history = { q: '', kind: '', entries: [], more: false, sequence: 0 };
  let searchTimer;

  // Each glyph pairs a rounded outline with a translucent second plane.
  const icons = {
    overview: ['M3 8V7.5q0-2.3 2.6-2.8L16 2.9q2-.4 2 1.7V7M20.5 10.5V10a3 3 0 0 0-3-3H5.2Q3 7 3 9.5v8A3.5 3.5 0 0 0 6.5 21h11a3 3 0 0 0 3-3v-1.5M21 11.5h-4a2.5 2.5 0 0 0 0 5h4zM17.5 14h.1', 'M3 8h17v3.5h-3a2.5 2.5 0 0 0 0 5h3V21H3z'],
    history: ['M5 20V4q0-1.7 1.6-1l2 1L12 2.4 15.4 4l2-1q1.6-.7 1.6 1v16q0 1.7-1.6 1l-2-1-3.4 1.6L8.6 20l-2 1Q5 21.7 5 20Zm4-12h6m-6 4h6m-6 4h3', 'M5 4h14v16H5z'],
    goals: ['M5 21.5V4.4Q8 1.5 13 4T21 4v10q-3 2.5-8 0t-8 .4', 'M5 4.4Q8 1.5 13 4T21 4v10q-3 2.5-8 0t-8 .4Z'],
    chat: ['M20.8 12c0 5.2-4 8.7-9.2 8.7a10 10 0 0 1-4.1-.9l-4.3 1.1 1.2-4.4A8.5 8.5 0 0 1 3 12c0-5.2 3.5-8.7 8.9-8.7s8.9 3.5 8.9 8.7ZM8 12h.3m3.55 0h.3m3.55 0h.3', 'M3 12a9 9 0 1 0 18 0 9 9 0 0 0-18 0'],
    transfer: ['M3 8h17l-4.5-4.5M21 16H4l4.5 4.5'],
    refresh: ['M19.9 9A8.4 8.4 0 1 0 20 15M20 4v5h-5'],
    calendar: ['M7 2.6v4.1m10-4.1v4.1M3.4 10h17.2M7 4.7h10q4 0 4 4v8.7q0 3.6-4 3.6H7q-4 0-4-3.6V8.7q0-4 4-4Zm1 10h3', 'M3 10V5h18v5z'],
    edit: ['M3.5 17.3V20h3.1q1.2 0 2.3-1L20 7.9q1.5-1.5-.6-3.6-2.1-2.1-3.6-.6L4.5 15q-1 1-1 2.3ZM13.7 5.8l4.2 4.2M13 20h7', 'm5 15 9-9 4 4-9 9-5 1z'],
    mic: ['M8.1 6.4a3.9 3.9 0 0 1 7.8 0v4.5a3.9 3.9 0 0 1-7.8 0ZM4.5 11q.4 7.2 7.5 7.2t7.5-7.2M12 18.3v3.2M13.4 6.5h2.1M13.4 10h2.1', 'M8 6a4 4 0 0 1 8 0v5a4 4 0 0 1-8 0Z'],
    keyboard: ['M20 13v3q0 4-4 4H8q-4 0-4-4V8q0-4 4-4h4m-2 7.2L18 3a1.8 1.8 0 0 1 2.6 0q1.6 1.5.4 2.8L12.7 14 9 15z', 'M4 6v12l3 2h11l2-2V8L13 14l-4 1 1-4 7-7H7z'],
    receipt: ['M2.5 7V5q0-2 2-2h2M17 3h2.5q2 0 2 2v2M2.5 17v2q0 2 2 2H7m10 0h2.5q2 0 2-2v-2M7 6h10v12l-2.5-1-2.5 1-2.5-1L7 18ZM10.5 10h3m-3 3H12', 'M7 6h10v11H7z'],
    camera: ['M5 7h2l1.5-2.5q.4-.7 1.7-.7h3.6q1.3 0 1.7.7L17 7h2q3 0 3 3v7q0 3-3 3H5q-3 0-3-3v-7q0-3 3-3ZM15.8 13a3.8 3.8 0 1 0-7.6 0 3.8 3.8 0 1 0 7.6 0', 'M2 7h20v13H2z'],
    gallery: ['M7 3h10q4 0 4 4v10q0 4-4 4H7q-4 0-4-4V7q0-4 4-4ZM3 17l4.3-4.2q1.7-1.5 3.4.2l3 3 1.9-1.9q1.6-1.6 3.3.1L21 16.3M16.8 8.6a1.5 1.5 0 1 1-3 0 1.5 1.5 0 0 1 3 0', 'M3 17l6-6 5 5 3-3 4 4q0 4-4 4H7q-4 0-4-4'],
    attach: ['M17.5 10 10 17.6a3.4 3.4 0 0 1-4.8-4.8l9.2-9.1a4.2 4.2 0 0 1 5.9 6L10.1 19.9a5.6 5.6 0 0 1-7.9-7.9L10 4.2'],
    next: ['m9.5 6.7 5.3 5.3-5.3 5.3'],
    close: ['M6.5 6.5l11 11m0-11-11 11'],
    plus: ['M12 4.5v15M4.5 12h15'],
    send: ['M12 19V5m-6 6 6-6 6 6'],
    stop: ['M8 5h8q3 0 3 3v8q0 3-3 3H8q-3 0-3-3V8q0-3 3-3Z'],
    search: ['M18 10.5a7.5 7.5 0 1 0-15 0 7.5 7.5 0 1 0 15 0Zm-2 5.5 5 5', 'M17 10.5a6.5 6.5 0 1 0-13 0 6.5 6.5 0 1 0 13 0'],
    income: ['M12 3v11m-4-4 4 4 4-4M7 7H6q-3 0-3 3v8q0 3 3 3h12q3 0 3-3v-8q0-3-3-3h-1', 'M3 15h18v4l-2 2H5l-2-2z'],
    saving: ['M4 12h16v6a3 3 0 0 1-3 3H7a3 3 0 0 1-3-3ZM9 16h6M16 6a4 4 0 1 0-8 0 4 4 0 0 0 8 0', 'M4 12h16v9H4zM16 6a4 4 0 1 0-8 0 4 4 0 0 0 8 0'],
    refund: ['M3 10a9 9 0 1 1 .6 6M3 5v5h5m1 3 2 2 4-5'],
    expense: ['M6 5h12q3 0 3 3v8q0 3-3 3H6q-3 0-3-3V8q0-3 3-3Zm-3 5h18M7 15h4', 'M3 5h18v5H3z'],
    goal_expense: ['M5 4h14q2 0 2 2v9q0 2-2 2h-2M7 17H5q-2 0-2-2V6q0-2 2-2Zm7 17V11m-4 4 4-4 4 4', 'M3 4h18v4H3z'],
    cart: ['M5 9h14q2.5 0 2 2l-2 7q-.5 2-3 2H8q-2.5 0-3-2l-2-7q-.5-2 2-2Zm1 0 4-6m8 6-4-6m-4.5 10v3m5-3v3', 'M3 9h18l-2 11H5z'],
    home: ['M3.5 10q0-1.5 1.5-2.5l5-4q2-1.4 4 0l5 4q1.5 1 1.5 2.5v8q0 3-3 3h-11q-3 0-3-3ZM10 17h4', 'M3 10l9-8 9 8v10H3z'],
    cafe: ['M4 9h13v5.5q0 6-6.5 6T4 14.5Zm13 1h1q3 0 3 3t-4 3M7 6q2-1 1-3m4 3q2-1 1-3', 'M4 9h13v6q0 6-6.5 6T4 15z'],
    car: ['M3 15v-3l2-1 2-5q.5-1 2-1h6q1.5 0 2 1l2 5 2 1v6H3ZM5 11h14M6 14.5h1.5m9 0H18M5 18v2m14-2v2', 'M3 12h18v6H3z'],
    health: ['M8 3h8q4 0 4 4v10q0 4-4 4H8q-4 0-4-4V7q0-4 4-4Zm0 9h8m-4-4v8', 'M4 3h16v18H4z'],
    phone: ['M9 2.5h6q3.5 0 3.5 3.5v12q0 3.5-3.5 3.5H9q-3.5 0-3.5-3.5V6q0-3.5 3.5-3.5Zm2 3h2M11 18h2', 'M6 15h12v6H6z'],
    heart: ['M12 20Q3 14.6 3 9q0-5 5-5 2.4 0 4 2 1.6-2 4-2 5 0 5 5 0 5.6-9 11Z', 'M12 20Q3 14.6 3 9q0-5 5-5 2.4 0 4 2 1.6-2 4-2 5 0 5 5 0 5.6-9 11Z'],
    sport: ['M3 9v6M6 6h2v12H6zm2 6h8m0-6h2v12h-2zm5 3v6'],
    bag: ['M7 8h10q2 0 2.4 2l.9 8q.3 3-3.2 3H6.9q-3.5 0-3.2-3l.9-8Q5 8 7 8Zm1 3V7a4 4 0 1 1 8 0v4', 'M5 8h14l1 13H4z'],
  };

  function icon(name, size = 22) {
    const [line, tint] = icons[name] || icons.expense;
    return `<svg width="${size}" height="${size}" viewBox="0 0 24 24" aria-hidden="true" fill="${name === 'stop' ? 'currentColor' : 'none'}" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
      ${tint ? `<path d="${tint}" stroke="none" fill="currentColor" fill-opacity=".2"/>` : ''}<path d="${line}"/></svg>`;
  }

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
    if (entry.transfer) return 'transfer';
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
    message = message.replace(/(\d) (?=\d{3}\b|(?:[A-Z]{3}|₸|฿|₫|₽))/gu, '$1\u00a0');
    notice.classList.toggle('error', error);
    notice.innerHTML = `<span>${esc(message)}</span>${retry ? '<button data-action="refresh" class="link">Обновить</button>' : ''}${square('dismiss', 'close', 'Скрыть сообщение')}`;
    notice.hidden = false;
    notice.scrollIntoView({ block: 'nearest' });
  }

  function openDialog(title, contents) {
    notice.hidden = true;
    dialog.innerHTML = `<div class="row"><h2 id="dialog-title">${esc(title)}</h2>${square('close', 'close', 'Закрыть')}</div>${contents}`;
    if (!dialog.open) dialog.showModal();
    dialog.scrollTop = 0;
    (dialog.querySelector('[autofocus]') || dialog.querySelector('button')).focus({ preventScroll: true });
    backVisibility();
  }

  function closeDialog() {
    if (request?.sending) return;
    if (transferEntry && !request) {
      const entry = transferEntry;
      transferEntry = null;
      details(entry);
      return;
    }
    transferEntry = null;
    discardRecording();
    clearPhoto();
    audioDraft = null;
    request = null;
    dialog.close();
    dialog.replaceChildren();
    if (document.activeElement === document.body) main.focus({ preventScroll: true });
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
    const position = Math.min(100, Math.max(0, 100 * (today + 0.5) / days));
    const used = ratio(state.spent, state.budget);
    // Half-day ticks make the spent fraction and today's marker independently legible.
    const count = days * 2;
    const ticks = Array.from({ length: count }, (_, i) =>
      `<rect x="${i * 5 + 1.25}" width="2.5" height="${i % 2 ? 13 : 21}" y="${i % 2 ? 4 : 0}" rx="1.25"/>`).join('');
    const status = periodStatus();
    const marker = status
      ? `<span class="period-status">${status}</span>`
      : `<span class="today" style="left:${position}%"></span><span class="today-label" style="left:clamp(30px, ${position}%, 100% - 30px)">Сегодня</span>`;
    return `<div class="ruler" role="img" aria-label="${spentLabel} бюджета. ${status || esc(dateText(state.today))}">
      <svg viewBox="0 0 ${count * 5} 21" preserveAspectRatio="none" aria-hidden="true">
        <defs><g id="days">${ticks}</g><clipPath id="used"><rect width="${count * 5 * used}" height="21"/></clipPath></defs>
        <use href="#days" fill="#655579"/>
        <use href="#days" fill="currentColor" clip-path="url(#used)"/>
      </svg>${marker}</div>`;
  }

  function budget() {
    const set = state.budget != null;
    const closed = state.status === 'closed';
    const spentLabel = set && Number(state.budget) > 0
      ? `Потрачено ${Math.round(100 * Number(state.spent) / Number(state.budget))}%` : 'Потратили';
    const over = Number(state.remaining) < 0;
    const amount = money(Math.abs(Number(state.remaining)));
    return `<section class="budget${over ? ' over' : ''}" aria-label="Бюджет на период">
      <div class="row">
        <span class="period">${icon('calendar', 18)}${esc(dateText(state.start))} — ${esc(dateText(state.end))}</span>
        ${set && !closed ? square('budget', 'edit', 'Изменить бюджет') : ''}
      </div>
      <div class="balance-row">
        <div>
          ${set ? `<p>${over ? 'Перерасход' : 'Осталось на расходы'}</p>
          <strong class="balance" style="--characters:${amount.length}">${amount}</strong>`
          : `<h2>${closed ? 'Бюджет не задан' : 'Сколько можно потратить за период?'}</h2>
            ${periodStatus() ? `<p>${periodStatus()}</p>` : ''}`}
        </div>
        <svg class="coin" viewBox="0 0 120 120" aria-hidden="true"><use href="#budget-coin"/></svg>
      </div>
      ${set ? ruler(spentLabel) : closed ? '' : `<button class="primary" data-action="budget">${icon('plus')}Установить бюджет</button>`}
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
          <button class="primary" data-action="voice" aria-label="Записать голосом">${icon('mic', 25)}Голосом</button>
          <button class="secondary" data-action="receipt" aria-label="Добавить чек">${icon('receipt', 24)}Чек</button>
          <button class="secondary" data-action="write">${icon('keyboard', 23)}Текстом</button>
        </div>
        <button class="link transfer-action" data-action="transfer">${icon('transfer', 18)}Перевод или снятие</button>
      </div>
      ${window.familySavings({ state, money, esc, icon, dateText, overview: true })}
      <section class="panel journal">
        <div class="row"><h2>Последние операции</h2><button class="link" data-page="history">Все ${icon('next', 16)}</button></div>
        ${journal(state.entries.slice(0, 6))}
      </section>
    </div>`;
  }

  function transferTitle(data) {
    return `${esc(data.source)} <svg width="15" height="15" viewBox="0 0 16 16" class="direction" aria-hidden="true">
      <path d="M2 8h11m-4-4 4 4-4 4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
      <span class="visually-hidden">на</span>${esc(data.destination)}`;
  }

  function transferCost(data) {
    if (Number(data.loss_kzt) > 0) return Number(data.fee_kzt) > 0 ? 'Комиссия и разница курса' : 'Разница курса';
    return Number(data.fee_kzt) > 0 ? 'Комиссия' : 'Без расходов';
  }

  function entryPrice(entry) {
    if (entry.transfer) return `<span class="price">${Number(entry.kzt) ? '−' : ''}${money(entry.kzt)}</span>`;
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
      <span class="description"><b>${entry.transfer ? transferTitle(entry.transfer) : esc(title)}</b><small>${entry.author ? esc(entry.author) + " · " : ""}${entry.transfer ? transferCost(entry.transfer) : esc(subtitle)}</small></span>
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
      return `<div class="empty">${icon('history', 40)}<h3>Пока нет операций</h3>
        <p>Сфотографируйте чек или назовите покупку, сумму и валюту.</p>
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
      ${window.familySavings({ state, money, esc, icon, dateText, overview: false })}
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
      <div class="messages" ${messages ? 'role="region" aria-label="История сообщений" tabindex="0"' : ''}>
        ${messages ? `<ol role="log" aria-label="Диалог с помощником">${messages}</ol>` :
        `<div class="empty">${icon('chat', 36)}<h3>Что записать или проверить?</h3>
          <p>Прикрепите фото чека или напишите, сколько потратили. Можно и голосом.</p></div>`}
      </div>
      <form id="composer">
        ${square('attach', 'attach', 'Прикрепить фото чека')}
        <textarea id="message" name="text" aria-label="Сообщение помощнику" rows="1" maxlength="4000" placeholder="Сообщение" required>${esc(draft)}</textarea>
        ${square('camera', 'camera', 'Сфотографировать чек')}
        <button type="button" class="primary square" data-action="voice" aria-label="Записать голосом">${icon('mic', 23)}</button>
        <button type="submit" aria-label="Отправить сообщение" class="primary square" hidden>${icon('send', 23)}</button>
      </form>
    </section>`;
  }

  function render() {
    history.sequence++;
    clearTimeout(searchTimer);
    $('#family-label').innerHTML = window.familyLabel({ state, esc, icon });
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
    const refundable = !entry.transfer && Number(entry.refundable) > 0;
    const title = entry.title || entry.category;
    const subtitle = entry.transfer ? transferCost(entry.transfer) : entry.category !== title && entry.category;
    openDialog(entry.transfer ? 'Перевод или снятие' : kindLabel[entry.kind], `
      <div class="entry-details">
        <h3>${entry.transfer ? transferTitle(entry.transfer) : esc(title)}</h3>
        <p>${entry.author ? esc(entry.author) + " · " : ""}${esc(dateText(entry.date, true))}${subtitle ? ` · ${esc(subtitle)}` : ''}</p>
        ${entryPrice(entry)}
        ${entry.transfer ? window.familyTransferDetails(entry.transfer) : ''}
        ${entry.receipt_text ? `<p class="receipt-text">${esc(entry.receipt_text)}</p>` : ''}
        ${refundable && Number(entry.refundable) < Number(entry.amount) ? `<p>Можно вернуть ещё ${money(entry.refundable, entry.currency)}</p>` : ''}
      </div>
      ${entry.transfer?.editable ? `<button class="primary wide" data-action="transfer" data-id="${esc(entry.transfer.id)}">${icon('edit', 18)}Изменить перевод</button>`
        : !entry.transfer && entry.editable ? `<button class="primary wide" data-action="edit">${icon('edit', 18)}Изменить</button>`
        : entry.receipt_text ? `<button class="primary wide" data-action="correct-receipt">${icon('chat', 19)}Исправить в помощнике</button>` : ''}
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

  function clearPhoto() {
    if (photo?.url) URL.revokeObjectURL(photo.url);
    photo = null;
  }

  function chooseReceipt(source, error = '') {
    const fromChat = page === 'chat';
    if (!photo) {
      const hasCaption = fromChat && draft.length <= 500;
      photo = { caption: hasCaption ? draft : '', fromChat, hasCaption };
    }
    openDialog('Добавить чек', `
      <input hidden type="file" id="camera" accept="image/*" capture="environment">
      <input hidden type="file" id="gallery" accept="image/*,.heic,.heif">
      <button class="picker wide" data-action="camera">${icon('camera', 24)}Сфотографировать${icon('next', 16)}</button>
      <button class="picker wide" data-action="gallery">${icon('gallery', 24)}Выбрать из галереи${icon('next', 16)}</button>
      <p class="hint">Чек магазина или банкомата до 16 МБ. Снимите все суммы целиком.</p>
      ${error ? `<p class="error" role="alert">${esc(error)}</p>` : ''}`);
    if (source) dialog.querySelector('#' + source).click();
  }

  function previewReceipt(file) {
    if (!file || !photo) return;
    if (!file.size || file.size > 16 * 1024 * 1024) {
      chooseReceipt(null, file.size ? 'Фото больше 16 МБ. Выберите файл поменьше.' : 'Файл пуст. Выберите другое фото.');
      return;
    }
    photo.file = file;
    photo.url = URL.createObjectURL(file);
    openDialog('Фото чека', `<form id="receipt">
      <div class="photo">
        <img src="${esc(photo.url)}" alt="Прикреплённый чек">
        <span hidden>${icon('receipt', 32)}${esc(file.name)}</span>
        ${square('remove-photo', 'close', 'Убрать фото')}
      </div>
      <label>Подпись <span class="muted">(необязательно)</span>
        <textarea rows="2" id="caption" name="caption" maxlength="500" placeholder="Что купили или сколько списали с карты">${esc(photo.caption)}</textarea>
      </label>
      ${photo.fromChat && !photo.hasCaption ? '<p class="hint">Текст длиннее 500 символов остался в чате.</p>' : ''}
      <label class="translate"><input type="checkbox" name="translate_only"${photo.translateOnly ? ' checked' : ''}>
        Только перевод, без записи расходов</label>
      <button class="primary wide" type="submit">${photo.translateOnly ? 'Перевести чек' : 'Учесть чек'}</button>
    </form>`);
    const image = dialog.querySelector('img');
    // Some WebViews can pick a HEIC file but cannot decode it for preview.
    image.onerror = () => {
      image.hidden = true;
      image.nextElementSibling.hidden = false;
    };
  }

  function submitReceipt(form) {
    if (request || !photo?.file) return;
    const data = new FormData(form);
    data.set('photo', photo.file);
    data.set('translate_only', String(form.elements.translate_only.checked));
    data.set('request_id', crypto.randomUUID());
    request = { path: '/receipt', data };
    sendReceipt(request);
  }

  async function sendReceipt(job) {
    if (!job || job.busy) return;
    job.busy = true;
    // Only the upload must finish here. Once accepted, processing continues on the server.
    job.sending = !job.receiptId;
    openDialog('Чек', '<div id="feedback" role="status">Загружаем фото…</div>');
    const feedback = $('#feedback');
    dialog.querySelector('[data-action="close"]').disabled = job.sending;
    try {
      let result;
      if (!job.receiptId) {
        result = await api(job.path, job.data);
        job.receiptId = result.receipt_id;
        job.sending = false;
        if (photo.hasCaption && result.status !== 'failed') {
          draft = '';
          $('#message').value = '';
          resizeComposer();
        }
      }
      if (!result || result.status === 'processing') {
        dialog.querySelector('[data-action="close"]').disabled = false;
        feedback.textContent = result?.answer || 'Распознаём чек…';
        dialog.insertAdjacentHTML('beforeend', '<p>Можно закрыть окно. Результат появится в чате после обновления.</p><button class="secondary wide" data-action="close">Закрыть</button>');
        while (!result || result.status === 'processing') {
          await new Promise(resolve => setTimeout(resolve, 1500));
          if (job !== request) return;
          result = await api('/receipt/' + encodeURIComponent(job.receiptId));
          if (job !== request) return;
          if (result.status === 'processing' && result.answer) feedback.textContent = result.answer;
        }
      }
      if (result.status === 'failed') {
        request = null;
        openDialog('Чек не учтён', `<p class="receipt-text" role="alert">${esc(result.answer)}</p>
          <button class="primary wide" data-action="replace-photo">Выбрать другое фото</button>
          <button class="secondary wide" data-action="close">Вернуться</button>`);
        await refresh();
        return;
      }
      closeDialog();
      if (result.status !== 'duplicate') go('chat');
      await refresh(result.answer);
    } catch (error) {
      if (job !== request) return;
      job.sending = job.busy = false;
      openDialog(job.receiptId ? 'Проверка чека' : 'Загрузка чека', `
        <p role="alert" class="error">${esc(error.message)}</p>
        ${error.rejected && !job.receiptId
          ? '<button class="primary wide" data-action="replace-photo">Выбрать другое фото</button>'
          : `<button class="primary wide" data-action="retry-receipt">${job.receiptId ? 'Проверить статус' : 'Повторить'}</button>`}
        <button class="secondary wide" data-action="close">Вернуться</button>`);
    }
  }

  function offerGoalEdit(previous) {
    const changed = state.goals.filter(goal => {
      const old = previous.find(item => item.id === goal.id);
      return !old || old.name !== goal.name || Number(old.target) !== Number(goal.target) || old.due !== goal.due;
    });
    if (changed.length !== 1) return;
    const [goal] = changed;
    const existed = previous.some(item => item.id === goal.id);
    openDialog(existed ? 'Цель обновлена' : 'Цель создана', `
      <div class="entry-details"><h3>${esc(goal.name)}</h3>
        <strong class="price">${money(goal.target, goal.currency)}</strong>
        <p>${goal.due ? 'До ' + esc(dateText(goal.due, true)) : 'Без срока'}</p></div>
      <button class="primary wide" data-action="goal" data-id="${esc(goal.id)}">${icon('edit', 19)}Изменить цель</button>
      <button class="secondary wide" data-action="close">Готово</button>`);
  }

  async function api(path, payload, retry = true) {
    const form = payload instanceof FormData;
    const headers = { 'X-Telegram-Init-Data': telegram?.initData || '' };
    if (sessionKey) headers['X-Mini-Session'] = sessionKey;
    if (payload && !form) headers['Content-Type'] = 'application/json';
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), payload ? 95000 : 20000);
    try {
      const response = await fetch('/api/mini' + path, {
        method: payload ? 'POST' : 'GET',
        headers, cache: 'no-store', signal: controller.signal,
        body: form ? payload : JSON.stringify(payload),
      });
      const nextKey = response.headers.get('X-Mini-Session');
      if (response.ok && nextKey) {
        sessionKey = nextKey;
        try { sessionStorage.setItem('budget-session', nextKey); } catch {}
      }
      const result = await response.json().catch(() => null);
      if (response.ok && result == null) throw new SyntaxError();
      if (!response.ok) {
        const fallback = response.status === 401
          ? 'Срок входа истёк. Откройте бюджет снова из Telegram.'
          : 'Сервер временно недоступен. Повторите запрос.';
        const error = new Error(typeof result?.detail === 'string' ? result.detail : fallback);
        error.status = response.status;
        error.rejected = response.status >= 400 && response.status < 500 && response.status !== 408;
        throw error;
      }
      return result;
    } catch (error) {
      // After suspension the first connection can be stale. Replay the exact same
      // request_id so a response lost after a successful write cannot double it.
      const safe = !payload || (form ? payload.has('request_id') : payload.request_id);
      if (retry && safe && (error instanceof TypeError || [502, 504].includes(error.status))) {
        await new Promise(resolve => setTimeout(resolve, 650));
        return api(path, payload, false);
      }
      if (error.name === 'AbortError' || error instanceof TypeError || error instanceof SyntaxError) {
        throw new Error('Нет ответа от сервера. Проверьте соединение и повторите запрос.');
      }
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }

  let syncTimer;
  let syncing = false;
  let suspended = false;
  const canSync = () => !suspended && !document.hidden && !dialog.open && !request &&
    !recording && !photo && !$('.refresh').disabled;

  async function syncFamily() {
    if (syncing || !canSync()) return;
    if (!state) return refresh();
    const sequence = refreshSequence;
    syncing = true;
    try {
      const latest = await api('/state');
      if (sequence !== refreshSequence || !canSync()) return;
      const changed = JSON.stringify(state) !== JSON.stringify(latest);
      if (!changed) return;
      // Keep the active composer, selected file, history filters and expanded rows intact.
      if (page === 'chat' && (draft || document.activeElement === $('#message'))) return;
      if (page === 'history' && (document.activeElement?.closest('.filters') ||
          history.entries.length > 50 || $('#results')?.hasAttribute('aria-busy'))) return;
      const expanded = $('.savings-details')?.open;
      const scroll = window.scrollY;
      state = latest;
      render();
      if (expanded && $('.savings-details')) $('.savings-details').open = true;
      window.scrollTo(0, scroll);
    } catch (error) {
      if (sequence === refreshSequence && canSync() && [401, 403].includes(error.status)) {
        showNotice(error.message, { error: true });
      }
    } finally {
      syncing = false;
    }
  }

  function onResume() {
    suspended = false;
    clearTimeout(syncTimer);
    syncTimer = setTimeout(syncFamily, 150);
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
    const previousGoals = state.goals;
    request.sending = true;
    if (!originalForm) {
      openDialog(voice ? 'Обрабатываем запись' : message ? 'Помощник' : 'Загружаем план', '');
    }
    dialog.querySelector('#feedback')?.remove();
    dialog.insertAdjacentHTML('beforeend', '<div id="feedback" role="status">Секунду…</div>');
    dialog.querySelectorAll('button, input, select, textarea').forEach(el => el.disabled = true);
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
      if (voice || message) offerGoalEdit(previousGoals);
      if (!dialog.open && page === 'chat' && message) $('#message').focus({ preventScroll: true });
    } catch (error) {
      request.sending = false;
      dialog.querySelector('[data-action="close"]').disabled = false;
      if (error.rejected && originalForm) {
        request = null;
        dialog.querySelectorAll('button, input, select, textarea').forEach(el => el.disabled = false);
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
        <p>Назовите покупку и сумму или создайте цель. Например, «Создай цель на отпуск, 300 тысяч тенге к июню».</p>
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
    const writing = Boolean(draft.trim());
    $('#composer [type="submit"]').hidden = !writing;
    $('#composer [data-action="voice"]').hidden = writing;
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
      case 'family':
        openDialog(state.family_name || 'Моя семья', `
          <p>У всех участников один бюджет, общая история операций и цели. Переписку с помощником каждый видит только свою.</p>
          <dl>${(state.members || []).map(member => `<div><dt>${esc(member.name)}</dt><dd>${member.me ? 'Вы' : 'В семье'}</dd></div>`).join('')}</dl>
          ${state.member_count === 1 ? '<p>Чтобы подключиться, второму участнику нужно нажать «Открыть бюджет» в вашей группе. Если Telegram не подтвердит участие, напишите в группе «Бюджет» и нажмите кнопку ещё раз.</p>' : ''}
          <button class="primary wide" data-action="close">Понятно</button>`);
        break;
      case 'refresh': refresh(); break;
      case 'dismiss': notice.hidden = true; break;
      case 'voice': startVoice(); break;
      case 'receipt': chooseReceipt(); break;
      case 'attach': chooseReceipt('gallery'); break;
      case 'camera':
      case 'gallery':
        if (dialog.open) dialog.querySelector('#' + action).click();
        else chooseReceipt(action);
        break;
      case 'remove-photo':
      case 'replace-photo':
        request = null;
        if (photo?.fromChat && action === 'remove-photo') {
          if (photo.hasCaption) draft = photo.caption;
          closeDialog();
          go('chat', true);
        } else {
          if (photo?.url) URL.revokeObjectURL(photo.url);
          photo.url = photo.file = null;
          chooseReceipt();
        }
        break;
      case 'retry-receipt': sendReceipt(request); break;
      case 'correct-receipt':
        draft = `Исправь покупку «${selected.title || selected.category}» за ${money(selected.amount, selected.currency)} от ${dateText(selected.date, true)}. `;
        closeDialog();
        go('chat', true);
        break;
      case 'transfer':
        transferEntry = id ? selected : null;
        window.familyTransfer({ data: transferEntry?.transfer || null, openDialog, submit, api, icon, esc, money, closeDialog });
        break;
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
    if (field.id === 'caption') photo.caption = field.value;
    if (field.form?.id === 'change' && field.form.dataset.action !== 'transfer') {
      field.removeAttribute('aria-invalid');
      $('#form-error').textContent = '';
    }
  });

  document.addEventListener('change', event => {
    const field = event.target;
    if (field.id === 'camera' || field.id === 'gallery') previewReceipt(field.files[0]);
    if (field.name === 'translate_only') {
      photo.translateOnly = field.checked;
      $('#receipt [type="submit"]').textContent = field.checked ? 'Перевести чек' : 'Учесть чек';
    }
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
    if (event.target.dataset.action === 'transfer') return;
    event.preventDefault();
    if (event.target.id === 'receipt') submitReceipt(event.target);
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
  window.addEventListener('pageshow', event => { if (event.persisted) onResume(); });
  window.addEventListener('online', onResume);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) onResume(); });
  if (telegram?.isVersionAtLeast?.('8.0')) {
    telegram.onEvent('activated', onResume);
    telegram.onEvent('deactivated', () => { suspended = true; });
  }
  setInterval(syncFamily, 20000);

  // iOS WebViews resize the visible viewport for the keyboard, but may leave 100dvh unchanged.
  function updateViewport() {
    if (!window.visualViewport || window.visualViewport.scale !== 1) return;
    document.documentElement.style.setProperty('--view-height', `${window.visualViewport.height}px`);
  }
  window.visualViewport?.addEventListener('resize', updateViewport);
  updateViewport();

  nav.innerHTML = Object.entries(pages).map(([key, label]) =>
    `<button data-page="${key}">${icon(key)}${label}</button>`).join('');
  $('.refresh').innerHTML = icon('refresh', 20);
  if (telegram?.isVersionAtLeast?.('6.1')) {
    back.onClick(() => dialog.open ? closeDialog() : go('overview'));
    if (telegram.isVersionAtLeast('6.9')) {
      telegram.setHeaderColor('#050507');
      telegram.setBackgroundColor('#050507');
      if (telegram.isVersionAtLeast('7.10')) telegram.setBottomBarColor?.('#050507');
    }
  }
  telegram?.ready();
  telegram?.expand();
  refresh();
})();
