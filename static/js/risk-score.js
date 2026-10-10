(() => {
  "use strict";

  // Score = probability x impact, as the server computes it; every text comes from the output's data attributes.
  const out = document.querySelector("output[data-risk-score]");
  if (!out) return;
  const d = out.dataset;
  const form = out.closest("form");
  const value = (name) => Number(form.elements[name]?.value) || 0;
  const level = (score) =>
    d[`label${score >= +d.critical ? "Critical" : score >= +d.high ? "High" : score >= +d.medium ? "Medium" : "Low"}`];
  const show = (score) => (score ? `${score} (${level(score)})` : "—");
  const render = () => {
    const inherent = value("probability") * value("impact");
    const residual = value("residual_probability") * value("residual_impact");
    const parts = [
      `${d.labelInherent}: ${show(inherent)}`,
      `${d.labelResidual}: ${show(residual)}`,
    ];
    if (d.appetite && residual) {
      // No posture until the residual is scored; same order as the server: escalation first, then above appetite.
      parts.push(residual >= +d.escalation ? d.textEscalation : residual > +d.appetite ? d.textAbove : d.textWithin);
    }
    out.textContent = parts.join(" · ");
  };
  form.addEventListener("input", render);
  form.addEventListener("change", render);
  render();
})();
