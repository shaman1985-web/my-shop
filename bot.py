import asyncio
import logging
import re
import os
import math
import sqlite3
from aiogram import Bot, Dispatcher, Router, F
from aiogram.enums import ParseMode
from aiogram.types import (
    Message, CallbackQuery, ReplyKeyboardMarkup, KeyboardButton,
    InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
)
from aiogram.fsm.strategy import FSMStrategy
from aiogram.filters import Command, BaseFilter
from aiogram.client.default import DefaultBotProperties

# ============ OPTIONAL: LLaMA for consultant ============
llm = None
try:
    from llama_cpp import Llama
    llm = Llama(model_path=os.path.join(os.getcwd(), "models", "openchat.gguf"))
except Exception as e:
    llm = None
    logging.warning(f"LLM не загружена (это не ошибка): {e}")

# ============ SETTINGS ============
API_TOKEN = '8111990921:AAG83nHEOlxIH88O8jzFPB03WFZBC3h_53o'  # <-- твой токен
ADMIN_ID = 6181665867                                         # <-- твой ID
DB_PATH = os.path.join(os.getcwd(), "shop.db")
IMAGES_DIR = os.path.join(os.getcwd(), "images")
QR_PATH = os.path.join(os.getcwd(), "qr.png")
PAGE_SIZE = 8
SEARCH_LIMIT = 10

logging.basicConfig(level=logging.INFO)

