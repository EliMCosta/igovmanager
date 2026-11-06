(() => {
  const summary = document.querySelector("[data-import-file-summary]");
  if (!summary) return;
  const form = summary.closest("form");
  const input = form.elements.file;
  const initialText = summary.textContent.trim();

  function update() {
    const [file] = input.files;
    let error = "";
    if (file && !file.name.toLowerCase().endsWith(".csv")) {
      error = summary.dataset.invalidFormat;
    } else if (file && file.size > Number(summary.dataset.maxBytes)) {
      error = summary.dataset.invalidSize;
    }
    input.setCustomValidity(error);
    summary.textContent = error || (file ? `${file.name} · CSV` : initialText);
  }

  input.addEventListener("change", update);
  form.addEventListener("submit", event => {
    update();
    if (!input.checkValidity()) {
      event.preventDefault();
      input.reportValidity();
    }
  });
})();
