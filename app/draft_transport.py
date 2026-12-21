"""Narrow Unix-socket client. Neither browser data nor credentials select a provider or URL."""
import json
from hashlib import sha256
from pathlib import Path
import socket
import re
from uuid import UUID

from .draft_source import project
from .pult_ai import Binding, Result, ServiceContract, UnconfirmedDraft, SOL_PREFIX

SOCKET = Path("/run/wb-crm-drafts.sock")
SOL_SOCKET = Path("/run/crm-sol/reviews.sock")
OPERATIONS = ("chat", "question", "review")
MESSAGES = {
    "test_account": "Тестовый кабинет. Платная подготовка отключена.",
    "out_of_scope": "Пульт не подтвердил доступ к этому кабинету.",
    "disabled": "Подготовка черновиков отключена в пульте.",
    "generation_disabled": "Подготовка отключена в пульте.",
    "invalid_record": "Нет подходящего сообщения покупателя или данных товара.",
    "answer_present": "На это обращение уже есть ответ.",
    "answered": "На это обращение уже есть ответ.",
    "manual_review": "Это обращение требует ручного ответа.",
    "no_card": "В каталоге нет карточки этого товара.",
    "no_verified_answer": "Для этого вопроса нет подтверждённых сведений о товаре.",
    "missing_product": "Не хватает сведений о товаре.",
    "budget_unavailable": "Лимит подготовки исчерпан или его нельзя проверить.",
    "relay_unavailable": "Сервис генерации сейчас недоступен.",
    "unavailable": "Агент сейчас недоступен. Проверьте состояние позже.",
    "luna_unavailable": "Луна сейчас недоступна.",
    "stale": "Обращение изменилось. Обновите карточку.",
    "hidden_review": "Отзыв скрыт или исключён из рейтинга.",
    "ineligible_review": "Не удалось подтвердить, что на отзыв можно ответить.",
    "visibility_unknown": "Видимость отзыва ещё не подтверждена.",
    "superseded": "У отзыва есть более новая версия.",
    "awaiting_sync": "Отзыв ещё не загружен в Сол. Дождитесь обновления и проверьте снова.",
    "existing_draft": "Для отзыва уже есть черновик. Откройте его в исходном пульте.",
    "review_blocked": "Подготовка ответа на этот отзыв недоступна.",
    "not_found": "Задание не найдено. Проверьте состояние позже.",
    "conflict": "Данные запроса изменились. Проверьте состояние задания.",
    "previous_job": "По этому отзыву уже есть задание. Проверьте его в исходном пульте.",
    "generator_unavailable": "Сервис подготовки сейчас недоступен.",
    "generation_unconfirmed": "Сервис не подтвердил результат. Проверьте состояние позже.",
    "unconfirmed": "Сервис не подтвердил данные задания.",
    "busy": "Сначала проверьте статус предыдущего задания.",
}


