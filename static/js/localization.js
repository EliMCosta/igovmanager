(() => {
  'use strict';
  const config = JSON.parse(document.getElementById('locale-config').textContent);
  const money = value => value == null ? '—' : new Intl.NumberFormat(
    config.language,
    config.currency ? {style: 'currency', currency: config.currency} : {minimumFractionDigits: 2, maximumFractionDigits: 2},
  ).format(value);
  const separators = new Intl.NumberFormat(config.language).formatToParts(12345.6);
  const decimal = separators.find(part => part.type === 'decimal').value;
  const group = separators.find(part => part.type === 'group')?.value;

  function moneyInput(value) {
    const [integer, fraction, ...extra] = value.trim().split(decimal);
    if (extra.length) return '';
    const groups = integer.split(group);
    if (groups.length > 1 && (!/^[+-]?\d{1,3}$/.test(groups[0]) || groups.slice(1).some(part => !/^\d{3}$/.test(part)))) {
      return '';
    }
    const normalized = fraction === undefined ? groups.join('') : `${groups.join('')}.${fraction}`;
    return /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/.test(normalized) ? money(normalized) : '';
  }

  window.govticLocale = Object.freeze({
    ...config,
    // Until the organization picks a currency, amounts show as plain numbers.
    money,
    moneyInput,
    number: value => new Intl.NumberFormat(config.language, {maximumFractionDigits: 4}).format(value),
    date: (value, options = {}) => new Intl.DateTimeFormat(config.language, {timeZone: config.timeZone, ...options}).format(value),
  });
})();
