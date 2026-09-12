(() => {
  'use strict';
  const config = JSON.parse(document.getElementById('locale-config').textContent);
  window.govticLocale = Object.freeze({
    ...config,
    money: value => value == null ? '—' : new Intl.NumberFormat(config.language, {style: 'currency', currency: config.currency}).format(value),
    number: value => new Intl.NumberFormat(config.language, {maximumFractionDigits: 4}).format(value),
    date: (value, options = {}) => new Intl.DateTimeFormat(config.language, {timeZone: config.timeZone, ...options}).format(value),
  });
})();
