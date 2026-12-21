"""One read boundary for report lists, details and related records."""
from sqlalchemy import or_, select, true
from fastapi import HTTPException
from .models import Chat, ChatSendReceipt, ManagerReport, Message


def visible_reports(principal):
    if principal is None or principal.can("reports.all"):
        return true()
    receipt = ChatSendReceipt
    last_actor = (select(Message.actor_user_id)
        .select_from(Message).join(Chat, (Chat.id == Message.chat_id) & (Chat.account_id == Message.account_id))
        .join(receipt, (receipt.account_id == Chat.account_id) & (receipt.wb_chat_id == Chat.wb_chat_id)
              & (receipt.message_id == Message.id) & (receipt.actor_user_id == Message.actor_user_id))
        .where(Chat.id == ManagerReport.chat_id, Chat.account_id == ManagerReport.account_id,
               Chat.is_demo.is_(False), Message.sender == "seller", Message.delivery_status == "sent",
               receipt.status == "sent")
        .order_by(Message.occurred_at.desc(), Message.id.desc()).limit(1)
        .correlate(ManagerReport).scalar_subquery())
    return or_(ManagerReport.author_user_id == principal.id, last_actor == principal.id)


def can_view_report(db, report, principal):
    return db.scalar(select(ManagerReport.id).where(ManagerReport.id == report.id,
        ManagerReport.account_id == report.account_id, visible_reports(principal))) is not None


def require_report_view(db, report, principal):
    if not can_view_report(db, report, principal):
        raise HTTPException(404, "Отчёт не найден или недоступен")