# ============ BOT / DISPATCHER / ROUTERS (order matters) ============
bot = Bot(token=API_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(fsm_strategy=FSMStrategy.CHAT)

# Create both routers BEFORE including them
router = Router(name="shop")          # магазин + общий
chat_router = Router(name="chat")     # живой чат

# Register routers
dp.include_router(chat_router)
dp.include_router(router)

# ============ STATE / MEMORY ============
user_cart: dict[int, dict] = {}        # {user_id: {"items": [], "phone": ""}}
user_mode: dict[int, str] = {}         # "shop" | "search" | "consult"

# live chat state
active_chats: dict[int, bool] = {}     # {user_id: True/False}
forward_map: dict[int, int] = {}       # {admin_message_id: user_id}

# ============ DB HELPERS ============
def fetchall(query, params=()):
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(query, params)
        rows = cur.fetchall()
        conn.close()
        return rows
    except sqlite3.OperationalError as e:
        logging.error(f"DB error: {e} — query={query} params={params}")
        return []

def fetchone(query, params=()):
    try:
        conn = sqlite3.connect(DB_PATH)
        cur = conn.cursor()
        cur.execute(query, params)
        row = cur.fetchone()
        conn.close()
        return row
    except sqlite3.OperationalError as e:
        logging.error(f"DB error: {e} — query={query} params={params}")
        return None

def get_categories():
    rows = fetchall("SELECT name FROM categories ORDER BY id")
    return [r[0] for r in rows] if rows else []

def get_subcategories(category_name):
    rows = fetchall("""
        SELECT s.name FROM subcategories s
        JOIN categories c ON c.id = s.category_id
        WHERE c.name = ?
        ORDER BY s.id
    """, (category_name,))
    return [r[0] for r in rows] if rows else []

def count_products(subcategory_name):
    row = fetchone("""
        SELECT COUNT(*) FROM products p
        JOIN subcategories s ON s.id = p.subcategory_id
        WHERE s.name = ?
    """, (subcategory_name,))
    return row[0] if row else 0

def get_products_page(subcategory_name, page=1, page_size=PAGE_SIZE):
    offset = (page - 1) * page_size
    rows = fetchall("""
        SELECT p.id, p.name, p.price, p.image, p.description
        FROM products p
        JOIN subcategories s ON s.id = p.subcategory_id
        WHERE s.name = ?
        ORDER BY p.id
        LIMIT ? OFFSET ?
    """, (subcategory_name, page_size, offset))
    return [
        {"id": r[0], "name": r[1], "price": r[2], "image": r[3], "description": r[4]}
        for r in rows
    ] if rows else []

def get_product_by_id(product_id):
    row = fetchone("SELECT id, name, price, image, description FROM products WHERE id = ?", (product_id,))
    return {"id": row[0], "name": row[1], "price": row[2], "image": row[3], "description": row[4]} if row else None

def search_products(query: str, limit=SEARCH_LIMIT):
    rows = fetchall("""
        SELECT id, name, price, image, description
        FROM products
        WHERE name LIKE ?
        ORDER BY id
        LIMIT ?
    """, (f"%{query}%", limit))
    return [{"id": r[0], "name": r[1], "price": r[2], "image": r[3], "description": r[4]} for r in rows] if rows else []

# ============ CONSULTANT (LLM) ============
user_history: dict[int, list[tuple[str, str]]] = {}

def get_ai_response(user_id: int, user_input: str) -> str:
    if llm is None:
        text = (user_input or "").strip()
        if not text:
            return "Задайте вопрос по товарам или рыбалке."
        return "Сейчас консультант недоступен. Могу подсказать по базе, задайте вопрос короче."

    try:
        user_history.setdefault(user_id, [])
        user_history[user_id].append(("user", user_input))
        if len(user_history[user_id]) > 10:
            user_history[user_id] = user_history[user_id][-10:]

        context = ""
        for role, t in user_history[user_id]:
            if role == "user":
                context += f"Покупатель спросил: {t}\n"
            else:
                context += f"Консультант ответил: {t}\n"

        prompt = (
            "Ты — консультант магазина рыболовных товаров в Telegram.\n"
            "❌ Не пиши за покупателя. ❌ Не придумывай вопросы.\n"
            "✅ Отвечай от лица консультанта, до 3 коротких предложений.\n"
            "✅ Только про рыбалку и товары.\n\n"
            f"{context}\n"
            "Теперь ответь как консультант:"
        )

        output = llm(prompt, max_tokens=120, temperature=0.4, repeat_penalty=1.3)
        text = (output.get("choices", [{}])[0].get("text") or "").strip()

        sentences = re.findall(r'[^.!?]+[.!?]', text)
        short_text = " ".join(sentences[:3]).strip()
        if short_text:
            user_history[user_id].append(("bot", short_text))
        return short_text or "⚠️ Ответ не получен."
    except Exception as e:
        logging.error(f"LLM error (id:{user_id}): {e}")
        return "⚠️ Ошибка при генерации ответа."

# ============ KEYBOARDS / UI ============
def get_reply_main_menu():
    cats = get_categories()
    all_buttons = (cats or []) + ["🔍 Поиск", "🛒 Корзина", "👨‍🔧 Консультант", "💬 Чат с админом"]
    rows = []
    for i in range(0, len(all_buttons), 2):
        row = [KeyboardButton(text=all_buttons[i])]
        if i + 1 < len(all_buttons):
            row.append(KeyboardButton(text=all_buttons[i + 1]))
        rows.append(row)
    return ReplyKeyboardMarkup(keyboard=rows, resize_keyboard=True)

async def show_product(user_id: int, product: dict, extra_text: str=""):
    caption = f"📌 {product['name']}\n💰 Цена: {product['price']} сом"
    if product.get("description"):
        caption += f"\n📝 {product['description']}"
    if extra_text:
        caption += f"\n{extra_text}"

    sent_ok = False
    if product.get("image"):
        img_path = os.path.join(IMAGES_DIR, product["image"])
        if os.path.exists(img_path):
            try:
                await bot.send_photo(user_id, photo=FSInputFile(img_path), caption=caption)
                sent_ok = True
            except Exception as e:
                logging.error(f"Ошибка отправки фото {img_path}: {e}")
    if not sent_ok:
        await bot.send_message(user_id, caption)

def nav_kb_for_sub(subcat, page, total, page_size=PAGE_SIZE):
    pages = max(1, math.ceil(total / page_size))
    buttons = []
    row = []
    if page > 1:
        row.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"sub:{subcat}|{page-1}"))
    row.append(InlineKeyboardButton(text=f"{page}/{pages}", callback_data="noop"))
    if page < pages:
        row.append(InlineKeyboardButton(text="Вперёд ▶️", callback_data=f"sub:{subcat}|{page+1}"))
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text="⬅️ В главное меню", callback_data="back")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)

