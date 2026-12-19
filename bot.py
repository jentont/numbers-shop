"""Бот: главное меню с баннером, язык, обучение, конкурс, звёзды, админка.

Всё, что связано с покупкой, живёт в Mini App. Бот — это вход,
уведомления и админ-команды.

Премиум-эмодзи: и в тексте (<tg-emoji>), и на кнопках
(icon_custom_emoji_id) — из своего набора, который бот создаёт сам
(/emoji). Если Telegram отбил кнопки с иконками (у владельца бота нет
Premium), меню уходит без иконок, а через 10 минут бот пробует снова.
"""
from __future__ import annotations

import asyncio
import html
import logging
import time

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramForbiddenError
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup,
    Message, PreCheckoutQuery, WebAppInfo,
)

import config
import db
import emoji
import i18n
import shop

log = logging.getLogger("numbers.bot")
router = Router(name="main")
BANNER = config.BASE_DIR / "assets" / "banner.jpg"

_icons_off_at = 0.0


def _icons_on() -> bool:
    return time.time() - _icons_off_at > 600


def _e(ch: str) -> str:
    """Премиум-эмодзи для текста. Нет премиума — пусто: обычные эмодзи не выводим."""
    return emoji.tag(ch)


def _btn(text: str, ch: str, **kw) -> InlineKeyboardButton:
    market = ch == "📱" and kw.get("web_app") is not None
    if market and "style" not in kw:
        kw["style"] = "primary"
    icon = (emoji.MARKET_ICON if market else emoji.button_icon(ch)) if _icons_on() else None
    if icon:
        return InlineKeyboardButton(text=text, icon_custom_emoji_id=icon, **kw)
    # Без премиум-иконки — только текст: обычный эмодзи на кнопку не ставим.
    return InlineKeyboardButton(text=text, **kw)


JOIN_OK = {"en": "You're in!", "ru": "Вы участвуете!", "es": "¡Estás dentro!", "ar": "أنت مشارك!",
           "hi": "आप शामिल हैं!", "zh": "已参加！"}
JOIN = {"en": "Join", "ru": "Участвовать", "es": "Participar", "ar": "شارك", "hi": "भाग लें", "zh": "参加"}


def _webapp(path: str = "") -> WebAppInfo | None:
    return WebAppInfo(url=config.WEBAPP_URL + "/" + path.lstrip("/")) if config.webapp_enabled() else None


def _support_url() -> str:
    s = config.SUPPORT.strip()
    if not s:
        return ""
    return s if s.startswith("http") else f"https://t.me/{s.lstrip('@')}"


#: Вид главного меню из админ-панели (settings: menu_media_id/kind, menu_text,
#: menu_button_style). Обновляется перед каждой отправкой меню.
MENU = {"media": "", "kind": "", "text": "", "style": ""}


async def load_menu() -> None:
    for key, name in (("media", "menu_media_id"), ("kind", "menu_media_kind"),
                      ("text", "menu_text"), ("style", "menu_button_style")):
        MENU[key] = await db.get_setting(name)


def menu_kb(lang: str) -> InlineKeyboardMarkup:
    t = lambda k: i18n.t(k, lang)  # noqa: E731
    rows = []
    wa = _webapp()
    import textmode as tm  # текстовая версия: тот же магазин кнопками в чате
    if wa:
        style = None if MENU["style"] == "plain" else MENU["style"] or "primary"
        rows.append([_btn(t("open"), "📱", web_app=wa, style=style)])
    rows.append([_btn(tm.tt("catalog", lang), "🛒", callback_data="tm:cat:all:0"),
                 _btn(tm.tt("profile", lang), "👤", callback_data="tm:p")])
    rows.append([_btn(t("howto"), "📖", callback_data="howto"), _btn(t("gw"), "🎁", callback_data="gw")])
    last = [_btn(t("lang"), "🌐", callback_data="lang")]
    if _support_url():
        last.append(_btn(t("support"), "💬", url=_support_url()))
    rows.append(last)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def menu_text(lang: str, name: str, kop: int, uid: int = 0, username: str = "") -> str:
    import re
    from textmode import tt
    values = {
        "name": html.escape(name or "Solik"), "balance": shop.money(kop),
        "id": str(uid), "username": html.escape("@" + username.lstrip("@") if username else "—"),
        "lang": html.escape(i18n.LANGS.get(lang, lang)),
        "wave": _e("👋"), "wallet": _e("💳"), "profile": _e("👤"), "gift": _e("🎁"),
    }
    if MENU["text"]:
        return re.sub(r"\{([a-z]+)\}", lambda m: values.get(m[1], m[0]), MENU["text"])
    greeting = ("Привет, " + values["name"] + "!") if lang == "ru" else html.escape(
        i18n.t("hi", lang, name=name or "Solik"))
    return (f"{values['wave']} <b>{greeting}</b>\n\n"
            f"<blockquote>{values['wallet']} <b>{tt('balance', lang)}</b>  {values['balance']}\n"
            f"{values['profile']} ID  <code>{uid}</code></blockquote>\n"
            f"{html.escape(i18n.t('menu', lang, m=config.markup_pct()))}")


