(() => {
  'use strict';
  const within = (root, selector) => [...(root.matches?.(selector) ? [root] : []), ...root.querySelectorAll(selector)];
  const tips = new Map();
  const menus = new Map();
  let sequence = 0;
  const floating = (trigger, popup, placement = 'bottom-end') => {
    const { computePosition, autoUpdate, offset, flip, shift } = window.FloatingUIDOM;
    return autoUpdate(trigger, popup, () => {
      computePosition(trigger, popup, { placement, strategy: 'fixed', middleware: [offset(6), flip(), shift({ padding: 8 })] })
        .then(({ x, y }) => { popup.style.left = `${x}px`; popup.style.top = `${y}px`; });
    });
  };
  function initializeTooltips(root) {
    within(root, '.ui-button-icon[title], [data-action-tooltip], [data-ui-tooltip]').forEach(trigger => {
      if (tips.has(trigger)) return;
      const label = trigger.getAttribute('title') || trigger.getAttribute('aria-label');
      if (!label) return;
      trigger.removeAttribute('title');
      const tip = document.createElement('div');
      tip.className = 'ui-tooltip'; tip.id = `ui-tooltip-${++sequence}`;
      tip.setAttribute('role', 'tooltip'); tip.setAttribute('popover', 'manual'); tip.textContent = label;
      const previousDescription = trigger.getAttribute('aria-describedby');
      const controller = new AbortController();
      const record = { tip, controller, stop: null, hideTimer: null };
      const hide = () => {
        clearTimeout(record.hideTimer);
        record.stop?.(); record.stop = null;
        if (tip.matches(':popover-open')) tip.hidePopover();
        tip.remove();
        if (previousDescription) trigger.setAttribute('aria-describedby', previousDescription);
        else trigger.removeAttribute('aria-describedby');
      };
      const show = () => {
        clearTimeout(record.hideTimer);
        if (trigger.getAttribute('aria-expanded') === 'true' || tip.isConnected) return;
        (trigger.closest('dialog, [data-project-viewport]') || document.body).append(tip);
        trigger.setAttribute('aria-describedby', [previousDescription, tip.id].filter(Boolean).join(' '));
        tip.showPopover(); record.stop = floating(trigger, tip, 'top');
      };
      record.hide = hide;
      for (const event of ['mouseenter', 'focus']) trigger.addEventListener(event, show, { signal: controller.signal });
      const leave = () => {
        record.hideTimer = setTimeout(() => {
          if (document.activeElement !== trigger && !trigger.matches(':hover') && !tip.matches(':hover')) hide();
        }, 150);
      };
      trigger.addEventListener('mouseleave', leave, { signal: controller.signal });
      tip.addEventListener('mouseenter', () => clearTimeout(record.hideTimer), { signal: controller.signal });
      tip.addEventListener('mouseleave', leave, { signal: controller.signal });
      trigger.addEventListener('blur', hide, { signal: controller.signal });
      // A help button does nothing else, so its click (the only gesture on touch screens) opens the tip.
      trigger.addEventListener('click', trigger.dataset.uiTooltip === 'help' ? show : hide, { signal: controller.signal });
      tips.set(trigger, record);
    });
  }
  function updateLabel(button, label) {
    button.setAttribute('aria-label', label);
    const span = button.querySelector('[data-action-label]');
    if (span) span.textContent = label;
    if (tips.has(button)) tips.get(button).tip.textContent = label;
    else if (button.classList.contains('ui-button-icon')) button.title = label;
  }
  function setIcon(button, name, label) {
    const template = document.querySelector(`template[data-action-icon="${name}"]`);
    if (!template) throw new Error(interpolate(gettext('Unregistered Action Icon: %(value0)s'), {value0: name}, true));
    button.replaceChildren(template.content.cloneNode(true));
    button.classList.toggle('ui-button-icon', ['close', 'fullscreen', 'exit_fullscreen'].includes(name));
    updateLabel(button, label); initializeTooltips(button);
  }
  function attachMenu(trigger, popup) {
    if (menus.has(trigger)) return;
    popup.id ||= `ui-menu-${++sequence}`;
    popup.setAttribute('popover', 'auto');
    // Let native light dismissal recognize the trigger; clicks are handled below.
    trigger.popoverTargetElement = popup;
    trigger.setAttribute('aria-controls', popup.id); trigger.setAttribute('aria-expanded', 'false');
    // These popovers contain ordinary links and forms, so retain their native roles.
    const controller = new AbortController();
    const record = { popup, controller, stop: null };
    const close = (restore = false) => {
      record.stop?.(); record.stop = null;
      if (popup.matches(':popover-open')) popup.hidePopover();
      trigger.setAttribute('aria-expanded', 'false');
      if (restore && trigger.isConnected) trigger.focus();
    };
    const open = () => {
      if (popup.matches(':popover-open')) return;
      for (const [other, menu] of menus) if (other !== trigger) menu.close();
      tips.get(trigger)?.hide(); popup.showPopover(); trigger.setAttribute('aria-expanded', 'true');
      record.stop = floating(trigger, popup);
    };
    record.close = close; record.open = open; menus.set(trigger, record);
    trigger.addEventListener('click', event => {
      event.preventDefault();
      popup.matches(':popover-open') ? close() : open();
    }, { signal: controller.signal });
    popup.addEventListener('toggle', () => { if (!popup.matches(':popover-open')) close(); }, { signal: controller.signal });
    const keyboard = event => {
      if (!['ArrowDown', 'ArrowUp', 'Home', 'End', 'Escape'].includes(event.key)) return;
      if (event.target.matches('input, textarea, select')) return;
      event.preventDefault(); event.stopPropagation();
      if (event.key === 'Escape') { close(true); return; }
      open();
      const items = [...popup.querySelectorAll('a[href], button:not(:disabled)')].filter(el => el.getAttribute('aria-disabled') !== 'true' && el.getClientRects().length);
      if (!items.length) return;
      const current = items.indexOf(document.activeElement);
      const index = event.key === 'Home' ? 0 : event.key === 'End' ? items.length - 1
        : current < 0 ? (event.key === 'ArrowUp' ? items.length - 1 : 0)
          : (current + (event.key === 'ArrowUp' ? -1 : 1) + items.length) % items.length;
      items[index].focus();
    };
    trigger.addEventListener('keydown', keyboard, { signal: controller.signal });
    popup.addEventListener('keydown', keyboard, { signal: controller.signal });
    const blur = () => setTimeout(() => {
      if (document.activeElement !== trigger && !popup.contains(document.activeElement)) close();
    }, 0);
    trigger.addEventListener('focusout', blur, { signal: controller.signal });
    popup.addEventListener('focusout', blur, { signal: controller.signal });
    return record;
  }
  function enhanceMenu(group) {
    if (group.dataset.actionMenuReady) return;
    group.dataset.actionMenuReady = 'true';
    // The template explicitly marks secondary actions; an unscoped group declares all its children secondary.
    const items = [...group.querySelectorAll(group.hasAttribute('data-action-menu-scope') ? '[data-secondary-action]' : ':scope > a, :scope > form, :scope > details')];
    if (!items.length) { if (!group.hasAttribute('data-action-menu-scope')) group.hidden = true; return; }
    const wrapper = document.createElement('div'); wrapper.className = 'ui-menu action-menu';
    const trigger = document.createElement('button'); trigger.type = 'button'; trigger.className = 'ui-button ui-button-secondary';
    const label = group.dataset.actionMenu || gettext('More actions');
    trigger.textContent = label; trigger.setAttribute('aria-label', label);
    const popup = document.createElement('div'); popup.className = 'ui-menu-popup action-menu-popup';
    wrapper.append(trigger, popup); group.append(wrapper);
    const panels = document.createElement('div'); panels.className = 'action-panels'; group.after(panels);
    const record = attachMenu(trigger, popup);
    let divided = false;
    items.forEach(item => {
      if (item.hasAttribute('data-destructive') && !divided) {
        if (popup.children.length) { const separator = document.createElement('hr'); separator.className = 'ui-menu-divider'; popup.append(separator); }
        divided = true;
      }
      let control;
      if (item.tagName === 'DETAILS') {
        const summary = item.querySelector(':scope > summary');
        const text = summary.textContent.trim();
        control = document.createElement('button'); control.type = 'button'; control.textContent = text;
        item.id ||= `action-panel-${++sequence}`;
        control.setAttribute('aria-controls', item.id); control.setAttribute('aria-expanded', 'false');
        summary.hidden = true; item.classList.add('action-panel'); item.hidden = true;
        item.setAttribute('role', 'region'); item.setAttribute('aria-label', text);
        const heading = document.createElement('h3'); heading.className = 'text-base'; heading.textContent = text; summary.after(heading);
        const cancel = document.createElement('button'); cancel.type = 'button'; cancel.className = 'ui-button ui-button-secondary mt-2'; cancel.textContent = gettext('Cancel');
        const closePanel = () => { item.open = false; item.hidden = true; control.setAttribute('aria-expanded', 'false'); };
        cancel.addEventListener('click', () => { closePanel(); trigger.focus(); });
        item.addEventListener('keydown', event => { if (event.key === 'Escape') { event.preventDefault(); event.stopPropagation(); closePanel(); trigger.focus(); } });
        item.append(cancel); panels.append(item);
        control.addEventListener('click', () => {
          panels.querySelectorAll('details').forEach(panel => { panel.hidden = true; panel.open = false; });
          popup.querySelectorAll('[aria-expanded]').forEach(button => button.setAttribute('aria-expanded', 'false'));
          record.close(); item.hidden = false; item.open = true; control.setAttribute('aria-expanded', 'true');
          item.querySelector('input:not([type=hidden]):not(:disabled), select:not(:disabled), textarea:not(:disabled), button:not(:disabled)')?.focus();
        });
        popup.append(control);
      } else { control = item.tagName === 'FORM' ? item.querySelector('button') : item; popup.append(item); }
      if (control) {
        [...control.classList].filter(name => name.startsWith('ui-button')).forEach(name => control.classList.remove(name));
        control.classList.add('ui-menu-item');
        if (item.hasAttribute('data-destructive')) control.classList.add('text-danger');
      }
    });
    if (!panels.children.length) panels.remove();
  }
  function initialize(root = document) {
    within(root, '[data-action-menu], [data-action-menu-scope]').forEach(enhanceMenu);
    within(root, '[data-menu-toggle]').forEach(trigger => attachMenu(trigger, document.getElementById(trigger.getAttribute('aria-controls'))));
    initializeTooltips(root);
  }
  function dispose(root) {
    for (const [trigger, tip] of tips) if (root === trigger || root.contains(trigger)) { tip.hide(); tip.controller.abort(); tips.delete(trigger); }
    for (const [trigger, menu] of menus) if (root === trigger || root.contains(trigger)) { menu.close(); menu.controller.abort(); menus.delete(trigger); }
  }
  document.addEventListener('keydown', event => { if (event.key === 'Escape') tips.forEach(tip => tip.hide()); }, true);
  document.addEventListener('htmx:load', event => initialize(event.detail.elt));
  document.addEventListener('htmx:beforeCleanupElement', event => dispose(event.detail.elt));
  window.GovActionUI = { initialize, dispose, updateLabel, setIcon };
  initialize();
})();