# ============ FILTERS to separate shop vs chat ============
class IsChatActive(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        return bool(active_chats.get(message.from_user.id))

class IsNotChatActive(BaseFilter):
    async def __call__(self, message: Message) -> bool:
        return not bool(active_chats.get(message.from_user.id))

# ============ CHAT WITH ADMIN (two-way) ============
@chat_router.message(F.text == "💬 Чат с админом")
async def start_chat_with_admin(message: Message):
    user_id = message.from_user.id
    active_chats[user_id] = True
    await message.answer(
        "📩 Вы подключены к чату с админом.\n"
        "Пишите сюда сообщения — я их перешлю.\n"
        "Чтобы выйти, нажмите «⬅️ Выйти из чата».",
        reply_markup=ReplyKeyboardMarkup(
            keyboard=[[KeyboardButton(text="⬅️ Выйти из чата")]],
            resize_keyboard=True
        )
    )
    try:
        await bot.send_message(ADMIN_ID, f"👤 Пользователь <code>{user_id}</code> вошёл в чат.", parse_mode="HTML")
    except Exception as e:
        logging.error(f"Не удалось уведомить админа о входе: {e}")

@chat_router.message(F.text == "⬅️ Выйти из чата")
async def exit_chat(message: Message):
    user_id = message.from_user.id
    active_chats[user_id] = False
    await message.answer("❌ Чат завершён. Вы вернулись в магазин.", reply_markup=get_reply_main_menu())
    try:
        await bot.send_message(ADMIN_ID, f"🚪 Пользователь <code>{user_id}</code> вышел из чата.", parse_mode="HTML")
    except Exception as e:
        logging.error(f"Не удалось уведомить админа о выходе: {e}")

# forward ANY content from user -> admin, only when chat active
@chat_router.message(IsChatActive())
async def forward_to_admin(message: Message):
    user_id = message.from_user.id
    try:
        # Сначала заголовок-карточка юзера
        sent_head = await bot.send_message(
            ADMIN_ID,
            f"📩 Сообщение от <a href='tg://user?id={user_id}'>пользователя</a>\n🆔 <code>{user_id}</code>",
            parse_mode="HTML"
        )
        # Затем пересылаем контент и запоминаем связь
        fwd = await bot.copy_message(chat_id=ADMIN_ID, from_chat_id=user_id, message_id=message.message_id, reply_to_message_id=sent_head.message_id)
        forward_map[fwd.message_id] = user_id
        await message.answer("✅ Передано администратору.")
    except Exception as e:
        logging.error(f"Ошибка пересылки админу: {e}")
        await message.answer("⚠️ Не удалось передать сообщение администратору.")

# admin -> user (reply only)
@chat_router.message(F.reply_to_message)
async def admin_reply(message: Message):
    if message.from_user.id != ADMIN_ID:
        return  # только админ
    try:
        src = message.reply_to_message.message_id
        target_user = forward_map.get(src)
        if not target_user:
            await message.answer("⚠️ Не найден получатель (ответьте реплаем на сообщение клиента).")
            return
        await bot.copy_message(chat_id=target_user, from_chat_id=ADMIN_ID, message_id=message.message_id)
        await message.answer("✅ Отправлено клиенту.")
    except Exception as e:
        logging.error(f"Ошибка ответа клиенту: {e}")
        await message.answer("⚠️ Не удалось отправить клиенту.")

# ============ SHOP / SEARCH / CART / PAYMENT ============
@router.message(Command("start"))
async def handle_start(message: Message):
    user_id = message.from_user.id
    user_mode[user_id] = "shop"
    user_cart[user_id] = {"items": [], "phone": ""}
    active_chats[user_id] = False
    await message.answer("📦 Добро пожаловать! Выберите категорию:", reply_markup=get_reply_main_menu())

# Поиск
@router.message(IsNotChatActive(), F.text == "🔍 Поиск")
async def handle_search_request(message: Message):
    user_mode[message.from_user.id] = "search"
    await message.answer("🔎 Введите название товара для поиска:")

# ================= КОРЗИНА =================

@router.message(IsNotChatActive(), F.text == "🛒 Корзина")
async def handle_cart(message: Message):
    user_id = message.from_user.id
    cart = user_cart.get(user_id, {}).get("items", [])
    if not cart:
        await message.answer("🛒 Ваша корзина пуста.")
        return

    total = sum(item["price"] for item in cart)
    text = "\n".join([f"{i+1}. {item['name']} — {item['price']} сом"
                      for i, item in enumerate(cart)])

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Оплатить", callback_data="pay")],
        [InlineKeyboardButton(text="🗑 Удалить товар", callback_data="remove_menu")],
        [InlineKeyboardButton(text="🔄 Очистить корзину", callback_data="clear_cart")],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")]
    ])

    await message.answer(
        f"🧾 В корзине:\n{text}\n\n💰 Итого: {total} сом",
        reply_markup=kb
    )


