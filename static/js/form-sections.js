(() => {
  "use strict";

  const initialize = (root = document) => {
    root.querySelectorAll("[data-form-sections-nav]").forEach((navigation) => {
      if (navigation.dataset.enhanced) return;
      navigation.dataset.enhanced = "true";
      const entries = Array.from(navigation.querySelectorAll('a[href^="#"]'))
        .map((link) => {
          const target = document.getElementById(decodeURIComponent(link.hash.slice(1)));
          const section = target?.closest(".form-section");
          return section ? { link, section } : null;
        })
        .filter(Boolean);
      if (!entries.length) return;

      const activate = (active) => {
        entries.forEach(({ link }) => {
          if (link === active) link.setAttribute("aria-current", "location");
          else link.removeAttribute("aria-current");
        });
      };

      const update = () => {
        const line = window.innerHeight * 0.25;
        let active = entries[0];
        for (const entry of entries) {
          if (entry.section.getBoundingClientRect().top <= line) active = entry;
          else break;
        }
        if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2) {
          active = entries[entries.length - 1];
        }
        activate(active.link);
      };
      activate(entries[0].link);

      navigation.addEventListener("click", (event) => {
        const link = event.target.closest('a[href^="#"]');
        const entry = entries.find((candidate) => candidate.link === link);
        if (entry) {
          if (entry.section.tagName === "DETAILS") entry.section.open = true;
          activate(entry.link);
        }
      });

      const observer = new IntersectionObserver(update, { rootMargin: "-20% 0px -55% 0px" });
      entries.forEach(({ section }) => observer.observe(section));

      let scheduled = false;
      window.addEventListener(
        "scroll",
        () => {
          if (scheduled) return;
          scheduled = true;
          requestAnimationFrame(() => {
            scheduled = false;
            update();
          });
        },
        { passive: true },
      );
    });
  };
  initialize();
  document.addEventListener("htmx:load", (event) => initialize(event.detail.elt));
})();
