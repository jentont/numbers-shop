import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import db
import emoji
import i18n
import textmode
from aiogram.types import WebAppInfo


async def check():
    async def stickers(name):
        data = {"FlagsEmoji": {"🇨🇦": "100"}, "AnimatedRemixIcons": {
            "👋": "101", "💳": "102", "👤": "103", "🛍️": "104", "🇨🇦": "105"}}
        return SimpleNamespace(stickers=[SimpleNamespace(emoji=k, custom_emoji_id=v)
                                        for k, v in data.get(name, {}).items()])
    with patch.object(db, "get_setting", AsyncMock(return_value="{}")):
        await emoji.load(SimpleNamespace(get_sticker_set=stickers))
    assert textmode.country_btn(dict(country="CAN", instant=True, **{"from": 200}), "ru").icon_custom_emoji_id == "100"
    with patch.object(bot, "_webapp", return_value=WebAppInfo(url="https://example.org")), \
            patch.object(bot, "_support_url", return_value="https://t.me/example"):
        for lang in i18n.LANGS:
            buttons = [b for row in bot.menu_kb(lang).inline_keyboard for b in row]
            assert len(buttons) == 7 and all(b.icon_custom_emoji_id for b in buttons)
            assert buttons[0].style == "primary"
            assert buttons[0].icon_custom_emoji_id == "5438349459199142834"
            assert buttons[1].icon_custom_emoji_id == "104"
            msg = bot.menu_text(lang, "<A>", 4200, 123)
            assert "&lt;A&gt;" in msg and "<blockquote>" in msg and "<code>123</code>" in msg
            assert "42" in msg and "tg-emoji" in msg
    with patch.dict(bot.MENU, text="<b>{name}</b> {username} {balance} {id} {lang} {wallet}"):
        msg = bot.menu_text("ru", "{balance}", 4200, 123, "test")
        assert "<b>{balance}</b>" in msg and "@test" in msg and "102" in msg
    print("Menu OK")


if __name__ == "__main__":
    asyncio.run(check())
