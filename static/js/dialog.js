(() => {
  "use strict";

  // Unified dialogs: any <dialog class="ui-dialog"> can be opened with
  // [data-dialog-open="dialog-id"] and closed with [data-dialog-close].
  // Native showModal() provides focus trapping, Escape and focus restore;
  // this adds backdrop-click dismissal and an HTMX-friendly API.

  const openDialog = (dialog) => {
    if (!dialog || dialog.open) return;
    if (typeof dialog.showModal === "function") dialog.showModal();
    else dialog.setAttribute("open", "");
  };

  const closeDialog = (dialog) => {
    if (!dialog || !dialog.open) return;
    if (typeof dialog.close === "function") dialog.close();
    else dialog.removeAttribute("open");
  };

  let backdropTarget = null;
  const isOutsideDialog = (dialog, event) => {
    const rect = dialog.getBoundingClientRect();
    return (
      event.clientX < rect.left ||
      event.clientX > rect.right ||
      event.clientY < rect.top ||
      event.clientY > rect.bottom
    );
  };

  document.addEventListener("pointerdown", (event) => {
    const dialog = event.target instanceof Element ? event.target.closest("dialog.ui-dialog") : null;
    backdropTarget = dialog && event.target === dialog && isOutsideDialog(dialog, event) ? dialog : null;
  }, true);

  document.addEventListener("click", (event) => {
    const opener = event.target.closest("[data-dialog-open]");
    if (opener) {
      backdropTarget = null;
      if (opener.matches("a[href]") && (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)) return;
      const dialog = document.getElementById(opener.dataset.dialogOpen);
      if (!dialog) return;
      // Links retain their real destination when scripts are unavailable.
      event.preventDefault();
      openDialog(dialog);
      return;
    }
    const closer = event.target.closest("[data-dialog-close]");
    if (closer) {
      backdropTarget = null;
      closeDialog(closer.closest("dialog"));
      return;
    }
    // Backdrop click: require both pointerdown and click strictly outside the
    // dialog's box so scrollbar interaction or dragged text selection never dismisses it.
    const dialog = event.target.closest("dialog.ui-dialog");
    const isBackdrop = dialog && event.target === dialog && backdropTarget === dialog && isOutsideDialog(dialog, event);
    backdropTarget = null;
    if (isBackdrop && !dialog.hasAttribute("data-dialog-persistent")) {
      closeDialog(dialog);
    }
  });

  document.addEventListener("keydown", (event) => {
    if (event.key !== "Tab") return;
    const dialog = event.target.closest("dialog.ui-dialog[open]");
    if (!dialog) return;
    const controls = [...dialog.querySelectorAll("a[href], button, input, select, textarea, summary, [tabindex]")]
      .filter(el => el.tabIndex >= 0 && !el.matches(":disabled") && el.getClientRects().length);
    const first = controls[0], last = controls[controls.length - 1];
    // Keep the keyboard cycle in the dialog, including engines that briefly
    // send focus to the browser chrome when Tab reaches the last control.
    if (first && event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (last && !event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  });

  window.govticDialog = {
    open: (id) => openDialog(document.getElementById(id)),
    close: (id) => closeDialog(document.getElementById(id)),
  };
})();
