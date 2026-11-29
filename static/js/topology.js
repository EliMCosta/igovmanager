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
    // Canvas text only uses a web font that has already loaded.
    .then((data) => (document.fonts ? document.fonts.ready.then(() => data) : data))
    .then((data) => {
      // Colours and font come from the design tokens, so the graph follows the theme.
      const stylesheet = () => {
        const styles = getComputedStyle(container);
        const token = name => styles.getPropertyValue(name).trim();
        const canvas = token("--gov-bg"), border = token("--gov-border-strong");
        // Labels sit on the canvas colour, so edges never run through their text.
        const label = { "font-family": styles.fontFamily, "text-background-color": canvas, "text-background-opacity": 1, "text-background-padding": 2, "min-zoomed-font-size": 7 };
        const kind = (name, style) => ({ selector: `node[kind = '${name}']`, style });
        const layer = (name, style) => ({ selector: `node[layer = '${name}']`, style });
        return [
          { selector: "node", style: { ...label, "background-color": token("--gov-primary"), label: "data(label)", color: token("--gov-ink"), "font-size": 12, "text-wrap": "wrap", "text-max-width": 120, "text-valign": "bottom", "text-margin-y": 6, width: 32, height: 32 } },
          kind("IT_PROCESS", { shape: "hexagon", "background-color": token("--topology-process"), width: 48, height: 48 }),
          kind("PRODUCT", { shape: "round-rectangle", "background-color": token("--topology-product"), width: 44, height: 44 }),
          kind("BUSINESS_SERVICE", { "background-color": token("--topology-service"), width: 44, height: 44 }),
          kind("CONTRACT", { shape: "round-rectangle", "background-color": token("--topology-contract") }),
          kind("SUPPLIER", { shape: "diamond", "background-color": token("--topology-supplier") }),
          layer("MOTIVATION", { shape: "diamond", "background-color": token("--arch-motivation"), width: 42, height: 42 }),
          layer("BUSINESS", { shape: "hexagon", "background-color": token("--arch-business"), width: 46, height: 46 }),
          layer("DATA", { shape: "barrel", "background-color": token("--arch-data"), width: 44, height: 40 }),
          layer("APPLICATION", { shape: "round-rectangle", "background-color": token("--arch-application"), width: 44, height: 40 }),
          layer("TECHNOLOGY", { shape: "octagon", "background-color": token("--arch-technology"), width: 44, height: 44 }),
          { selector: "edge", style: { ...label, width: 1.5, "line-color": border, "target-arrow-color": border, "target-arrow-shape": "triangle", "curve-style": "bezier", label: "data(label)", "font-size": 10, color: token("--gov-muted"), "text-background-shape": "round-rectangle" } },
          { selector: ":selected", style: { "border-width": 3, "border-color": token("--gov-ink") } }
        ];
      };
      const graph = cytoscape({
        container,
        elements: [...data.nodes, ...data.edges],
        layout: { name: "breadthfirst", directed: true, padding: 40, spacingFactor: 1, nodeDimensionsIncludeLabels: true },
        style: stylesheet()
      });
      const fitGraph = () => {
        const visible = graph.elements(":visible");
        if (!visible.length) return;
        graph.fit(visible, 32);
        if (graph.zoom() > 1.35) { graph.zoom(1.35); graph.center(visible); }
      };
      fitGraph();
      if (typeof ResizeObserver !== "undefined") {
        let frame;
        const observer = new ResizeObserver(() => {
          cancelAnimationFrame(frame);
          frame = requestAnimationFrame(() => {
            graph.resize();
            if (!container.dataset.fitOnResize) return;
            fitGraph();
          });
        });
        observer.observe(container);
        graph.on("destroy", () => { observer.disconnect(); cancelAnimationFrame(frame); });
      }
      const controls = document.querySelector("[data-graph-controls]");
      if (controls) {
        controls.hidden = false;
        controls.querySelectorAll("[data-graph-zoom]").forEach(button => {
          button.addEventListener("click", () => {
            graph.zoom({
              level: Math.min(4, Math.max(0.2, graph.zoom() * Number(button.dataset.graphZoom))),
              renderedPosition: { x: container.clientWidth / 2, y: container.clientHeight / 2 }
            });
          });
        });
        controls.querySelector("[data-graph-fit]").addEventListener("click", fitGraph);
      }
      const layerFilters = document.querySelectorAll("[data-graph-layer-filter]");
      if (layerFilters.length) {
        const applyLayerFilters = () => {
          const active = new Set(
            Array.from(layerFilters).filter((input) => input.checked).map((input) => input.value)
          );
          graph.nodes().forEach((node) => {
            const nodeLayer = node.data("layer");
            const visible = !nodeLayer || active.has(nodeLayer);
            node.style("display", visible ? "element" : "none");
          });
          graph.edges().forEach((edge) => {
            const visible =
              edge.source().style("display") !== "none" && edge.target().style("display") !== "none";
            edge.style("display", visible ? "element" : "none");
          });
          fitGraph();
        };
        layerFilters.forEach((input) => input.addEventListener("change", applyLayerFilters));
      }
      graph.on("tap", "node", (event) => {
        const targetUrl = event.target.data("url");
        if (targetUrl) window.location.assign(targetUrl);
      });
      const updateTheme = () => graph.style(stylesheet());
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
