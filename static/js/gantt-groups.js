(() => {
  "use strict";
  const svgNode = (tag, attributes) => {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
    return node;
  };
  const pinned = new WeakSet();
  // Text enlargement needs the same row geometry in the list, bars and date headers.
  function dimensions(root) {
    const scale = Math.max(1, parseFloat(getComputedStyle(document.documentElement).fontSize) / 16);
    const options = { bar_height: Math.ceil(20 * scale), padding: Math.ceil(28 * scale), upper_header_height: Math.ceil(36 * scale), lower_header_height: Math.ceil(30 * scale) };
    const rowHeight = options.bar_height + options.padding;
    const headerHeight = options.upper_header_height + options.lower_header_height + 10;
    for (const [name, value] of [["--gantt-text-scale", String(scale)], ["--gantt-row-height", `${rowHeight}px`], ["--gantt-header-height", `${headerHeight}px`]]) {
      if (root.style.getPropertyValue(name) !== value) root.style.setProperty(name, value);
    }
    return { options, rowHeight, headerHeight };
  }
  // Keep labels of bars that start before the visible edge readable while scrolling.
  function pinLabels(container) {
    if (!container || !container.isConnected) return;
    const left = container.scrollLeft;
    const updates = [];
    for (const label of container.querySelectorAll(".bar-wrapper .bar-label:not(.big), .project-delivery-label")) {
      const bar = label.closest(".bar-wrapper")?.querySelector(".bar");
      if (!bar) continue;
      const x = Number(bar.getAttribute("x")), width = Number(bar.getAttribute("width"));
      let labelWidth;
      try { labelWidth = label.getBBox().width; } catch { continue; }
      // Frappe anchors labels at their start; inner labels never leave their bar.
      const start = Math.max(x, left), preferred = label.classList.contains("project-delivery-label") ? start + 6 : start + (x + width - start - labelWidth) / 2;
      updates.push([label, Math.max(x + 6, Math.min(preferred, x + width - labelWidth - 6))]);
    }
    for (const [label, targetX] of updates) label.setAttribute("x", targetX);
  }
  function render(host, tasks) {
    const canvas = host.querySelector("svg.gantt");
    if (!canvas) return;
    const container = canvas.closest(".gantt-container");
    if (container && !pinned.has(container)) {
      pinned.add(container);
      // Moving SVG labels during a scroll trails the compositor by a frame and shakes; settle them once it stops.
      let settle, left = container.scrollLeft;
      container.addEventListener("scroll", () => {
        if (container.scrollLeft === left) return;
        left = container.scrollLeft; clearTimeout(settle);
        settle = setTimeout(() => pinLabels(container), 90);
      }, { passive: true });
    }
    if (container) requestAnimationFrame(() => pinLabels(container));
    canvas.querySelectorAll(".project-package-shadows, .project-deadline-marker, .project-delivery-summary, .project-delivery-label, .project-package-outline, .project-package-summary, .project-package-label").forEach(node => node.remove());
    const wrappers = new Map([...canvas.querySelectorAll(".bar-wrapper")].map(node => [node.dataset.id, node]));
    const byId = new Map(tasks.map(task => [task.id, task]));
    const shadows = svgNode("g", { class: "project-package-shadows", "aria-hidden": "true", "pointer-events": "none" });
    const barLayer = canvas.querySelector(".bar-wrapper")?.parentNode;
    if (!barLayer) return;
    canvas.insertBefore(shadows, barLayer);
    for (const task of tasks) {
      const wrapper = wrappers.get(task.id), bar = wrapper?.querySelector(".bar");
      if (!bar) continue;
      // Summary paths use final dates; keep task bars aligned from the first frame too.
      wrapper.querySelectorAll('animate[attributeName="width"]').forEach(animation => animation.remove());
      const delivery = task.structure_role === "DELIVERY", workPackage = task.structure_role === "WORK_PACKAGE";
      wrapper.classList.toggle("project-delivery", delivery);
      wrapper.classList.toggle("project-work-package", workPackage);
      const x = Number(bar.getAttribute("x")), width = Number(bar.getAttribute("width"));
      const originalY = Number(bar.dataset.groupY ?? bar.getAttribute("y"));
      const originalHeight = Number(bar.dataset.groupHeight ?? bar.getAttribute("height"));
      if (delivery) {
        bar.dataset.groupY = originalY; bar.dataset.groupHeight = originalHeight;
        const y = originalY + (originalHeight - 5) / 2, cap = Math.min(6, width / 2);
        bar.setAttribute("y", y); bar.setAttribute("height", 5); bar.setAttribute("rx", 0); bar.setAttribute("ry", 0);
        wrapper.append(svgNode("path", { class: "project-delivery-summary", "aria-hidden": "true", "pointer-events": "none",
          d: `M ${x} ${y} H ${x + width} V ${y + 11} L ${x + width - cap} ${y + 5} H ${x + cap} L ${x} ${y + 11} Z` }));
        const label = wrapper.querySelector(".bar-label");
        if (label) {
          const title = label.cloneNode(true);
          title.classList.add("big", "project-delivery-label");
          title.setAttribute("x", x + 6); title.setAttribute("y", y - 2);
          title.setAttribute("text-anchor", "start"); title.setAttribute("aria-hidden", "true");
          wrapper.append(title);
        }
      }
      if (task.deadline && task.start && task.end && !delivery && !workPackage && task.type !== "MILESTONE") {
        // A deadline (a process step's, say) marks the end of its day on the bar's scale.
        const day = value => Date.parse(`${value}T00:00:00Z`) / 864e5;
        const at = x + (day(task.deadline) - day(task.start) + 1) * width / (day(task.end) - day(task.start) + 1);
        const marker = svgNode("path", { class: "project-deadline-marker", "pointer-events": "none",
          d: `M ${at} ${originalY - 4} V ${originalY + originalHeight + 4}` });
        marker.append(svgNode("title", {}));
        marker.firstChild.textContent = `${gettext("Deadline")}: ${task.deadline}`;
        wrapper.append(marker);
      }
      if (!workPackage) continue;
      bar.dataset.groupY = originalY; bar.dataset.groupHeight = originalHeight;
      const summaryY = originalY + (originalHeight - 4) / 2;
      bar.setAttribute("y", summaryY); bar.setAttribute("height", 4); bar.setAttribute("rx", 0); bar.setAttribute("ry", 0);
      const packagePath = `M ${x} ${summaryY + 9} V ${summaryY + 2} H ${x + width} V ${summaryY + 9}`;
      for (const className of ["project-package-outline", "project-package-summary"]) {
        wrapper.append(svgNode("path", { class: className, "aria-hidden": "true", "pointer-events": "none", d: packagePath }));
      }
      const label = wrapper.querySelector(".bar-label");
      if (label) {
        const title = label.cloneNode(true);
        title.classList.add("big", "project-package-label");
        title.setAttribute("x", x + width + 5); title.setAttribute("y", originalY + originalHeight / 2);
        title.setAttribute("text-anchor", "start"); title.setAttribute("aria-hidden", "true");
        wrapper.append(title);
      }
      let bottom = originalY + originalHeight;
      for (const descendant of tasks) {
        let parent = byId.get(descendant.parent);
        while (parent && parent.id !== task.id) parent = byId.get(parent.parent);
        if (!parent && !(descendant.ancestors || "").split(" ").includes(task.id)) continue;
        const childBar = wrappers.get(descendant.id)?.querySelector(".bar");
        if (childBar) bottom = Math.max(bottom, Number(childBar.getAttribute("y")) + Number(childBar.getAttribute("height")) + 8);
      }
      const top = summaryY + 2;
      if (bottom > originalY + originalHeight) shadows.append(svgNode("rect", {
        x, y: top, width, height: bottom - top, class: "project-package-shadow", "data-package-shadow": task.id,
      }));
    }
  }
  const synced = new WeakMap(), followed = new WeakSet();
  // One vertical position for the list and the chart. Writes skip sub-pixel echoes, which would otherwise
  // bounce between the panes and interrupt smooth scrolling on fractional device pixel ratios.
  function syncRows(list, container) {
    if (!list || !container) return;
    const follow = (from, to) => { if (Math.abs(to().scrollTop - from.scrollTop) >= 1) to().scrollTop = from.scrollTop; };
    if (!synced.has(list)) list.addEventListener("scroll", () => follow(list, () => synced.get(list)), { passive: true });
    synced.set(list, container);
    if (!followed.has(container)) {
      followed.add(container);
      container.addEventListener("scroll", () => { if (synced.get(list) === container) follow(container, () => list); }, { passive: true });
    }
    // Equal scroll ranges keep the last rows aligned when either pane reaches the bottom.
    list.style.paddingBottom = "";
    const gap = (container.scrollHeight - container.clientHeight) - (list.scrollHeight - list.clientHeight);
    if (gap) list.style.paddingBottom = `${Math.max(0, parseFloat(getComputedStyle(list).paddingBottom) + gap)}px`;
    list.scrollTop = container.scrollTop;
  }
  window.GanttGroups = { render, syncRows, dimensions };
})();
