(() => {
  "use strict";

  // An acceptance bounds the next review (the server refuses a later one): the picker and its hint follow
  // the response and the validity as they change; the texts come from the field's data attributes.
  const review = document.querySelector("input[data-review-limit]");
  if (review?.form) {
    const fields = review.form.elements;
    const hint = document.getElementById(`${review.id}_helptext`);
    const follow = () => {
      const limit = fields.response?.value === "ACCEPT" ? fields.accepted_until?.value : "";
      if (limit) review.max = limit;
      else review.removeAttribute("max");
      if (!hint) return;
      const date = limit && new Date(`${limit}T00:00`).toLocaleDateString(document.documentElement.lang || undefined);
      hint.textContent = date ? review.dataset.reviewLimit.replace("{date}", date) : review.dataset.reviewHint;
    };
    review.form.addEventListener("input", follow);
    review.form.addEventListener("change", follow);
    follow();
  }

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