async def _send(bot: Bot, chat_id: int, text: str, kb_fn, lang: str, photo: bool = True) -> None:
    """Шлёт меню. Отбили иконки или премиум-эмодзи — повторяет без них."""
    global _icons_off_at
    for attempt in range(2):
        kb = kb_fn(lang)
        try:
            kind, media = MENU["kind"], MENU["media"]
            if photo and kind == "none":
                await bot.send_message(chat_id, text, reply_markup=kb)
            elif photo and media and kind in ("photo", "animation", "video"):
                send = {"photo": bot.send_photo, "animation": bot.send_animation, "video": bot.send_video}[kind]
                await send(chat_id, media, caption=text, reply_markup=kb)
            elif photo and BANNER.exists():
                fkey = f"banner_file_id:{BANNER.stat().st_size}:{int(BANNER.stat().st_mtime)}"
                fid = await db.get_setting(fkey)
                msg = await bot.send_photo(chat_id, fid or FSInputFile(BANNER), caption=text, reply_markup=kb)
                if not fid and msg.photo:
                    await db.set_setting(fkey, msg.photo[-1].file_id)
            else:
                await bot.send_message(chat_id, text, reply_markup=kb)
            return
        except TelegramAPIError as exc:
            low = str(exc).lower()
            if attempt == 0 and ("button" in low or "emoji" in low or "entit" in low):
                log.warning("меню с премиум-эмодзи не принято: %s — шлю без них", exc)
                _icons_off_at = time.time()
                text = _plain(text)
                continue
            if attempt == 0 and "file" in low:
                await db.set_setting(f"banner_file_id:{BANNER.stat().st_size}:{int(BANNER.stat().st_mtime)}", "")
                continue
            raise


def _plain(text: str) -> str:
    """Убирает премиум-эмодзи целиком (если Telegram их не принял) — без замены на обычные."""
    import re
    text = re.sub(r'<tg-emoji emoji-id="\d+">.*?</tg-emoji>\s?', "", text)
    return re.sub(r"(?m)^ +", "", text)


# ── Пользователь ──────────────────────────────────────────────────────

@router.message(CommandStart())
async def start(m: Message, command: CommandObject) -> None:
    u = await db.touch_user(m.from_user.id, m.from_user.full_name, m.from_user.username or "")
    lang = u["lang"]
    if not lang:
        lang = i18n.pick(m.from_user.language_code)
        await db.set_lang(m.from_user.id, lang)
    args = command.args or ""
    if (args.startswith("ref") and args[3:].isdigit() and len(args) <= 18
            and await db.set_ref(m.from_user.id, int(args[3:]))):
        inviter = int(args[3:])
        st = await shop.ref_state(inviter)
        await notify(inviter, "ref_new", name=m.from_user.first_name or "—",
                     n=st["invited"], goal=st["goal"])
    import gate
    if (gate.active() and m.from_user.id not in config.ADMIN_IDS
            and not await shop.is_subscribed(m.from_user.id)):
        gate.PENDING[m.from_user.id] = args
        return await gate.send(m.bot, m.chat.id, lang)
    await shop.ref_subscribed(m.from_user.id)
    await load_menu()
    await _send(m.bot, m.chat.id, menu_text(lang, m.from_user.first_name, int(u["kop"]), m.from_user.id, m.from_user.username or ""), menu_kb, lang)
    if args == "gw":
        await _gw_card(m.bot, m.chat.id, m.from_user.id, lang)


async def _lang_of(uid: int) -> str:
    u = await db.get_user(uid)
    return i18n.pick(u["lang"] if u else "en")


@router.callback_query(F.data == "nowebapp")
async def nowebapp(c: CallbackQuery) -> None:
    await c.answer("WEBAPP_URL не настроен", show_alert=True)


@router.callback_query(F.data == "howto")
async def howto(c: CallbackQuery) -> None:
    lang = await _lang_of(c.from_user.id)
    steps = i18n.t("tour", lang).split("\n")
    marks = ["💳", "🔎", "🛒", "🔑"]
    body = "\n\n".join(f"{_e(marks[i % 4])} {html.escape(s)}" for i, s in enumerate(steps))
    kb = InlineKeyboardMarkup(inline_keyboard=[[_btn(i18n.t("open", lang), "📱", web_app=_webapp("?tour=1"))]]
                              if config.webapp_enabled() else [])
    try:
        await c.message.answer(f"<b>{i18n.t('howto', lang)}</b>\n\n{body}", reply_markup=kb)
    except TelegramAPIError:
        await c.message.answer(_plain(f"<b>{i18n.t('howto', lang)}</b>\n\n{body}"))
    await c.answer()


