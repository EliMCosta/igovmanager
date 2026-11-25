(() => {
  const pattern = /^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:-(alpha|beta|rc)\.([1-9][0-9]*))?$/;
  const initialize = (root = document) => {
    const controls = [
      ...(root.matches?.('[data-semver-control]') ? [root] : []),
      ...(root.querySelectorAll ? root.querySelectorAll('[data-semver-control]') : []),
    ];
    controls.forEach(control => {
      const button = control.querySelector('[data-semver-suggest]');
      if (!button || button.dataset.bound) return;
      button.dataset.bound = 'true';
      button.addEventListener('click', () => {
        const input = control.querySelector('input[name]');
        const origin = control.querySelector('[data-semver-origin]').value.trim();
        const message = control.querySelector('[data-semver-message]');
        const match = origin.match(pattern);
        if (!match) { message.textContent = message.dataset.invalid; return; }
        let [major, minor, patch] = match.slice(1, 4).map(BigInt);
        const change = control.querySelector('[data-semver-change]').value;
        const phase = control.querySelector('[data-semver-phase]').value;
        if (change === 'major') { major++; minor = 0n; patch = 0n; }
        if (change === 'minor') { minor++; patch = 0n; }
        if (change === 'patch') patch++;
        let count = change === 'phase' && phase === match[4] ? BigInt(match[5]) + 1n : 1n;
        const used = new Set(JSON.parse(input.dataset.existing || '[]'));
        const base = `${major}.${minor}.${patch}`;
        if (phase) {
          for (const version of used) {
            const other = version.match(pattern);
            if (other && `${other[1]}.${other[2]}.${other[3]}` === base && other[4] === phase) {
              const next = BigInt(other[5]) + 1n;
              if (next > count) count = next;
            }
          }
        }
        let candidate = `${major}.${minor}.${patch}${phase ? `-${phase}.${count}` : ''}`;
        while (used.has(candidate)) {
          if (phase) count++; else patch++;
          candidate = `${major}.${minor}.${patch}${phase ? `-${phase}.${count}` : ''}`;
        }
        const ranks = {alpha: 0, beta: 1, rc: 2, undefined: 3};
        if (change === 'phase' && (ranks[phase || 'undefined'] < ranks[match[4]] || (!phase && !match[4]))) {
          message.textContent = message.dataset.invalid;
          return;
        }
        input.value = candidate;
        input.dispatchEvent(new Event('input', {bubbles: true}));
        message.textContent = input.value;
        input.focus();
      });
    });
  };
  initialize();
  document.addEventListener('htmx:load', event => initialize(event.detail.elt));
})();
