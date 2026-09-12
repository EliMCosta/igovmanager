(() => {
  "use strict";
  const tooltipSelector = '.btn-icon[title], .btn-icon[data-bs-original-title], [data-action-tooltip], [data-bs-toggle="tooltip"]';
  const within = (root, selector) => [...(root.matches?.(selector) ? [root] : []), ...root.querySelectorAll(selector)];
  let sequence = 0;
  const tips = new Map();
  const menus = new Map();

  function initializeTooltips(root) {
    within(root, tooltipSelector).forEach(trigger => {
      if (tips.has(trigger)) return;
      // Bootstrap stores one component per element: dropdowns own their button,
      // so their tooltip belongs to the surrounding dropdown instead.
      const dropdown = trigger.matches('[data-bs-toggle="dropdown"]');
      const target = dropdown ? trigger.closest('.dropdown') : trigger;
      const title = trigger.getAttribute('title') || trigger.getAttribute('data-bs-original-title') || trigger.getAttribute('aria-label');
      const instance = bootstrap.Tooltip.getOrCreateInstance(target, {
        container: trigger.closest('dialog, [data-project-viewport]') || document.body,
        trigger: "hover focus",
        // Immediate dismissal allows dialogs/HTMX to dispose safely during navigation.
        animation: false,
        ...(dropdown ? { title } : {}),
      });
      if (dropdown) {
        trigger.removeAttribute('title');
        target.addEventListener('show.bs.tooltip', event => {
          if (trigger.getAttribute('aria-expanded') === 'true') event.preventDefault();
        });
        trigger.addEventListener('show.bs.dropdown', () => instance.hide());
      }
      tips.set(trigger, instance);
    });
  }
  function updateLabel(button, label) {
    button.setAttribute('aria-label', label);
    const hiddenLabel = button.querySelector('[data-action-label]');
    if (hiddenLabel) hiddenLabel.textContent = label;
    if (tips.has(button)) {
      button.removeAttribute('title');
      button.setAttribute('data-bs-original-title', label);
      tips.get(button).setContent({ '.tooltip-inner': label });
    } else button.title = label;
  }
  function setIcon(button, name, label) {
    const template = document.querySelector(`template[data-action-icon="${name}"]`);
    if (!template) throw new Error(interpolate(gettext("Unregistered Action Icon: %(value0)s"), {value0: name}, true));
    button.replaceChildren(template.content.cloneNode(true));
    button.classList.add('btn-icon');
    updateLabel(button, label);
    initializeTooltips(button);
  }
  function positionMenu(menu, trigger) {
    const rect = trigger.getBoundingClientRect();
    menu.style.left = `${Math.max(8, Math.min(rect.right - menu.offsetWidth, innerWidth - menu.offsetWidth - 8))}px`;
    menu.style.top = `${Math.max(8, rect.bottom + menu.offsetHeight + 8 <= innerHeight ? rect.bottom + 4 : rect.top - menu.offsetHeight - 4)}px`;
  }
  function enhanceMenu(group) {
    if (group.dataset.actionMenuReady) return;
    group.dataset.actionMenuReady = 'true';
    const scoped = group.hasAttribute('data-action-menu-scope');
    if (group.hasAttribute('data-action-row') && group.querySelectorAll(':scope > .btn, :scope > form, :scope > details').length <= 2) return;
    const items = [...group.querySelectorAll(scoped ? '[data-secondary-action]' : ':scope > a, :scope > form, :scope > details')];
    if (!items.length) { if (!scoped) group.hidden = true; return; }
    const wrapper = document.createElement('div');
    wrapper.className = "dropdown action-menu";
    const trigger = document.createElement('button');
    trigger.type = 'button'; trigger.className = "btn btn-icon btn-outline-secondary";
    trigger.dataset.bsToggle = 'dropdown'; trigger.dataset.actionTooltip = '';
    const label = group.dataset.actionMenu || gettext("More actions");
    trigger.title = label; trigger.setAttribute('aria-label', label); trigger.setAttribute('aria-expanded', 'false');
    const icon = document.querySelector(`template[data-action-icon="${group.dataset.actionMenuIcon || 'more'}"]`);
    trigger.append(icon.content.cloneNode(true));
    trigger.querySelector('[data-action-label]').textContent = label;
    const menu = document.createElement('div');
    menu.className = "dropdown-menu action-menu-popup"; menu.id = `action-menu-${++sequence}`;
    menu.setAttribute('popover', 'manual'); trigger.setAttribute('aria-controls', menu.id);
    wrapper.append(trigger, menu); group.append(wrapper);
    const panels = document.createElement('div'); panels.className = 'action-panels';
    group.after(panels);
    const destructive = item => Boolean(item.querySelector('.btn-danger, .btn-outline-danger') || item.matches('.btn-danger, .btn-outline-danger'));
    let divided = false;
    items.sort((a, b) => Number(destructive(a)) - Number(destructive(b))).forEach(item => {
      const danger = destructive(item);
      if (danger && !divided) {
        if (menu.children.length) { const separator = document.createElement('hr'); separator.className = 'dropdown-divider'; menu.append(separator); }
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
        const heading = document.createElement('h3'); heading.className = 'h6'; heading.textContent = text;
        summary.after(heading);
        const cancel = document.createElement('button'); cancel.type = 'button'; cancel.className = "btn btn-outline-secondary mt-2"; cancel.textContent = gettext("Cancel");
        const close = () => { item.open = false; item.hidden = true; control.setAttribute('aria-expanded', 'false'); };
        cancel.addEventListener('click', () => { close(); trigger.focus(); });
        item.addEventListener('keydown', event => {
          if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); close(); trigger.focus(); }
        });
        item.append(cancel); panels.append(item);
        control.addEventListener('click', () => {
          panels.querySelectorAll('details').forEach(panel => { panel.hidden = true; panel.open = false; });
          menu.querySelectorAll('[aria-expanded]').forEach(button => button.setAttribute('aria-expanded', 'false'));
          dropdown.hide(); item.hidden = false; item.open = true; control.setAttribute('aria-expanded', 'true');
          item.querySelector('input:not([type=hidden]):not(:disabled), select:not(:disabled), textarea:not(:disabled), button:not(:disabled)')?.focus();
        });
        menu.append(control);
      } else {
        control = item.tagName === 'FORM' ? item.querySelector('button') : item;
        menu.append(item);
      }
      if (control) {
        [...control.classList].filter(name => name === 'btn' || name.startsWith('btn-')).forEach(name => control.classList.remove(name));
        control.classList.add('dropdown-item');
        if (danger) control.classList.add('text-danger');
      }
    });
    if (!panels.children.length) panels.remove();
    const dropdown = new bootstrap.Dropdown(trigger, { display: 'static' });
    menus.set(trigger, { menu, dropdown });
    trigger.addEventListener('shown.bs.dropdown', () => { tips.get(trigger)?.hide(); menu.showPopover(); positionMenu(menu, trigger); });
    trigger.addEventListener('hide.bs.dropdown', () => { if (menu.matches(':popover-open')) menu.hidePopover(); });
    const keyboard = event => {
      if (!['ArrowDown', 'ArrowUp', "Home", "End", "Escape"].includes(event.key)) return;
      event.preventDefault(); event.stopPropagation();
      if (event.key === "Escape") { dropdown.hide(); trigger.focus(); return; }
      dropdown.show();
      const controls = [...menu.querySelectorAll('.dropdown-item:not(:disabled):not([aria-disabled=true])')];
      if (!controls.length) return;
      const current = controls.indexOf(document.activeElement);
      const index = event.key === "Home" ? 0 : event.key === "End" ? controls.length - 1
        : current < 0 ? (event.key === 'ArrowUp' ? controls.length - 1 : 0)
          : (current + (event.key === 'ArrowUp' ? -1 : 1) + controls.length) % controls.length;
      controls[index].focus();
    };
    wrapper.addEventListener('keydown', keyboard);
    wrapper.addEventListener('focusout', () => {
      setTimeout(() => { if (!wrapper.contains(document.activeElement)) dropdown.hide(); }, 0);
    });
  }
  function initialize(root = document) {
    within(root, '[data-action-menu], [data-action-menu-scope]').forEach(enhanceMenu);
    initializeTooltips(root);
  }
  function dispose(root) {
    for (const [trigger, tip] of tips) {
      if (root === trigger || root.contains(trigger)) { tip.dispose(); tips.delete(trigger); }
    }
    for (const [trigger, { dropdown }] of menus) {
      if (root === trigger || root.contains(trigger)) { dropdown.hide(); dropdown.dispose(); menus.delete(trigger); }
    }
  }
  document.addEventListener('keydown', event => {
    if (event.key === "Escape") tips.forEach(tip => tip.hide());
  }, true);
  const reposition = () => menus.forEach(({ menu }, trigger) => {
    if (menu.matches(':popover-open')) positionMenu(menu, trigger);
  });
  window.addEventListener('resize', reposition);
  document.addEventListener('scroll', reposition, true);
  document.addEventListener("htmx:load", event => initialize(event.detail.elt));
  document.addEventListener("htmx:beforeCleanupElement", event => dispose(event.detail.elt));
  window.GovActionUI = { initialize, dispose, updateLabel, setIcon };
  initialize();
})();
