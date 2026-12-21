from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Chat, SyncState, utcnow


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class AccountRepository:
    def __init__(self, session: Session, account_id: str):
        self.session, self.account_id = session, account_id

    def chat_count(self) -> int:
        return int(self.session.scalar(select(func.count(Chat.id)).where(Chat.account_id == self.account_id, Chat.is_demo.is_(False))) or 0)

    def chats_by_wb_id(self, wb_ids: set[str] | None = None) -> dict[str, Chat]:
        """None requests the full snapshot. An empty event page needs no chat rows."""
        query = select(Chat).where(Chat.account_id == self.account_id)
        if wb_ids is None:
            return {row.wb_chat_id: row for row in self.session.scalars(query)}
        ids = sorted(wb_ids)
        result = {}
        for start in range(0, len(ids), 500):
            batch = query.where(Chat.wb_chat_id.in_(ids[start:start + 500]))
            result.update((row.wb_chat_id, row) for row in self.session.scalars(batch))
        return result

    def find_state(self, source: str) -> SyncState | None:
        return self.session.scalar(select(SyncState).where(SyncState.account_id == self.account_id, SyncState.source == source))

    def state(self, source: str) -> SyncState:
        value = self.find_state(source)
        if value is None:
            value = SyncState(account_id=self.account_id, source=source)
            self.session.add(value)
            self.session.flush()
        return value

    def needs_snapshot(self, source: str, max_age_minutes: int) -> bool:
        if self.session.scalar(select(Chat.id).where(
                Chat.account_id == self.account_id, Chat.is_demo.is_(False)).limit(1)) is None:
            return True
        state = self.find_state(source)
        if state is None or state.status != "success" or _utc(state.last_sync_at) is None:
            return True
        return _utc(state.last_sync_at) < utcnow() - timedelta(minutes=max(max_age_minutes, 1))

    def mark_snapshot_success(self, source: str, *, changed: bool) -> None:
        state, now = self.state(source), utcnow()
        state.last_sync_at, state.last_success_at, state.status, state.last_error = now, now, "success", None
        state.last_changed = changed
        if changed:
            state.last_change_at = now
