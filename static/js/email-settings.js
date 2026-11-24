(function () {
  const form = document.querySelector("[data-email-settings-form]");
  if (!form) return;

  const transport = form.querySelector("[data-email-transport]");
  const provider = form.querySelector("[data-email-provider]");
  const authType = form.querySelector("[data-email-auth-type]");
  const endpoint = form.querySelector("[data-email-endpoint]");
  const domain = form.querySelector("[data-email-domain]");
  const secretWrap = form.querySelector("[data-email-secret-wrap]");
  const presetsNode = document.getElementById("email-provider-endpoints");
  const presets = presetsNode ? JSON.parse(presetsNode.textContent || "{}") : {};

  function updateVisibility() {
    const activeTransport = transport ? transport.value : "ENVIRONMENT";
    form.querySelectorAll("[data-email-section]").forEach((section) => {
      section.hidden = section.dataset.emailSection !== activeTransport;
    });

    const activeProvider = provider ? provider.value : "";
    form.querySelectorAll("[data-email-provider-only]").forEach((node) => {
      node.hidden = activeTransport !== "REST_API" || node.dataset.emailProviderOnly !== activeProvider;
    });

    const activeAuth = authType ? authType.value : "BEARER";
    form.querySelectorAll("[data-email-generic-auth]").forEach((node) => {
      node.hidden =
        activeTransport !== "REST_API" ||
        activeProvider !== "GENERIC" ||
        node.dataset.emailGenericAuth !== activeAuth;
    });

    if (secretWrap) {
      const hideSecret =
        activeTransport === "REST_API" && activeProvider === "GENERIC" && activeAuth === "NONE";
      secretWrap.hidden = hideSecret;
    }
  }

  function applyProviderPlaceholderAndDefault(changedByUser) {
    if (!provider || !endpoint) return;
    const selected = provider.value;
    const defaultUrl = presets[selected] || "";
    endpoint.placeholder = defaultUrl.replace("{domain}", domain?.value.trim() || "{domain}") || "https://mailer.example.gov.br/api/v1/send";
    if (changedByUser) endpoint.value = "";
  }

  if (transport) {
    transport.addEventListener("change", updateVisibility);
  }
  if (provider) {
    provider.addEventListener("change", () => {
      applyProviderPlaceholderAndDefault(true);
      updateVisibility();
    });
  }
  if (authType) {
    authType.addEventListener("change", updateVisibility);
  }
  if (domain) {
    domain.addEventListener("input", () => applyProviderPlaceholderAndDefault(false));
  }

  applyProviderPlaceholderAndDefault(false);
  updateVisibility();
})();
