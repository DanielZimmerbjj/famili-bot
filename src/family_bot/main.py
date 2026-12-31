from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import MenuButtonWebApp, Update, WebAppInfo
from fastapi import FastAPI, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from family_bot.config import Settings, get_settings
from family_bot.database import Database
from family_bot.mini import MAX_AUDIO, MAX_PHOTO
from family_bot.mini import router as mini_router
from family_bot.models import Household, Member, ProcessedUpdate
from family_bot.services import relay
from family_bot.services.cycles import get_current_cycle, seed_all_households
from family_bot.services.dialogue_check import start_dialogue_check
from family_bot.services.expense_ai import ExpenseInterpreter
from family_bot.services.plan import AnnualPlan, import_plan
from family_bot.services.rates import RateService
from family_bot.services.receipt_ai import ReceiptExtractor
from family_bot.services.receipts import ReceiptService, ReceiptWorker
from family_bot.services.scheduler import ReportScheduler
from family_bot.telegram.handlers import TelegramDependencies, build_router

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class Runtime:
    settings: Settings
    database: Database
    bot: Bot
    dispatcher: Dispatcher
    worker: ReceiptWorker
    scheduler: ReportScheduler
    worker_task: asyncio.Task[None]
    scheduler_task: asyncio.Task[None]
    polling_task: asyncio.Task[None] | None