@router.callback_query(F.data == "lang")
async def lang_menu(c: CallbackQuery) -> None:
    items = list(i18n.LANGS.items())
    rows = [[_btn(name, "🌐", callback_data=f"setlang:{code}") for code, name in items[i:i + 3]]
            for i in range(0, len(items), 3)]
    await c.message.answer(f"{_e('🌐')} Language / Язык", reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    await c.answer()


@router.callback_query(F.data.startswith("setlang:"))
async def set_lang(c: CallbackQuery) -> None:
    code = c.data.split(":", 1)[1]
    if code not in i18n.LANGS:
        return await c.answer()
    await db.set_lang(c.from_user.id, code)
    u = await db.get_user(c.from_user.id)
    try:
        await c.message.delete()
    except TelegramAPIError:
        pass
    await load_menu()
    await _send(c.bot, c.from_user.id, menu_text(code, c.from_user.first_name, int(u["kop"]), c.from_user.id, c.from_user.username or ""), menu_kb, code)
    await c.answer(i18n.LANGS[code])


async def _gw_card(bot: Bot, chat_id: int, uid: int, lang: str) -> None:
    st = await shop.giveaway_state(uid)
    rows = []
    if config.CHANNEL_URL:
        rows.append([_btn(config.CHANNEL or "Channel", "📢", url=config.CHANNEL_URL)])
    if not st["joined"]:
        rows.append([_btn(JOIN.get(lang, JOIN["en"]), "🎁", callback_data="gw:join")])
    if config.webapp_enabled():
        rows.append([_btn(i18n.t("open", lang), "📱", web_app=_webapp("?tab=gw"))])
    left = max(0, st["draw_at"] - int(time.time()))
    text = (f"{_e('🎁')} <b>{i18n.t('gw', lang)}</b>\n\n{html.escape(i18n.t('gw_new', lang))}\n\n"
            f"{_e('👥')} {st['count']}   {_e('⏰')} {left // 3600:02d}:{left % 3600 // 60:02d}"
            + (f"\n{_e('✅')}" if st["joined"] else ""))
    try:
        await bot.send_message(chat_id, text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except TelegramAPIError:
        await bot.send_message(chat_id, _plain(text), reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))


@router.callback_query(F.data == "gw")
async def gw(c: CallbackQuery) -> None:
    await _gw_card(c.bot, c.from_user.id, c.from_user.id, await _lang_of(c.from_user.id))
    await c.answer()


@router.callback_query(F.data == "gw:join")
async def gw_join(c: CallbackQuery) -> None:
    try:
        await shop.giveaway_join(c.from_user.id)
    except shop.ShopError as exc:
        msg = "Подпишитесь на канал и нажмите ещё раз" if exc.code == "not_subscribed" else "Конкурс выключен"
        return await c.answer(msg, show_alert=True)
    await c.answer(JOIN_OK.get(await _lang_of(c.from_user.id), JOIN_OK["en"]))
    try:
        await c.message.delete()
    except TelegramAPIError:
        pass
    await _gw_card(c.bot, c.from_user.id, c.from_user.id, await _lang_of(c.from_user.id))


# ── Звёзды ────────────────────────────────────────────────────────────

@router.pre_checkout_query()
async def pre_checkout(q: PreCheckoutQuery) -> None:
    ok = False
    if q.invoice_payload.startswith("inv:") and q.invoice_payload[4:].isdigit():
        row = await db.get_invoice(int(q.invoice_payload[4:]))
        ok = bool(row and row["provider"] == "stars" and row["status"] in ("new", "expired")
                  and int(row["user_id"]) == q.from_user.id and int(row["amount"]) == q.total_amount)
    await q.answer(ok=ok, error_message=None if ok else "Счёт устарел, создайте новый в приложении")


@router.message(F.successful_payment)
async def paid(m: Message) -> None:
    sp = m.successful_payment
    if not sp.invoice_payload.startswith("inv:"):
        return
    if not sp.invoice_payload[4:].isdigit() or len(sp.invoice_payload) > 20:
        return
    inv_id = int(sp.invoice_payload[4:])
    row = await db.get_invoice(inv_id)
    # Сверяем, что заплатил тот, кому выставлен счёт, ровно столько и в звёздах.
    if (row is None or row["provider"] != "stars" or int(row["user_id"]) != m.from_user.id
            or sp.currency != "XTR" or int(row["amount"]) != sp.total_amount):
        log.error("звёзды: несовпадение счёта #%s: %s", inv_id, sp)
        await shop._admin_note(f"{_e('🛡')} Оплата звёздами не совпала со счётом #{inv_id} — проверьте вручную\n"  # noqa: SLF001
                               f"{await shop.who(m.from_user.id)}")
        return
    # Звёзды списаны — счёт зачисляем, даже если он успел «просрочиться».
    await db.run("UPDATE invoices SET status='new', external_id=? WHERE id=? AND provider='stars' "
                 "AND status='expired'", (sp.telegram_payment_charge_id, inv_id))
    import crypto
    await crypto.credit(inv_id)


# ── Уведомления из магазина ───────────────────────────────────────────

async def notify(uid: int, kind: str, **kw) -> None:
    lang = await _lang_of(uid)
    marks = {"done": "✅", "refund": "↩️", "won": "🏆", "topup": "💳", "received": "🎁", "ref_new": "👥", "ref_ok": "✅"}
    if "name" in kw:
        kw["name"] = html.escape(str(kw["name"]))
    text = f"{_e(marks.get(kind, '🔔'))} {i18n.t(kind, lang, **kw)}"
    kb = InlineKeyboardMarkup(inline_keyboard=[[_btn(i18n.t("open", lang), "📱", web_app=_webapp("?tab=orders"))]]) \
        if config.webapp_enabled() else None
    try:
        await shop.bot.send_message(uid, text, reply_markup=kb)
    except TelegramAPIError as exc:
        if isinstance(exc, TelegramForbiddenError):
            await db.run("UPDATE users SET blocked=1 WHERE id=?", (uid,))
            return
        await shop.bot.send_message(uid, _plain(text))


async def broadcast(key: str, **kw) -> int:
    """Рассылка на языке каждого человека. ~20 сообщений в секунду."""
    sent = 0
    for u in await db.all_("SELECT id, lang FROM users WHERE blocked=0"):
        lang = i18n.pick(u["lang"])
        kb = InlineKeyboardMarkup(inline_keyboard=[[_btn(i18n.t("gw", lang), "🎁", callback_data="gw")]])
        try:
            await shop.bot.send_message(u["id"], f"{_e('🎁')} {html.escape(i18n.t(key, lang, **kw))}", reply_markup=kb)
            sent += 1
        except TelegramForbiddenError:
            await db.run("UPDATE users SET blocked=1 WHERE id=?", (u["id"],))
        except TelegramAPIError as exc:
            log.debug("рассылка %s: %s", u["id"], exc)
        await asyncio.sleep(0.05)
    return sent


# ── Админка ───────────────────────────────────────────────────────────

def _is_admin(uid: int) -> bool:
    return uid in config.ADMIN_IDS


ADMIN_HELP = (
    "<b>Команды</b>\n"
    "/admin — статистика\n"
    "/promo RUS 5 — акция −5% на страну (0 — снять)\n"
    "/give 123456 100 — начислить ₽ (минус — списать)\n"
    "/code SALE 50 100 — промокод на 50 ₽, 100 активаций\n"
    "/whois +79991234567 — кому выдан номер (жалобы на спам)\n"
    "/ban 123456 причина — запретить покупки, /unban 123456\n"
    "/draw — провести конкурс дня сейчас\n"
    "/reserve — докупить резерв сейчас\n"
    "/emoji — создать/обновить свой набор премиум-эмодзи\n"
    "/broadcast текст — рассылка всем\n"
    "/lzt — почему нет лотов: токен, баланс, поиск\n"
    "/lzt_check ID — проверить лот перед покупкой (бесплатно), /lzt_buy ID — купить через API\n"
    "/lzt_code ЗАКАЗ — что LZT отдаёт по коду входа (если покупателю «код не идёт»)\n"
    "/backup — копия базы файлом; восстановить: отправить файл с подписью /restore\n"
    "/buy_on — снять паузу покупок\n"
    "/seller_ban НИК — не продавать лоты продавца, /seller_unban НИК — вернуть\n"
    "/emoji_list — какие премиум-эмодзи найдены, /emoji_set 📱 + премиум — заменить"
)


async def admin_old(m: Message) -> None:  # заменено панелью adminpanel.py (/admin)
    if not _is_admin(m.from_user.id):
        return
    day = await db.stats(int(time.time()) - 86400)
    alltime = await db.stats(0)
    bal = await __import__("lzt").balance()
    promos = await db.promos()
    f = shop.money
    await m.answer(
        f"<b>{config.BRAND}</b>{' · ДЕМО (без LZT_TOKEN)' if config.LZT_DEMO else ''}\n\n"
        f"<b>24 часа</b>: продаж {day['orders']} · выручка {f(day['revenue'])} · маржа {f(day['margin'])}\n"
        f"пополнений {f(day['topups'])} · новых людей {day['new_users']} · конкурс {f(day['giveaway_cost'])}\n\n"
        f"<b>Всё время</b>: продаж {alltime['orders']} · выручка {f(alltime['revenue'])} · маржа {f(alltime['margin'])}\n"
        f"людей {alltime['users']} · на балансах {f(alltime['balances'])}\n\n"
        f"Резерв: {alltime['reserve']} шт на {f(alltime['reserve_cost'])}\n"
        f"Баланс LZT: {'—' if bal is None else f'{bal:.2f} ₽'}\n"
        f"Наценка: {config.MARKUP * 100:.0f}% · звёзды ×{config.STARS_MARKUP:g}\n"
        f"Акции: {', '.join(f'{c} −{p}%' for c, p in promos.items()) or 'нет'}\n\n{ADMIN_HELP}"
    )


@router.message(Command("promo"))
async def promo(m: Message, command: CommandObject) -> None:
    if not _is_admin(m.from_user.id):
        return
    parts = (command.args or "").split()
    if len(parts) != 2 or not parts[1].isdigit() or int(parts[1]) > 50:
        return await m.answer("Формат: /promo RUS 5 (скидка 0–50%)")
    await db.set_promo(parts[0].upper(), int(parts[1]))
    await m.answer(f"Готово: {parts[0].upper()} −{parts[1]}%. Цена не опустится ниже закупки + 1 ₽.")


@router.message(Command("give"))
async def give(m: Message, command: CommandObject) -> None:
    if not _is_admin(m.from_user.id):
        return
    parts = (command.args or "").split()
    try:
        uid, rub = int(parts[0]), float(parts[1])
    except (IndexError, ValueError):
        return await m.answer("Формат: /give 123456 100")
    if not await db.get_user(uid):
        return await m.answer("Такого человека нет в базе")
    left = await db.add_kop(uid, int(round(rub * 100)), "admin", f"by {m.from_user.id}")
    await m.answer(f"Баланс {uid}: {shop.money(left)}")


@router.message(Command("code"))
async def code_cmd(m: Message, command: CommandObject) -> None:
    if not _is_admin(m.from_user.id):
        return
    parts = (command.args or "").split()
    try:
        code, rub, uses = parts[0], float(parts[1]), int(parts[2])
    except (IndexError, ValueError):
        return await m.answer("Формат: /code SALE 50 100 (код, ₽, активаций)")
    await db.create_promo(code, int(round(rub * 100)), uses)
    await m.answer(f"Промокод <code>{html.escape(code.upper())}</code>: {rub:g} ₽ × {uses} активаций "
                   f"= до {rub * uses:g} ₽ из вашего кармана.")


@router.message(Command("whois"))
async def whois_cmd(m: Message, command: CommandObject) -> None:
    if not _is_admin(m.from_user.id):
        return
    rows = await db.whois(command.args or "")
    if not rows:
        return await m.answer("Такой номер мы не выдавали (или формат не тот: /whois +79991234567)")
    lines = []
    for r in rows:
        who = f"@{r['username']}" if r["username"] else html.escape(r["name"] or "")
        ban = " · <b>забанен</b>" if r["banned"] else ""
        lines.append(f"#{r['id']} {r['phone']} → {who} <code>{r['user_id']}</code>{ban}\n"
                     f"    {time.strftime('%d.%m.%Y %H:%M', time.localtime(r['created_at']))} · LZT {r['item_id']}")
    await m.answer("\n".join(lines) + "\n\nЗабанить: <code>/ban ID причина</code>")


@router.message(Command("ban"))
async def ban_cmd(m: Message, command: CommandObject) -> None:
    if not _is_admin(m.from_user.id):
        return
    parts = (command.args or "").split(maxsplit=1)
    if not parts or not parts[0].isdigit():
        return await m.answer("Формат: /ban 123456 причина")
    ok = await db.set_ban(int(parts[0]), parts[1] if len(parts) > 1 else "нарушение условий")
    await m.answer("Забанен: покупки, переводы и конкурсы закрыты." if ok else "Нет такого человека")


@router.message(Command("trust", "untrust"))
async def trust_cmd(m: Message, command: CommandObject) -> None:
    if not _is_admin(m.from_user.id) or not (command.args or "").strip().isdigit():
        return
    on = command.command == "trust"
    await db.run("UPDATE users SET trusted=? WHERE id=?", (1 if on else 0, int(command.args.strip())))
    await m.answer("Доверенный: без лимита покупок" if on else "Снят флаг доверенного")


@router.message(Command("unban"))
async def unban_cmd(m: Message, command: CommandObject) -> None:
    if not _is_admin(m.from_user.id):
        return
    if (command.args or "").strip().isdigit():
        await db.set_ban(int(command.args.strip()), "")
        await m.answer("Разбанен")


@router.message(Command("terms", "privacy"))
async def legal_cmd(m: Message, command: CommandObject) -> None:
    kind = "terms" if command.command == "terms" else "privacy"
    lang = "ru" if (await _lang_of(m.from_user.id)) == "ru" else "en"
    if config.webapp_enabled():
        return await m.answer(f"{config.WEBAPP_URL}/{kind}?lang={lang}")
    import re
    body = (config.BASE_DIR / "webapp" / "legal" / f"{kind}.{lang}.html").read_text(encoding="utf-8")
    text = re.sub(r"<h2>(.*?)</h2>", r"<b>\1</b>", body)
    text = re.sub(r"<h3>(.*?)</h3>", r"\n<b>\1</b>", text)
    text = re.sub(r"<li>", "• ", text)
    text = re.sub(r"</?(ul|li|p|span)[^>]*>", "", text)
    text = re.sub(r'<p class="legal-date">', "", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    for i in range(0, len(text), 3800):
        await m.answer(text[i:i + 3800], disable_web_page_preview=True)


@router.message(Command("draw"))
async def draw_now(m: Message) -> None:
    if _is_admin(m.from_user.id):
        await m.answer(str(await shop.draw(force=True)))


@router.message(Command("reserve"))
async def reserve_now(m: Message) -> None:
    if _is_admin(m.from_user.id):
        await shop.keep_reserve()
        await m.answer(f"Резерв: {len(await db.reserve_ready())} шт")


def _lot_id(arg: str) -> int:
    """ID лота из «273051224» или из ссылки lzt.market/273051224/."""
    import re
    m = re.search(r"(\d{5,12})", arg or "")
    return int(m.group(1)) if m else 0


@router.message(Command("lzt_check", "lzt_buy"))
async def lzt_try(m: Message, command: CommandObject) -> None:
    """Проба покупки через API на живом лоте: точный ответ маркета.

    /lzt_check — проверка лота перед покупкой (ничего не покупает),
    /lzt_buy — настоящая покупка с баланса LZT (аккаунт останется у вас на маркете).
    """
    if not _is_admin(m.from_user.id):
        return
    import json as _json
    import lzt
    item_id = _lot_id(command.args or "")
    if not item_id:
        return await m.answer(f"Формат: /{command.command} 273051224 (или ссылка на лот)")
    real = command.command == "lzt_buy"
    path = f"/{item_id}/fast-buy" if real else f"/{item_id}/check-account"
    body = None
    if real:
        lot = await lzt.item(item_id)
        if lot is None:
            return await m.answer("Лот не найден на маркете")
        body = {"price": lot["cost"]}
    try:
        data = await lzt._call("POST", path, json=body)  # noqa: SLF001
        text = _json.dumps(data, ensure_ascii=False)[:2500]
        await m.answer(f"<b>{'Покупка' if real else 'Проверка'} лота {item_id}: OK</b>\n<code>{html.escape(text)}</code>")
    except Exception as exc:  # noqa: BLE001
        await m.answer(f"<b>{'Покупка' if real else 'Проверка'} лота {item_id}: ошибка</b>\n"
                       f"<code>{html.escape(str(exc))[:1500]}</code>")


async def send_backup(chat_ids, title: str = "Копия базы") -> int:
    """Отправляет файл базы указанным людям. Возвращает, скольким дошло."""
    import tempfile
    from pathlib import Path
    from aiogram.types import FSInputFile
    bot = shop.bot
    if bot is None:
        return 0
    stamp = time.strftime("%Y%m%d_%H%M")
    path = Path(tempfile.gettempdir()) / f"numbers_{stamp}.db"
    await db.backup_file(path)
    st = await db.stats_brief()
    caption = (f"{emoji.tag('📦')} <b>{html.escape(title)}</b>\n"
               f"Людей: {st['users']} · заказов: {st['orders']} · на балансах: {shop.money(int(st['kop']))}\n"
               "Восстановить: отправьте этот файл боту с подписью /restore")
    sent = 0
    try:
        for cid in chat_ids:
            try:
                await bot.send_document(cid, FSInputFile(path, filename=path.name), caption=caption)
                sent += 1
            except TelegramAPIError as exc:
                log.warning("копия базы для %s: %s", cid, exc)
    finally:
        path.unlink(missing_ok=True)
    return sent


@router.message(Command("backup"))
async def backup_cmd(m: Message) -> None:
    if _is_admin(m.from_user.id):
        await send_backup([m.chat.id])


@router.message(F.document, F.caption.startswith("/restore"))
async def restore_cmd(m: Message) -> None:
    """Файл копии с подписью /restore — заменяет базу. Перед этим текущая база уходит админу."""
    if not _is_admin(m.from_user.id):
        return
    import tempfile
    from pathlib import Path
    doc = m.document
    if (doc.file_size or 0) > 20 * 1024 * 1024:
        return await m.answer("Файл больше 20 МБ — Telegram не даст боту его скачать.")
    path = Path(tempfile.gettempdir()) / f"restore_{doc.file_unique_id}.db"
    try:
        await m.bot.download(doc, destination=path)
        if (doc.file_name or "").lower().endswith(".csv"):
            # Выгрузка людей из админки: досыпаем балансы, никому не уменьшаем.
            try:
                import datetime as _dt
                import re as _re
                exp = 0
                mt = _re.search(r"(\d{8})_(\d{4})", doc.file_name or "")
                if mt:
                    exp = int(_dt.datetime.strptime(mt.group(1) + mt.group(2), "%Y%m%d%H%M")
                              .replace(tzinfo=shop.MSK).timestamp()) + 60
                res = await db.restore_balances_csv(path.read_bytes(), exp)
            except ValueError as exc:
                return await m.answer(f"Не восстанавливаю: {html.escape(str(exc))}")
            return await m.answer(f"{emoji.tag('✅')} <b>Балансы восстановлены из CSV</b>\n"
                                  f"Начислено {res['users']} людям, всего {shop.money(res['kop'])}.\n"
                                  f"Не тронуто (база у них цела): {res['skipped']}. "
                                  "Повторная отправка ничего не удвоит.")
        try:
            info = db.check_backup(path)
        except ValueError as exc:
            return await m.answer(f"Не восстанавливаю: {html.escape(str(exc))}")
        await send_backup([m.chat.id], "Копия ДО восстановления (на всякий случай)")
        info = await db.restore_from(path)
        await m.answer(f"{emoji.tag('✅')} <b>База восстановлена</b>\n"
                       f"Людей: {info['users']} · заказов: {info['orders']} · "
                       f"на балансах: {shop.money(int(info['kop']))}")
    finally:
        path.unlink(missing_ok=True)


@router.message(Command("lzt_code"))
async def lzt_code_cmd(m: Message, command: CommandObject) -> None:
    """/lzt_code 12 (номер заказа) или ID лота — сырой ответ LZT по коду входа."""
    if not _is_admin(m.from_user.id):
        return
    import json as _json
    import lzt
    arg = (command.args or "").strip().lstrip("#")
    if not arg.isdigit():
        return await m.answer("Формат: /lzt_code 12 (номер заказа) или /lzt_code 273051224 (ID лота)")
    n = int(arg)
    head = ""
    item_id = n
    if n < 10_000_000:
        o = await db.get_order(n)
        if o is None:
            return await m.answer(f"Заказ #{n} не найден")
        item_id = o["item_id"]
        head = (f"Заказ #{n} · статус {html.escape(str(o['status']))} · "
                f"страна {html.escape(str(o['country']))} · LZT {item_id}\n")
    try:
        data = await lzt._call("GET", f"/{item_id}/telegram-login-code")  # noqa: SLF001
    except Exception as exc:  # noqa: BLE001
        return await m.answer(f"{head}<b>Ошибка LZT</b>\n<code>{html.escape(str(exc))[:1500]}</code>")
    best = lzt.parse_login_code(data)
    got = (f"Найден код: <code>{best['code']}</code>"
           + (f" от {time.strftime('%d.%m %H:%M', time.localtime(best['date']))}" if best["date"] else "")
           if best else "Код в ответе не найден — на аккаунт ещё не приходил код. "
                        "Пусть покупатель введёт номер в Telegram, дождётся «код отправлен» и нажмёт «Получить код» снова.")
    raw = _json.dumps(data, ensure_ascii=False)[:2500]
    await m.answer(f"{head}{got}\n\n<b>Ответ LZT:</b>\n<code>{html.escape(raw)}</code>")


@router.message(Command("seller_ban", "seller_unban"))
async def seller_cmd(m: Message, command: CommandObject) -> None:
    if not _is_admin(m.from_user.id):
        return
    key = (command.args or "").strip().lstrip("@")
    if not key:
        return await m.answer(f"Формат: /{command.command} AccPoint (ник или ID продавца на LZT)\n"
                              f"Сейчас в чёрном списке: {html.escape(config.SELLER_BLACKLIST) or '—'}")
    value = await shop.seller_ban(key, on=command.command == "seller_ban")
    await m.answer(f"Чёрный список продавцов: {html.escape(value) or '—'}")


@router.message(Command("buy_on"))
async def buy_on(m: Message) -> None:
    if _is_admin(m.from_user.id):
        shop.LZT_STATE.update(buy_paused=False, buy_fails=0)
        await m.answer("Покупки снова включены.")


@router.message(Command("lzt"))
async def lzt_diag(m: Message) -> None:
    """Почему нет лотов: токен, баланс, поиск, формат стран."""
    if not _is_admin(m.from_user.id):
        return
    import lzt
    from collections import Counter
    from countries import to_iso3
    tok = config.LZT_TOKEN
    lines = ["<b>Диагностика LZT</b>",
             f"Режим: {'ДЕМО (лоты выдуманы)' if config.LZT_DEMO else 'боевой'}",
             f"Токен: {'нет' if not tok else html.escape(tok[:4] + '…' + tok[-4:]) + f' ({len(tok)} символов)'}"
             + (" — <b>есть пробелы/переносы!</b>" if tok != tok.strip() or " " in tok else "")]
    st = shop.LZT_STATE
    if st.get("buy_paused"):
        lines.append(f"<b>Покупки на паузе</b>: <code>{html.escape(st['buy_error'])}</code> — включить: /buy_on")
    if st["error"]:
        lines.append(f"Последняя ошибка: <code>{html.escape(st['error'])}</code>")
    if config.LZT_DEMO:
        return await m.answer("\n".join(lines + ["", "Задайте LZT_TOKEN, чтобы включить боевой режим."]))
    bal = await lzt.balance()
    lines.append(f"Баланс: {'не получен' if bal is None else f'{bal:.2f} ₽'}")
    funds = await shop.check_lzt_funds()
    if funds:
        lines.append(f"На балансах покупателей: {funds['owed']:.2f} ₽"
                     + (f" — <b>не хватает {funds['short']:.0f} ₽</b>" if funds["short"] > 0 else " — хватает"))
    for title, params in (("Все страны", [("order_by", "price_to_up"), ("currency", "rub")]),
                          ("Россия (RUS)", [("order_by", "price_to_up"), ("currency", "rub"), ("country[]", "RUS")]),
                          ("Россия (RU)", [("order_by", "price_to_up"), ("currency", "rub"), ("country[]", "RU")])):
        try:
            data = await lzt.raw_search(params)
        except Exception as exc:  # noqa: BLE001
            lines.append(f"{title}: <b>ошибка</b> <code>{html.escape(str(exc))[:250]}</code>")
            continue
        items = data.get("items") or []
        raw = Counter(str(i.get("telegram_country")) for i in items)
        unknown = [c for c in raw if not to_iso3(c)]
        lines.append(f"{title}: лотов {len(items)} из {data.get('totalItems', '?')}; страны в ответе: "
                     + html.escape(", ".join(f"{k}×{v}" for k, v in raw.most_common(8)) or "—")
                     + (f"; <b>не распознаны</b>: {html.escape(', '.join(unknown[:8]))}" if unknown else ""))
    cheapest = min((x for _, (_, lots) in shop.SNAP.items() for x in lots), key=lambda x: x["cost"], default=None)
    if cheapest:
        try:
            await lzt._call("POST", f"/{cheapest['id']}/check-account")  # noqa: SLF001
            lines.append(f"Проверка перед покупкой (лот {cheapest['id']}): OK — покупка через API разрешена")
        except Exception as exc:  # noqa: BLE001
            lines.append(f"Проверка перед покупкой (лот {cheapest['id']}): <b>ошибка</b> "
                         f"<code>{html.escape(str(exc))[:250]}</code>")
    from collections import defaultdict
    sellers: dict = defaultdict(lambda: [0, 0, 0])
    for _, (_, lots) in shop.SNAP.items():
        for x in lots:
            if x.get("seller"):
                s = sellers[x["seller"]]
                s[0] += 1
                s[1], s[2] = x.get("seller_sold", 0), x.get("seller_restore", 0)
    top = sorted(sellers.items(), key=lambda kv: -kv[1][0])[:8]
    if top:
        lines.append("Продавцы в витрине (лотов · продаж · % восстановл.): " + "; ".join(
            f"{html.escape(k)} {v[0]}·{v[1]}·{v[2]}%" for k, v in top))
    lines.append(f"Фильтр продавцов: от {config.SELLER_MIN_SOLD} продаж, восстановлений ≤ {config.SELLER_MAX_RESTORE}%, "
                 f"чёрный список: {html.escape(config.SELLER_BLACKLIST) or '—'}")
    found = await lzt.probe_country_format()
    lines.append(f"Значения фильтра страны из /telegram/params: "
                 + (html.escape(", ".join(f"{k}={v}" for k, v in list(lzt.COUNTRY_VALUES.items())[:8])) or "не найдены"))
    by_price = {"<30": 0, "30–80": 0, "80–200": 0, "200+": 0}
    rus = 0
    for c3, (_, lots) in shop.SNAP.items():
        for x in lots:
            k = "<30" if x["cost"] < 30 else "30–80" if x["cost"] < 80 else "80–200" if x["cost"] < 200 else "200+"
            by_price[k] += 1
            rus += c3 == "RUS"
    lines.append("Витрина по цене: " + ", ".join(f"{k} ₽: {v}" for k, v in by_price.items()) + f"; Россия: {rus}")
    lines.append("Фильтр страны (Россия): " + ", ".join(f"{k}={'ошибка' if v < 0 else v}" for k, v in found.items())
                 + f" → {lzt.COUNTRY_FMT['fmt']}")
    total = sum(len(v[1]) for v in shop.SNAP.values())
    lines.append(f"\nВ витрине: <b>{total}</b> аккаунтов, стран {sum(1 for _, (_, x) in shop.SNAP.items() if x)} "
                 f"(обход: {config.CRAWL_CHEAP_PAGES}+{config.CRAWL_NEW_PAGES} стр. раз в {config.CRAWL_EVERY} с)")
    await m.answer("\n".join(lines))


@router.message(Command("emoji_set"))
async def emoji_set(m: Message) -> None:
    """/emoji_set 📱 <премиум-эмодзи> — какой премиум ставить вместо символа. Без премиума — сброс."""
    if not _is_admin(m.from_user.id):
        return
    parts = (m.text or "").split(maxsplit=2)
    if len(parts) < 2:
        return await m.answer("Формат: /emoji_set 📱 и сразу премиум-эмодзи, которым его заменить")
    ch = parts[1][:4]
    cid = next((e.custom_emoji_id for e in (m.entities or []) if e.type == "custom_emoji"), "")
    await emoji.set_manual(ch, cid or "")
    await m.answer(f"Готово: {_e(ch) or 'сброшено'}" if cid else "Замена сброшена")


@router.message(Command("emoji_list"))
async def emoji_list(m: Message) -> None:
    if not _is_admin(m.from_user.id):
        return
    have = [f"{_e(ch)} {emoji.SOURCES.get(ch, '')}" for ch in emoji.USED if emoji.get(ch)]
    miss = [ch for ch in emoji.USED if not emoji.get(ch)]
    text = (f"<b>Премиум-эмодзи</b>: пак {html.escape(emoji.PACK)} + свой набор\n\n" + "  ".join(have)
            + (f"\n\n<b>Нет премиума</b> (на этих местах пусто): {' '.join(miss)}\n"
               "Назначить: <code>/emoji_set 📱</code> + премиум-эмодзи" if miss else ""))
    try:
        await m.answer(text)
    except TelegramAPIError:
        await m.answer(_plain(text))


@router.message(Command("emoji"))
async def emoji_cmd(m: Message) -> None:
    if _is_admin(m.from_user.id):
        ok, text = await emoji.create(m.bot, m.from_user.id, recreate="re" in (m.text or ""))
        await m.answer(text)


@router.message(Command("broadcast"))
async def bc(m: Message, command: CommandObject) -> None:
    if not _is_admin(m.from_user.id) or not command.args:
        return
    n = 0
    for u in await db.all_("SELECT id FROM users WHERE blocked=0"):
        try:
            await m.bot.send_message(u["id"], command.args)
            n += 1
        except TelegramForbiddenError:
            await db.run("UPDATE users SET blocked=1 WHERE id=?", (u["id"],))
        except TelegramAPIError:
            pass
        await asyncio.sleep(0.05)
    await m.answer(f"Отправлено: {n}")
