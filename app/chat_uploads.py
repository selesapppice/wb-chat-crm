"""Chat messages from the composer. Only attachment metadata is kept in CRM."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from uuid import UUID

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field, PrivateAttr, ValidationError
from python_multipart.exceptions import MultipartParseError
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

FILE_LIMIT = 5 * 1024 * 1024
TOTAL_LIMIT = 30 * 1024 * 1024
BODY_LIMIT = TOTAL_LIMIT + 256 * 1024
FORMATS = {
    "jpg": ("image/jpeg", b"\xff\xd8\xff"),
    "jpeg": ("image/jpeg", b"\xff\xd8\xff"),
    "png": ("image/png", b"\x89PNG\r\n\x1a\n"),
    "pdf": ("application/pdf", b"%PDF-"),
}


@dataclass(frozen=True)
class ChatUpload:
    name: str
    mime: str
    data: bytes = field(repr=False)

    def metadata(self):
        return {"name": self.name, "kind": "photo" if self.mime.startswith("image/") else "file",
                "size": len(self.data)}


class SendMessageBody(BaseModel):
    text: str = Field(default="", max_length=1000)
    request_id: UUID | None = None
    restore_epoch: UUID | None = None
    account_id: str | None = Field(default=None, max_length=100)
    wb_chat_id: str | None = Field(default=None, max_length=200)
    _files: list[ChatUpload] = PrivateAttr(default_factory=list)

    @property
    def files(self):
        return self._files

    def digest(self):
        # Keep text-only receipts valid across upgrades.
        text = self.text.strip()
        if not self.files:
            return hashlib.sha256(text.encode()).hexdigest()
        parts = [(f.name, f.mime, hashlib.sha256(f.data).hexdigest()) for f in self.files]
        return hashlib.sha256(b"\xff" + json.dumps([text, parts]).encode()).hexdigest()


class BodyTooLarge(MultiPartException):
    pass


class ChatFormParser(MultiPartParser):
    complete = False

    def on_end(self):
        self.complete = True


async def _limited_stream(request):
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > BODY_LIMIT:
            raise BodyTooLarge("Суммарный размер файлов превышает 30 МБ")
        yield chunk


async def _read_file(upload: UploadFile) -> ChatUpload:
    name = re.split(r"[/\\]", upload.filename or "")[-1].strip()
    if not name or len(name.encode("utf-8")) > 255 or re.search(r'[\x00-\x1f\x7f"\u202a-\u202e\u2066-\u2069]', name):
        raise HTTPException(422, "Переименуйте файл и прикрепите его заново")
    mime, signature = FORMATS.get(name.rpartition(".")[2].lower(), ("", b""))
    if not mime or upload.content_type not in (mime, None, "", "application/octet-stream"):
        raise HTTPException(422, "Для чатов WB подходят только JPEG, PNG и PDF")
    if upload.size is None or upload.size > FILE_LIMIT:
        raise HTTPException(413, "Размер одного файла не должен превышать 5 МБ")
    data = await upload.read()
    if not data.startswith(signature) or len(data) <= len(signature):
        raise HTTPException(422, "Файл пуст или его содержимое не соответствует формату")
    return ChatUpload(name, mime, data)


async def read_chat_message(request: Request) -> SendMessageBody:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    try:
        if media_type in ("", "application/json"):
            return SendMessageBody.model_validate_json(await request.body())
        if media_type != "multipart/form-data":
            raise HTTPException(415, "Нужны данные сообщения или форма с вложениями")
        parser = ChatFormParser(request.headers, _limited_stream(request), max_files=100,
                                max_fields=5, max_part_size=8192)
        form = await parser.parse()
        try:
            # A truncated multipart body can still contain complete parts.
            if not parser.complete:
                raise HTTPException(422, "Загрузка прервалась. Прикрепите файлы заново")
            fields, uploads = {}, []
            for key, value in form.multi_items():
                if key == "file" and isinstance(value, UploadFile):
                    uploads.append(value)
                elif key in SendMessageBody.model_fields and isinstance(value, str) and key not in fields:
                    fields[key] = value
                else:
                    raise HTTPException(422, "Неверные поля сообщения")
            if not uploads:
                raise HTTPException(422, "Выберите файл для отправки")
            if sum(f.size or 0 for f in uploads) > TOTAL_LIMIT:
                raise HTTPException(413, "Суммарный размер файлов превышает 30 МБ")
            body = SendMessageBody.model_validate(fields)
            body._files = [await _read_file(upload) for upload in uploads]
            return body
        finally:
            await form.close()
    except BodyTooLarge as exc:
        raise HTTPException(413, exc.message) from exc
    except (MultiPartException, MultipartParseError, ValidationError, UnicodeError) as exc:
        raise HTTPException(422, "Проверьте текст сообщения и вложения") from exc