def create_app() -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logging.basicConfig(
            level=getattr(logging, settings.log_level.upper(), logging.INFO),
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
        )
        if settings.staged_boot:
            logger.info("Staged boot: serving static assets and health checks only")
            yield
            return
        if not settings.bot_token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is required")
        if not settings.openai_key:
            raise RuntimeError("OPENAI_API_KEY is required")
        if settings.telegram_delivery_mode == "webhook" and not (
            settings.telegram_webhook_url and settings.webhook_secret
        ):
            raise RuntimeError(
                "Webhook mode requires TELEGRAM_WEBHOOK_URL and TELEGRAM_WEBHOOK_SECRET"
            )
        database = Database(settings)
        bot = Bot(
            token=settings.bot_token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        dispatcher = Dispatcher()
        rate_service = RateService()
        receipt_service = ReceiptService(settings)
        expense_interpreter = ExpenseInterpreter(
            api_key=settings.openai_key,
            intent_model=settings.openai_intent_model,
            reasoning_effort=settings.openai_intent_effort,
            fallback_model=settings.openai_fallback_model,
            transcription_model=settings.openai_transcription_model,
            default_currency=settings.default_spending_currency,
            timeout=settings.openai_timeout_seconds,
        )
        extractor = ReceiptExtractor(
            api_key=settings.openai_key,
            model=settings.openai_receipt_model,
            fallback_model=settings.openai_fallback_model,
            timeout=settings.openai_timeout_seconds,
        )
        worker = ReceiptWorker(
            settings,
            database.session_factory,
            bot,
            extractor,
            rate_service,
        )
        scheduler = ReportScheduler(
            settings,
            database.session_factory,
            bot,
            rate_service,
        )
        app.state.deps = TelegramDependencies(
            settings=settings,
            session_factory=database.session_factory,
            rate_service=rate_service,
            receipt_service=receipt_service,
            expense_interpreter=expense_interpreter,
        )
        dispatcher.include_router(build_router(app.state.deps))
        if settings.auto_seed:
            async with database.session_factory() as session, session.begin():
                await seed_all_households(session, settings)
        if settings.family_plan_file:
            async with database.session_factory() as session, session.begin():
                if not settings.telegram_allowed_chat_id or not settings.telegram_owner_user_id:
                    raise RuntimeError("Configure a single household and owner before plan import")
                household = await session.scalar(
                    select(Household)
                    .join(Member)
                    .where(
                        Household.active.is_(True),
                        Household.telegram_chat_id == settings.telegram_allowed_chat_id,
                        Member.telegram_user_id == settings.telegram_owner_user_id,
                        Member.active.is_(True),
                        Member.role == "owner",
                    )
                    .with_for_update()
                )
                if not household:
                    raise RuntimeError("Plan import requires a household owner")
                if not household.spending_plan:
                    plan = AnnualPlan.model_validate_json(settings.family_plan_file.read_bytes())
                    cycle = await get_current_cycle(
                        session,
                        household,
                        datetime.now(settings.timezone).date(),
                        settings.financial_cycle_start_day,
                    )
                    if cycle.status == "open":
                        await import_plan(
                            session, household, cycle, plan, settings.telegram_owner_user_id
                        )
        if settings.webapp_url:
            try:
                await asyncio.wait_for(
                    bot.set_chat_menu_button(
                        menu_button=MenuButtonWebApp(
                            text="Бюджет", web_app=WebAppInfo(url=settings.webapp_url)
                        )
                    ),
                    timeout=8,
                )
            except Exception as exc:
                logger.warning("Telegram menu unavailable (%s)", type(exc).__name__)
        polling_task: asyncio.Task[None] | None = None
        if settings.telegram_delivery_mode == "webhook":
            await bot.set_webhook(
                settings.telegram_webhook_url,
                secret_token=settings.webhook_secret,
                allowed_updates=dispatcher.resolve_used_update_types(),
            )
            await dispatcher.emit_startup(bot=bot)
        else:
            await bot.delete_webhook(drop_pending_updates=False)
            polling_task = asyncio.create_task(
                dispatcher.start_polling(
                    bot,
                    allowed_updates=dispatcher.resolve_used_update_types(),
                    handle_signals=False,
                    close_bot_session=False,
                ),
                name="telegram-polling",
            )
            logger.info("Telegram long polling started")
        worker_task = asyncio.create_task(worker.run(), name="receipt-worker")
        scheduler_task = asyncio.create_task(scheduler.run(), name="report-scheduler")
        app.state.runtime = Runtime(
            settings=settings,
            database=database,
            bot=bot,
            dispatcher=dispatcher,
            worker=worker,
            scheduler=scheduler,
            worker_task=worker_task,
            scheduler_task=scheduler_task,
            polling_task=polling_task,
        )
        check = start_dialogue_check(settings, expense_interpreter)
        try:
            yield
        finally:
            if check is not None:
                check.cancel()
                with suppress(asyncio.CancelledError):
                    await check
            if polling_task is not None:
                with suppress(RuntimeError):
                    await dispatcher.stop_polling()
                with suppress(asyncio.CancelledError):
                    await polling_task
            else:
                await dispatcher.emit_shutdown(bot=bot)
            await worker.stop()
            await scheduler.stop()
            for task in (worker_task, scheduler_task):
                with suppress(asyncio.CancelledError):
                    await task
            await bot.session.close()
            await database.dispose()

    app = FastAPI(title=settings.app_name, lifespan=lifespan)
    if relay.enabled():
        app.include_router(relay.router)
    if not settings.staged_boot:
        app.include_router(mini_router)
    app.mount("/app", StaticFiles(directory=Path(__file__).with_name("web"), html=True), name="app")

    @app.middleware("http")
    async def private_responses(request: Request, call_next):
        if request.url.path.startswith("/api/mini/"):
            length = request.headers.get("content-length", "")
            maximum = {
                "/api/mini/voice": MAX_AUDIO + 32768,
                "/api/mini/receipt": MAX_PHOTO + 32768,
            }.get(request.url.path, 65536)
            if request.method == "POST" and (not length.isdigit() or int(length) > maximum):
                from fastapi.responses import JSONResponse

                return JSONResponse({"detail": "Проверьте размер запроса."}, status_code=413)
        response = await call_next(request)
        if request.url.path.startswith(("/api/mini/", "/app/")):
            response.headers["Cache-Control"] = "no-store"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.get("/health/live")
    async def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    async def ready(request: Request) -> dict:
        revision = {"revision": settings.revision} if settings.revision else {}
        if relay.enabled():
            revision["hermes"] = relay.get_status()
        if settings.staged_boot:
            return {"status": "staged", **revision}
        runtime: Runtime = request.app.state.runtime
        if runtime.polling_task is not None and runtime.polling_task.done():
            raise HTTPException(status_code=503, detail="Telegram polling stopped")
        if runtime.worker_task.done():
            raise HTTPException(status_code=503, detail="Receipt worker stopped")
        if runtime.scheduler_task.done():
            raise HTTPException(status_code=503, detail="Report scheduler stopped")
        async with runtime.database.session_factory() as session:
            await session.execute(text("SELECT 1"))
        return {"status": "ready", **revision}

    if settings.staged_boot:
        return app

    @app.post("/telegram/webhook")
    async def telegram_webhook(request: Request) -> dict[str, bool]:
        if settings.telegram_delivery_mode != "webhook":
            raise HTTPException(status_code=404)
        supplied = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not settings.webhook_secret or not hmac.compare_digest(
            supplied.encode(), settings.webhook_secret.encode()
        ):
            raise HTTPException(status_code=403, detail="Invalid webhook secret")
        runtime: Runtime = request.app.state.runtime
        payload = await request.json()
        update = Update.model_validate(payload, context={"bot": runtime.bot})
        async with runtime.database.session_factory() as session:
            duplicate = await session.scalar(
                select(ProcessedUpdate.telegram_update_id).where(
                    ProcessedUpdate.telegram_update_id == update.update_id
                )
            )
            if duplicate is not None:
                return {"ok": True}
            await runtime.dispatcher.feed_update(runtime.bot, update)
            session.add(ProcessedUpdate(telegram_update_id=update.update_id))
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
        return {"ok": True}

    return app


app = create_app()
