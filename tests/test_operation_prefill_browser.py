"""Known links are suggestions; money and dates remain manually entered facts."""
import re
from pathlib import Path
from playwright.sync_api import sync_playwright


def test_operation_links_do_not_replace_money_existing_values_or_other_cabinet():
    app=Path(__file__).resolve().parents[1]/"app"
    html=(app/"templates/index.html").read_text(encoding="utf8")
    form=re.search(r'<form id="reportOperationForm".*?</form>',html,re.S).group()
    form=re.sub(r'{% for code, label in operation_types.items\(\) %}.*?{% endfor %}',
                '<option value="in_lk">Возврат в ЛК</option><option value="outside_lk">Вне ЛК</option>',
                form,flags=re.S)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        page=browser.new_page(viewport={"width":560,"height":850})
        page.route("**/*",lambda route:route.fulfill(content_type="text/html",body=
            '<html data-crm-user-scope="user-1">'+form+'</html>'))
        page.goto("http://127.0.0.1:8123/")
        page.add_style_tag(content=(app/"static/app.css").read_text(encoding="utf8"))
        page.add_script_tag(content=(app/"static/cabinet-picker.js").read_text(encoding="utf8"))
        page.add_script_tag(content=re.sub(r"\nstart\(\);\s*$","\n",(app/"static/app.js").read_text(encoding="utf8")))
        sample=dict(id=1,account_id="a",chat_id=1,can_edit=True,review_feedback_id="review",
                    related=dict(account_id="a",chat_id=1,order=dict(rid="RID"),
                                 review=dict(feedback_id="review"),returns=dict(linked_numbers=["claim"])))
        page.evaluate("r=>{activeReport=r;state.activeChat={id:1,account_id:'a'};openOperationForm();}",sample)
        read=lambda:page.evaluate("""()=>Object.fromEntries(
            ["order_rid","review_feedback_id","return_request_number","operation_date","amount_rub"]
            .map(k=>[k,document.querySelector('#reportOperationForm').elements.namedItem(k).value]))""")
        assert read()==dict(order_rid="RID",review_feedback_id="review",return_request_number="claim",
                            operation_date="",amount_rub="")
        # Correcting an existing fact, including explicit empty links, must preserve it.
        page.evaluate("""()=>openOperationForm({id:9,order_rid:"old-rid",review_feedback_id:"",
          return_request_number:"manual-claim",operation_date:"2026-12-01",amount_kopecks:5000,operation_type:"in_lk"})""")
        assert read()==dict(order_rid="old-rid",review_feedback_id="",return_request_number="manual-claim",
                            operation_date="2026-12-01",amount_rub="50.00")
        # Several applications for the order: no arbitrary first claim.
        sample["related"]["returns"]["linked_numbers"]=["claim","other-claim"]
        sample["review_feedback_id"]="manually-chosen"
        page.evaluate("r=>{activeReport=r;openOperationForm();}",sample)
        assert read()["return_request_number"]=="" and read()["review_feedback_id"]==""
        assert read()["order_rid"]=="RID"
        # Context from another chat/account is ignored; the old form is cleared.
        for key,value in (("chat_id",2),("account_id","b")):
            sample["related"][key]=value
            page.evaluate("r=>{activeReport=r;openOperationForm();}",sample)
            assert all(value=="" for value in read().values())
            sample["related"][key]=sample[key]
        page.evaluate("()=>{state.activeChat={id:2,account_id:'b'};openOperationForm();}")
        assert all(value=="" for value in read().values())
        browser.close()
