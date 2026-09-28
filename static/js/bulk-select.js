(() => {
  "use strict";
  // Row checkboxes live in the table and point at the bulk form through the form attribute.
  document.querySelectorAll("[data-bulk-form]").forEach(form => {
    const items = () => [...document.querySelectorAll(`[data-bulk-item][form="${form.id}"]`)];
    const selectAll = document.querySelector(`[data-bulk-select-all][form="${form.id}"]`);
    const count = form.querySelector("[data-bulk-count]");
    const initial = count ? count.textContent : "";
    const update = () => {
      const all = items();
      const selected = all.filter(item => item.checked).length;
      if (selectAll) {
        selectAll.checked = selected > 0 && selected === all.length;
        selectAll.indeterminate = selected > 0 && selected < all.length;
      }
      if (count) {
        count.textContent = selected
          ? interpolate(ngettext("%s row selected", "%s rows selected", selected), [selected])
          : initial;
      }
    };
    selectAll?.addEventListener("change", () => {
      items().forEach(item => { item.checked = selectAll.checked; });
      update();
    });
    items().forEach(item => item.addEventListener("change", update));
    form.addEventListener("submit", event => {
      if (!items().some(item => item.checked)) {
        event.preventDefault();
        if (count) count.textContent = gettext("Select at least one row.");
      }
    });
    update();
  });
})();
