"""Offline WB markup only, with every browser request intercepted locally."""

import asyncio
import os

import pytest

from app.question_indicators import read_indicators


def question(key, article, text):
    return {"id": key, "questionInfo": {"text": text}, "productInfo": {"nmId": article},
            "tags": ["PRODUCT_SPECS"], "rank": 5}


def row(article, text, chips="", attrs=""):
    return f"""<tr {attrs}><th><div>Товар</div><span>{article}</span></th>
        <td><div class="Not-answered-question-details-cell__hash"><span>{text}</span></div>
        <div class="Question-type-chips__hash">{chips}</div></td></tr>"""


def test_visible_questions_are_matched_one_to_one():
    pw = pytest.importorskip("playwright.async_api")

    async def exercise():
        async with pw.async_playwright() as driver:
            browser = await driver.chromium.launch(executable_path=os.environ.get("CRM_TEST_CHROMIUM_PATH") or None)
            try:
                page = await browser.new_page(service_workers="block")
                async def offline(route):
                    await route.fulfill(content_type="text/html; charset=utf-8", body="<!doctype html><body></body>")
                await page.route("**/*", offline)
                await page.goto("https://seller.wildberries.ru/feedbacks/questions-tab/not-answered")
                both = "<span>Влияет на продажи</span><span>Характеристики из карточки</span>"
                text = "Какая длина?"
                rows = [
                    row(121, "Какая&nbsp; длина?", both),
                    row(121, text, attrs="hidden"),
                    row(122, text, "<span>Влияет на продажи</span>"),
                    row(123, "Влияет на продажи", '<span style="opacity:0">Влияет на продажи</span>'),
                    row(124, text, both), row(124, text),
                    row(125, "Артикул 126", both),
                    row(127, text, both),
                    row(128, text, "<span>Характеристики из карточки</span>"),
                    row(129, text, both),
                ]
                await page.set_content("<table><tbody>" + "".join(rows) + "</tbody></table>")
                payload = {"data": {"questions": [
                    question("first", 121, " Какая длина? "), question("second", "122", text),
                    question("buyer-text", 123, "Влияет на продажи"),
                    question("two-rows", 124, text), question("wrong-sku", 126, "Артикул 126"),
                    question("dup-key-a", 127, text), question("dup-key-b", 127, text),
                    question("specs", 128, text), question("dup-id", 129, text),
                    question("dup-id", 130, text), question("substring", 21, text),
                ]}}
                assert await read_indicators(page.main_frame, payload) == {
                    "first": ["sales_impact", "product_specs"], "second": ["sales_impact"],
                    "buyer-text": [], "specs": ["product_specs"],
                }
                await page.goto("https://seller.wildberries.ru/feedbacks/questions-tab/answered")
                assert await read_indicators(page.main_frame, payload) == {}
            finally:
                await browser.close()

    asyncio.run(exercise())


def test_unavailable_table_does_not_block_capture():
    class MissingFrame:
        url = "https://seller.wildberries.ru/feedbacks/questions-tab/not-answered"

        async def evaluate(self, script, args):
            raise RuntimeError("Tab closed")

    assert asyncio.run(read_indicators(MissingFrame(), {"data": {"questions": [question("one", 11, "Вопрос")]}})) == {}
    assert asyncio.run(read_indicators(MissingFrame(), {"data": None})) == {}


def test_only_current_visible_indicators_reach_the_question():
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session
    from app.database import Base
    from app.internal_bridge import QUESTIONS_PATH, ingest, pair
    from app.models import Account
    from app.question_repository import QuestionSnapshot, merge_question_fields

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as db:
        db.add(Account(id="zhelezoglo", name="Z", token_env="Z"))
        db.commit()
        pair(db, "zhelezoglo", "sid")
        host = "seller-reviews.wildberries.ru"
        start = datetime.now(timezone.utc) - timedelta(minutes=5)

        def capture(seconds, indicators=None):
            payload = dict(account_id="zhelezoglo", supplier_id="sid", event_id=str(seconds),
                           source_key="questions_internal", observed_at=(start + timedelta(seconds=seconds)).isoformat(),
                           request=dict(host=host, path=QUESTIONS_PATH, method="GET"),
                           response={"data": {"questions": [question("q1", 123, "Какой размер?")]},
                                     "_crm_question_rows": {"q1": ["sales_impact"]}})
            if indicators is not None:
                payload["question_indicators"] = {"q1": indicators}
            ingest(db, payload, allowed_hosts={host}, max_bytes=200000)
            db.expire_all()
            return db.scalars(select(QuestionSnapshot)).one()

        assert capture(0).wb_indicators is None
        both = ["sales_impact", "product_specs"]
        assert capture(2, both).wb_indicators == ",".join(both)
        assert capture(1, []).wb_indicators == ",".join(both)
        assert capture(3, []).wb_indicators == ""
        row = capture(4, both)
        assert row.wb_indicators == ",".join(both)
        merge_question_fields(row, {"is_answered": True}, start + timedelta(seconds=5), official=True)
        assert row.wb_indicators is None and row.wb_indicators_at is None
