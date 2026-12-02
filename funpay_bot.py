"""
Телеграм-бот для FunPay.
Установка:  pip install aiogram FunPayAPI requests beautifulsoup4
Запуск:     python funpay_bot.py

Команды:
  /login           -> вход: логин, пароль (и 4 цифры карты, если FunPay попросит)
  /key             -> вход по golden_key, если при логине просит капчу
  /send <ник>      -> бот попросит прислать текст или фото, и отправит на FunPay
  (ответ реплаем на входящее уведомление — отправит ответ в тот же чат)
  Авто-ответ: при новом заказе бот пишет покупателю, выдаёт товар (если автовыдача)
  и просит подтвердить заказ. Покупатель может позвать тебя командой /owner.
  /orders          -> мои продажи (заказы): активные и завершённые
  /purchases       -> мои покупки: активные и завершённые
  /balance         -> баланс
  /cash            -> вывод средств
"""
import asyncio
import json
import os
import tempfile
import threading

import requests
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandObject
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import Message
from bs4 import BeautifulSoup
from FunPayAPI import Account, Runner
from FunPayAPI.updater.events import NewMessageEvent, NewOrderEvent

# ================== НАСТРОЙКИ ==================
BOT_TOKEN = "9284783871:AAGxtGYafhLApOg9RFD0foxwoJZjEJkpfko"
OWNER_FILE = "owner.txt"
OWNER_ID = int(open(OWNER_FILE).read().strip()) if os.path.exists(OWNER_FILE) else 0
SESSION_FILE = "session.txt"            # сюда сохраняется golden_key после входа (пароль НЕ хранится)
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"

# ---------- АВТОВЫДАЧА ----------
# match   — слово из названия лота (регистр не важен)
# mode    — "auto": бот сам выдаёт товар; "manual": только приветствие + уведомление тебе
# text    — что отправить покупателю (для гайдов, ссылок и т.п.)
# stock   — (необязательно) файл с товарами, по одному в строке: каждый заказ получает следующую строку
GOODS = [
    {"match": "гайд", "mode": "auto", "text": "Вот ваш гайд: https://example.com/guide"},
    {"match": "аккаунт", "mode": "auto", "stock": "stock_accounts.txt"},
]
DEFAULT_MODE = "manual"       # для лотов, которых нет в GOODS
OWNER_CALL = ("/owner", "/овнер", "/овер")
GREETING = ("Здравствуйте! Это бот для выдачи товара. "
            "Если хотите позвать владельца, напишите /owner.")
CONFIRM_TEXT = ("Пожалуйста, после проверки подтвердите выполнение заказа и оставьте отзыв: "
                "https://funpay.com/orders/{oid}/")
# ===============================================

bot = Bot(BOT_TOKEN)
dp = Dispatcher()

acc: Account | None = None
GOLDEN_KEY = ""
listener_started = False
login_tmp: dict[int, dict] = {}                   # временные данные входа

pending_target: dict[int, tuple[int, str]] = {}   # tg user -> (funpay chat_id, ник)
notif_map: dict[int, int] = {}                    # id сообщения бота -> funpay chat_id
loop: asyncio.AbstractEventLoop | None = None


def owner_only(m: Message) -> bool:
    return bool(m.from_user) and m.from_user.id == OWNER_ID


@dp.message(Command("start"))
async def cmd_start(m: Message):
    global OWNER_ID
    if OWNER_ID == 0:                       # первый, кто нажал /start, становится владельцем
        OWNER_ID = m.from_user.id
        with open(OWNER_FILE, "w") as f:
            f.write(str(OWNER_ID))
        return await m.answer("👑 Ты владелец бота. Войди в FunPay: /login")
    if m.from_user.id == OWNER_ID:
        return await m.answer("Команды: /login /key /send /orders /purchases /balance /cash")



# ---------- вход ----------
class Auth(StatesGroup):
    login = State()
    password = State()
    card = State()


def activate(golden_key: str):
    """Включает аккаунт и запускает приём сообщений."""
    global acc, GOLDEN_KEY, listener_started
    GOLDEN_KEY = golden_key
    acc = Account(golden_key, user_agent=USER_AGENT)
    acc.get()
    with open(SESSION_FILE, "w") as f:
        f.write(golden_key)
    if not listener_started:
        listener_started = True
        threading.Thread(target=funpay_listener, daemon=True).start()


