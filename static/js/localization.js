(() => {
  'use strict';
  const config = JSON.parse(document.getElementById('locale-config').textContent);
  window.govticLocale = Object.freeze({
    ...config,
    // Until the organization picks a currency, amounts show as plain numbers.
    money: value => value == null ? '—' : new Intl.NumberFormat(config.language, config.currency ? {style: 'currency', currency: config.currency} : {minimumFractionDigits: 2, maximumFractionDigits: 2}).format(value),
    number: value => new Intl.NumberFormat(config.language, {maximumFractionDigits: 4}).format(value),
    date: (value, options = {}) => new Intl.DateTimeFormat(config.language, {timeZone: config.timeZone, ...options}).format(value),
  });
})();
