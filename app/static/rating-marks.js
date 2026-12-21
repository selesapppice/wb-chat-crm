/* A star can share a text node with a date, number or caption. Colour just
   that glyph, leaving the accessible name, selection and copy text intact. */
(() => {
  if (!window.CSS?.highlights || !window.Highlight) return;
  const selector = [
    ".feedback-bar > span", ".feedback-bars", ".pult-star > span:first-child", ".fg-stars-row > span",
    ".ov-value", ".ov-card strong", ".ov-card-title", ".an-view strong", ".an-view td.num", ".an-view th",
    ".an-view .text-row > span", "[data-current-meta]", "[data-first-meta]", "#headerReviewInfo",
    ".crm-select-menu [role=option]", ".negative-reasons p", ".feedback-report strong"
  ].join(",");
  const stars = new Highlight();
  CSS.highlights.set("crm-rating", stars);
  let frame;
  function paint() {
    frame = null;
    stars.clear();
    document.querySelectorAll(selector).forEach(label => {
      for (const node of label.childNodes) {
        if (node.nodeType !== Node.TEXT_NODE) continue;
        for (const match of node.data.matchAll(/[★☆]+/g)) {
          const range = new Range();
          range.setStart(node,match.index);
          range.setEnd(node,match.index + match[0].length);
          stars.add(range);
        }
      }
    });
  }
  const involvesStars = nodes => Array.from(nodes).some(node =>
    (node.nodeType === Node.ELEMENT_NODE || node.nodeType === Node.TEXT_NODE) &&
    /[★☆]/.test(node.textContent));
  new MutationObserver(changes => {
    if (!frame && changes.some(change => involvesStars(change.addedNodes) || involvesStars(change.removedNodes)))
      frame = requestAnimationFrame(paint);
  }).observe(document.body, {subtree:true, childList:true});
  paint();
})();
