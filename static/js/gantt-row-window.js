(() => {
  "use strict";
  // Bound SVG and row construction; the caller retains the complete scheduling graph.
  window.GanttRowWindow = class {
    constructor(root, redraw) {
      this.page = 0;
      this.size = 100;
      this.changed = false;
      root.querySelector("[data-gantt-row-pages]")?.remove();
      this.nav = document.createElement("nav");
      this.nav.dataset.ganttRowPages = "";
      this.nav.className = "project-view-toolbar";
      this.nav.setAttribute("aria-label", gettext("Schedule rows"));
      this.label = document.createElement("span");
      this.label.setAttribute("aria-live", "polite");
      const control = (title, step) => {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "ui-button ui-button-small ui-button-secondary";
        button.textContent = title;
        button.addEventListener("click", () => { this.page += step; this.changed = true; redraw(); });
        this.nav.append(button);
        return button;
      };
      this.previous = control(gettext("Previous rows"), -1);
      this.nav.append(this.label);
      this.next = control(gettext("Next rows"), 1);
      root.querySelector(".project-gantt-layout").before(this.nav);
    }
    select(rows, id) {
      const index = rows.findIndex(row => row.id === id);
      if (index < 0 || Math.floor(index / this.size) === this.page) return false;
      this.page = Math.floor(index / this.size);
      this.changed = true;
      return true;
    }
    slice(rows) {
      this.page = Math.max(0, Math.min(this.page, Math.ceil(rows.length / this.size) - 1));
      this.nav.hidden = rows.length <= this.size;
      this.previous.disabled = this.page === 0;
      this.next.disabled = (this.page + 1) * this.size >= rows.length;
      const start = this.page * this.size;
      this.label.textContent = interpolate(gettext("Rows %(start)s–%(end)s of %(total)s"), {
        start: rows.length ? start + 1 : 0, end: Math.min(start + this.size, rows.length), total: rows.length,
      }, true);
      return rows.slice(start, start + this.size);
    }
  };
})();
