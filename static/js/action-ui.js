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
    within(root, '.ui-button-icon, [data-action-tooltip], [data-ui-tooltip]').forEach(trigger => {
      if (tips.has(trigger)) return;
      const label = trigger.getAttribute('title') || trigger.getAttribute('aria-label') || trigger.querySelector('[data-action-label]')?.textContent.trim();
      if (!label) return;
      trigger.removeAttribute('title');
      const tip = document.createElement('div');
      tip.className = 'ui-tooltip'; tip.id = `ui-tooltip-${++sequence}`;
      tip.setAttribute('role', 'tooltip'); tip.setAttribute('popover', 'manual'); tip.textContent = label;
      // Icon tooltips usually repeat the accessible name. Exposing that same
      // text as a description makes screen readers announce it twice.
      const accessibleName = trigger.getAttribute('aria-label') || trigger.querySelector('[data-action-label]')?.textContent.trim() || trigger.textContent.trim();
      const normalizedName = accessibleName.replace(/\s+/g, ' ').trim();
      const repeatsName = normalizedName.includes(label.replace(/\s+/g, ' ').trim());
      if (repeatsName) tip.setAttribute('aria-hidden', 'true');
      const previousDescription = trigger.getAttribute('aria-describedby');
      const controller = new AbortController();
      const record = { tip, controller, stop: null, hideTimer: null, repeatsName };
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
        if (!record.repeatsName) trigger.setAttribute('aria-describedby', [previousDescription, tip.id].filter(Boolean).join(' '));
        tip.showPopover(); record.stop = floating(trigger, tip, 'top');
      };
      record.hide = hide; record.show = show;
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
    if (tips.has(button)) {
      const record = tips.get(button);
      const wasVisible = record.tip.isConnected;
      record.hide(); record.repeatsName = true;
      record.tip.textContent = label; record.tip.setAttribute('aria-hidden', 'true');
      if (wasVisible) record.show();
    }
    else if (button.classList.contains('ui-button-icon')) button.title = label;
  }
  const ACTION_ICON_GLYPHS = new Set([
    'next', 'external', 'open', 'read', 'help', 'more', 'follow', 'unfollow', 'fullscreen', 'exit_fullscreen',
    'edit', 'search', 'filter', 'download', 'back', 'clear', 'add', 'undo', 'redo', 'start', 'calendar',
    'keyboard', 'expand', 'collapse', 'expand_all', 'collapse_all', 'process', 'save', 'delete', 'copy',
    'refresh', 'upload', 'send', 'check', 'reject', 'archive', 'publish', 'pause', 'play', 'warning',
    'assign', 'link', 'unlink', 'up', 'down', 'zoom_in', 'zoom_out', 'settings', 'comment', 'lock', 'history',
  ]);
  const SVG_NS = 'http://www.w3.org/2000/svg';
  function buildActionIconSvg(glyph) {
    const sprite = document.body?.dataset?.iconSprite || '/static/img/icons.svg';
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('class', 'icon');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('focusable', 'false');
    const use = document.createElementNS(SVG_NS, 'use');
    use.setAttribute('href', `${sprite}#action-${glyph}`);
    svg.append(use);
    return svg;
  }
  function setIcon(button, name, label) {
    const template = document.querySelector(`template[data-action-icon="${name}"]`);
    if (template) {
      button.replaceChildren(template.content.cloneNode(true));
    } else {
      const glyph = name === 'close' ? 'clear' : name;
      if (!ACTION_ICON_GLYPHS.has(glyph)) {
        throw new Error(interpolate(gettext('Unregistered action icon: %(value0)s'), {value0: name}, true));
      }
      const nodes = [buildActionIconSvg(glyph)];
      if (glyph === 'expand') nodes.push(buildActionIconSvg('collapse'));
      const span = document.createElement('span');
      span.setAttribute('data-action-label', '');
      nodes.push(span);
      button.replaceChildren(...nodes);
    }
    // Presentation belongs to the caller, not to the chosen glyph.
    if (name === 'close' && !button.classList.contains('ui-menu-item')) button.classList.add('ui-button-icon');
    updateLabel(button, label); initializeTooltips(button);
  }
  function overflowActions(group) {
    if (group.dataset.actionMenuReady) return;
    group.setAttribute('data-action-menu-scope', '');
    const actions = [...group.children].filter(item => item.matches('a.ui-button, button.ui-button, form, details.workflow-action, .ui-menu'));
    const limit = Number(group.dataset.actionLimit || 3);
    if (actions.length <= limit) return;
    // Templates explicitly opt in. Workflow steps and existing submenus stay direct.
    const keep = new Set(actions.filter(item => item.matches('[data-action-keep], .ui-menu') || item.querySelector('[data-action-keep]')
      || (item.matches('form') && item.querySelector('input:not([type=hidden]), select, textarea'))));
    const primary = actions.find(item => item.matches('.ui-button-primary') || item.querySelector('.ui-button-primary'));
    if (primary) keep.add(primary);
    for (const item of actions) if (keep.size < limit && !item.hasAttribute('data-secondary-action')) keep.add(item);
    for (const item of actions) if (!keep.has(item)) item.setAttribute('data-secondary-action', '');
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
    const items = [...group.querySelectorAll(group.hasAttribute('data-action-menu-scope') ? ':scope > [data-secondary-action]' : ':scope > a, :scope > button, :scope > form, :scope > details')];
    if (!items.length) { if (!group.hasAttribute('data-action-menu-scope')) group.hidden = true; return; }
    const wrapper = document.createElement('div'); wrapper.className = 'ui-menu action-menu';
    const trigger = document.createElement('button'); trigger.type = 'button'; trigger.className = 'ui-button ui-button-secondary';
    const label = group.dataset.actionMenu || gettext('More actions');
    setIcon(trigger, 'more', label);
    if (group.hasAttribute('data-action-row')) trigger.classList.add('ui-button-icon');
    const popup = document.createElement('div'); popup.className = 'ui-menu-popup action-menu-popup';
    wrapper.append(trigger, popup); group.append(wrapper);
    const panels = document.createElement('div'); panels.className = 'action-panels'; group.after(panels);
    const record = attachMenu(trigger, popup);
    const destructive = item => item.hasAttribute('data-destructive') || item.matches('.ui-button-destructive, .ui-button-danger') || !!item.querySelector('.ui-button-destructive, .ui-button-danger');
    const ordered = [...items.filter(item => !destructive(item)), ...items.filter(destructive)];
    let divided = false;
    ordered.forEach(item => {
      const isDestructive = destructive(item);
      if (isDestructive && !divided) {
        if (popup.children.length) { const separator = document.createElement('hr'); separator.className = 'ui-menu-divider'; popup.append(separator); }
        divided = true;
      }
      let control;
      if (item.tagName === 'DETAILS') {
        const summary = item.querySelector(':scope > summary');
        const text = summary.textContent.trim();
        control = document.createElement('button'); control.type = 'button';
        control.append(...[...summary.childNodes].map(node => node.cloneNode(true)));
        item.id ||= `action-panel-${++sequence}`;
        control.setAttribute('aria-controls', item.id); control.setAttribute('aria-expanded', 'false');
        summary.hidden = true; item.classList.add('action-panel'); item.hidden = true;
        item.setAttribute('role', 'region'); item.setAttribute('aria-label', text);
        const heading = document.createElement('h3'); heading.className = 'text-base'; heading.textContent = text; summary.after(heading);
        const cancel = document.createElement('button'); cancel.type = 'button'; cancel.className = 'ui-button ui-button-secondary mt-2'; setIcon(cancel, 'back', gettext('Cancel'));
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
        if (isDestructive) control.classList.add('text-danger');
      }
    });
    if (!panels.children.length) panels.remove();
  }
  function initialize(root = document) {
    within(root, '[data-action-overflow]').forEach(overflowActions);
    within(root, '[data-action-overflow]').forEach(enhanceMenu);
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
