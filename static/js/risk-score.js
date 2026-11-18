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

  // The level comes from the policy matrix, as the server reads it; every text comes from the output's data attributes.
  const out = document.querySelector("output[data-risk-score]");
  if (!out) return;
  const d = out.dataset;
  const form = out.closest("form");
  const matrix = JSON.parse(d.matrix || "{}");
  const ranks = ["LOW", "MEDIUM", "HIGH", "CRITICAL"];
  const value = (name) => Number(form.elements[name]?.value) || 0;
  const level = (p, i) => (p && i ? matrix[`${p},${i}`] : "");
  const label = (code) => d[`label${code.charAt(0)}${code.slice(1).toLowerCase()}`];
  const show = (p, i) => (p && i ? `${p * i} (${label(level(p, i))})` : "—");
  const render = () => {
    const residual = level(value("residual_probability"), value("residual_impact"));
    const parts = [
      `${d.labelInherent}: ${show(value("probability"), value("impact"))}`,
      `${d.labelResidual}: ${show(value("residual_probability"), value("residual_impact"))}`,
    ];
    if (d.appetite && residual) {
      // No posture until the residual is scored; same order as the server: escalation, capacity, appetite.
      const rank = ranks.indexOf(residual);
      parts.push(
        rank >= ranks.indexOf(d.escalation)
          ? d.textEscalation
          : rank > ranks.indexOf(d.capacity)
            ? d.textCapacity
            : rank > ranks.indexOf(d.appetite)
              ? d.textAbove
              : d.textWithin,
      );
    }
    out.textContent = parts.join(" · ");
  };
  form.addEventListener("input", render);
  form.addEventListener("change", render);
  render();
})();
