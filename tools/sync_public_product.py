"""Refresh one public product card in the local pilot database using its observed URL."""
import argparse
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
import httpx
from sqlalchemy import select
from app.config import get_settings
from app.database import SessionLocal
from app.models import Chat
from app.account_registry import expected_supplier_id
from app.public_product import fetch_public_card, validate_url
from app.seller_product_details import save_product_details

def main(article, observed_url):
    validate_url(observed_url,article)
    settings=get_settings()
    if (set(settings.active_account_ids)!={"zhelezoglo"} or settings.host!="127.0.0.1"
        or any((settings.allow_send_messages,settings.allow_return_actions,
                settings.allow_review_answers,settings.allow_question_answers))):
        raise ValueError("public_product_local_scope")
    db_path=Path(settings.database_url.removeprefix("sqlite:///")).resolve()
    if db_path != Path("D:/WB_CRM/Data/crm_chats.db") or not db_path.is_file():
        raise ValueError("public_product_database")
    with SessionLocal() as db:
        sid=expected_supplier_id(db,"zhelezoglo")
        known=db.scalar(select(Chat.id).where(Chat.account_id=="zhelezoglo",
             Chat.is_demo.is_(False),Chat.article==str(article)).limit(1))
        if not sid or not known:raise ValueError("public_product_unknown_article")
    backup_dir=Path(settings.backup_directory).resolve()
    if backup_dir.drive.upper()!="D:" or not backup_dir.is_dir():
        raise ValueError("public_product_backup_directory")
    backup=backup_dir/("before-public-card-"+datetime.now().strftime("%Y%m%d-%H%M%S-%f")+".db")
    with sqlite3.connect(db_path.as_uri()+"?mode=ro",uri=True) as src, sqlite3.connect(backup) as dest:
        src.backup(dest)
        if dest.execute("PRAGMA quick_check").fetchone()[0]!="ok":
            raise ValueError("public_product_backup")
    with httpx.Client(timeout=25,follow_redirects=False,trust_env=False) as client:
        facts=fetch_public_card(client,observed_url,article)
    with SessionLocal.begin() as db:
        if expected_supplier_id(db,"zhelezoglo")!=sid:
            raise ValueError("public_product_scope_changed")
        count=save_product_details(db,"zhelezoglo",sid,[str(article)],"public",
                                  [facts],datetime.now(timezone.utc))
        if count!=1:raise ValueError("public_product_not_saved")
    print("public_card_saved",count,"characteristics",len(facts.get("characteristics",[])))

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--article",required=True)
    parser.add_argument("--observed-url",required=True)
    args=parser.parse_args()
    main(args.article,args.observed_url)
