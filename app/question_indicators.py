"""Pair a question from the current Fetch response with visible WB row badges."""

from __future__ import annotations

import asyncio
from collections import Counter
from urllib.parse import urlsplit


_PAGE = "/feedbacks/questions-tab/not-answered"
_READ = r"""
items => {
  if (location.origin !== "https://seller.wildberries.ru" ||
      location.pathname !== "/feedbacks/questions-tab/not-answered") return null;
  const norm = value => (value || "").replace(/\s+/gu, " ").trim();
  function visible(el) {
    if (!el.getClientRects().length || !el.offsetHeight || !el.offsetWidth) return false;
    for (let node = el; node; node = node.parentElement) {
      const s = getComputedStyle(node);
      if (node.hidden || node.getAttribute("aria-hidden") === "true" ||
          s.display === "none" || s.visibility !== "visible" || Number(s.opacity) === 0) return false;
    }
    return true;
  }
  const rows = [];
  for (const tr of document.querySelectorAll("tbody tr")) {
    if (!visible(tr)) continue;
    const details = [...tr.querySelectorAll('[class*="Not-answered-question-details-cell"]')]
      .filter(el => el.closest("tr") === tr && visible(el));
    if (!details.length) continue;
    const cells = new Set(details.map(el => el.closest("td,th")));
    if (cells.size !== 1 || cells.has(null)) continue;
    const texts = new Set(details.flatMap(el => [...el.querySelectorAll("span")]
      .filter(n => n.closest("tr") === tr && !n.closest('[class*="Question-type-chips"]') && visible(n))
      .map(n => norm(n.innerText))));
    const numbers = new Set();
    for (const cell of tr.cells) {
      if (cells.has(cell) || !visible(cell)) continue;
      for (const part of cell.innerText.split(/\r?\n/)) {
        if (/^\d+$/.test(part.trim())) numbers.add(part.trim());
      }
      for (const el of cell.querySelectorAll("span,a,button")) {
        if (el.closest("tr") === tr && /^\d+$/.test(norm(el.innerText)) && visible(el))
          numbers.add(norm(el.innerText));
      }
    }
    const badges = new Set([...tr.querySelectorAll('[class*="Question-type-chips"] span')]
      .filter(el => el.closest("tr") === tr && visible(el))
      .map(el => norm(el.innerText)));
    const codes = [];
    if (badges.has("Влияет на продажи")) codes.push("sales_impact");
    if (badges.has("Характеристики из карточки")) codes.push("product_specs");
    rows.push({numbers, texts, codes});
  }
  const matches = items.map(([sku, text]) => rows.filter(row => row.numbers.has(sku) && row.texts.has(norm(text))));
  return matches.map(found => found.length === 1 &&
    matches.filter(other => other.includes(found[0])).length === 1 ? found[0].codes : null);
}
"""


def _candidates(response):
    questions = response["data"]["questions"]
    if not isinstance(questions, list) or len(questions) > 500:
        return []
    items = []
    for q in questions:
        if not isinstance(q, dict):
            continue
        product, info, qid = q.get("productInfo"), q.get("questionInfo"), q.get("id")
        if not isinstance(product, dict) or not isinstance(info, dict) or type(qid) not in (str, int):
            continue
        sku, text = product.get("nmId"), info.get("text")
        if type(sku) not in (str, int) or not isinstance(text, str):
            continue
        qid, sku, text = str(qid).strip(), str(sku).strip(), " ".join(text.split())
        if (0 < len(qid) <= 180 and 0 < len(sku) <= 20 and sku.isascii() and sku.isdigit()
                and not sku.startswith("0") and 0 < len(text) <= 10000):
            items.append((qid, sku, text))
    ids = Counter(item[0] for item in items)
    keys = Counter(item[1:] for item in items)
    return [item for item in items if ids[item[0]] == 1 and keys[item[1:]] == 1]


async def _observe(frame, items):
    previous = None
    previous_at = None
    loop = asyncio.get_running_loop()
    # Send only the two matching fields into the page. WB IDs stay in the bridge.
    pairs = [[sku, text] for _, sku, text in items]
    while True:
        url = urlsplit(frame.url)
        if url.scheme != "https" or url.netloc != "seller.wildberries.ru" or url.path != _PAGE:
            return {}
        values = await frame.evaluate(_READ, pairs)
        if not isinstance(values, list) or len(values) != len(items):
            return {}
        current = {}
        for (qid, _, _), codes in zip(items, values):
            if codes in ([], ["sales_impact"], ["product_specs"], ["sales_impact", "product_specs"]):
                current[qid] = codes
        now = loop.time()
        if current != previous:
            previous, previous_at = current, now
        elif current and now - previous_at >= (0.9 if len(current) < len(items) or [] in current.values() else 0.25):
            return current
        await asyncio.sleep(0.3)


async def read_indicators(frame, response) -> dict[str, list[str]]:
    """No observation is different from a matched row with no current labels."""
    try:
        items = _candidates(response)
        if items:
            return await asyncio.wait_for(_observe(frame, items), timeout=3.9)
    except Exception:
        # A missing, navigated or closed page must not interrupt question ingestion.
        pass
    return {}