def fp_login(login: str, password: str):
    """Возвращает ('ok', golden_key) | ('card', session) | ('error', текст)."""
    s = requests.Session()
    s.headers["User-Agent"] = USER_AGENT
    r = s.get("https://funpay.com/", timeout=20)
    body = BeautifulSoup(r.text, "html.parser").find("body")
    csrf = json.loads(body["data-app-data"])["csrf-token"]
    r = s.post("https://funpay.com/account/login",
               data={"csrf_token": csrf, "login": login, "password": password,
                     "golden_key": "", "g-recaptcha-response": ""},
               headers={"X-Requested-With": "XMLHttpRequest"}, timeout=20)
    if s.cookies.get("golden_key"):
        return "ok", s.cookies.get("golden_key")
    text = r.text.lower()
    if "карт" in text:                       # FunPay просит последние 4 цифры карты
        return "card", s
    if "captcha" in text or "капч" in text:
        return "error", "FunPay просит капчу. Войди в браузере и пришли /key"
    return "error", "Не удалось войти (неверный логин/пароль?)"


def fp_card(session: requests.Session, digits: str):
    """
    Отправка 4 цифр карты. Точный запрос у FunPay не публичный:
    1) Войди в браузере, дойди до шага с вводом 4 цифр, открой DevTools -> Network.
    2) Отправь цифры и скопируй этот POST (URL и поля).
    3) Подставь сюда, например: session.post(URL, data={..., "digits": digits})
    После успеха в session.cookies появится golden_key.
    """
    raise NotImplementedError("Вставь сюда запрос шага с 4 цифрами карты (см. комментарий)")


@dp.message(Command("login"), owner_only)
async def cmd_login(m: Message, state: FSMContext):
    await state.set_state(Auth.login)
    await m.answer("🔐 Вход в FunPay.\nВведи логин:")


@dp.message(StateFilter(Auth.login), owner_only)
async def auth_login(m: Message, state: FSMContext):
    login_tmp[m.from_user.id] = {"login": m.text.strip()}
    await state.set_state(Auth.password)
    await m.answer("Теперь пароль (сообщение я сразу удалю):")


@dp.message(StateFilter(Auth.password), owner_only)
async def auth_password(m: Message, state: FSMContext):
    password = m.text
    await m.delete()
    data = login_tmp.get(m.from_user.id, {})
    try:
        kind, val = await asyncio.to_thread(fp_login, data.get("login", ""), password)
    except Exception as e:
        await state.clear()
        return await m.answer(f"❌ Ошибка входа: {e}")
    if kind == "ok":
        await asyncio.to_thread(activate, val)
        login_tmp.pop(m.from_user.id, None)
        await state.clear()
        await m.answer(f"✅ Вошёл как {acc.username}")
    elif kind == "card":
        data["session"] = val
        await state.set_state(Auth.card)
        await m.answer("FunPay просит последние 4 цифры карты. Пришли их:")
    else:
        await state.clear()
        await m.answer(f"❌ {val}")


@dp.message(StateFilter(Auth.card), owner_only)
async def auth_card(m: Message, state: FSMContext):
    digits = (m.text or "").strip()
    await m.delete()
    if not (digits.isdigit() and len(digits) == 4):
        return await m.answer("Нужны ровно 4 цифры. Ещё раз:")
    data = login_tmp.get(m.from_user.id, {})
    try:
        await asyncio.to_thread(fp_card, data["session"], digits)
        key = data["session"].cookies.get("golden_key")
        if not key:
            raise RuntimeError("golden_key не получен")
        await asyncio.to_thread(activate, key)
        await m.answer(f"✅ Вошёл как {acc.username}")
    except NotImplementedError as e:
        await m.answer(f"⚠️ {e}")
    except Exception as e:
        await m.answer(f"❌ {e}")
    login_tmp.pop(m.from_user.id, None)
    await state.clear()


@dp.message(Command("key"), owner_only)
async def cmd_key(m: Message, command: CommandObject):
    key = (command.args or "").strip()
    await m.delete()
    if not key:
        return await m.answer("Использование: /key golden_key")
    try:
        await asyncio.to_thread(activate, key)
        await m.answer(f"✅ Вошёл как {acc.username}")
    except Exception as e:
        await m.answer(f"❌ Неверный ключ: {e}")


