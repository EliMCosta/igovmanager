// Shared by the task/Scrum boards (work-boards.js) and the project board (project-workspace.js).
window.GovKanban = (() => {
  "use strict";
  // Move a card now and keep the column counters in step; the server confirms later.
  const moveCard = (card, container, next, columnSelector) => {
    const from = card.closest(columnSelector);
    const to = container.closest(columnSelector);
    container.insertBefore(card, next);
    if (from === to) return;
    for (const [column, delta] of [[from, -1], [to, 1]]) {
      if (!column) continue;
      const count = column.querySelector(".project-column-count");
      if (!count) continue;
      const match = count.textContent.match(/^\s*(\d+)/);
      if (!match) continue;
      const nextCount = Math.max(0, Number(match[1]) + delta);
      count.textContent = count.textContent.replace(/^\s*\d+/, String(nextCount));
      const limitValue = column.dataset.wipLimit || count.dataset.wipLimit;
      if (limitValue) {
        const limit = Number(limitValue);
        const over = Number.isFinite(limit) && nextCount > limit;
        column.classList.toggle("is-over-wip", over);
        count.classList.toggle("is-over-wip", over);
      }
    }
  };
  // Scroll the board, and optionally a column, while a card is dragged near an edge.
  const edgeScroll = (board, event, cards = null) => {
    const bounds = board.getBoundingClientRect();
    const cardBounds = cards ? cards.getBoundingClientRect() : null;
    if (event.clientX > bounds.right - 48) board.scrollLeft += 18;
    else if (event.clientX < bounds.left + 48) board.scrollLeft -= 18;
    if (!cardBounds) return;
    if (event.clientY > cardBounds.bottom - 40) cards.scrollTop += 14;
    else if (event.clientY < cardBounds.top + 40) cards.scrollTop -= 14;
  };
  // Board and column scroll positions, to restore after the board markup is replaced.
  const scrollState = board => ({
    left: board.scrollLeft,
    tops: [...board.querySelectorAll(".project-column-cards")].map(cards => cards.scrollTop),
  });
  const restoreScroll = (board, state) => {
    board.scrollLeft = state.left;
    board.querySelectorAll(".project-column-cards").forEach((cards, index) => { cards.scrollTop = state.tops[index] || 0; });
  };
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
  return { moveCard, edgeScroll, scrollState, restoreScroll };
})();