# Меню удаления товаров
@router.callback_query(F.data == "remove_menu")
async def handle_remove_menu(callback_query: CallbackQuery):
    user_id = callback_query.from_user.id
    cart = user_cart.get(user_id, {}).get("items", [])
    if not cart:
        await bot.send_message(user_id, "🛒 Корзина пуста.")
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=f"❌ {item['name']} — {item['price']} сом",
                                  callback_data=f"remove:{i}")]
            for i, item in enumerate(cart)
        ] + [[InlineKeyboardButton(text="⬅️ Назад", callback_data="back")]]
    )

    await bot.send_message(user_id, "Выберите товар для удаления:", reply_markup=kb)


# Удаление конкретного товара
@router.callback_query(F.data.startswith("remove:"))
async def handle_remove_item(callback_query: CallbackQuery):
    user_id = callback_query.from_user.id
    idx = int(callback_query.data.split(":", 1)[1])
    cart = user_cart.get(user_id, {}).get("items", [])

    if 0 <= idx < len(cart):
        removed = cart.pop(idx)
        await bot.send_message(user_id, f"✅ Удалено: {removed['name']}")
    else:
        await bot.send_message(user_id, "⚠️ Ошибка: товар не найден.")

    # пересобираем корзину
    await handle_cart(callback_query.message)


# Очистка корзины
@router.callback_query(F.data == "clear_cart")
async def handle_clear_cart(callback_query: CallbackQuery):
    user_id = callback_query.from_user.id
    user_cart.setdefault(user_id, {"items": [], "phone": ""})["items"] = []
    await bot.send_message(user_id, "🧹 Корзина очищена.")


# --- Оплата: сразу выдаём QR ---
@router.callback_query(F.data == "pay")
async def handle_payment(callback_query: CallbackQuery):
    user_id = callback_query.from_user.id
    cart = user_cart.get(user_id, {}).get("items", [])
    total = sum(item["price"] for item in cart)

    qr_path = os.path.join(os.getcwd(), "qr.png")
    if not os.path.exists(qr_path):
        await callback_query.message.answer("⚠️ QR-код не найден. Положите qr.png рядом с bot.py")
        return

    qr_file = FSInputFile(qr_path)
    await callback_query.message.answer_photo(
        photo=qr_file,
        caption=f"📷 Отсканируйте QR-код для оплаты\n\n💳 Сумма: {total} сом\n\nПосле оплаты отправьте скриншот чека."
    )


# --- Приём чека ---
@router.message(F.photo | F.document)
async def handle_payment_check(message: Message):
    try:
        user_id = message.from_user.id
        ADMIN_ID = 6181665867  # твой ID
        os.makedirs("checks", exist_ok=True)

        if message.photo:
            file_id = message.photo[-1].file_id
        else:
            file_id = message.document.file_id

        file = await bot.get_file(file_id)
        local_path = f"checks/{user_id}_{file_id}.jpg"
        await bot.download_file(file.file_path, local_path)

        await message.answer("✅ Чек получен! Мы проверим и свяжемся с вами.", reply_markup=get_reply_main_menu())

        total = sum(item["price"] for item in user_cart.get(user_id, {}).get("items", []))
        caption = (
            f"🧾 Новый чек!\n"
            f"👤 Пользователь: {user_id}\n"
            f"💰 Сумма: {total} сом\n"
        )

        if message.photo:
            await bot.send_photo(ADMIN_ID, photo=file_id, caption=caption)
        else:
            await bot.send_document(ADMIN_ID, document=file_id, caption=caption)

    except Exception as e:
        logging.exception("Ошибка в handle_payment_check")
        await message.answer("⚠️ Не удалось принять чек. Попробуйте ещё раз.")


# Консультант (LLM)
@router.message(IsNotChatActive(), F.text == "👨‍🔧 Консультант")
async def handle_consultant(message: Message):
    user_mode[message.from_user.id] = "consult"
    await message.answer("🧠 Задайте вопрос по товарам или рыбалке. Я отвечу коротко и по делу.")