def need_login(m: Message) -> bool:
    return acc is None


# ---------- входящие с FunPay ----------
def find_good(description: str):
    d = (description or "").lower()
    for g in GOODS:
        if g["match"].lower() in d:
            return g
    return None


def take_from_stock(path: str):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as f:
        lines = [l.rstrip("\n") for l in f if l.strip()]
    if not lines:
        return None
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines[1:]) + ("\n" if len(lines) > 1 else ""))
    return lines[0]


def tg_text(text: str):
    asyncio.run_coroutine_threadsafe(bot.send_message(OWNER_ID, text), loop)


def handle_new_order(order):
    oid = str(order.id).lstrip("#")
    buyer = order.buyer_username
    chat = acc.get_chat_by_name(buyer, True)
    chat_id = chat.id
    good = find_good(order.description)
    acc.send_message(chat_id, GREETING)

    if good and good.get("mode", DEFAULT_MODE) == "auto":
        parts = []
        if good.get("text"):
            parts.append(good["text"])
        if good.get("stock"):
            item = take_from_stock(good["stock"])
            if item is None:
                acc.send_message(chat_id, "Товар временно закончился, владелец скоро свяжется с вами.")
                return tg_text(f"⚠️ Заказ #{oid} ({buyer}): склад пуст, выдай вручную!")
            parts.append(item)
        acc.send_message(chat_id, "Ваш товар:\n" + "\n".join(parts))
        acc.send_message(chat_id, CONFIRM_TEXT.format(oid=oid))
        tg_text(f"✅ Заказ #{oid} ({buyer}): {order.description}\nТовар выдан автоматически.")
    else:
        acc.send_message(chat_id, "Владелец скоро выдаст ваш товар вручную.")
        tg_text(f"🛍 Новый заказ #{oid} ({buyer}): {order.description}\nВыдай вручную (автовыдача не настроена).")


def funpay_listener():
    runner = Runner(acc)
    for event in runner.listen(requests_delay=4):
        try:
            if isinstance(event, NewOrderEvent):
                handle_new_order(event.order)
                continue
            if not isinstance(event, NewMessageEvent):
                continue
            msg = event.message
            if msg.author_id == acc.id:
                continue
            if (msg.text or "").strip().lower() in OWNER_CALL:
                acc.send_message(msg.chat_id, "Позвал владельца, он скоро ответит.")
                text = f"🔔 {msg.chat_name or msg.author} зовёт тебя!"
            else:
                text = f"💬 {msg.chat_name or msg.author}:\n{msg.text or ''}"
            asyncio.run_coroutine_threadsafe(notify(text, msg.chat_id, msg.image_link), loop)
        except Exception as e:
            tg_text(f"❌ Ошибка обработки события: {e}")


async def notify(text: str, chat_id: int, image_link: str | None):
    if image_link:
        sent = await bot.send_photo(OWNER_ID, image_link, caption=text[:1000])
    else:
        sent = await bot.send_message(OWNER_ID, text)
    notif_map[sent.message_id] = chat_id


# ---------- отправка на FunPay ----------
@dp.message(Command("send"), owner_only)
async def cmd_send(m: Message, command: CommandObject):
    if acc is None:
        return await m.answer("Сначала войди: /login")
    nick = (command.args or "").strip()
    if not nick:
        return await m.answer("Использование: /send ник\nПотом пришли текст или фото.")
    try:
        chat = await asyncio.to_thread(acc.get_chat_by_name, nick, True)
    except Exception as e:
        return await m.answer(f"Не нашёл чат с «{nick}»: {e}")
    if not chat:
        return await m.answer(f"Чат с «{nick}» не найден.")
    pending_target[m.from_user.id] = (chat.id, nick)
    await m.answer(f"Ок, пиши текст или кидай фото — отправлю «{nick}».")


@dp.message(F.reply_to_message, owner_only)
async def reply_to_notification(m: Message):
    chat_id = notif_map.get(m.reply_to_message.message_id)
    if chat_id is None:
        return
    await deliver(m, chat_id, "чат")


@dp.message(F.photo | F.text, owner_only)
async def plain_message(m: Message):
    if m.text and m.text.startswith("/"):
        return
    target = pending_target.get(m.from_user.id)
    if not target:
        return
    await deliver(m, target[0], target[1])


