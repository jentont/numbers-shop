"""Точка входа: база, бот, Mini App и фоновые задачи в одном процессе.

    python main.py

Без BOT_TOKEN запускается только витрина (для проверки: DEV_AUTH=1,
http://localhost:8090/?dev=1).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os

from aiohttp import web

from bootstrap_users import restore_if_empty
import config
import crypto
import db
import lzt
import shop
import web as webmod

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                    datefmt="%H:%M:%S")
log = logging.getLogger("numbers")


async def worker() -> None:
    """Оплаты, резерв и конкурс. Воркер не имеет права умирать."""
    last_reserve = 0.0
    while True:
        try:
            await crypto.poll()
            loop = asyncio.get_running_loop()
            if loop.time() - last_reserve > 300:
                last_reserve = loop.time()
                await shop.check_lzt_funds()
                await shop.auto_resume()
                await shop.keep_reserve()
                if shop.bot is not None:
                    import botprofile
                    await botprofile.refresh(shop.bot)
            now = dt.datetime.now(shop.MSK)
            if shop.bot is not None and config.BACKUP_HOUR >= 0 and now.hour == config.BACKUP_HOUR:
                if await db.get_setting("backup_day") != shop.today():
                    await db.set_setting("backup_day", shop.today())
                    import bot as botmod
                    await botmod.send_backup(config.ADMIN_IDS, "Ежедневная копия базы")
            if config.GIVEAWAY_ON and now.hour == config.GIVEAWAY_HOUR:
                row = await db.one("SELECT status FROM giveaways WHERE day=?", (shop.today(),))
                if row is None or row["status"] == "open":
                    res = await shop.draw()
                    if res.get("status") == "done" and config.GIVEAWAY_BROADCAST and shop.bot:
                        import bot as botmod
                        u = await db.get_user(res["winner"])
                        await botmod.broadcast("gw_res", name=shop._mask(u["name"] if u else ""))  # noqa: SLF001
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("воркер: %s", exc)
        await asyncio.sleep(config.POLL_INTERVAL)


async def run_bot():
    from aiogram import Bot, Dispatcher
    from aiogram.client.default import DefaultBotProperties
    from aiogram.types import MenuButtonWebApp, WebAppInfo

    import bot as botmod
    import emoji

    bot = Bot(config.BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML", link_preview_is_disabled=True))
    me = await bot.get_me()
    config.BOT_USERNAME = me.username
    shop.bot = bot
    await emoji.load(bot)
    if config.webapp_enabled():
        try:
            await bot.set_chat_menu_button(menu_button=MenuButtonWebApp(text="Market", web_app=WebAppInfo(url=config.WEBAPP_URL)))
        except Exception as exc:  # noqa: BLE001
            log.warning("кнопка меню: %s", exc)
    import botprofile
    # Название, описание, короткое описание и команды на 6 языках — в фоне, не тормозя запуск.
    asyncio.create_task(botprofile.apply(bot))
    dp = Dispatcher()
    import adminpanel
    import textmode
    import gate
    gate.setup(dp)                         # обязательная подписка на канал
    dp.include_router(adminpanel.router)  # /admin и ap:*
    dp.include_router(botmod.router)
    dp.include_router(textmode.router)  # после команд: ловит свободный текст
    log.info("бот @%s запущен", me.username)
    return bot, dp


async def main() -> None:
    await db.init()
    try:
        restore_if_empty(config.DB_PATH, os.getenv("DB_BOOTSTRAP_KEY", "").strip())
    except Exception:
        await db.close()
        raise
    runner = web.AppRunner(webmod.app())
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", config.PORT).start()
    log.info("витрина: http://localhost:%s%s", config.PORT, " (DEV: ?dev=1)" if config.DEV_AUTH else "")
    if config.LZT_DEMO:
        log.warning("LZT в демо-режиме: лоты выдуманы, покупки без денег")
    tasks = [asyncio.create_task(shop.snapshot_worker()), asyncio.create_task(worker())]
    try:
        if config.BOT_TOKEN:
            bot, dp = await run_bot()
            await dp.start_polling(bot, handle_signals=False)
        else:
            log.warning("BOT_TOKEN не задан — работает только витрина")
            await asyncio.Event().wait()
    finally:
        for t in tasks:
            t.cancel()
        await lzt.close()
        await crypto.close()
        await runner.cleanup()
        await db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
