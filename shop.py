"""Ядро магазина: цены, витрина, покупка, резерв, «завоз» и конкурс.

Правило бизнеса: мы всегда в плюсе.
* Цена = закупка LZT + 10 %, но не меньше закупки + MIN_MARGIN_RUB.
* Акция режет только нашу наценку, цена не опускается ниже закупки + 1 ₽.
* Покупка на LZT идёт с потолком цены = закупка, по которой мы назвали
  цену покупателю. Подорожал лот — LZT откажет, деньги вернутся.
* Конкурс тратит деньги, только если маржа за сутки покрывает приз.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import json
import logging
import math
import random
import time
from typing import Any

import config
import db
import emoji
import lzt
from countries import COUNTRIES, flag, name_ru

log = logging.getLogger("numbers.shop")

MSK = dt.timezone(dt.timedelta(hours=3))
bot = None                       # ставит main.py: нужен для уведомлений

#: Снимок витрины: страна → (время, лоты). Обновляет воркер по кругу,
#: чтобы главный экран открывался мгновенно и не жёг лимит LZT.
SNAP: dict[str, tuple[float, list[dict]]] = {}
#: Лента «завоза»: новые лоты, которых не было в прошлом снимке.
ARRIVALS: list[dict] = []
_seen: dict[str, set[int]] = {}
#: Последний успех и последняя ошибка LZT — для витрины, /lzt и админки.
LZT_STATE: dict = {"ok_at": 0.0, "error": "", "error_at": 0.0, "crawled": 0,
                   "buy_fails": 0, "buy_paused": False, "buy_error": ""}
#: После стольких отказов LZT подряд (разные лоты) покупки ставятся на паузу:
#: иначе каждый покупатель получает только «не удалось, деньги вернулись».
BUY_FAILS_PAUSE = 3
_code_at: dict[int, float] = {}
#: Покупки одного человека идут строго по очереди: иначе 50 параллельных
#: запросов проскочат проверки (лимит, бан) одновременно.
_locks: dict[int, asyncio.Lock] = {}
_promo_tries: dict[int, list[float]] = {}
_ref_checked: dict[int, float] = {}


def _lock(uid: int) -> asyncio.Lock:
    if uid not in _locks:
        if len(_locks) > 50_000:
            _locks.clear()
        _locks[uid] = asyncio.Lock()
    return _locks[uid]


def allowed_lot(lot: dict | None) -> bool:
    """Продаём только то, что сами показали: Telegram, наши страны, без
    спамблока и только разрешённого происхождения (никаких stealer/phishing)."""
    if not lot or lot["country"] in HIDDEN_COUNTRIES or lot["country"] not in COUNTRIES:
        return False
    if lot["cost"] <= 0 or lot["cost"] > config.LZT_MAX_PRICE:
        return False
    if config.LZT_NO_SPAM and lot.get("spam"):
        return False
    origin = lot.get("origin") or ""
    if origin and origin not in config.LZT_ORIGINS:
        return False
    return lzt.seller_ok(lot)


# ── Цены ──────────────────────────────────────────────────────────────

def price_kop(cost_rub: float, promo: int = 0) -> int:
    """Наша цена в копейках, округлённая вверх до рубля."""
    base = max(cost_rub * (1 + config.MARKUP), cost_rub + config.MIN_MARGIN_RUB)
    if promo > 0:
        base = max(base * (1 - promo / 100), cost_rub + 1)
    return int(math.ceil(base)) * 100


def stars_for(kop: int) -> int:
    """Сколько звёзд за пополнение на kop копеек (в звёздах ×STARS_MARKUP)."""
    return max(1, math.ceil(kop / 100 / config.STAR_RUB * config.STARS_MARKUP))


def money(kop: int) -> str:
    rub = kop / 100
    return f"{rub:,.0f} ₽".replace(",", " ") if rub == int(rub) else f"{rub:,.2f} ₽".replace(",", " ")


async def _promos() -> dict[str, int]:
    return await db.promos()


def _public(lot: dict, promos: dict[str, int]) -> dict:
    p = promos.get(lot["country"], 0)
    out = {k: v for k, v in lot.items() if k != "cost"}
    out["price"] = price_kop(lot["cost"], p)
    if p:
        out["old"] = price_kop(lot["cost"], 0)
    out["promo"] = p
    return out


# ── Витрина ───────────────────────────────────────────────────────────

async def refresh_country(c3: str) -> list[dict]:
    lots = await lzt.search(country=c3, pages=2)
    ids = {x["id"] for x in lots}
    before = _seen.get(c3)
    if before is not None:
        new = [x for x in lots if x["id"] not in before]
        if len(new) >= 3:
            ARRIVALS.insert(0, {"country": c3, "count": len(new), "at": int(time.time()),
                                "from": min(x["cost"] for x in new)})
            del ARRIVALS[40:]
    _seen[c3] = ids
    SNAP[c3] = (time.time(), lots)
    return lots


def _ingest(lots: list[dict]) -> None:
    """Раскладывает лоты общего обхода по странам и отмечает «завоз»."""
    by: dict[str, dict[int, dict]] = {}
    for x in lots:
        if x["country"] in COUNTRIES:
            by.setdefault(x["country"], {})[x["id"]] = x
    now = time.time()
    for c3, items in by.items():
        lst = sorted(items.values(), key=lambda x: x["cost"])
        before = _seen.get(c3)
        if before is not None:
            new = [x for x in lst if x["id"] not in before]
            if len(new) >= 3:
                ARRIVALS.insert(0, {"country": c3, "count": len(new), "at": int(now),
                                    "from": min(x["cost"] for x in new)})
                del ARRIVALS[40:]
        _seen[c3] = {x["id"] for x in lst}
        SNAP[c3] = (now, lst)
    for c3 in list(SNAP):
        if c3 not in by and now - SNAP[c3][0] > 3 * config.CRAWL_EVERY:
            SNAP.pop(c3)          # страна пропала из выдачи надолго — убираем


async def snapshot_worker() -> None:
    """Витрина из общего обхода каталога LZT: ~40 запросов раз в CRAWL_EVERY секунд.

    Фильтр страны у маркета ненадёжен, поэтому берём дешёвые и новые лоты
    всего каталога страницами и раскладываем по странам у себя.
    """
    if config.LZT_DEMO:
        while True:
            for c3 in COUNTRIES:
                try:
                    await refresh_country(c3)
                except Exception:  # noqa: BLE001
                    pass
                await asyncio.sleep(0.05)
            await asyncio.sleep(60)
    while True:
        try:
            if not lzt.COUNTRY_FMT["probed"]:
                await lzt.probe_country_format()
            cheap = await lzt.crawl("price_to_up", config.CRAWL_CHEAP_PAGES)
            fresh = await lzt.crawl("pdate_to_down", config.CRAWL_NEW_PAGES)
            banded: list[dict] = []
            for lo, hi, pages in lzt.bands():
                banded += await lzt.crawl("pdate_to_down", pages, pmin=lo, pmax=hi)
            cheap = cheap + banded
            if lzt.COUNTRY_FMT["fmt"] != "none":
                # Фильтр страны работает — Россию добираем точечно (самые ходовые).
                for c3 in ("RUS", "KAZ", "UKR", "BLR", "UZB"):
                    cheap += await lzt.search(country=c3, pages=3)
            _ingest(cheap + fresh)
            LZT_STATE.update(ok_at=time.time(), error="", crawled=len(cheap) + len(fresh))
            log.info("витрина: %s лотов, %s стран", len(cheap) + len(fresh), len(SNAP))
        except Exception as exc:  # noqa: BLE001 — воркер не умирает
            # Не молчим: без этого пустой каталог выглядит как «нет товара».
            LZT_STATE.update(error=f"{type(exc).__name__}: {exc}"[:300], error_at=time.time())
            log.warning("LZT: %s", exc)
            await _admin_note(f"{emoji.tag('🛡')} LZT не отдаёт лоты: {html.escape(str(exc))[:300]}\n"
                              "Проверьте LZT_TOKEN (право market) и баланс. Подробно: /lzt", key="lzt_down")
        await asyncio.sleep(config.CRAWL_EVERY)


HIDDEN_COUNTRIES = frozenset({"RUS", "UKR"})


async def home() -> dict:
    """Главный экран: страны с ценой «от», новинки дня, акции, завоз, мгновенные."""
    promos = await _promos()
    ready = await db.reserve_ready()
    instant: dict[str, list] = {}
    for r in ready:
        if r["country"] in HIDDEN_COUNTRIES:
            continue
        instant.setdefault(r["country"], []).append(r)
    countries, fresh = [], []
    day_ago = time.time() - 86400
    for c3, (_, lots) in SNAP.items():
        if c3 in HIDDEN_COUNTRIES:
            continue
        if not lots and c3 not in instant:
            continue
        cheapest = min((x["cost"] for x in lots), default=None)
        inst = instant.get(c3) or []
        countries.append({
            "country": c3, "count": len(lots), "instant": len(inst),
            "from": price_kop(cheapest, promos.get(c3, 0)) if cheapest is not None else
                    price_kop(min(r["cost_kop"] for r in inst) / 100, promos.get(c3, 0)),
            "promo": promos.get(c3, 0),
        })
        fresh += [x for x in lots if x["published"] >= day_ago]
    total_lots = sum(c["count"] for c in countries)
    countries.sort(key=lambda x: (-(x["instant"] > 0), -x["count"]))
    fresh.sort(key=lambda x: -x["published"])
    inst_cards = []
    for c3, rows in instant.items():
        cheapest = min(r["cost_kop"] for r in rows) / 100
        inst_cards.append({"country": c3, "count": len(rows), "price": price_kop(cheapest, promos.get(c3, 0))})
    return {
        "countries": countries,
        "fresh": [_public(x, promos) for x in fresh[:12]],
        "promos": [{"country": c, "percent": p} for c, p in promos.items() if c not in HIDDEN_COUNTRIES],
        "arrivals": [r for r in ARRIVALS if r["country"] not in HIDDEN_COUNTRIES][:10],
        "instant": inst_cards,
        "demo": config.LZT_DEMO,
        "total": total_lots,
        "buy_paused": LZT_STATE["buy_paused"] and not config.LZT_DEMO,
        # Каталог пуст из-за сбоя маркета, а не потому, что товара нет.
        "market_down": not countries and bool(LZT_STATE["error"]),
        "catalog_loading": not countries and not config.LZT_DEMO
                           and not LZT_STATE["ok_at"] and not LZT_STATE["error"],
    }


async def lots(country: str, f: dict) -> list[dict]:
    """Лоты страны с фильтрами витрины."""
    if country in HIDDEN_COUNTRIES or country not in COUNTRIES:
        return []
    items = await lzt.search(country=country, pages=3)
    if items:
        # Фильтр страны работает — дополняем витрину свежими лотами этой страны.
        merged = {x["id"]: x for x in SNAP.get(country, (0, []))[1]} | {x["id"]: x for x in items}
        SNAP[country] = (time.time(), sorted(merged.values(), key=lambda x: x["cost"]))
    items = SNAP.get(country, (0, []))[1]
    promos = await _promos()
    out = []
    pmin, pmax = float(f.get("pmin") or 0) * 100, float(f.get("pmax") or 0) * 100
    for x in items:
        if await db.lzt_item_taken(x["id"]):
            continue
        pub = _public(x, promos)
        if pmin and pub["price"] < pmin or pmax and pub["price"] > pmax:
            continue
        if f.get("premium") and not x["premium"]:
            continue
        if f.get("nopass") and x["password"]:
            continue
        if f.get("origin") and x["origin"] != f["origin"]:
            continue
        if f.get("fresh") and x["published"] < time.time() - 86400:
            continue
        out.append(pub)
    sort = f.get("sort") or "cheap"
    if sort == "new":
        out.sort(key=lambda x: -x["published"])
    elif sort == "expensive":
        out.sort(key=lambda x: -x["price"])
    elif sort == "old":
        out.sort(key=lambda x: -x["session_days"])
    else:
        out.sort(key=lambda x: x["price"])
    return out[:600]


def _cached_lot(item_id: int) -> dict | None:
    for _, items in SNAP.values():
        for x in items:
            if x["id"] == item_id:
                return x
    for _, items in lzt._cache.values():  # noqa: SLF001 — тот же процесс
        for x in items:
            if x["id"] == item_id:
                return x
    return None


# ── Покупка ───────────────────────────────────────────────────────────

class ShopError(Exception):
    def __init__(self, code: str, **extra: Any):
        super().__init__(code)
        self.code = code
        self.extra = extra


async def guard(uid: int) -> None:
    """Перед любой покупкой: бан, принятые условия, суточный лимит.

    Лимит — главная защита от спам-ферм: им нужны десятки и сотни
    аккаунтов сразу, обычному человеку — один-два.
    """
    u = await db.get_user(uid)
    if u is None:
        raise ShopError("not_found")
    if u["banned"]:
        raise ShopError("banned")
    if LZT_STATE["buy_paused"] and not config.LZT_DEMO:
        raise ShopError("buy_paused")
    if not u["terms_at"]:
        raise ShopError("terms")
    if u["trusted"]:
        return
    limit = config.MAX_PER_DAY_NEW if time.time() - int(u["created_at"]) < 86400 else config.MAX_PER_DAY
    if limit > 0 and await db.bought_today(uid) >= limit:
        raise ShopError("day_limit", limit=limit)


async def buy_instant(uid: int, country: str) -> dict:
    """Мгновенная выдача из резерва."""
    async with _lock(uid):
        return await _buy_instant(uid, country)


async def _buy_instant(uid: int, country: str) -> dict:
    if country in HIDDEN_COUNTRIES:
        raise ShopError("sold_out")
    await guard(uid)
    promos = await _promos()
    for r in await db.reserve_ready(country):
        if not await db.reserve_claim(int(r["id"])):
            continue          # забрал соседний запрос — берём следующий
        # Аккаунт мог «умереть», пока лежал в резерве. Давно не проверяли —
        # проверяем через гарантию LZT; невалидный не продаём, а списываем.
        if time.time() - max(int(r["checked_at"] or 0), int(r["bought_at"])) > config.RESERVE_CHECK_MIN * 60:
            state = await lzt.check_owned(int(r["item_id"]))
            if state == "invalid":
                await db.run("UPDATE reserve SET status='dead' WHERE id=?", (r["id"],))
                log.warning("резерв #%s невалиден — списан, компенсация не подтверждена", r["id"])
                continue
            await db.run("UPDATE reserve SET checked_at=? WHERE id=?", (db.now(), r["id"]))
        price = price_kop(r["cost_kop"] / 100, promos.get(country, 0))
        if not await db.take_kop(uid, price, "buy", f"reserve#{r['id']}"):
            await db.reserve_release(int(r["id"]))
            raise ShopError("no_money", need=price)
        oid = await db.create_order(uid, "reserve", int(r["item_id"]), country, int(r["cost_kop"]), price)
        if not await db.finish_order(oid, r["phone"], r["password"], json.loads(r["info"] or "{}")):
            await _blocked_order(oid)
            return await order_view(await db.get_order(oid))
        await _admin_note(f"{emoji.tag('⚡')} Мгновенная продажа #{oid}: {emoji.tag(flag(country))}{name_ru(country)} · "
                          f"{money(price)} (закупка {money(int(r['cost_kop']))})\n{await who(uid)}")
        return await order_view(await db.get_order(oid))
    raise ShopError("sold_out")


async def buy_lot(uid: int, item_id: int, expected: int) -> dict:
    """Покупка лота с LZT под заказ. Деньги списываются сразу, LZT — в фоне."""
    async with _lock(uid):
        return await _buy_lot(uid, item_id, expected)


async def _buy_lot(uid: int, item_id: int, expected: int) -> dict:
    await guard(uid)
    # Только лоты из нашей же выдачи. Произвольный item_id с маркета (другая
    # категория, украденный аккаунт, спамблок) купить через нас нельзя.
    lot = _cached_lot(item_id)
    if not allowed_lot(lot):
        raise ShopError("gone")
    if await db.lzt_item_taken(item_id):
        raise ShopError("gone")
    promos = await _promos()
    price = price_kop(lot["cost"], promos.get(lot["country"], 0))
    if expected and price != expected:
        raise ShopError("price_changed", price=price)
    if not await db.take_kop(uid, price, "buy", f"lzt#{item_id}"):
        raise ShopError("no_money", need=price)
    oid = await db.create_order(uid, "live", item_id, lot["country"], int(round(lot["cost"] * 100)), price)
    asyncio.create_task(_fulfil(oid, item_id, lot["cost"], {"seller": lot.get("seller", ""),
                                                            "seller_id": lot.get("seller_id", 0)}))
    return await order_view(await db.get_order(oid))


#: Ошибки, при которых виноват сам аккаунт LZT/токен, а не конкретный лот.
_AUTH_ERRORS = ("invalid or expired access token", "invalid_token", "insufficient_scope", "access token is")


def _auth_error(exc: Exception) -> bool:
    """Ошибка токена, а не лота. Смотрим код ответа после «→», а не всю строку:
    в ней путь с ID лота, и ID вроде 2734015 раньше ложно ловился как «401»."""
    text = str(exc)
    status = text.split("→", 1)[1].strip()[:3] if "→" in text else ""
    return status == "401" or any(w in text.lower() for w in _AUTH_ERRORS)
#: Сколько разных лотов пробуем купить за один заказ.
LOT_ATTEMPTS = 5


async def auto_resume() -> bool:
    """Покупки на паузе, а токен снова работает (/me отвечает) — включаем сами."""
    if not LZT_STATE["buy_paused"] or config.LZT_DEMO:
        return False
    if await lzt.balance() is None:
        return False
    LZT_STATE.update(buy_paused=False, buy_fails=0)
    await _admin_note(f"{emoji.tag('✅')} Токен LZT снова работает — покупки включены сами.", key="buy_on")
    return True


def _drop_lot(item_id: int) -> None:
    """Лот мёртвый или недоступен — убираем из витрины сразу."""
    for c3, (ts, lots) in list(SNAP.items()):
        if any(x["id"] == item_id for x in lots):
            SNAP[c3] = (ts, [x for x in lots if x["id"] != item_id])


async def _alternatives(order, tried: set[int]) -> list[dict]:
    """Похожие лоты той же страны, которые укладываются в оплаченную цену (с нашей наценкой)."""
    promos = await _promos()
    p = promos.get(order["country"], 0)
    out = []
    for x in sorted(SNAP.get(order["country"], (0, []))[1], key=lambda x: x["cost"]):
        if x["id"] in tried or not allowed_lot(x) or await db.lzt_item_taken(x["id"]):
            continue
        if price_kop(x["cost"], p) <= int(order["price_kop"]):
            out.append(x)
    return out


async def _fulfil(oid: int, item_id: int, cost: float, seller: dict | None = None) -> None:
    """Покупает лот на LZT. Лот мёртвый или уже ушёл — берёт следующий похожий
    (та же страна, цена с наценкой не выше оплаченной) до LOT_ATTEMPTS раз;
    не вышло ни разу — возвращает деньги."""
    order = await db.get_order(oid)
    uid = int(order["user_id"])
    tried: set[int] = set()
    errors: list[str] = []
    cand = {"id": item_id, "cost": cost, **(seller or {})}
    got = None
    for _ in range(LOT_ATTEMPTS):
        tried.add(int(cand["id"]))
        try:
            got = await lzt.buy(int(cand["id"]), float(cand["cost"]))
            break
        except Exception as exc:  # noqa: BLE001
            log.warning("заказ #%s: LZT не продал %s: %s", oid, cand["id"], exc)
            errors.append(f"{cand['id']}: {exc}")
            _drop_lot(int(cand["id"]))
            if _auth_error(exc):
                # Сбой токена/аккаунта LZT: дальше пробовать бессмысленно.
                LZT_STATE["buy_fails"] += 1
                LZT_STATE["buy_error"] = str(exc)[:300]
                if (LZT_STATE["buy_fails"] >= BUY_FAILS_PAUSE and not LZT_STATE["buy_paused"]
                        and await lzt.balance() is None):        # /me тоже не пускает — токен правда мёртв
                    LZT_STATE["buy_paused"] = True
                    await _admin_note(
                        f"{emoji.tag('🛡')} <b>Покупки на паузе</b>: токен LZT не принимается "
                        f"(«{html.escape(str(exc))[:200]}»). Деньги покупателям вернулись.\n"
                        "Проверьте LZT_TOKEN. Включить покупки снова: /buy_on")
                break
            alts = await _alternatives(order, tried)
            if not alts:
                break
            cand = alts[0]
    if got is None:
        row = await db.fail_order(oid, "; ".join(errors)[-300:])
        if row is not None:
            await db.add_kop(uid, int(row["price_kop"]), "refund", f"order#{oid}")
            await notify(uid, "refund", order=oid, amount=money(int(row["price_kop"])))
            await _admin_note(f"{emoji.tag('↩️')} Заказ #{oid}: {len(tried)} лот(а) не купились, деньги вернули.\n"
                              + html.escape("\n".join(errors))[:600])
        return
    LZT_STATE.update(buy_fails=0)
    if int(cand["id"]) != item_id:
        # Купили замену — в заказе её ID (по нему код входа и гарантия).
        await db.run("UPDATE orders SET item_id=? WHERE id=?", (int(cand["id"]), oid))
    seller_info = {"seller": cand.get("seller", ""), "seller_id": cand.get("seller_id", 0)}
    # Продавец — в данные заказа: по нему считаются жалобы «не работает».
    if not await db.finish_order(oid, got["phone"], got["password"], {**got["raw"], **seller_info},
                          int(round(got["cost"] * 100))):
        await _blocked_order(oid)
        return
    _drop_lot(int(cand["id"]))
    await notify(uid, "done", order=oid, phone=got["phone"])
    swap = f" (замена после {len(tried) - 1} недоступн.)" if len(tried) > 1 else ""
    await _admin_note(f"{emoji.tag('🛒')} Продажа #{oid}: {emoji.tag(flag(order['country']))}{name_ru(order['country'])} · "
                      f"{money(int(order['price_kop']))} (закупка {money(int(round(got['cost'] * 100)))}){swap}\n"
                      f"{await who(uid)}")


async def _blocked_order(oid):
    row = await db.get_order(oid)
    if row and row["error"] == "repeat_sale":
        await _admin_note(f"Заказ #{oid} заблокирован. Совпадение с прошлой выдачей. "
                          f"Возврат на баланс {money(row['price_kop'])}. "
                          "Компенсация поставщика не подтверждена.")
        if row["price_kop"]:
            await notify(row["user_id"], "refund", order=oid, amount=money(row["price_kop"]))


async def order_view(o) -> dict:
    info = json.loads(o["info"] or "{}")
    # После возврата денег данные аккаунта больше не показываем.
    hide = o["status"] == "refunded"
    return {
        "id": o["id"], "status": o["status"], "source": o["source"], "country": o["country"],
        "price": o["price_kop"], "phone": "" if hide else o["phone"], "password": "" if hide else o["password"],
        "created": o["created_at"], "done": o["done_at"], "error": "" if o["status"] != "refunded" else "refunded",
        "demo": bool(info.get("demo")),
        "can_report": o["status"] == "done" and bool(o["done_at"])
                      and time.time() - int(o["done_at"]) < config.GUARANTEE_H * 3600,
        "guarantee_h": config.GUARANTEE_H,
    }


async def report(uid: int, oid: int) -> dict:
    """«Аккаунт не работает»: проверка через гарантию LZT.

    Невалиден — LZT возвращает деньги нам, мы — покупателю на баланс.
    Валиден — просим войти ещё раз. Не чаще раза в 30 минут на заказ.
    """
    o = await db.get_order(oid)
    if o is None or int(o["user_id"]) != uid or o["status"] != "done":
        raise ShopError("not_found")
    if time.time() - int(o["done_at"] or 0) > config.GUARANTEE_H * 3600:
        raise ShopError("guarantee_over")
    cur = await db.run("UPDATE orders SET reported=? WHERE id=? AND reported<?",
                       (db.now(), oid, db.now() - 1800))
    if cur.rowcount != 1:
        raise ShopError("slow_down")
    state = await lzt.check_owned(int(o["item_id"]))
    if state != "invalid":
        await _admin_note(f"{emoji.tag('🛡')} Жалоба на заказ #{oid}: проверка LZT = {state}\n{await who(uid)}")
        return {"result": state}
    cur = await db.run("UPDATE orders SET status='refunded', error='invalid' WHERE id=? AND status='done'", (oid,))
    if cur.rowcount == 1 and int(o["price_kop"]) > 0:
        await db.add_kop(uid, int(o["price_kop"]), "refund", f"invalid#{oid}")
    await _admin_note(f"{emoji.tag('🛡')} Заказ #{oid} невалиден — компенсация LZT не подтверждена, покупателю вернули "
                      f"{money(int(o['price_kop']))}\n{await who(uid)}")
    await seller_strike(json.loads(o["info"] or "{}"))
    return {"result": "refunded"}


async def seller_strike(info: dict) -> None:
    """Ещё один нерабочий аккаунт от продавца. SELLER_STRIKES штук — продавец в чёрном списке."""
    name = str(info.get("seller") or "").strip()
    sid = str(info.get("seller_id") or "").strip()
    key = name or sid
    if not key or key == "0":
        return
    strikes = json.loads(await db.get_setting("seller_strikes", "{}") or "{}")
    strikes[key] = int(strikes.get(key, 0)) + 1
    await db.set_setting("seller_strikes", json.dumps(strikes, ensure_ascii=False))
    if strikes[key] >= config.SELLER_STRIKES:
        await seller_ban(key)
        await _admin_note(f"{emoji.tag('🛡')} Продавец <b>{html.escape(key)}</b> в чёрном списке: "
                          f"{strikes[key]} нерабочих аккаунтов. Его лоты больше не продаём. Вернуть: /seller_unban {html.escape(key)}")


async def seller_ban(key: str, on: bool = True) -> str:
    items = [x.strip() for x in config.SELLER_BLACKLIST.split(",") if x.strip()]
    low = {x.lower() for x in items}
    if on and key.lower() not in low:
        items.append(key)
    if not on:
        items = [x for x in items if x.lower() != key.lower()]
    value = ",".join(items)
    await db.set_override("SELLER_BLACKLIST", value)
    # Убираем его лоты из витрины сразу, не дожидаясь следующего обхода.
    for c3, (ts, lots) in list(SNAP.items()):
        SNAP[c3] = (ts, [x for x in lots if lzt.seller_ok(x)])
    return value


async def get_code(uid: int, oid: int) -> dict:
    o = await db.get_order(oid)
    if o is None or int(o["user_id"]) != uid or o["status"] != "done":
        raise ShopError("not_found")
    last = _code_at.get(oid, 0)
    if time.time() - last < 5:
        raise ShopError("slow_down")
    _code_at[oid] = time.time()
    try:
        got = await lzt.login_code(int(o["item_id"]))
    except lzt.LztError as exc:
        log.info("код для #%s: %s", oid, exc)
        got = None
    if not got:
        raise ShopError("no_code")
    return got


# ── Деньги на LZT ──────────────────────────────────────────────────────

async def check_lzt_funds() -> dict | None:
    """Хватит ли денег на LZT, чтобы покупатели потратили свои балансы.

    Покупатели пополняют баланс у нас (часто звёздами — они выводятся через
    ~21 день), а покупка на маркете идёт сразу живыми рублями с баланса LZT.
    Если на LZT меньше, чем лежит на балансах, — пишем админу, сколько
    докинуть (не чаще раза в час). Возвращает цифры для проверки.
    """
    if config.LZT_DEMO:
        return None
    bal = await lzt.balance()
    if bal is None:
        return None
    row = await db.one("SELECT COALESCE(SUM(kop),0) s, COUNT(*) n FROM users WHERE kop>0")
    owed = int(row["s"]) / 100
    reserve_need = 0.0
    if config.RESERVE_SIZE > 0:
        have = len(await db.reserve_ready())
        reserve_need = max(0, config.RESERVE_SIZE - have) * config.RESERVE_MAX_PRICE
    need = owed + reserve_need
    info = {"lzt": bal, "owed": owed, "reserve": reserve_need, "short": max(0.0, need - bal), "users": row["n"]}
    LZT_STATE["funds"] = info
    if bal < need:
        await _admin_note(
            f"{emoji.tag('💳')} <b>На LZT мало денег</b>: {bal:.2f} ₽, а на балансах покупателей "
            f"{owed:.2f} ₽ у {row['n']} чел."
            + (f" и на докупку резерва нужно до {reserve_need:.0f} ₽" if reserve_need else "")
            + f".\nПополните LZT минимум на <b>{need - bal:.0f} ₽</b>, иначе покупки начнут "
            "отклоняться (деньги вернутся покупателям, но продажи будут упущены)."
            + ("\nМожно выключить резерв: /admin → Настройки → RESERVE_SIZE = 0." if reserve_need else ""),
            key="lzt_funds")
    return info


# ── Резерв ────────────────────────────────────────────────────────────

async def keep_reserve() -> None:
    """Докупает резерв до RESERVE_SIZE самыми дешёвыми лотами."""
    if config.RESERVE_SIZE <= 0 or not config.RESERVE_COUNTRIES:
        return
    stale = await db.all_("SELECT * FROM reserve WHERE status='ready' AND MAX(checked_at, bought_at)<? "
                          "ORDER BY checked_at LIMIT 5", (db.now() - config.RESERVE_CHECK_MIN * 60,))
    for r in stale:
        state = await lzt.check_owned(int(r["item_id"]))
        if state == "invalid":
            await db.run("UPDATE reserve SET status='dead' WHERE id=? AND status='ready'", (r["id"],))
            log.warning("резерв #%s невалиден — списан", r["id"])
        elif state == "valid":
            await db.run("UPDATE reserve SET checked_at=? WHERE id=?", (db.now(), r["id"]))
    per = max(1, config.RESERVE_SIZE // len(config.RESERVE_COUNTRIES))
    for c3 in config.RESERVE_COUNTRIES:
        if c3 in HIDDEN_COUNTRIES:
            continue
        have = len(await db.reserve_ready(c3))
        if have >= per:
            continue
        bal = await lzt.balance()
        lots = sorted((await lzt.search(country=c3, pmax=config.RESERVE_MAX_PRICE)), key=lambda x: x["cost"])
        for lot in lots:
            if have >= per:
                break
            if lot["cost"] > config.RESERVE_MAX_PRICE or lot["password"]:
                continue
            if bal is not None and bal < lot["cost"]:
                await _admin_note(f"{emoji.tag('💳')} На LZT не хватает денег на резерв — пополните баланс маркета.", key="lzt_low")
                return
            if await db.lzt_item_taken(lot["id"]):
                continue
            try:
                got = await lzt.buy(lot["id"], lot["cost"])
            except Exception as exc:  # noqa: BLE001
                log.info("резерв %s: %s", lot["id"], exc)
                continue
            await db.reserve_add(lot["id"], c3, int(round(got["cost"] * 100)), got["phone"], got["password"], got["raw"])
            have += 1
            if bal is not None:
                bal -= got["cost"]
            log.info("резерв +1 %s за %.2f ₽", c3, got["cost"])


# ── Конкурс ───────────────────────────────────────────────────────────

def today() -> str:
    return dt.datetime.now(MSK).strftime("%Y-%m-%d")


async def giveaway_state(uid: int | None = None) -> dict:
    day = today()
    n = await db.one("SELECT COUNT(*) n FROM giveaway_entries WHERE day=?", (day,))
    joined = bool(uid and await db.one("SELECT 1 FROM giveaway_entries WHERE day=? AND user_id=?", (day, uid)))
    last = await db.all_("SELECT g.day, g.status, g.winner_id, u.name FROM giveaways g "
                         "LEFT JOIN users u ON u.id=g.winner_id WHERE g.day<? ORDER BY g.day DESC LIMIT 5", (day,))
    at = dt.datetime.now(MSK).replace(hour=config.GIVEAWAY_HOUR, minute=0, second=0, microsecond=0)
    if dt.datetime.now(MSK) >= at:
        at += dt.timedelta(days=1)
    return {
        "on": config.GIVEAWAY_ON, "day": day, "count": n["n"], "joined": joined,
        "draw_at": int(at.timestamp()), "channel": config.CHANNEL_URL, "prize_max": config.GIVEAWAY_MAX_PRICE,
        "winners": [{"day": r["day"], "status": r["status"], "name": _mask(r["name"] or "")} for r in last],
    }


def _mask(name: str) -> str:
    return name[:1] + "•" * max(2, min(5, len(name) - 1)) if name else "—"


_subs: dict[int, tuple[str, float, bool | None]] = {}


def forget_sub(uid: int) -> None:
    _subs.pop(uid, None)


def sub_error(uid: int) -> bool:
    hit = _subs.get(uid)
    return bool(hit and hit[0] == config.CHANNEL and hit[2] is None)


async def is_subscribed(uid: int) -> bool:
    channel = config.CHANNEL
    if not channel:
        return True
    hit = _subs.get(uid)
    if hit and hit[0] == channel and time.monotonic() - hit[1] < (60 if hit[2] else 5):
        return bool(hit[2])
    try:
        target = int(channel) if channel.startswith("-100") else channel
        m = await bot.get_chat_member(target, uid)
    except Exception as exc:
        _subs[uid] = (channel, time.monotonic(), None)
        log.warning("Ошибка проверки подписки: %s", type(exc).__name__)
        await _admin_note(f"{emoji.tag('🛡')} Не могу проверить подписку. Проверьте ID канала "
                          "и права администратора бота. Доступ до проверки закрыт.", key="sub_check")
        return False
    if channel != config.CHANNEL:
        return False
    ok = m.status in ("member", "administrator", "creator") or (m.status == "restricted" and getattr(m, "is_member", False))
    _subs[uid] = (channel, time.monotonic(), ok)
    if len(_subs) > 200_000:
        _subs.clear()
    return ok


async def giveaway_join(uid: int) -> dict:
    if not config.GIVEAWAY_ON:
        raise ShopError("off")
    u = await db.get_user(uid)
    if u and u["banned"]:
        raise ShopError("banned")
    if not await is_subscribed(uid):
        raise ShopError("not_subscribed", channel=config.CHANNEL_URL)
    await db.run("INSERT OR IGNORE INTO giveaway_entries(day,user_id) VALUES(?,?)", (today(), uid))
    return await giveaway_state(uid)


async def _prize(max_rub: float | None = None) -> tuple[str, int, int, str, str, dict, str] | None:
    """(источник, item_id, закупка коп, телефон, 2FA, info, страна) или None."""
    max_rub = max_rub or config.GIVEAWAY_MAX_PRICE
    for r in sorted(await db.reserve_ready(), key=lambda x: x["cost_kop"]):
        if r["cost_kop"] <= max_rub * 100 and await db.reserve_claim(int(r["id"]), "prize"):
            return ("reserve", int(r["item_id"]), int(r["cost_kop"]), r["phone"], r["password"],
                    json.loads(r["info"] or "{}"), r["country"])
    cheap = sorted(await lzt.search(pmax=max_rub), key=lambda x: x["cost"])
    for lot in cheap[:5]:
        if lot["password"] or await db.lzt_item_taken(lot["id"]):
            continue
        try:
            got = await lzt.buy(lot["id"], lot["cost"])
        except Exception as exc:  # noqa: BLE001
            log.info("приз %s: %s", lot["id"], exc)
            continue
        return ("live", lot["id"], int(round(got["cost"] * 100)), got["phone"], got["password"],
                got["raw"], lot["country"])
    return None


async def draw(force: bool = False) -> dict:
    """Розыгрыш дня. Вызывает воркер в GIVEAWAY_HOUR по МСК (или админ)."""
    day = today()
    row = await db.one("SELECT status FROM giveaways WHERE day=?", (day,))
    if row and row["status"] != "open" and not force:
        return {"status": row["status"]}
    await db.run("INSERT OR IGNORE INTO giveaways(day,created_at) VALUES(?,?)", (day, db.now()))
    entries = [r["user_id"] for r in await db.all_("SELECT user_id FROM giveaway_entries WHERE day=?", (day,))]
    if not entries:
        await db.run("UPDATE giveaways SET status='skipped', note='нет участников' WHERE day=?", (day,))
        return {"status": "skipped", "note": "нет участников"}
    st = await db.stats(int(time.time()) - 86400)
    if st["margin"] < config.GIVEAWAY_MAX_PRICE * 100 and not force:
        await db.run("UPDATE giveaways SET status='skipped', note='маржа за сутки меньше приза' WHERE day=?", (day,))
        await _admin_note(f"{emoji.tag('🎁')} Конкурс {day} пропущен: маржа за сутки {money(st['margin'])} меньше приза.")
        return {"status": "skipped", "note": "маржа меньше приза"}
    random.shuffle(entries)
    winner = None
    for uid in entries[:50]:
        if await is_subscribed(uid):
            winner = uid
            break
    if winner is None:
        await db.run("UPDATE giveaways SET status='skipped', note='никто не подписан' WHERE day=?", (day,))
        return {"status": "skipped", "note": "никто не подписан"}
    prize = await _prize()
    if prize is None:
        await _admin_note(f"{emoji.tag('🎁')} Конкурс {day}: не нашёл приз до {config.GIVEAWAY_MAX_PRICE:.0f} ₽ — розыгрыш отложен.")
        return {"status": "open", "note": "нет приза"}
    src, item_id, cost, phone, pwd, info, c3 = prize
    oid = await db.create_order(winner, "giveaway", item_id, c3, cost, 0)
    if not await db.finish_order(oid, phone, pwd, info):
        await _blocked_order(oid)
        return {"status": "open", "note": "repeat_sale"}
    await db.run("UPDATE giveaways SET status='done', winner_id=?, order_id=? WHERE day=?", (winner, oid, day))
    await notify(winner, "won", order=oid)
    await _admin_note(f"{emoji.tag('🎁')} Конкурс {day}: победитель {await who(winner)}, приз {emoji.tag(flag(c3))}{name_ru(c3)} за {money(cost)}")
    return {"status": "done", "winner": winner, "order": oid, "entries": len(entries)}


# ── Рефералы ──────────────────────────────────────────────────────────

def ref_link(uid: int) -> str:
    return f"https://t.me/{config.BOT_USERNAME}?start=ref{uid}" if config.BOT_USERNAME else f"ref{uid}"


async def ref_state(uid: int) -> dict:
    u = await db.get_user(uid)
    row = await db.one("SELECT COUNT(*) n, COALESCE(SUM(ref_ok),0) ok FROM users WHERE ref_by=?", (uid,))
    used = int(u["ref_used"]) if u else 0
    have = max(0, int(row["ok"]) - used)
    return {
        "link": ref_link(uid), "invited": row["n"], "confirmed": row["ok"],
        "progress": min(have, config.REF_GOAL), "goal": config.REF_GOAL,
        "claimable": have // config.REF_GOAL, "prize_max": config.REF_PRIZE_MAX,
        "claimed": used // config.REF_GOAL, "need_channel": bool(config.CHANNEL), "channel": config.CHANNEL_URL,
    }


async def ref_confirm(uid: int, full: bool = False) -> int:
    """Засчитывает друзей, подписанных на канал. Не чаще раза в минуту на человека
    (каждая проверка — запрос к Telegram). full=True перед выдачей приза
    перепроверяет всех: отписавшиеся друзья перестают считаться."""
    if time.time() - _ref_checked.get(uid, 0) < 60 and not full:
        return 0
    _ref_checked[uid] = time.time()
    where = "" if full else "AND ref_ok=0"
    rows = await db.all_(f"SELECT id FROM users WHERE ref_by=? {where} LIMIT 200", (uid,))
    n = 0
    for r in rows:
        ok = await is_subscribed(int(r["id"]))
        await db.run("UPDATE users SET ref_ok=? WHERE id=?", (1 if ok else 0, r["id"]))
        n += ok
    return n


async def ref_subscribed(uid: int) -> bool:
    """Друг подписался на канал — засчитываем его пригласившему сразу и пишем тому об этом.

    Вызывается, как только подписка подтверждена (кнопка «Проверить подписку»,
    /start подписчика, проверка в Mini App). Засчитывается один раз:
    UPDATE с условием ref_ok=0.
    """
    u = await db.get_user(uid)
    if not u or not u["ref_by"] or u["ref_ok"]:
        return False
    if not await is_subscribed(uid):
        return False
    cur = await db.run("UPDATE users SET ref_ok=1 WHERE id=? AND ref_ok=0", (uid,))
    if cur.rowcount != 1:
        return False
    inviter = int(u["ref_by"])
    st = await ref_state(inviter)
    await notify(inviter, "ref_ok", name=u["name"] or "—", n=st["progress"], goal=st["goal"])
    return True


async def ref_claim(uid: int) -> dict:
    """Приз за каждые REF_GOAL друзей — самый дешёвый аккаунт до REF_PRIZE_MAX ₽."""
    async with _lock(uid):
        return await _ref_claim(uid)


async def _ref_claim(uid: int) -> dict:
    u = await db.get_user(uid)
    if u and u["banned"]:
        raise ShopError("banned")
    if time.time() - _ref_checked.get(uid, 0) < 10:
        raise ShopError("slow_down")
    await ref_confirm(uid, full=True)
    st = await ref_state(uid)
    if st["claimable"] < 1:
        raise ShopError("ref_not_enough", need=config.REF_GOAL - st["progress"])
    today_n = await db.one("SELECT COUNT(*) n FROM orders WHERE source='ref' AND created_at>=?",
                           (int(time.time()) - 86400,))
    if today_n["n"] >= config.REF_DAILY_MAX:
        raise ShopError("ref_limit")
    if not await db.use_ref_prize(uid, config.REF_GOAL, int(st["confirmed"])):
        raise ShopError("ref_not_enough", need=config.REF_GOAL)
    prize = await _prize(config.REF_PRIZE_MAX)
    if prize is None:
        await db.run("UPDATE users SET ref_used=ref_used-? WHERE id=?", (config.REF_GOAL, uid))
        raise ShopError("no_prize")
    src, item_id, cost, phone, pwd, info, c3 = prize
    oid = await db.create_order(uid, "ref", item_id, c3, cost, 0)
    if not await db.finish_order(oid, phone, pwd, info):
        await _blocked_order(oid)
        await db.run("UPDATE users SET ref_used=ref_used-? WHERE id=?", (config.REF_GOAL, uid))
        raise ShopError("no_prize")
    await _admin_note(f"{emoji.tag('👥')} Реферальный приз #{oid}: {emoji.tag(flag(c3))}{name_ru(c3)}\n{await who(uid)}")
    return await order_view(await db.get_order(oid))


# ── Уведомления ───────────────────────────────────────────────────────

async def who(uid: int) -> str:
    u = await db.get_user(uid)
    if not u:
        return f"id {uid}"
    # Имя задаёт сам человек — экранируем, иначе <a href> в имени попадёт админу.
    tag = f"@{html.escape(u['username'])}" if u["username"] else html.escape(u["name"] or "")
    return f"{tag} · <code>{uid}</code>"


async def transfer(src: int, to: str, kop: int) -> dict:
    """Перевод другу — общий для Mini App и текстовой версии."""
    if kop < 1000 or kop > 10_000_000:
        raise ShopError("min:10" if kop < 1000 else "bad")
    u = await db.get_user(src)
    if u is None or u["banned"]:
        raise ShopError("banned")
    dst = await db.find_user(to[:64])
    if dst is None:
        raise ShopError("user_not_found")
    if int(dst["id"]) == src:
        raise ShopError("self_send")
    async with _lock(src):
        if not await db.transfer(src, int(dst["id"]), kop):
            raise ShopError("no_money", need=kop)
    await notify(int(dst["id"]), "received", amount=money(kop), name=u["name"] or str(src))
    return {"to": dst["name"] or dst["username"] or dst["id"], "dst": int(dst["id"])}


async def promo(uid: int, code: str) -> int:
    """Промокод: не больше 10 попыток в час — перебором коды не подобрать."""
    u = await db.get_user(uid)
    if u is None or u["banned"]:
        raise ShopError("banned")
    tries = [t for t in _promo_tries.get(uid, []) if time.time() - t < 3600]
    if len(tries) >= 10:
        raise ShopError("slow_down")
    tries.append(time.time())
    _promo_tries[uid] = tries
    got = await db.use_promo(uid, code[:32])
    if isinstance(got, str):
        raise ShopError(got)
    return got


async def notify(uid: int, kind: str, **kw: Any) -> None:
    if bot is None:
        return
    import bot as botmod  # тексты и кнопки живут в боте
    try:
        await botmod.notify(uid, kind, **kw)
    except Exception as exc:  # noqa: BLE001 — человек мог заблокировать бота
        log.debug("уведомление %s %s: %s", uid, kind, exc)


_admin_keys: dict[str, float] = {}


async def _admin_note(text: str, key: str = "") -> None:
    if bot is None:
        return
    if key:
        if time.time() - _admin_keys.get(key, 0) < 3600:
            return
        _admin_keys[key] = time.time()
    for aid in config.ADMIN_IDS:
        try:
            await bot.send_message(aid, text)
        except Exception:  # noqa: BLE001
            pass
