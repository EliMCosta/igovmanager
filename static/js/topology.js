(() => {
  "use strict";
  const container = document.getElementById("topology-graph");
  if (!container || typeof cytoscape === "undefined") return;
  const fallback = document.getElementById("graph-fallback");
  fetch(container.dataset.graphUrl, { headers: { Accept: "application/json" } })
    .then((response) => {
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      return response.json();
    })
    .then((data) => {
      cytoscape({
        container,
        elements: [...data.nodes, ...data.edges],
        layout: { name: "breadthfirst", directed: true, padding: 40, spacingFactor: 1.2 },
        style: [
          { selector: "node", style: { "background-color": "#185d55", label: "data(label)", color: "#172526", "font-size": 11, "text-wrap": "wrap", "text-max-width": 110, "text-valign": "bottom", "text-margin-y": 8, width: 32, height: 32 } },
          { selector: "node[kind = 'IT_PROCESS']", style: { shape: "hexagon", "background-color": "#b74f3f", width: 48, height: 48 } },
          { selector: "node[kind = 'BUSINESS_SERVICE']", style: { "background-color": "#d9a441", width: 44, height: 44 } },
          { selector: "node[kind = 'CONTRACT']", style: { shape: "round-rectangle", "background-color": "#526d82" } },
          { selector: "node[kind = 'SUPPLIER']", style: { shape: "diamond", "background-color": "#7b5c9e" } },
          { selector: "edge", style: { width: 1.5, "line-color": "#8da7a3", "target-arrow-color": "#8da7a3", "target-arrow-shape": "triangle", "curve-style": "bezier", label: "data(label)", "font-size": 8, color: "#607071", "text-background-color": "#fff", "text-background-opacity": .8 } },
          { selector: ":selected", style: { "border-width": 4, "border-color": "#d9a441" } }
        ]
      });
      if (data.truncated && fallback) {
        fallback.classList.remove("visually-hidden");
        fallback.textContent = "O subgrafo foi limitado a 500 nós. Reduza a profundidade para ver os detalhes.";
      }
    })
    .catch(() => {
      container.textContent = "Não foi possível carregar o grafo.";
    });
})();
