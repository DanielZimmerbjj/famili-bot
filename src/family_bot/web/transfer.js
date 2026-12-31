(() => {
  'use strict';

  const cash = 'Наличные';
  const currencies = ['KZT', 'THB', 'VND', 'USD', 'EUR', 'RUB'];
  const amounts = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 });
  const rates = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 8 });
  const decimal = text => text.replace(/\s+/gu, '').replace(',', '.');
  const validAmount = text => /^\d+(\.\d{1,2})?$/.test(text) && Number(text) <= 1e13;

  // Keep the fee, rate and rounded payout in exact decimal units.
  function units(decimal, places) {
    const [whole, fraction = ''] = decimal.split('.');
    return BigInt(whole + fraction.padEnd(places, '0'));
  }

  function payout(debited, fee, rate, feeInSource, included) {
    if (!validAmount(debited) || !validAmount(fee)
        || !/^\d+(\.\d{1,8})?$/.test(rate) || !Number(rate)) return '';
    const price = units(rate, 8);
    // An included ATM fee in the payout currency is deducted after conversion.
    const deduction = included ? units(fee, 2) : 0n;
    const net = units(debited, 2) - (feeInSource ? deduction : 0n);
    const converted = (net * 100000000n + price / 2n) / price;
    const cents = converted - (feeInSource ? 0n : deduction);
    if (cents <= 0n) return '0,00';
    return `${cents / 100n},${String(cents % 100n).padStart(2, '0')}`;
  }

  // The API serializes Decimal with up to eight places, including e.g. 1E-8.
  function tenge(...values) {
    const sum = values.reduce((total, value) => {
      const text = String(value);
      return total + units(/[eE]/.test(text) ? Number(text).toFixed(8) : text, 8);
    }, 0n);
    const cents = (sum + 500000n) / 1000000n;
    if (sum && !cents) return '< 0,01 ₸';
    const fraction = String(cents % 100n).padStart(2, '0').replace(/0+$/, '');
    return amounts.format(cents / 100n) + (fraction ? ',' + fraction : '') + ' ₸';
  }

  function breakdown(transfer, quote, preview) {
    const list = document.createElement('dl');
    list.className = 'transfer-breakdown';
    const row = (label, value) => {
      const line = document.createElement('div');
      const term = document.createElement('dt');
      const amount = document.createElement('dd');
      term.textContent = label;
      amount.textContent = value;
      line.append(term, amount);
      list.append(line);
    };
    const { source_currency: from, destination_currency: to } = transfer;
    const feeCurrency = transfer.fee_currency || from;
    const separate = transfer.fee_included === false;
    if (!preview) {
      row(separate ? 'Списано без комиссии' : 'Списано всего', `${amounts.format(transfer.debited)} ${from}`);
      row('Получено', `${amounts.format(transfer.received)} ${to}`);
    }
    const fee = tenge(quote.fee_kzt);
    const inferred = preview && from === to && !Number(transfer.fee) && Number(quote.fee);
    const feeLabel = separate ? 'Комиссия сверху' : 'Комиссия включена';
    row(inferred ? 'Комиссия по разнице' : Number(quote.fee) ? feeLabel : 'Комиссия',
      feeCurrency === 'KZT' || !Number(quote.fee) ? fee : `${amounts.format(quote.fee)} ${feeCurrency} · ${fee}`);
    if (from !== to) {
      const price = value => `1 ${to} = ${rates.format(value)} ${from}`;
      row('Ваш курс', price(quote.actual_rate));
      row('Курс НБК', price(quote.reference_rate));
      row('Потери на курсе', tenge(quote.loss_kzt));
    }
    if (preview) row('В расходы', tenge(quote.fee_kzt, quote.loss_kzt));
    return list;
  }

  window.familyTransferDetails = data => breakdown(data, data, false).outerHTML;

  window.familyTransfer = ({ data, openDialog, submit, api, icon, esc }) => {
    const withdrawal = data?.destination === cash;
    const amountInput = name => `<input id="transfer-${name}" name="${name}" inputmode="decimal"
      maxlength="26" placeholder="0" ${name !== 'fee' ? 'required' : ''} aria-describedby="form-error"
      value="${data && Number(data[name]) ? amounts.format(data[name]) : ''}">`;
    const amountRow = (amount, name, initial, label) => {
      const currency = data?.[name] || initial;
      const options = [...new Set([...currencies, currency])].map(code =>
        `<option ${code === currency ? 'selected' : ''}>${esc(code)}</option>`).join('');
      return `<div class="transfer-amount">
        ${amountInput(amount)}
        <select name="${name}" aria-label="${label}">${options}<option value="">Другая</option></select>
      </div>
      <label class="transfer-code" hidden>Код валюты
        <input name="${name}_code" placeholder="ABC" maxlength="3" autocapitalize="characters"
          spellcheck="false" aria-label="${label}, код из трёх букв" aria-describedby="form-error">
      </label>`;
    };

    openDialog(data ? 'Изменить операцию' : 'Новая операция', `
      <form id="change" data-action="transfer" class="transfer-editor" autocomplete="off" novalidate>
        <div class="transfer-mode" role="group" aria-label="Тип операции">
          <label><input type="radio" class="visually-hidden" name="mode" value="bank" ${withdrawal ? '' : 'checked'}>
            <span>${icon('transfer', 18)}Перевод</span></label>
          <label><input type="radio" class="visually-hidden" name="mode" value="cash" ${withdrawal ? 'checked' : ''}>
            <span>${icon('income', 18)}Снятие</span></label>
        </div>
        <div class="transfer-banks">
          <label>Откуда<input name="source" maxlength="100" value="${esc(data?.source)}"
            required placeholder="Ваш банк" aria-describedby="form-error"></label>
          <label>Куда<input name="destination" maxlength="100" value="${esc(data?.destination)}"
            required placeholder="Банк" aria-describedby="form-error" ${withdrawal ? 'readonly' : ''}></label>
        </div>
        <div>
          <label id="debit-label" for="transfer-debited">Списано всего</label>
          ${amountRow('debited', 'source_currency', 'KZT', 'Валюта списания')}
        </div>
        <div>
          <div class="transfer-method">
            <label id="received-label" for="transfer-received">Получено</label>
            <button type="button" class="link" aria-controls="rate-field" aria-expanded="false">Ввести курс</button>
          </div>
          ${amountRow('received', 'destination_currency', 'THB', 'Валюта получения')}
        </div>
        <label id="rate-field" hidden><span></span>
          <input name="rate" inputmode="decimal" maxlength="26" placeholder="0" aria-describedby="form-error">
        </label>
        <div>
          <label for="transfer-fee">Комиссия</label>
          <div class="transfer-amount">
            ${amountInput('fee')}
            <select name="fee_currency" aria-label="Валюта комиссии"></select>
          </div>
          <label class="transfer-included">
            <input name="fee_included" type="checkbox" ${data?.fee_included === false ? '' : 'checked'}>
            Комиссия включена в списание
          </label>
        </div>
        <div class="transfer-preview" role="status" aria-atomic="true"></div>
        <span id="form-error" class="error" role="alert"></span>
        <button class="primary wide" type="submit">Рассчитать</button>
      </form>`);

    const form = document.querySelector('#change');
    const fields = form.elements;
    const rateField = form.querySelector('#rate-field');
    const method = form.querySelector('.transfer-method button');
    const preview = form.querySelector('.transfer-preview');
    const error = form.querySelector('#form-error');
    const button = form.querySelector('button[type=submit]');
    const path = '/transfer/quote' + (data?.id ? '?id=' + encodeURIComponent(data.id) : '');
    let bank = withdrawal ? '' : fields.destination.value;
    let feeInDestination = data?.fee_currency && data.fee_currency !== data.source_currency;
    let feePair;
    let previousAmount = '';
    let timer;
    let revision = 0;
    let quoted = null;

    function currency(name) {
      const code = fields[name + '_code'];
      code.parentElement.hidden = !!fields[name].value;
      code.required = !code.parentElement.hidden;
      return fields[name].value || code.value.trim().toUpperCase();
    }

    function feeCurrency(from, to) {
      const selector = fields.fee_currency;
      const pair = from + '/' + to;
      if (pair !== feePair) {
        // Preserve which side charged the fee when editing a currency or its ISO code.
        feePair = pair;
        const choices = [...new Set([from, to].filter(Boolean))];
        selector.replaceChildren(...choices.map(code => new Option(code, code)));
        selector.disabled = choices.length < 2;
        selector.value = (feeInDestination ? to : from) || choices[0] || '';
      }
      return selector.value;
    }

    function setRateMode(enabled) {
      if (enabled) previousAmount = fields.received.value;
      else if (!fields.received.value) fields.received.value = previousAmount;
      rateField.hidden = !enabled;
      fields.received.readOnly = fields.rate.required = enabled;
      fields.rate.value = '';
      method.textContent = enabled ? 'Ввести сумму' : 'Ввести курс';
      method.setAttribute('aria-expanded', String(enabled));
    }

    function read(showError) {
      const source = fields.source.value.trim();
      const destination = fields.destination.value.trim();
      const source_currency = currency('source_currency');
      const destination_currency = currency('destination_currency');
      const fromValid = /^[A-Z]{3}$/.test(source_currency);
      const toValid = /^[A-Z]{3}$/.test(destination_currency);
      const same = source_currency === destination_currency;
      const debited = decimal(fields.debited.value);
      const fee = decimal(fields.fee.value) || '0';
      const fee_currency = feeCurrency(fromValid ? source_currency : '', toValid ? destination_currency : '');
      const fee_included = fields.fee_included.checked;
      const feeInSource = fee_currency === source_currency;
      form.querySelector('#debit-label').textContent = fee_included ? 'Списано всего' : 'Списано без комиссии';
      form.querySelector('#received-label').textContent = fields.destination.readOnly ? 'Получено на руки' : 'Получено';
      fields.fee.placeholder = same && fee_included ? 'По разнице' : '0';
      method.hidden = same || !fromValid || !toValid;
      if (!rateField.hidden) {
        rateField.querySelector('span').textContent = `Сколько ${source_currency} за 1 ${destination_currency}`;
        fields.received.value = payout(debited, fee, decimal(fields.rate.value), feeInSource, fee_included);
      }
      const received = decimal(fields.received.value);
      function invalid(field, message) {
        if (showError) {
          // Keep the message beside the field when the keyboard covers the bottom.
          let group = field;
          while (group.parentElement !== form) group = group.parentElement;
          group.after(error);
          field.setAttribute('aria-invalid', 'true');
          error.textContent = message;
          field.focus();
        }
        return null;
      }
      if (!source) return invalid(fields.source, 'Укажите банк или счёт списания.');
      if (!destination) return invalid(fields.destination, 'Укажите банк или счёт получения.');
      const codeError = 'Введите три латинские буквы кода валюты.';
      if (!fromValid) return invalid(fields.source_currency_code, codeError);
      if (!toValid) return invalid(fields.destination_currency_code, codeError);
      const amountError = 'Введите сумму от 0,01 до 10 трлн, до двух знаков после запятой.';
      if (!validAmount(debited) || !Number(debited)) return invalid(fields.debited, amountError);
      if (!validAmount(fee)) return invalid(fields.fee, 'Введите комиссию от нуля, до двух знаков после запятой.');
      if (fee_included && feeInSource && Number(fee) >= Number(debited)) {
        return invalid(fields.fee, 'Комиссия должна быть меньше суммы списания.');
      }
      if (!rateField.hidden && !received) return invalid(fields.rate, 'Введите курс больше нуля, до восьми знаков после запятой.');
      if (!validAmount(received) || !Number(received)) {
        return rateField.hidden ? invalid(fields.received, amountError)
          : invalid(fields.rate, 'Проверьте курс и комиссию. Сумма получения должна быть от 0,01 до 10 трлн.');
      }
      return { source, destination, debited, source_currency, received, destination_currency, fee, fee_currency, fee_included };
    }

    async function calculate(transfer, version) {
      if (!form.isConnected) return;
      button.disabled = true;
      button.textContent = 'Считаем…';
      preview.textContent = 'Рассчитываем расходы…';
      try {
        const quote = await api(path, transfer);
        if (!form.isConnected || version !== revision) return;
        preview.replaceChildren(breakdown(transfer, quote, true));
        quoted = JSON.stringify(transfer);
        button.textContent = 'Сохранить';
      } catch (cause) {
        if (!form.isConnected || version !== revision) return;
        preview.replaceChildren();
        error.textContent = cause.message;
        button.textContent = 'Повторить расчёт';
      } finally {
        if (version === revision) button.disabled = false;
      }
    }

    function refresh(explicit = false) {
      clearTimeout(timer);
      revision++;
      const invalid = form.querySelector('[aria-invalid]');
      if (invalid) {
        invalid.removeAttribute('aria-invalid');
        button.before(error);
      }
      error.textContent = '';
      const transfer = read(explicit);
      if (explicit && transfer && quoted === JSON.stringify(transfer)) {
        submit({ action: 'transfer', id: data?.id || null, version_id: data?.entry_id || null, transfer });
        return;
      }
      quoted = null;
      button.disabled = false;
      button.textContent = 'Рассчитать';
      preview.textContent = 'В расходы попадут только комиссия и потери на курсе.';
      if (transfer) {
        if (explicit) calculate(transfer, revision);
        else timer = setTimeout(calculate, 350, transfer, revision);
      }
    }

    form.addEventListener('input', ({ target }) => {
      if (target.name === 'mode') {
        const takeCash = target.value === 'cash';
        if (!data && !fields.fee.value) {
          feeInDestination = takeCash;
          feePair = null;
        }
        if (takeCash) bank = fields.destination.value;
        fields.destination.value = takeCash ? cash : bank;
        fields.destination.readOnly = takeCash;
      }
      if (target.name === 'fee_currency') {
        feeInDestination = target.value !== currency('source_currency');
      } else if (target.name.includes('_currency') && !rateField.hidden) {
        fields.received.value = previousAmount;
        setRateMode(false);
      }
      refresh();
      if (target.tagName === 'SELECT' && !target.value) fields[target.name + '_code'].focus();
    });
    method.addEventListener('click', () => {
      setRateMode(rateField.hidden);
      refresh();
      (rateField.hidden ? fields.received : fields.rate).focus();
    });
    form.addEventListener('keydown', event => {
      if (event.key === 'Enter' && event.target.tagName === 'INPUT' && !event.isComposing && quoted) {
        // Completing text entry should not silently accept a just-arrived quote.
        event.preventDefault();
        button.focus();
      }
    });
    form.addEventListener('submit', event => {
      event.preventDefault();
      if (!button.disabled) refresh(true);
    });
    refresh();
  };
})();
