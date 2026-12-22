"""Exercise the actual CRM menu markup, SVG sprite, counters and stylesheet cascade offline."""
import os
import re
from pathlib import Path

import pytest
from jinja2 import Environment, FileSystemLoader


APP = Path(__file__).resolve().parents[1] / "app"
ICONS = {"chats", "questions", "reviews", "returns", "orders", "reports",
         "analytics", "team", "operations", "settings"}


def _rail(template, *, team_link=True, allowed=None, base_only=False):
    env = Environment(loader=FileSystemLoader(APP / "templates"), autoescape=True)
    source = (APP / "templates" / template).read_text(encoding="utf-8")
    # Keep the real includes and stylesheet order, but do not start the application.
    fragment = source[:source.index("</aside>") + len("</aside>")]
    fragment += ("</main>" if template == "index.html" else "</div>") + "</body></html>"
    html = env.from_string(fragment).render(
        operations_access=True, team_link=team_link,
        allowed=allowed if allowed is not None else {"chats", "questions", "reviews", "returns", "orders", "reports", "analytics"},
        request={"state": {"auth_user": {"id": 1, "display_name": "Тест"}}},
        static_revision="test", local_state_scope="user-1",
        url_for=lambda name, path: "/static/" + path,
    )
    html = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S)
    if base_only:
        html = re.sub(r'<link rel="stylesheet" href="/static/(?!app\.css)[^"]+">', "", html)
    return re.sub(r'<link rel="stylesheet" href="/static/([\w-]+\.css)[^"]*">',
                  lambda m: "<style>" + (APP / "static" / m[1]).read_text(encoding="utf-8") + "</style>", html)


@pytest.fixture
def browser():
    pytest.importorskip("playwright")
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        instance = pw.chromium.launch(headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        try:
            yield instance
        finally:
            instance.close()


def test_mobile_layout_keeps_settings_navigation_available(browser):
    page = browser.new_page(viewport={"width": 390, "height": 844}, service_workers="block")
    page.route("**/*", lambda route: route.abort())
    # The shared navigation stylesheet widens the base rail from 54 to 64 pixels.
    for base_only, width in ((True, 54), (False, 64)):
        page.set_content(_rail("index.html", base_only=base_only))
        rail = page.locator(".rail")
        assert rail.bounding_box()["width"] == width
        assert rail.locator("#settingsButton").is_visible()
        if base_only:
            assert rail.evaluate("el => getComputedStyle(el).flexBasis") == "54px"


def test_soft_navigation_glyphs_and_compact_counts(browser):
    for template in ("index.html", "workspace.html"):
        restricted = _rail(template, team_link=False, allowed={"chats"})
        assert 'id="teamNav"' not in restricted
        assert not re.search(r'<(?:button|a)\b[^>]*(?:data-section="reviews"|href="/workspace\?section=reviews")', restricted)

    for template in ("index.html", "workspace.html"):
        page = browser.new_page(service_workers="block")
        page.route("**/*", lambda route: route.abort())
        page.set_content(_rail(template))
        page.add_script_tag(content=(APP / "static/navigation-counts.js").read_text(encoding="utf-8"))
        assert page.locator("#teamNav").get_attribute("href") == "/users"
        assert page.locator("#operationsNav").get_attribute("href") == "/operations"
        for section in ("questions", "reviews", "returns"):
            selector = (f'a[href="/workspace?section={section}"]' if template == "index.html"
                        else f'button[data-section="{section}"]')
            assert page.locator(f".rail {selector} .nav-glyph use").get_attribute("href") == "#nav-" + section
        for width in (390, 960, 1366):
            page.set_viewport_size({"width": width, "height": 900})
            assert page.locator(".rail").bounding_box()["width"] == 64
            metrics = page.evaluate("""async () => {
                const stats = {known: 124, total: 124, unread: 124};
                WbNavigationCounts.render({unread_count: 124,
                    saved_read_counts: {questions: stats, reviews: stats}});
                const ops = document.querySelector('#operationsNav [data-ops-badge]');
                ops.hidden = false;
                ops.textContent = '124';
                ops.dataset.compact = '99+';
                await document.fonts.ready;
                return [...document.querySelectorAll('.rail .nav-glyph')].map(svg => {
                    const link = svg.closest('a,button');
                    const use = svg.querySelector('use');
                    const badge = link.querySelector('em');
                    const box = use.getBoundingClientRect();
                    const style = getComputedStyle(svg);
                    let overlap = false, count = '';
                    if (badge) {
                        const digits = badge.getBoundingClientRect();
                        const compact = getComputedStyle(badge, '::after');
                        if (digits.width && digits.height && parseFloat(compact.fontSize) > 0 &&
                            getComputedStyle(badge).fontSize === '0px' && badge.textContent === '124') {
                            count = compact.content.replaceAll('"', '');
                        }
                        overlap = digits.left < box.right && digits.right > box.left &&
                                  digits.top < box.bottom && digits.bottom > box.top;
                    }
                    return {name: use.getAttribute('href').replace('#nav-', ''),
                            pseudo: getComputedStyle(link, '::before').content,
                            visible: box.width > 10 && box.height > 10 && style.visibility === 'visible'
                                     && Number(style.opacity) > 0 && link.getClientRects().length > 0,
                            count, overlap};
                });
            }""")
            assert len(metrics) == 10 and {m["name"] for m in metrics} == ICONS, (template, width, metrics)
            for m in metrics:
                info = (template, width, m)
                assert m["visible"] and m["pseudo"] in ("none", "normal"), info
                if m["name"] in {"chats", "questions", "reviews", "operations"}:
                    assert m["count"] == "99+" and not m["overlap"], info
        page.close()
