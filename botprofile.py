"""Профиль бота: название, короткое описание, описание и команды на 6 языках.

Бот выставляет их сам при запуске (setMyName / setMyShortDescription /
setMyDescription / setMyCommands) — и только если текст изменился, потому
что Telegram ограничивает частоту этих вызовов.

В описаниях нет эмодзи: премиум-эмодзи Telegram там не поддерживает,
а обычные в этом боте запрещены.

Картинки для BotFather лежат в assets/brand/ (см. BOTFATHER.md):
avatar_1024.png — аватарка, description_640x360.jpg — картинка над
описанием, miniapp_640x360.jpg — превью Mini App.
"""
from __future__ import annotations

import logging

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError
from aiogram.types import BotCommand, BotCommandScopeChat

import config

log = logging.getLogger("numbers.profile")

NAME = "Solutions Numbers"

#: Короткое описание — видно в профиле бота и при пересылке ссылки (до 120 символов).
SHORT = {
    "ru": "Солик на связи. Проверяйте баланс, следите за заказами и пишите в поддержку прямо в Mini App.",
    "en": "Solik is here. Check your balance, track orders and contact support in the Mini App.",
    "es": "Solik está aquí. Consulta tu saldo, revisa tus pedidos y contacta con soporte en la Mini App.",
    "ar": "سوليك معك. راجع رصيدك وتابع طلباتك وتواصل مع الدعم من التطبيق المصغر.",
    "hi": "सोलिक आपके साथ है। मिनी ऐप में बैलेंस देखें, ऑर्डर ट्रैक करें और सहायता लें।",
    "zh": "Solik 在线。查看余额、跟踪订单或联系小程序客服。",
}

LONG = {
    "ru": "Привет, я Солик!\n\nВ «Покупках» можно посмотреть статус заказа, а в «Кошельке» — баланс и историю операций.\n\nЕсли что-то пошло не так, откройте заказ и нажмите «Проблема с заказом». Укажите номер заказа. Пароли и коды входа никому не отправляйте.",
    "en": "Hi, I’m Solik!\n\nCheck your order status in Purchases and your balance and transaction history in Wallet.\n\nNeed help? Open the order and select Order issue. Share only your order number. Never send passwords or login codes.",
    "es": "¡Hola, soy Solik!\n\nConsulta tus pedidos en Compras y tu saldo y movimientos en Billetera.\n\nSi necesitas ayuda, abre el pedido y pulsa «Problema con el pedido». Indica solo el número de pedido. Nunca compartas contraseñas ni códigos de acceso.",
    "ar": "مرحبًا، أنا سوليك!\n\nتابع حالة طلباتك في المشتريات وراجع رصيدك وسجل العمليات في المحفظة.\n\nللمساعدة، افتح الطلب واختر «مشكلة في الطلب». أرسل رقم الطلب فقط. لا تشارك كلمات المرور أو رموز الدخول.",
    "hi": "नमस्ते, मैं सोलिक हूँ!\n\nखरीदारी में ऑर्डर की स्थिति और वॉलेट में बैलेंस व लेनदेन का इतिहास देखें।\n\nमदद के लिए ऑर्डर खोलें और «ऑर्डर में समस्या» चुनें। केवल ऑर्डर नंबर भेजें। पासवर्ड या लॉगिन कोड कभी साझा न करें।",
    "zh": "你好，我是 Solik！\n\n在购买记录中查看订单状态，在钱包中查看余额和交易记录。\n\n需要帮助？打开订单并选择「订单问题」。只需提供订单编号，请勿发送密码或登录验证码。",
}

#: Команды в меню «/» для всех.
COMMANDS = {
    "ru": [("start", "Главное меню"), ("terms", "Условия использования"), ("privacy", "Политика конфиденциальности")],
    "en": [("start", "Main menu"), ("terms", "Terms of Use"), ("privacy", "Privacy Policy")],
    "es": [("start", "Menú principal"), ("terms", "Términos de uso"), ("privacy", "Política de privacidad")],
    "ar": [("start", "القائمة الرئيسية"), ("terms", "شروط الاستخدام"), ("privacy", "سياسة الخصوصية")],
    "hi": [("start", "मुख्य मेनू"), ("terms", "उपयोग की शर्तें"), ("privacy", "गोपनीयता नीति")],
    "zh": [("start", "主菜单"), ("terms", "使用条款"), ("privacy", "隐私政策")],
}
#: Дополнительно у админов в меню «/».
ADMIN_COMMANDS = [("admin", "Админ-панель"), ("lzt", "Проверить LZT: токен, баланс, лоты"), ("lzt_code", "Код входа по заказу: ответ LZT"), ("backup", "Копия базы файлом"),
                  ("emoji_list", "Премиум-эмодзи: что найдено")]


def _check() -> None:
    for lang, s in SHORT.items():
        assert len(s.format(m="12.5")) <= 120, f"short {lang}: {len(s)}"
    for lang, s in LONG.items():
        assert len(s) <= 512, f"long {lang}: {len(s)}"


_check()


#: Наценка, с которой описание выставлено в последний раз.
APPLIED = {"m": ""}


async def refresh(bot: Bot) -> None:
    """Наценку поменяли в админке — обновляем описание бота (раз в цикл воркера)."""
    if APPLIED["m"] != config.markup_pct():
        await apply(bot)


async def apply(bot: Bot) -> None:
    """Выставляет профиль бота. Ошибки не роняют запуск — только пишутся в лог."""
    APPLIED["m"] = config.markup_pct()
    for lang in [None, *SHORT]:
        key = lang or "en"            # без языка — английский, для всех остальных языков мира
        code = lang or ""
        try:
            short = SHORT[key].format(m=config.markup_pct())
            if (await bot.get_my_short_description(language_code=code)).short_description != short:
                await bot.set_my_short_description(short_description=short, language_code=code)
            if (await bot.get_my_description(language_code=code)).description != LONG[key]:
                await bot.set_my_description(description=LONG[key], language_code=code)
            await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in COMMANDS[key]],
                                      language_code=code or None)
        except TelegramAPIError as exc:
            log.warning("профиль бота (%s): %s", key, exc)
    try:
        if (await bot.get_my_name()).name != NAME:
            await bot.set_my_name(name=NAME)
    except TelegramAPIError as exc:
        log.warning("имя бота: %s", exc)
    admin_cmds = [BotCommand(command=c, description=d) for c, d in COMMANDS["ru"] + ADMIN_COMMANDS]
    for aid in config.ADMIN_IDS:
        try:
            await bot.set_my_commands(admin_cmds, scope=BotCommandScopeChat(chat_id=aid))
        except TelegramAPIError as exc:
            log.debug("команды админа %s: %s", aid, exc)
