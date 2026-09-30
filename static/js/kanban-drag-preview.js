(() => {
  "use strict";
  let preview = null;
  let frame = 0;
  let offsetX = 0;
  let offsetY = 0;
  let x = 0;
  let y = 0;
  const emptyImage = document.createElement("canvas");
  emptyImage.width = emptyImage.height = 1;
  // WebKit needs a rendered drag image; a detached canvas cancels the drag.
  emptyImage.setAttribute("aria-hidden", "true");
  Object.assign(emptyImage.style, { position: "fixed", left: "0", top: "0", pointerEvents: "none" });
  document.body.append(emptyImage);
  const clear = () => {
    cancelAnimationFrame(frame);
    frame = 0;
    preview?.remove();
    preview = null;
  };
  const paint = () => {
    frame = 0;
    if (preview) preview.style.transform = `translate3d(${x - offsetX}px, ${y - offsetY}px, 0)`;
  };
  document.addEventListener("dragstart", event => {
    const card = event.target.closest('.project-card[draggable="true"]');
    if (event.defaultPrevented || !card || !card.closest("[data-project-board], [data-work-board]")) return;
    clear();
    const bounds = card.getBoundingClientRect();
    offsetX = event.clientX - bounds.left;
    offsetY = event.clientY - bounds.top;
    x = event.clientX;
    y = event.clientY;
    preview = card.cloneNode(true);
    // Render the clone beside the card so board, density and status styles
    // still match without copying computed styles (a visible hitch on start).
    [preview, ...preview.querySelectorAll("*")].forEach(copy => {
      for (const name of ["id", "name", "data-task", "data-work-card", "draggable"]) copy.removeAttribute(name);
    });
    preview.classList.remove("is-dragging");
    preview.dataset.kanbanDragPreview = "";
    preview.setAttribute("aria-hidden", "true");
    preview.inert = true;
    Object.assign(preview.style, {
      position: "fixed", left: "0", top: "0", margin: "0",
      width: `${bounds.width}px`, height: `${bounds.height}px`,
      boxSizing: "border-box", opacity: "1", zIndex: "2147483647",
      transition: "none", animation: "none", willChange: "transform", pointerEvents: "none",
    });
    paint();
    card.after(preview);
    event.dataTransfer.setDragImage(emptyImage, 0, 0);
  });
  const move = event => {
    if (!preview) return;
    x = event.clientX;
    y = event.clientY;
    if (!frame) frame = requestAnimationFrame(paint);
  };
  document.addEventListener("dragover", move);
  document.addEventListener("dragenter", move);
  document.addEventListener("drop", clear, true);
  document.addEventListener("dragend", clear, true);
  window.addEventListener("pagehide", clear);
})();
