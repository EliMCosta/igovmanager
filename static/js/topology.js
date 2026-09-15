(() => {
  "use strict";
  const container = document.getElementById("topology-graph");
  if (!container || typeof cytoscape === "undefined") return;
  const status = document.getElementById("graph-status");
  const loading = document.querySelector("[data-graph-loading]");
  fetch(container.dataset.graphUrl, { headers: { Accept: "application/json" } })
    .then((response) => {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.json();
    })
    .then((data) => {
      const palette = () => {
        const styles = getComputedStyle(container);
        const token = name => styles.getPropertyValue(name).trim();
        return { ink: token("--gov-ink"), muted: token("--gov-muted"), surface: token("--gov-surface"), border: token("--gov-border-strong"), primary: token("--gov-primary") };
      };
      const colors = palette();
      const graph = cytoscape({
        container,
        elements: [...data.nodes, ...data.edges],
        layout: { name: "breadthfirst", directed: true, padding: 40, spacingFactor: 1.2 },
        style: [
          { selector: "node", style: { "background-color": colors.primary, label: "data(label)", color: colors.ink, "font-size": 11, "text-wrap": "wrap", "text-max-width": 110, "text-valign": "bottom", "text-margin-y": 8, width: 32, height: 32 } },
          { selector: "node[kind = 'IT_PROCESS']", style: { shape: "hexagon", "background-color": "#b74f3f", width: 48, height: 48 } },
          { selector: "node[kind = 'PRODUCT']", style: { "background-color": "#7356a8", shape: "round-rectangle", width: 44, height: 44 } },
          { selector: "node[kind = 'BUSINESS_SERVICE']", style: { "background-color": "#d9a441", width: 44, height: 44 } },
          { selector: "node[kind = 'CONTRACT']", style: { shape: "round-rectangle", "background-color": "#526d82" } },
          { selector: "node[kind = 'SUPPLIER']", style: { shape: "diamond", "background-color": "#7b5c9e" } },
          { selector: "edge", style: { width: 1.5, "line-color": colors.border, "target-arrow-color": colors.border, "target-arrow-shape": "triangle", "curve-style": "bezier", label: "data(label)", "font-size": 8, color: colors.muted, "text-background-color": colors.surface, "text-background-opacity": .8 } },
          { selector: ":selected", style: { "border-width": 4, "border-color": "#d9a441" } }
        ]
      });
      if (container.dataset.fitOnResize && typeof ResizeObserver !== "undefined") {
        let frame;
        const observer = new ResizeObserver(() => {
          cancelAnimationFrame(frame);
          frame = requestAnimationFrame(() => {
            graph.resize();
            graph.fit(undefined, 32);
            if (graph.zoom() > 1.5) { graph.zoom(1.5); graph.center(); }
          });
        });
        observer.observe(container);
        graph.on("destroy", () => { observer.disconnect(); cancelAnimationFrame(frame); });
      }
      const updateTheme = () => {
        const colors = palette();
        graph.style().selector("node").style({ color: colors.ink })
          .selector("edge").style({ color: colors.muted, "text-background-color": colors.surface,
            "line-color": colors.border, "target-arrow-color": colors.border }).update();
      };
      document.addEventListener("govtic:theme-change", updateTheme);
      graph.on("destroy", () => document.removeEventListener("govtic:theme-change", updateTheme));
      container.setAttribute("aria-busy", "false");
      if (loading) loading.hidden = true;
      if (status) {
        status.textContent = data.truncated
          ? gettext("The graph was limited to 500 nodes. Reduce the depth to see details.")
          : interpolate(gettext("%(value0)s nodes and %(value1)s relationships loaded."), {value0: data.nodes.length, value1: data.edges.length}, true);
      }
    })
    .catch(() => {
      container.textContent = gettext("Could not load graph.");
      container.setAttribute("aria-busy", "false");
      if (loading) loading.hidden = true;
      if (status) status.textContent = gettext("Loading visual representation failed. Use the textual representation below.");
    });
})();