# Универсальный текстовый обработчик магазина
@router.message(IsNotChatActive(), F.text)
async def handle_text_input(message: Message):
    user_id = message.from_user.id
    text = (message.text or "").strip()
    mode = user_mode.get(user_id, "shop")

    # Категории
    cats = get_categories()
    if text in cats:
        subcats = get_subcategories(text)
        if not subcats:
            await message.answer("⚠️ Подкатегорий пока нет.")
            return
        kb = InlineKeyboardMarkup(inline_keyboard=[
            *[[InlineKeyboardButton(text=sub, callback_data=f"sub:{sub}|1")] for sub in subcats],
            [InlineKeyboardButton(text="⬅️ Назад", callback_data="back")]
        ])
        await message.answer(f"📂 {text}\nВыберите подкатегорию:", reply_markup=kb)
        return

    # Поиск
    if mode == "search":
        query = text
        results = search_products(query)
        if results:
            await message.answer(f"🔎 Найдено: {len(results)} (покажу до {SEARCH_LIMIT})")
            for item in results:
                await show_product(user_id, item)
                kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🛒 В корзину", callback_data=f"add:{item['id']}")]])
                await bot.send_message(user_id, "Выберите действие:", reply_markup=kb)
        else:
            await message.answer("⚠️ Ничего не найдено. Попробуйте другое название.")
        user_mode[user_id] = "shop"
        return

    # Консультант
    if mode == "consult":
        response = get_ai_response(user_id, text)
        await message.answer(response)
        return

    # По умолчанию
    await message.answer("⚠️ Не понимаю. Выберите категорию или нажмите «Консультант».", reply_markup=get_reply_main_menu())

# Подкатегория (пагинация)
@router.callback_query(F.data.startswith("sub:"))
async def handle_subcategory(callback_query: CallbackQuery):
    payload = callback_query.data.split(":", 1)[1]
    if "|" in payload:
        subcat, page_str = payload.split("|", 1)
        try:
            page = max(1, int(page_str))
        except ValueError:
            page = 1
    else:
        subcat, page = payload, 1

    total = count_products(subcat)
    if total == 0:
        await bot.send_message(callback_query.from_user.id, "⚠️ В этой подкатегории пока нет товаров.")
        return

    items = get_products_page(subcat, page)
    for item in items:
        await show_product(callback_query.from_user.id, item)
        kb_item = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🛒 В корзину", callback_data=f"add:{item['id']}")]])
        await bot.send_message(callback_query.from_user.id, "Выберите действие:", reply_markup=kb_item)

    nav = nav_kb_for_sub(subcat, page, total)
    await bot.send_message(callback_query.from_user.id, f"Страница {page} из {max(1, math.ceil(total / PAGE_SIZE))}", reply_markup=nav)

# Добавление в корзину
@router.callback_query(F.data.startswith("add:"))
async def handle_add_to_cart(callback_query: CallbackQuery):
    product_id = callback_query.data.split(":", 1)[1]
    user_id = callback_query.from_user.id
    item = get_product_by_id(product_id)
    if item:
        user_cart.setdefault(user_id, {"items": [], "phone": ""})["items"].append(item)
        await show_product(user_id, item, extra_text="✅ Добавлено в корзину!")

# Назад в главное меню
@router.callback_query(F.data == "back")
async def handle_back(callback_query: CallbackQuery):
    await bot.send_message(callback_query.from_user.id, "🔙 Возврат в главное меню.", reply_markup=get_reply_main_menu())

# Заглушка для noop
@router.callback_query(F.data == "noop")
async def handle_noop(callback_query: CallbackQuery):
    await callback_query.answer("")

# ============ ENTRYPOINT ============
if __name__ == "__main__":
    try:
        print("🤖 Бот запускается...")
        if not os.path.exists(DB_PATH):
            logging.warning(f"shop.db не найден по пути: {DB_PATH}. Создайте и заполните базу (db_init_populate.py).")
        if not get_categories():
            logging.warning("Категории пустые. Заполните базу (init_db + populate).")
        if not os.path.exists(IMAGES_DIR):
            logging.warning(f"Папка с фото не найдена: {IMAGES_DIR}. Создайте и положите картинки.")
        dp.run_polling(bot)
    except Exception as e:
        logging.error(f"❌ Ошибка запуска: {e}")
