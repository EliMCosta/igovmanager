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

  document.addEventListener("click", (event) => {
    const opener = event.target.closest("[data-dialog-open]");
    if (opener) {
      openDialog(document.getElementById(opener.dataset.dialogOpen));
      return;
    }
    const closer = event.target.closest("[data-dialog-close]");
    if (closer) {
      closeDialog(closer.closest("dialog"));
      return;
    }
    // Backdrop click: a click directly on the <dialog> element (outside its
    // content box) dismisses it.
    const dialog = event.target.closest("dialog.ui-dialog");
    if (dialog && event.target === dialog && !dialog.hasAttribute("data-dialog-persistent")) {
      closeDialog(dialog);
    }
  });

  window.govticDialog = {
    open: (id) => openDialog(document.getElementById(id)),
    close: (id) => closeDialog(document.getElementById(id)),
  };
})();