async def deliver(m: Message, chat_id: int, name: str):
    try:
        if m.photo:
            f = await bot.get_file(m.photo[-1].file_id)
            path = os.path.join(tempfile.gettempdir(), f"{f.file_unique_id}.jpg")
            await bot.download_file(f.file_path, path)
            await asyncio.to_thread(acc.send_image, chat_id, path)
            if m.caption:
                await asyncio.to_thread(acc.send_message, chat_id, m.caption)
        else:
            await asyncio.to_thread(acc.send_message, chat_id, m.text)
        await m.answer(f"✅ Отправлено ({name})")
    except Exception as e:
        await m.answer(f"❌ Ошибка: {e}")


# ---------- заказы / покупки ----------
def parse_orders(url: str, limit: int = 15):
    r = requests.get(url, cookies={"golden_key": GOLDEN_KEY},
                     headers={"User-Agent": USER_AGENT}, timeout=20)
    soup = BeautifulSoup(r.text, "html.parser")
    rows = []
    for a in soup.select("a.tc-item")[:limit]:
        g = lambda sel: (a.select_one(sel).get_text(" ", strip=True) if a.select_one(sel) else "")
        rows.append({
            "id": g(".tc-order"),
            "date": g(".tc-date-time"),
            "desc": g(".order-desc div") or g(".order-desc"),
            "who": g(".media-user-name"),
            "status": g(".tc-status"),
            "price": g(".tc-seller-sum") or g(".tc-price"),
        })
    return rows


def format_orders(rows):
    done = [r for r in rows if "закрыт" in r["status"].lower() or "заверш" in r["status"].lower()]
    active = [r for r in rows if r not in done]
    def block(title, items):
        if not items:
            return f"{title}: пусто"
        lines = [f"{r['id']} · {r['status']} · {r['price']}\n   {r['desc'][:60]} — {r['who']} ({r['date']})" for r in items]
        return f"{title}:\n" + "\n".join(lines)
    return block("🟡 Незавершённые", active) + "\n\n" + block("✅ Завершённые", done)


@dp.message(Command("orders"), owner_only)
async def cmd_orders(m: Message):
    if acc is None:
        return await m.answer("Сначала войди: /login")
    rows = await asyncio.to_thread(parse_orders, "https://funpay.com/orders/trade")
    await m.answer("📦 Мои продажи\n\n" + format_orders(rows))


@dp.message(Command("purchases"), owner_only)
async def cmd_purchases(m: Message):
    if acc is None:
        return await m.answer("Сначала войди: /login")
    rows = await asyncio.to_thread(parse_orders, "https://funpay.com/orders/")
    await m.answer("🛒 Мои покупки\n\n" + format_orders(rows))


@dp.message(Command("balance"), owner_only)
async def cmd_balance(m: Message):
    if acc is None:
        return await m.answer("Сначала войди: /login")
    await asyncio.to_thread(acc.get)
    await m.answer(f"💰 Баланс: {acc.total_balance} {getattr(acc, 'currency', '')}\n"
                   f"Активных продаж: {acc.active_sales} | покупок: {acc.active_purchases}")


# ---------- вывод ----------
def funpay_withdraw() -> str:
    """
    У FunPay нет публичного метода вывода, поэтому здесь запрос нужно подставить вручную:
    1) Открой funpay.com/account/balance, нажми «Вывести», открой DevTools -> Network.
    2) Подтверди вывод и скопируй POST-запрос (URL и поля формы).
    3) Подставь их ниже. Карта у тебя уже привязана, так что хватит суммы и csrf.
    """
    raise NotImplementedError("Вставь сюда запрос вывода из DevTools (см. комментарий выше)")


@dp.message(Command("cash"), owner_only)
async def cmd_cash(m: Message):
    if acc is None:
        return await m.answer("Сначала войди: /login")
    try:
        result = await asyncio.to_thread(funpay_withdraw)
        await m.answer(f"💸 {result}")
    except NotImplementedError as e:
        await m.answer(f"⚠️ {e}")
    except Exception as e:
        await m.answer(f"❌ Не удалось вывести: {e}")


async def main():
    global loop
    loop = asyncio.get_running_loop()
    if os.path.exists(SESSION_FILE):
        try:
            await asyncio.to_thread(activate, open(SESSION_FILE).read().strip())
        except Exception:
            pass
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