class Ineligible(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(MESSAGES.get(code, "Не удалось подтвердить данные для черновика."))


def exchange(payload):
    return _exchange(SOCKET, payload, 1, 65536)


def _exchange(path, payload, version, limit):
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode() + b"\n"
    if len(raw) > limit:
        raise OSError("request size")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(12)
        conn.connect(str(path))
        conn.sendall(raw)
        with conn.makefile("rb") as stream:
            response = stream.readline(65537)
    if len(response) > 65536 or not response.endswith(b"\n"):
        raise OSError("response size")
    try:
        body = json.loads(response)
    except ValueError:
        raise OSError("protocol") from None
    if not isinstance(body, dict) or type(body.get("v")) is not int or body["v"] != version:
        raise OSError("protocol")
    return body


def revision(record):
    raw = json.dumps(record, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return "crm-v1:" + sha256(raw.encode()).hexdigest()


def _sol_request(identity, op, **args):
    if (identity.operation != "review" or not re.fullmatch(r"wb_[a-f0-9]{32}", identity.account_id)
            or not identity.wb_id.strip() or identity.wb_id != identity.wb_id.strip() or len(identity.wb_id) > 80
            or not identity.wb_id.isprintable()):
        raise OSError("review scope")
    message = dict(v=2, op=op, operation="review", account_id=identity.account_id, wb_id=identity.wb_id, **args)
    result = _exchange(SOL_SOCKET, message, 2, 4096)
    if any(field in result and result[field] != message.get(field)
           for field in ("account_id", "wb_id", "operation", "request_id")):
        raise OSError("review identity")
    return result


def _sol_reason(result):
    code = result.get("reason_code")
    return code if isinstance(code, str) and code in MESSAGES else "unconfirmed"


def _sol_lookup(identity, record):
    if not re.fullmatch(r"wb_[a-f0-9]{32}", identity.account_id):
        raise Ineligible("out_of_scope")
    if sha256(str(UUID(hex=identity.account_id[3:])).encode()).hexdigest() != record["sid_hash"]:
        raise Ineligible("out_of_scope")
    result = _sol_request(identity, "lookup")
    status = result.get("status")
    if status in ("ready", "pending"):
        # A lookup alone does not establish ownership of a private draft.
        raise Ineligible("existing_draft" if status == "ready" else "previous_job")
    if status in ("failed", "unknown"):
        raise Ineligible(_sol_reason(result))
    key = result.get("key")
    if status != "available" or not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{64}", key):
        raise OSError("review lookup")
    return Binding(identity, record["source_id"], SOL_PREFIX + key + ":" + revision(record).split(":")[1])


def _sol_result(binding, op, request_id):
    try:
        if str(UUID(request_id)) != request_id:
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise OSError("request id") from None
    data = {"request_id": request_id}
    if op == "prepare":
        data.update(key=binding.revision.split(":")[1], confirm_paid=True)
    response = _sol_request(binding.identity, op, **data)
    status = response.get("status")
    remote = response.get("job_id")
    if remote is not None or status in ("pending", "ready"):
        if not isinstance(remote, str) or not re.fullmatch(r"[a-f0-9]{32}", remote):
            raise OSError("job id")
    if status in ("unknown", "failed"):
        code = _sol_reason(response)
        if status == "unknown" or code == "generation_unconfirmed" or (op == "status" and code in (
                "not_found", "unavailable", "conflict", "unconfirmed")):
            raise UnconfirmedDraft(MESSAGES[code])
        return Result(binding, binding.key(), "failed", reason=MESSAGES[code])
    if status not in ("pending", "ready"):
        raise OSError("review status")
    text = response.get("text") if status == "ready" else None
    if status == "ready" and (not isinstance(text, str) or not text.strip()):
        raise OSError("review text")
    return Result(binding, binding.key(), status, text)


class ManualDrafts:
    def __init__(self, db):
        self.db = db

    def contract(self, operation):
        path = SOL_SOCKET if operation == "review" else SOCKET
        if operation in OPERATIONS and path.is_socket():
            return ServiceContract("record", True, True)

    def job_available(self, binding):
        return (SOL_SOCKET if binding.sol else SOCKET).is_socket()

    def lookup(self, identity):
        if identity.account_id == "zhelezoglo":
            raise Ineligible("test_account")
        try:
            record = project(self.db, identity, sol=identity.operation == "review")
        except ValueError as exc:
            raise Ineligible(str(exc)) from None
        if identity.operation == "review":
            return _sol_lookup(identity, record)
        binding = Binding(identity, record["source_id"], revision(record))
        result = exchange({"op": "lookup", "record": record})
        if "error" in result:
            raise Ineligible(result["error"])
        return binding if result.get("key") == binding.key() else None

    def current(self, binding):
        try:
            record = project(self.db, binding.identity, sol=binding.sol)
        except ValueError:
            return False
        expected = binding.revision
        if binding.sol:
            if not re.fullmatch(r"sol-v2:[a-f0-9]{64}:[a-f0-9]{64}", expected):
                return False
            expected = "crm-v1:" + expected.rsplit(":", 1)[1]
        return binding.rec_id == record["source_id"] and revision(record) == expected

    def prepare(self, binding, idempotency_key, *, request_id=None):
        if binding.identity.operation == "review":
            if not binding.sol or binding.key() != idempotency_key or not self.current(binding):
                return Result(binding, idempotency_key, "failed", reason=MESSAGES["stale"])
            self.db.commit()
            return _sol_result(binding, "prepare", request_id)
        try:
            record = project(self.db, binding.identity)
        except ValueError:
            record = None
        self.db.commit()
        if (not record or record["source_id"] != binding.rec_id or revision(record) != binding.revision
                or idempotency_key != binding.key()):
            return Result(binding, idempotency_key, "failed")
        response = exchange({"op": "prepare", "key": idempotency_key,
                             "record": record, "confirm_paid": True})
        return self._result(binding, response)

    def status(self, binding, idempotency_key, *, request_id=None):
        if idempotency_key != binding.key():
            raise OSError("binding")
        if binding.sol:
            return _sol_result(binding, "status", request_id)
        return self._result(binding, exchange({"op": "status", "key": idempotency_key}))

    @staticmethod
    def _result(binding, data):
        if data.get("key") == binding.key() and data.get("status") == "unknown":
            code = data.get("reason_code")
            if code == "unavailable":
                raise UnconfirmedDraft("Сервис не вернул готовый ответ.")
            if isinstance(code, str) and code in MESSAGES:
                raise UnconfirmedDraft(MESSAGES[code])
        if data.get("key") != binding.key() or data.get("status") not in ("ready", "pending", "failed"):
            raise OSError("unconfirmed")
        return Result(binding, binding.key(), data["status"], data.get("text"))
