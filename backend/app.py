"""Same-origin, authenticated local API. Blocking mail calls run off event loop."""

from .timing import CURRENT as TIMING, span, header as timing_header, emit as emit_timing


import json
from contextlib import asynccontextmanager
import os
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Literal
from uuid import UUID

from anyio.to_thread import run_sync

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, SecretStr

from .drafts import DraftStore, DraftError
from .contact_views import find_chat
from .models import ProviderError
from .diagnostics import SyncAttempt, classify, stage
from .provider import ImapAdapter
from .provider_config import ProviderId, PROFILES, get_profile
from .secrets import SecretStore
from .storage import Store
from .send_service import SendService, message_destination
from .sending import SendError
from .sent_persistence import SentPersistence
from .sent_adapter import PersistenceError
from .sent_worker import SentWorker


class Credentials(BaseModel):
    password: SecretStr = Field(min_length=1, max_length=1024)
    remember: bool = False


class Connect(Credentials):
    provider: ProviderId = "yandex"
    email: str = Field(min_length=3, max_length=320, pattern=r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


class SyncRequest(BaseModel):
    limit: int = Field(default=50, ge=1, le=500)


class ThreadSelection(BaseModel):
    thread_id: str | None = Field(default=None, max_length=128)


class SentRequest(BaseModel):
    model_config = {"extra": "forbid"}
    action: Literal["check", "persist"] = "check"
    retry_rejected: bool = False


class SendRequest(BaseModel):
    model_config = {"extra": "forbid"}
    request_id: UUID
    selection_revision: int | None = Field(default=None, ge=0)
    chat_id: str = Field(min_length=1, max_length=128)
    mode: Literal["new", "continue", "reply"]
    body: str = Field(min_length=1, max_length=100000)
    subject: str | None = Field(default=None, max_length=200)
    thread_id: str | None = Field(default=None, max_length=128)
    reply_message_id: str | None = Field(default=None, max_length=128)


class DraftContent(BaseModel):
    model_config = {"extra": "forbid"}
    recipient_text: str = Field(default="", max_length=320)
    subject: str = Field(default="", max_length=200)
    body: str = Field(default="", max_length=100000)
    mode: Literal["new", "reply", "continue"] = "new"
    topic_chosen: bool | None = None
    chat_id: str | None = Field(default=None, max_length=128)
    compose_thread_id: str | None = Field(default=None, max_length=128)
    reply_message_id: str | None = Field(default=None, max_length=128)
    selection_revision: int | None = Field(default=None, ge=0)


class DraftSave(BaseModel):
    model_config = {"extra": "forbid"}
    expected_revision: int = Field(ge=0)
    mutation_id: UUID
    content: DraftContent


class DraftSend(BaseModel):
    model_config = {"extra": "forbid"}
    source_revision: int = Field(ge=1)
    request_id: UUID
    retry_of_request_id: UUID | None = None


class DraftDeleteItem(BaseModel):
    model_config = {"extra": "forbid"}
    draft_id: UUID
    expected_revision: int = Field(ge=0)


class DraftDeleteBatch(BaseModel):
    model_config = {"extra": "forbid"}
    operation_id: UUID
    items: list[DraftDeleteItem] = Field(max_length=10000)


def create_app(
    store: Store | None = None,
    provider_factory=None,
    secret_store: SecretStore | None = None,
    token: str | None = None,
    port: int = 8765,
    frontend_dir: str | Path | None = None,
    sending_enabled: bool = False,
    transport_factory=None,
    sent_factory=None,
    sent_append_scope: tuple[str, str] | None = None,
    automatic_sent_accounts=(),
):
    @asynccontextmanager
    async def lifespan(app):
        app.state.sent_worker.start()
        try:
            yield
        finally:
            await run_sync(app.state.sent_worker.stop)

    automatic_sent_accounts = frozenset(automatic_sent_accounts)
    app = FastAPI(title="Email Messenger", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.store = store or Store(
        Path(os.environ.get("EMAIL_MESSENGER_DATA", ".local-data")) / "mail.sqlite3"
    )
    app.state.secrets = secret_store or SecretStore()
    app.state.token = token or secrets.token_urlsafe(32)
    app.state.provider_factory = provider_factory
    app.state.sending_enabled = sending_enabled
    app.state.send_service = SendService(
        app.state.store,
        app.state.secrets,
        transport_factory,
        auto_accounts=automatic_sent_accounts,
    )
    app.state.drafts = DraftStore(app.state.store, app.state.send_service)
    app.state.sent_service = SentPersistence(
        app.state.send_service.outbox,
        app.state.secrets,
        factory=sent_factory,
        scope=sent_append_scope,
        auto_accounts=automatic_sent_accounts,
    )
    app.state.synced_accounts = set()
    app.state.sync_locks = {}
    app.state.send_locks = {}
    app.state.locks_lock = threading.Lock()
    app.state.sent_worker = SentWorker(app)
    valid_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    valid_origins = {f"http://{host}" for host in valid_hosts}

    @app.middleware("http")
    async def local_security(request: Request, call_next):
        host = request.headers.get("host", "")
        origin = request.headers.get("origin")
        if host not in valid_hosts:
            return JSONResponse({"detail": "Недопустимый локальный адрес."}, status_code=403)
        if origin and origin not in valid_origins:
            return JSONResponse(
                {"detail": "Доступ разрешён только из локального приложения."}, status_code=403
            )
        if request.headers.get("sec-fetch-site") == "cross-site":
            return JSONResponse({"detail": "Межсайтовый доступ запрещён."}, status_code=403)
        if request.url.path.startswith("/api"):
            supplied = request.headers.get("authorization", "")
            expected = "Bearer " + app.state.token
            if not secrets.compare_digest(supplied, expected):
                return JSONResponse(
                    {"detail": "Откройте ссылку приложения из терминала запуска."}, status_code=401
                )
        if TIMING.get() is not None:
            response = await call_next(request)  # retain the outer trusted BFF trace
        else:
            values = {}
            marker = TIMING.set(values)
            try:
                with span("request"):
                    response = await call_next(request)
            finally:
                TIMING.reset(marker)
            response.headers["Server-Timing"] = timing_header(values)
            emit_timing(values)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
        )
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        # FastAPI default validation errors may echo the password input.
        return JSONResponse({"detail": "Некорректные параметры запроса."}, status_code=422)

    def account_or_404(account_id):
        account = app.state.store.account(account_id)
        if not account:
            raise HTTPException(404, "Аккаунт не найден.")
        return account

    def public_account(account):
        result = dict(account)
        result["limit"] = result.pop("sync_limit")
        result["credential_available"] = bool(app.state.secrets.get(account["id"]))
        result["status"] = (
            "error" if account["error"] else "connected" if result["credential_available"] else "locked"
        )
        result["freshness"] = (
            "current" if account["id"] in app.state.synced_accounts and not account["error"] else "stale"
        )
        return result

    def adapter(account, password=None):
        value = password or app.state.secrets.get(account["id"])
        if not value:
            raise HTTPException(409, "Введите пароль приложения для повторного подключения.")
        if app.state.provider_factory:
            return app.state.provider_factory(account["email"], value)
        return ImapAdapter(account["email"], value, profile=get_profile(account["provider"]))

    @app.get("/api/health")
    def health():
        return {"status": "ok"}

    @app.get("/api/session")
    def session():
        return {
            "providers": [{"id": p.id, "title": p.title} for p in PROFILES.values()],
            "secret_storage": app.state.secrets.kind,
            "sending_enabled": app.state.sending_enabled,
            "sent_append_enabled": app.state.sent_service.scope is not None or bool(automatic_sent_accounts),
            "automatic_sent_accounts": sorted(automatic_sent_accounts),
            "coverage_scope": "inbox_and_sent_only",
            "max_sync_limit": 500,
        }

    @app.get("/api/accounts")
    def accounts():
        return {"accounts": [public_account(a) for a in app.state.store.accounts()]}

    @app.post("/api/accounts", status_code=201)
    def connect(body: Connect):
        email = body.email.strip()
        try:
            adapter(
                {"email": email, "provider": body.provider}, body.password.get_secret_value()
            ).check_connection()
            account = app.state.store.add_account(email, body.provider)
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from None
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Этот почтовый аккаунт уже подключён.") from None
        remembered = app.state.secrets.put(account["id"], body.password.get_secret_value(), body.remember)
        app.state.sent_worker.notify(account["id"])
        result = public_account(account)
        result["secret_remembered"] = remembered
        return result

    @app.post("/api/accounts/{account_id}/unlock")
    def unlock(account_id: str, body: Credentials):
        account = account_or_404(account_id)
        try:
            adapter(account, body.password.get_secret_value()).check_connection()
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from None
        remembered = app.state.secrets.put(account_id, body.password.get_secret_value(), body.remember)
        app.state.sent_worker.notify(account["id"])
        result = public_account(account)
        result["secret_remembered"] = remembered
        return result

    @app.get("/api/accounts/{account_id}/folders")
    def folders(account_id: str):
        account = account_or_404(account_id)
        try:
            return {"folders": adapter(account).list_folders()}
        except ProviderError as exc:
            raise HTTPException(502, str(exc)) from None

    @app.post("/api/accounts/{account_id}/sync")
    def sync(account_id: str, body: SyncRequest, response: Response):
        account = account_or_404(account_id)
        with SyncAttempt() as attempt:
            headers = {"X-Sync-Attempt-ID": attempt.id}
            with app.state.locks_lock:
                lock = app.state.sync_locks.setdefault(account_id, threading.Lock())
            if not lock.acquire(blocking=False):
                attempt.fail("request", "sync_busy")
                raise HTTPException(409, "Обновление этого аккаунта уже выполняется.", headers=headers)

            def failed_state():
                app.state.synced_accounts.discard(account_id)
                try:
                    app.state.store.error(account_id)
                except sqlite3.Error:
                    attempt.emit(
                        "sync_state_error", "error", "apply_snapshot", "storage", "cache_error_state_failed"
                    )

            try:
                stage("credentials")
                provider = adapter(account)
                stage("read_cache")
                cached = app.state.store.cached_uids(account_id)
                # One connection per attempt, no hidden automatic retries.
                stage("connect")
                effective_limit = max(body.limit, account["sync_limit"])
                snapshots = provider.fetch(effective_limit, cached=cached)
                stage("apply_snapshot")
                # No writes until all required remote reads have succeeded.
                app.state.store.sync(account_id, snapshots, effective_limit)
                app.state.synced_accounts.add(account_id)
                response.headers.update(headers)
                return public_account(app.state.store.account(account_id))
            except ProviderError as exc:
                kind, reason = classify(exc, attempt.stage)
                if attempt.stage == "apply_snapshot" and reason == "provider_error":
                    kind, reason = "response", "snapshot_rejected"
                attempt.fail(kind, reason)
                headers.update({"X-Sync-Reason": reason, "X-Sync-Error-Type": kind})
                failed_state()
                raise HTTPException(502, str(exc), headers=headers) from None
            except HTTPException:
                attempt.fail("request", "credentials_required")
                raise HTTPException(
                    409, "Введите пароль приложения для повторного подключения.", headers=headers
                ) from None
            except sqlite3.Error as exc:
                attempt.fail(*classify(exc, attempt.stage))
                failed_state()
                raise HTTPException(
                    503, "Не удалось сохранить обновление. Кеш сохранён; повторите попытку.", headers=headers
                ) from None
            except Exception as exc:
                # Never let raw exception messages/remote responses reach the
                # default server traceback logger. The error remains visible.
                attempt.fail(*classify(exc, attempt.stage))
                failed_state()
                raise HTTPException(
                    500, "Не удалось обновить почту. Кеш доступен; повторите попытку.", headers=headers
                ) from None
            finally:
                lock.release()

    def send_result(account_id, row):
        # Reconciliation only inspects already fetched local Sent occurrences.
        app.state.store.projections(account_id)
        row = app.state.send_service.outbox.get(account_id, row["request_id"])
        return {
            "send": app.state.send_service.outbox.public(row),
            "active_thread_id": app.state.store.active_thread(account_id, row["chat_id"]),
        }

    @app.get("/api/accounts/{account_id}/sends/{request_id}")
    def send_state(account_id: str, request_id: UUID):
        account_or_404(account_id)
        row = app.state.send_service.outbox.get(account_id, str(request_id))
        if row is None:
            raise HTTPException(404, "Попытка отправки не зарегистрирована.")
        return send_result(account_id, row)

    @app.post("/api/accounts/{account_id}/sends/{request_id}/sent")
    def sent_persistence(account_id: str, request_id: UUID, body: SentRequest):
        account_or_404(account_id)
        request_id = str(request_id)
        service = app.state.sent_service
        row = app.state.send_service.outbox.get(account_id, request_id)
        if row is None:
            raise HTTPException(404, "Попытка отправки не найдена.")
        if row["status"] != "accepted" or not row["wire"]:
            raise HTTPException(409, "APPEND доступен только для подтверждённого исходящего SMTP.")
        if body.action == "persist" and not service.allowed(account_id, request_id):
            raise HTTPException(
                403, "Запись Sent выключена. Требуется отдельное разрешение на одно сообщение."
            )
        if body.retry_rejected and body.action != "persist":
            raise HTTPException(400, "Повтор сохранения требует явного разрешения записи.")
        with app.state.locks_lock:
            lock = app.state.sync_locks.setdefault(account_id, threading.Lock())
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "Почтовая операция уже выполняется.")
        try:
            service.process(
                account_id, request_id, persist=body.action == "persist", retry_rejected=body.retry_rejected
            )
            return send_result(account_id, row)
        except PersistenceError:
            raise HTTPException(409, "Требуется подтверждённая SMTP-отправка.") from None
        except Exception:
            # SMTP acceptance remains true even if Sent bookkeeping fails.
            return JSONResponse(
                {
                    "detail": "SMTP уже принял письмо; состояние Sent пока недоступно. Повторять отправку не нужно."
                },
                status_code=503,
            )
        finally:
            lock.release()

    def persist_scoped_now(account_id, request_id):
        # Legacy one-message capability: serialize only its IMAP phase with
        # sync/worker. SMTP uses a separate account lock so a slow history task
        # does not block sending the user's next message.
        with app.state.locks_lock:
            lock = app.state.sync_locks.setdefault(account_id, threading.Lock())
        if not lock.acquire(blocking=False):
            return
        try:
            app.state.sent_service.process(account_id, request_id, persist=True)
        finally:
            lock.release()

    @app.post("/api/accounts/{account_id}/send")
    def send_message(account_id: str, body: SendRequest):
        account_or_404(account_id)
        intent = body.model_dump(mode="json", exclude_none=True)
        service = app.state.send_service
        try:
            existing = service.outbox.existing(account_id, intent)
        except SendError as exc:
            raise HTTPException(409, str(exc)) from None
        if existing:
            return send_result(account_id, existing)
        if not app.state.sending_enabled:
            raise HTTPException(
                403,
                "SMTP выключен. Первый реальный тест требует отдельного согласования и запуска с --enable-smtp.",
            )
        with app.state.locks_lock:
            lock = app.state.send_locks.setdefault(account_id, threading.Lock())
        if not lock.acquire(blocking=False):
            raise HTTPException(
                409, "Почтовая операция уже выполняется; проверьте состояние попытки перед повтором."
            )
        try:
            row = service.send(account_id, intent)
            if row["status"] == "accepted":
                app.state.sent_worker.notify()
            if row["status"] == "accepted" and app.state.sent_service.allowed(account_id, row["request_id"]):
                try:
                    persist_scoped_now(account_id, row["request_id"])
                except Exception:
                    # Persistence bookkeeping cannot roll back SMTP acceptance.
                    payload = json.loads(row["payload"])
                    accepted = {
                        key: row[key] for key in ("id", "request_id", "status", "reason_code", "chat_id")
                    }
                    accepted.update(
                        message_id=payload["message_id"],
                        reconciled=False,
                        sent_persistence="uncertain",
                        sent_reason_code="sent_state_unavailable",
                        sent_attempt_count=0,
                    )
                    return JSONResponse({"send": accepted, "active_thread_id": None}, status_code=202)
            result = send_result(account_id, row)
            if result["send"]["status"] == "accepted":
                return JSONResponse(result, status_code=202)
            if result["send"]["status"] == "in_flight":
                return JSONResponse(result, status_code=202)
            message = (
                "Результат SMTP неизвестен. Проверьте Отправленные и состояние попытки, не отправляйте повторно."
                if result["send"]["status"] == "uncertain"
                else "SMTP не принял письмо. Проверьте доступ, адресата и код причины."
            )
            return JSONResponse({"detail": message, **result}, status_code=502)
        except SendError as exc:
            if exc.reason == "contact_attempt_active":
                return JSONResponse({"code": exc.reason}, status_code=409)
            try:
                row = service.outbox.reject(account_id, intent, exc.reason)
                return JSONResponse({"detail": str(exc), **send_result(account_id, row)}, status_code=400)
            except SendError:
                raise HTTPException(409, "Идентификатор попытки уже относится к другому сообщению.") from None
            except Exception:
                return JSONResponse(
                    {"detail": "Не удалось сохранить отказ. Проверьте ID попытки перед повтором."},
                    status_code=503,
                )
        except Exception:
            # A durable reservation may already exist; do not return its wire or
            # retry SMTP when finalizing SQLite failed after provider acceptance.
            return JSONResponse(
                {"detail": "Не удалось подтвердить состояние отправки. Проверьте ID попытки перед повтором."},
                status_code=503,
            )
        finally:
            lock.release()

    @app.exception_handler(DraftError)
    async def draft_error(request: Request, exc: DraftError):
        return JSONResponse(
            {"code": exc.code, "detail": "Не удалось выполнить действие с черновиком."},
            status_code=exc.status,
        )

    @app.get("/api/accounts/{account_id}/drafts")
    def draft_list(account_id: str, offset: int = 0, chat_id: str | None = None):
        account_or_404(account_id)
        if offset < 0 or offset > 1000000:
            raise DraftError("invalid_offset", 422)
        return app.state.drafts.listing(account_id, offset, chat_id)

    @app.get("/api/accounts/{account_id}/draft-deletion-preview")
    def draft_deletion_preview(account_id: str):
        account_or_404(account_id)
        return app.state.drafts.deletion_preview(account_id)

    @app.get("/api/accounts/{account_id}/draft-deletions/{operation_id}")
    def draft_deletion_result(account_id: str, operation_id: UUID):
        account_or_404(account_id)
        with app.state.store.lock:
            row = app.state.store.db.execute(
                "SELECT result FROM draft_delete_operations WHERE account_id=? AND operation_id=?",
                (account_id, str(operation_id)),
            ).fetchone()
        if not row:
            raise DraftError("deletion_not_confirmed", 404)
        return json.loads(row[0])

    @app.post("/api/accounts/{account_id}/draft-deletions")
    def draft_delete_batch(account_id: str, body: DraftDeleteBatch):
        account_or_404(account_id)
        return app.state.drafts.discard_many(
            account_id,
            str(body.operation_id),
            [
                {"draft_id": str(item.draft_id), "expected_revision": item.expected_revision}
                for item in body.items
            ],
        )

    @app.get("/api/accounts/{account_id}/drafts/{draft_id}")
    def draft_detail(account_id: str, draft_id: UUID):
        account_or_404(account_id)
        return app.state.drafts.get(account_id, str(draft_id))

    @app.put("/api/accounts/{account_id}/drafts/{draft_id}")
    def draft_save(account_id: str, draft_id: UUID, body: DraftSave):
        account_or_404(account_id)
        try:
            content = body.content.model_dump()
            if content["topic_chosen"] is None:
                del content["topic_chosen"]
            return app.state.drafts.save(
                account_id, str(draft_id), body.expected_revision, str(body.mutation_id), content
            )
        except sqlite3.Error:
            return JSONResponse({"code": "draft_store_unavailable"}, status_code=503)

    @app.delete("/api/accounts/{account_id}/drafts/{draft_id}")
    def draft_discard(account_id: str, draft_id: UUID, expected_revision: int):
        account_or_404(account_id)
        return app.state.drafts.discard(account_id, str(draft_id), expected_revision)

    @app.post("/api/accounts/{account_id}/drafts/{draft_id}/send")
    def draft_submit(account_id: str, draft_id: UUID, body: DraftSend):
        account_or_404(account_id)
        # Resolve a prior linked operation even if SMTP is currently disabled.
        with app.state.store.lock:
            linked = app.state.store.db.execute(
                "SELECT 1 FROM draft_submissions WHERE account_id=? AND request_id=?",
                (account_id, str(body.request_id)),
            ).fetchone()
        if not linked and not app.state.sending_enabled:
            return JSONResponse({"code": "sending_disabled"}, status_code=403)
        with app.state.locks_lock:
            lock = app.state.send_locks.setdefault(account_id, threading.Lock())
        if not lock.acquire(blocking=False):
            raise DraftError("draft_attempt_active")
        try:
            row = app.state.drafts.send(
                account_id,
                str(draft_id),
                body.source_revision,
                str(body.request_id),
                str(body.retry_of_request_id) if body.retry_of_request_id else None,
            )
            if row["status"] == "accepted":
                app.state.sent_worker.notify()
            return JSONResponse(send_result(account_id, row), status_code=202)
        except SendError as exc:
            return JSONResponse({"code": exc.reason}, status_code=422)
        except DraftError:
            raise
        except Exception:
            # SMTP may already have accepted. Never translate this to confirmed failed.
            return JSONResponse({"code": "send_state_unavailable"}, status_code=503)
        finally:
            lock.release()

    @app.get("/api/accounts/{account_id}/sends/{request_id}/diagnostics")
    def send_diagnostics(account_id: str, request_id: UUID):
        account_or_404(account_id)
        row = app.state.send_service.outbox.get(account_id, str(request_id))
        if not row:
            raise DraftError("send_not_found", 404)
        public = app.state.send_service.outbox.public(row)
        allowed = {
            "request_id",
            "status",
            "reason_code",
            "reconciled",
            "sent_persistence",
            "sent_reason_code",
            "sent_attempt_count",
            "sent_job_state",
            "sent_automatic",
        }
        return {"schema_version": 1, "operation": {k: v for k, v in public.items() if k in allowed}}

    @app.get("/api/accounts/{account_id}/chats")
    def chats(account_id: str, section: Literal["inbox", "dialogs"] = "inbox"):
        account = account_or_404(account_id)
        values, _ = app.state.store.projections(account_id)
        key = "in_inbox" if section == "inbox" else "participated"
        return {"chats": [c for c in values if c[key]], "coverage": account["coverage"]}

    def detail_data(account_id, chat_id):
        account = account_or_404(account_id)
        chats, buckets = app.state.store.projections(account_id)
        chat = find_chat(chats, chat_id)
        if not chat:
            raise HTTPException(404, "Чат не найден в доступной истории.")
        return account, chat, buckets[chat["id"]]

    @app.get("/api/accounts/{account_id}/chats/{chat_id}")
    def detail(account_id: str, chat_id: str, view: Literal["inbox", "all"] = "all"):
        account, chat, all_messages = detail_data(account_id, chat_id)
        threads = {}
        for m in all_messages:
            threads[m["thread_id"]] = {
                "id": m["thread_id"],
                "subject": m["subject"],
                "last_activity": m["date"],
            }
        active = app.state.store.active_thread(account_id, chat_id)
        if active not in threads:
            active = None
        presented = []
        for message in all_messages:
            try:
                destination = message_destination(account, message) if chat["kind"] == "personal" else None
            except SendError:
                destination = None
            presented.append({**message, "reply_destination": destination})
        return {
            "chat": chat,
            "requested_chat_id": chat_id,
            "selection_conflict": len(
                {
                    app.state.store.active_thread(account_id, old)
                    for old in chat.get("legacy_chat_ids", [chat_id])
                    if app.state.store.active_thread(account_id, old)
                }
            )
            > 1,
            "legacy_contexts": [
                {
                    **context,
                    "active_thread_id": app.state.store.active_thread(account_id, context["chat_id"]),
                    "selection_revision": app.state.send_service.outbox.revision(
                        account_id, context["chat_id"]
                    ),
                }
                for context in chat.get("legacy_contexts", [])
            ],
            "messages": [m for m in presented if view == "all" or m["in_inbox"]],
            "threads": sorted(threads.values(), key=lambda t: t["last_activity"], reverse=True),
            "active_thread_id": active,
            "selection_revision": app.state.send_service.outbox.revision(account_id, chat_id),
            "coverage": account["coverage"],
        }

    @app.put("/api/accounts/{account_id}/chats/{chat_id}/active-thread")
    def active_thread(account_id: str, chat_id: str, body: ThreadSelection):
        _, _, messages = detail_data(account_id, chat_id)
        if body.thread_id is not None and body.thread_id not in {m["thread_id"] for m in messages}:
            raise HTTPException(422, "Цепочка не принадлежит этому чату.")
        app.state.store.set_thread(account_id, chat_id, body.thread_id)
        return {
            "active_thread_id": body.thread_id,
            "selection_revision": app.state.send_service.outbox.revision(account_id, chat_id),
        }

    directory = Path(frontend_dir or Path(__file__).resolve().parents[1] / "frontend" / "dist")
    if directory.is_dir():
        app.mount("/", StaticFiles(directory=directory, html=True), name="frontend")
    return app
