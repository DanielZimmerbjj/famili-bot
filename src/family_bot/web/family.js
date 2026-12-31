(() => {
  'use strict';

  const plurals = new Intl.PluralRules('ru');
  const forms = { one: 'участник', few: 'участника', many: 'участников' };

  window.familyLabel = ({ state, esc, icon }) => {
    const name = esc(state.family_name || 'Моя семья');
    const count = Number(state.member_count);
    const members = Number.isInteger(count) && count >= 0
      ? `${count} ${forms[plurals.select(count)]}`
      : '';
    return `<button class="family-link" type="button" data-action="family"
      aria-label="${name}${members ? `, ${members}` : ''}. Открыть сведения о семье">
      <span>${name}</span>${members ? `<span>· ${members}</span>` : ''}${icon('next', 15)}
    </button>`;
  };

  window.familySavings = ({ state, money, esc, icon, dateText, overview }) => {
    const plan = state.savings_plan;
    const saved = state.saved;
    const title = 'Накопления за период';
    const hasTarget = Number(plan) > 0;
    const part = hasTarget ? Math.min(1, Math.max(0, Number(saved) / Number(plan))) : 0;
    const period = !overview && dateText && state.start && state.end
      ? `<span class="savings-period">${esc(dateText(state.start))} — ${esc(dateText(state.end))}</span>`
      : '';
    let status = '';
    if (hasTarget) {
      if (Number(state.savings_left) > 0) {
        status = `Осталось отложить <strong>${money(state.savings_left)}</strong>`;
      } else if (Number(state.savings_excess) > 0) {
        status = `Сверх плана <strong>${money(state.savings_excess)}</strong>`;
      } else {
        status = 'План выполнен';
      }
    } else if (plan != null && Number(state.income_gap) > 0) {
      status = `Плановый доход ниже бюджета на <strong>${money(state.income_gap)}</strong>`;
    }
    return `<section class="${overview ? 'income-summary' : 'period-savings'} panel">
      <div class="row savings-heading">
        <h2>${title}</h2>
        ${overview ? `<button type="button" class="link" data-page="goals">Цели ${icon('next', 16)}</button>` : period}
      </div>
      <dl class="savings-totals">
        <div><dt>План отложить</dt><dd>${plan == null ? 'Не задан' : money(plan)}</dd></div>
        <div><dt>Уже отложили</dt><dd>${money(saved)}</dd></div>
      </dl>
      ${hasTarget ? `<progress class="savings-progress" value="${part}" max="1" aria-label="${title}"></progress>` : ''}
      ${status ? `<p class="savings-status">${status}</p>` : ''}
      <details class="savings-details">
        <summary>Как считаем ${icon('next', 16)}</summary>
        <dl>
          <div><dt>Плановый доход</dt><dd>${state.planned_income == null ? 'Не задан' : money(state.planned_income)}</dd></div>
          <div><dt>Бюджет на расходы</dt><dd>${state.budget == null ? 'Не задан' : money(state.budget)}</dd></div>
          <div><dt>Получили за период</dt><dd>${money(state.income)}</dd></div>
        </dl>
        <p>Из планового дохода вычитаем бюджет на расходы.${plan != null && !hasTarget ? ' Если разница нулевая или отрицательная, план накоплений равен нулю.' : ''}</p>
        <p>В накопления входят только пополнения целей. Остаток бюджета автоматически не откладывается.</p>
      </details>
    </section>`;
  };
})();
