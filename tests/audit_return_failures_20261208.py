"""Audit only: actual drawer/decision JS, synthetic local HTTP, no WB traffic."""
import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_drawer_decision_failures_and_late_receipts(tmp_path, decision):
    from playwright.sync_api import sync_playwright, expect

    app = Path(__file__).resolve().parents[1] / "app"
    template = (app / "templates/index.html").read_text(encoding="utf-8")
    start = template.index('<div class="drawer-backdrop hidden" id="orderDrawer">')
    end = template.index('<div class="backdrop hidden" id="askProductModal">', start)
    html = '<!doctype html><html><head><meta charset="utf-8"></head><body>' + template[start:end] + '</body></html>'
    origin = "http://127.0.0.1:8123"
    current = {"error": False, "post_error": True, "hold": False, "verified": set()}
    writes, unexpected, held, page_errors = [], [], [], []
    actions = [
        {"code": "approve1", "label": "Одобрить с возвратом", "decision": "approve"},
        {"code": "rejectcustom", "label": "Своя причина", "decision": "reject", "comment_required": True, "comment_allowed": True},
    ]

    def serve(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "127.0.0.1:8123":
            unexpected.append(url.hostname)
            return route.abort()
        if url.path == "/":
            return route.fulfill(content_type="text/html", body=html)
        if "/returns/" not in url.path or not url.path.endswith("/decision"):
            unexpected.append(url.path)
            return route.abort()
        status = 200
        if req.method == "POST":
            writes.append({"path": url.path, "body": req.post_data_json})
            if current["post_error"]:
                status, data = 502, {"detail": "Тестовая ошибка WB: решение не подтверждено"}
            else:
                current["verified"].add(url.path)
                data = {"ok": True, "status": "verified"}
                if current["hold"]:
                    held.append((route, data))
                    return
        elif current["error"]:
            status, data = 503, {"detail": "Тестовая сессия недоступна"}
        else:
            verified = url.path in current["verified"]
            data = {"enabled": not verified, "actions": actions,
                    "result": {"status": "verified", "action": decision} if verified else None}
        route.fulfill(status=status, json=data)

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, executable_path=os.getenv("CRM_TEST_CHROMIUM_PATH"))
        context = browser.new_context(viewport={"width": 1366, "height": 768}, service_workers="block")
        try:
            context.route("**/*", serve)
            page = context.new_page()
            page.set_default_timeout(5000)
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.goto(origin)
            for name in re.findall(r"(?:path='|href=\"/static/)([^?'\"/]+\.css)", template):
                page.add_style_tag(content=(app / "static" / name).read_text(encoding="utf-8"))
            page.add_script_tag(content=(app / "static/return-decision.js").read_text(encoding="utf-8"))
            page.evaluate("""() => {
                document.querySelector('#orderDrawer').classList.remove('hidden');
                document.querySelectorAll('[data-order-panel]').forEach(x => x.classList.toggle('hidden', x.dataset.orderPanel !== 'return'));
                document.querySelectorAll('[data-order-tab]').forEach(x => { x.classList.toggle('active', x.dataset.orderTab === 'return'); x.setAttribute('aria-selected', String(x.dataset.orderTab === 'return')); });
                const root = document.createElement('div'); root.id = 'auditDecision';
                document.querySelector('[data-order-panel="return"]').append(root);
                window.auditMount = (id) => WbReturnDecision.mount(root, {accountId:'zhelezoglo', requestNumber:id});
                window.auditRefresh = () => WbReturnDecision.reload(root);
            }""")
            current["error"] = True
            page.evaluate("auditMount('audit-old-return-1')")
            expect(page.locator(".rd-status")).to_have_text("Тестовая сессия недоступна")
            expect(page.locator("[data-confirm-decision]")).to_have_count(0)
            current["error"] = False
            page.get_by_role("button", name="Обновить", exact=True).click()
            expect(page.locator(".rd-approve")).to_have_count(1)

            def choose():
                if decision == "approve":
                    page.get_by_role("button", name="Одобрить с возвратом", exact=True).click()
                else:
                    page.locator(".rd-reject select").select_option("rejectcustom")
                    page.locator("[data-return-comment]").fill("Тестовый комментарий оператора")

            choose()
            expect(page.locator(".rd-number")).to_contain_text("audit-old-return-1")
            page.locator("[data-confirm-decision]").click()
            expect(page.locator(".rd-status")).to_contain_text("Тестовая ошибка WB")
            expect(page.locator("[data-confirm-decision]")).to_be_enabled()
            if decision == "reject":
                expect(page.locator("[data-return-comment]")).to_have_value("Тестовый комментарий оператора")
            page.screenshot(path=str(tmp_path / f"return-{decision}-502.png"), full_page=True)
            assert "WB подтвердил решение" not in page.locator("#auditDecision").inner_text()
            assert writes[0]["path"] == "/api/workspace/returns/zhelezoglo/audit-old-return-1/decision"
            assert writes[0]["body"]["decision"] == decision
            assert writes[0]["body"]["confirmation"] == "audit-old-return-1"

            current.update(post_error=False, hold=True)
            page.locator("[data-confirm-decision]").click()
            expect(page.locator("[data-confirm-decision]")).to_be_disabled()
            page.evaluate("auditMount('audit-neighbor-return-2')")
            expect(page.locator(".rd-approve")).to_be_enabled()
            assert len(held) == 1
            route, data = held.pop()
            route.fulfill(json=data)
            page.wait_for_timeout(200)
            assert "WB подтвердил решение" not in page.locator("#auditDecision").inner_text()
            choose()
            expect(page.locator(".rd-number")).to_contain_text("audit-neighbor-return-2")
            current["hold"] = False
            page.locator("[data-confirm-decision]").click()
            expect(page.locator(".rd-status")).to_have_text("WB подтвердил решение.")
            expect(page.locator("[data-confirm-decision]")).to_have_count(0)
            assert writes[-1]["path"].endswith("/audit-neighbor-return-2/decision")
            assert not page_errors and not unexpected
            (tmp_path / "request-targets.json").write_text(json.dumps(writes, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            context.close()
            browser.close()
