#!/usr/bin/env python3
"""
Простой Telegram-бот для учёта расходов.
- SQLite база данных
- Inline-кнопки для всего управления
- 10 базовых категорий + возможность добавить свои
- Запуск: python bot.py
"""

import asyncio
import logging
import os
import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal

from aiogram import Bot, Dispatcher, F, Router, types
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)
from dotenv import load_dotenv

# ─── Конфигурация ───
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
if not BOT_TOKEN:
    raise RuntimeError("Укажи BOT_TOKEN в .env файле")

DB_PATH = "expenses.db"

# ─── База данных ───
DEFAULT_CATEGORIES = [
    "🍔 Еда",
    "🚌 Транспорт",
    "🛍 Покупки",
    "💊 Здоровье",
    "🎮 Развлечения",
    "🏠 Жильё/Коммуналка",
    "📚 Образование",
    "👕 Одежда",
    "🎁 Подарки/Благотворительность",
    "📦 Прочее",
]


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with closing(get_db()) as db:
        db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                name TEXT NOT NULL,
                is_default BOOLEAN DEFAULT 0,
                UNIQUE(user_id, name)
            );
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                category_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                comment TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (category_id) REFERENCES categories(id)
            );
            CREATE INDEX IF NOT EXISTS idx_expenses_user_date
                ON expenses(user_id, created_at DESC);
        """
        )
        # Добавляем дефолтные категории для каждого пользователя при первом запуске
        # (делается лениво в get_user_categories)


def ensure_user(db, user_id: int):
    db.execute(
        "INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,)
    )
    # Создаём дефолтные категории, если их нет
    existing = {
        row["name"]
        for row in db.execute(
            "SELECT name FROM categories WHERE user_id = ?", (user_id,)
        )
    }
    for cat in DEFAULT_CATEGORIES:
        if cat not in existing:
            db.execute(
                "INSERT INTO categories (user_id, name, is_default) VALUES (?, ?, 1)",
                (user_id, cat),
            )
    db.commit()


def get_user_categories(db, user_id: int) -> list[sqlite3.Row]:
    ensure_user(db, user_id)
    return db.execute(
        "SELECT id, name FROM categories WHERE user_id = ? ORDER BY is_default DESC, name",
        (user_id,),
    ).fetchall()


def add_category(db, user_id: int, name: str) -> int:
    cur = db.execute(
        "INSERT INTO categories (user_id, name, is_default) VALUES (?, ?, 0)",
        (user_id, name),
    )
    db.commit()
    return cur.lastrowid


def add_expense(db, user_id: int, category_id: int, amount: float, comment: str = ""):
    db.execute(
        "INSERT INTO expenses (user_id, category_id, amount, comment) VALUES (?, ?, ?, ?)",
        (user_id, category_id, amount, comment),
    )
    db.commit()


def get_expenses(db, user_id: int, limit: int = 50) -> list[sqlite3.Row]:
    return db.execute(
        """
        SELECT e.amount, e.comment, e.created_at, c.name as category
        FROM expenses e
        JOIN categories c ON c.id = e.category_id
        WHERE e.user_id = ?
        ORDER BY e.created_at DESC
        LIMIT ?
    """,
        (user_id, limit),
    ).fetchall()


def get_stats(db, user_id: int, days: int = 30) -> list[sqlite3.Row]:
    return db.execute(
        """
        SELECT c.name as category, SUM(e.amount) as total, COUNT(*) as count
        FROM expenses e
        JOIN categories c ON c.id = e.category_id
        WHERE e.user_id = ?
          AND e.created_at >= date('now', ?)
        GROUP BY c.id
        ORDER BY total DESC
    """,
        (user_id, f"-{days} days"),
    ).fetchall()


def get_total_today(db, user_id: int) -> float:
    row = db.execute(
        """
        SELECT COALESCE(SUM(amount), 0) as total
        FROM expenses
        WHERE user_id = ? AND date(created_at) = date('now')
    """,
        (user_id,),
    ).fetchone()
    return row["total"]


def get_total_month(db, user_id: int) -> float:
    row = db.execute(
        """
        SELECT COALESCE(SUM(amount), 0) as total
        FROM expenses
        WHERE user_id = ? AND strftime('%Y-%m', created_at) = strftime('%Y-%m', 'now')
    """,
        (user_id,),
    ).fetchone()
    return row["total"]


def delete_all_expenses(db, user_id: int) -> int:
    """Удаляет все расходы пользователя. Возвращает количество удалённых записей."""
    cur = db.execute("DELETE FROM expenses WHERE user_id = ?", (user_id,))
    db.commit()
    return cur.rowcount


# ─── Клавиатуры ───
def main_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="➕ Добавить расход", callback_data="add_expense"),
                InlineKeyboardButton(text="📋 История", callback_data="history"),
            ],
            [
                InlineKeyboardButton(text="📊 Статистика за месяц", callback_data="stats_month"),
                InlineKeyboardButton(text="📈 Статистика за 30 дней", callback_data="stats_30"),
            ],
            [
                InlineKeyboardButton(text="⚙️ Категории", callback_data="categories"),
            ],
        ]
    )


def categories_kb(categories: list[sqlite3.Row], page: int = 0, per_page: int = 8) -> InlineKeyboardMarkup:
    start = page * per_page
    end = start + per_page
    page_cats = categories[start:end]

    buttons = []
    for cat in page_cats:
        buttons.append(
            [InlineKeyboardButton(text=cat["name"], callback_data=f"cat_{cat['id']}")]
        )

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"cat_page_{page-1}"))
    if end < len(categories):
        nav.append(InlineKeyboardButton(text="▶️ Вперёд", callback_data=f"cat_page_{page+1}"))
    if nav:
        buttons.append(nav)

    buttons.append([InlineKeyboardButton(text="➕ Новая категория", callback_data="new_category")])
    buttons.append([InlineKeyboardButton(text="🔙 В меню", callback_data="main_menu")])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def expense_amount_kb(category_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="100₽", callback_data=f"amt_{category_id}_100"),
                InlineKeyboardButton(text="200₽", callback_data=f"amt_{category_id}_200"),
                InlineKeyboardButton(text="500₽", callback_data=f"amt_{category_id}_500"),
            ],
            [
                InlineKeyboardButton(text="1000₽", callback_data=f"amt_{category_id}_1000"),
                InlineKeyboardButton(text="2000₽", callback_data=f"amt_{category_id}_2000"),
                InlineKeyboardButton(text="💰 Своя сумма", callback_data=f"amt_{category_id}_custom"),
            ],
            [
                InlineKeyboardButton(text="🔙 К категориям", callback_data="categories"),
            ],
        ]
    )


def confirm_kb(category_id: int, amount: float) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Подтвердить", callback_data=f"confirm_{category_id}_{amount}"),
                InlineKeyboardButton(text="✏️ Добавить комментарий", callback_data=f"comment_{category_id}_{amount}"),
            ],
            [
                InlineKeyboardButton(text="🔙 Изменить сумму", callback_data=f"cat_{category_id}"),
            ],
        ]
    )


def history_kb(expenses: list[sqlite3.Row], page: int = 0, per_page: int = 10) -> InlineKeyboardMarkup:
    start = page * per_page
    end = start + per_page
    page_expenses = expenses[start:end]

    buttons = []
    for exp in page_expenses:
        dt = exp["created_at"][:16].replace("T", " ")
        comment = f" — {exp['comment']}" if exp["comment"] else ""
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"{dt} | {exp['category']} | {exp['amount']:.0f}₽{comment}",
                    callback_data="noop",
                )
            ]
        )

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="◀️ Назад", callback_data=f"hist_page_{page-1}"))
    if end < len(expenses):
        nav.append(InlineKeyboardButton(text="▶️ Вперёд", callback_data=f"hist_page_{page+1}"))
    if nav:
        buttons.append(nav)

    # Кнопка удаления всей истории
    buttons.append([InlineKeyboardButton(text="🗑 Удалить всю историю", callback_data="delete_history_confirm")])
    buttons.append([InlineKeyboardButton(text="🔙 В меню", callback_data="main_menu")])

    return InlineKeyboardMarkup(inline_keyboard=buttons)


def delete_history_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Да, удалить всё", callback_data="delete_history_yes"),
                InlineKeyboardButton(text="❌ Отмена", callback_data="history"),
            ],
        ]
    )


def stats_kb(stats: list[sqlite3.Row], period: str) -> InlineKeyboardMarkup:
    buttons = []
    total = sum(row["total"] for row in stats)
    for row in stats:
        pct = (row["total"] / total * 100) if total else 0
        buttons.append(
            [
                InlineKeyboardButton(
                    text=f"{row['category']}: {row['total']:.0f}₽ ({pct:.0f}%) ×{row['count']}",
                    callback_data="noop",
                )
            ]
        )
    buttons.append([InlineKeyboardButton(text=f"💸 Итого: {total:.0f}₽", callback_data="noop")])
    buttons.append([InlineKeyboardButton(text="🔙 В меню", callback_data="main_menu")])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


# ─── FSM ───
class AddExpense(StatesGroup):
    waiting_amount = State()
    waiting_comment = State()
    waiting_category = State()  # Новое состояние: ждём выбор категории после текстового ввода


class NewCategory(StatesGroup):
    waiting_name = State()


# ─── Роутер ───
router = Router()


@router.message(CommandStart())
async def cmd_start(message: types.Message):
    with closing(get_db()) as db:
        ensure_user(db, message.from_user.id)
    await message.answer(
        "👋 Привет! Я бот для учёта расходов.\n\n"
        "Можешь писать расходы текстом: «кофе 300», «такси 1000»\n"
        "Последняя цифра — сумма, остальное — название/комментарий.\n"
        "Потом выбери категорию кнопкой.",
        reply_markup=main_kb(),
    )


# ─── Парсинг текстового ввода: «название сумма» ───
async def parse_expense_text(text: str):
    """
    Парсит текст вроде «кофе 300» или «такси 1000 руб».
    Возвращает (comment, amount) или None если не распознано.
    """
    text = text.strip()
    if not text:
        return None

    # Ищем последнее число в строке (сумма)
    import re
    numbers = re.findall(r'\d+(?:[.,]\d+)?', text)
    if not numbers:
        return None

    amount_str = numbers[-1].replace(',', '.')
    try:
        amount = float(amount_str)
    except ValueError:
        return None

    if amount <= 0:
        return None

    # Всё, что перед последним числом — это комментарий/название
    # Находим позицию последнего числа
    last_num_pos = text.rfind(numbers[-1])
    comment = text[:last_num_pos].strip().rstrip(' ,.;:')
    # Если комментарий пустой, используем дефолт
    if not comment:
        comment = "Расход"

    return comment, amount


@router.message(F.text & ~F.text.startswith("/"))
async def handle_expense_text(message: types.Message, state: FSMContext):
    """Обрабатывает текстовые сообщения в формате «название сумма»"""
    parsed = await parse_expense_text(message.text)
    if not parsed:
        # Не похоже на расход — игнорируем или показываем меню
        return

    comment, amount = parsed

    with closing(get_db()) as db:
        cats = get_user_categories(db, message.from_user.id)

    # Сохраняем сумму и комментарий в состоянии, ждём выбор категории
    await state.update_data(amount=amount, comment=comment)
    await state.set_state(AddExpense.waiting_category)

    await message.answer(
        f"📝 Расход: {comment}\n💰 Сумма: {amount:.0f}₽\n\n📂 Выбери категорию:",
        reply_markup=categories_kb(cats),
    )


@router.callback_query(F.data == "main_menu")
async def cb_main_menu(callback: types.CallbackQuery, state: FSMContext):
    await state.clear()
    await callback.message.edit_text("Главное меню:", reply_markup=main_kb())


@router.callback_query(F.data == "add_expense")
async def cb_add_expense(callback: types.CallbackQuery):
    with closing(get_db()) as db:
        cats = get_user_categories(db, callback.from_user.id)
    await callback.message.edit_text("📂 Выбери категорию:", reply_markup=categories_kb(cats))


# ─── Категории ───
@router.callback_query(F.data == "categories")
async def cb_categories(callback: types.CallbackQuery):
    with closing(get_db()) as db:
        cats = get_user_categories(db, callback.from_user.id)
    await callback.message.edit_text("📂 Выбери категорию или создай новую:", reply_markup=categories_kb(cats))


@router.callback_query(F.data.startswith("cat_page_"))
async def cb_cat_page(callback: types.CallbackQuery):
    page = int(callback.data.split("_")[-1])
    with closing(get_db()) as db:
        cats = get_user_categories(db, callback.from_user.id)
    await callback.message.edit_reply_markup(reply_markup=categories_kb(cats, page))


@router.callback_query(F.data == "new_category")
async def cb_new_category(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(NewCategory.waiting_name)
    await callback.message.edit_text("✏️ Напиши название новой категории:")


@router.message(NewCategory.waiting_name)
async def process_new_category(message: types.Message, state: FSMContext):
    name = message.text.strip()
    if not name:
        await message.answer("Название не может быть пустым. Попробуй ещё раз:")
        return
    if len(name) > 50:
        await message.answer("Слишком длинное название (макс. 50 символов). Попробуй ещё раз:")
        return

    with closing(get_db()) as db:
        try:
            add_category(db, message.from_user.id, name)
        except sqlite3.IntegrityError:
            await message.answer("Такая категория уже существует. Введи другое название:")
            return

    await state.clear()
    with closing(get_db()) as db:
        cats = get_user_categories(db, message.from_user.id)
    await message.answer(f"✅ Категория «{name}» добавлена!", reply_markup=categories_kb(cats))


# ─── Добавление расхода ───

# Выбор категории после текстового ввода («кофе 300»)
@router.callback_query(F.data.startswith("cat_") & ~F.data.startswith("cat_page_"), AddExpense.waiting_category)
async def cb_select_category_from_text(callback: types.CallbackQuery, state: FSMContext):
    category_id = int(callback.data.split("_")[1])
    data = await state.get_data()
    amount = data.get("amount")
    comment = data.get("comment", "")

    with closing(get_db()) as db:
        add_expense(db, callback.from_user.id, category_id, amount, comment)
        cat = db.execute("SELECT name FROM categories WHERE id = ?", (category_id,)).fetchone()

    cat_name = cat["name"] if cat else "Неизвестно"
    await state.clear()

    text = f"✅ Расход добавлен!\n📂 {cat_name}\n💰 {amount:.0f}₽"
    if comment:
        text += f"\n💬 {comment}"

    await callback.message.edit_text(text, reply_markup=main_kb())


# Выбор категории через кнопку «Добавить расход» (старый флоу)
@router.callback_query(F.data.startswith("cat_") & ~F.data.startswith("cat_page_"))
async def cb_select_category(callback: types.CallbackQuery, state: FSMContext):
    category_id = int(callback.data.split("_")[1])
    await state.update_data(category_id=category_id)
    await callback.message.edit_text("💰 Выбери сумму или введи свою:", reply_markup=expense_amount_kb(category_id))


@router.callback_query(F.data.startswith("amt_"))
async def cb_select_amount(callback: types.CallbackQuery, state: FSMContext):
    _, cat_id_str, amount_str = callback.data.split("_", 2)
    category_id = int(cat_id_str)

    if amount_str == "custom":
        await state.set_state(AddExpense.waiting_amount)
        await state.update_data(category_id=category_id)
        await callback.message.edit_text("✏️ Введи сумму (только число, например: 1250):")
        return

    amount = float(amount_str)
    await state.update_data(amount=amount, category_id=category_id)

    with closing(get_db()) as db:
        cat = db.execute("SELECT name FROM categories WHERE id = ?", (category_id,)).fetchone()
    cat_name = cat["name"] if cat else "Неизвестно"

    await callback.message.edit_text(
        f"📝 Категория: {cat_name}\n💰 Сумма: {amount:.0f}₽\n\nПодтвердить или добавить комментарий?",
        reply_markup=confirm_kb(category_id, amount),
    )


@router.message(AddExpense.waiting_amount)
async def process_custom_amount(message: types.Message, state: FSMContext):
    try:
        amount = float(message.text.replace(",", "."))
        if amount <= 0:
            raise ValueError
    except ValueError:
        await message.answer("Неверная сумма. Введи положительное число (например: 1250):")
        return

    data = await state.get_data()
    category_id = data["category_id"]
    await state.update_data(amount=amount)

    with closing(get_db()) as db:
        cat = db.execute("SELECT name FROM categories WHERE id = ?", (category_id,)).fetchone()
    cat_name = cat["name"] if cat else "Неизвестно"

    await message.answer(
        f"📝 Категория: {cat_name}\n💰 Сумма: {amount:.0f}₽\n\nПодтвердить или добавить комментарий?",
        reply_markup=confirm_kb(category_id, amount),
    )


@router.callback_query(F.data.startswith("comment_"))
async def cb_add_comment(callback: types.CallbackQuery, state: FSMContext):
    _, cat_id_str, amount_str = callback.data.split("_", 2)
    await state.set_state(AddExpense.waiting_comment)
    await state.update_data(category_id=int(cat_id_str), amount=float(amount_str))
    await callback.message.edit_text("✏️ Напиши комментарий (или отправь «-» чтобы пропустить):")


@router.message(AddExpense.waiting_comment)
async def process_comment(message: types.Message, state: FSMContext):
    comment = "" if message.text.strip() == "-" else message.text.strip()
    data = await state.get_data()
    category_id = data["category_id"]
    amount = data["amount"]

    with closing(get_db()) as db:
        cat = db.execute("SELECT name FROM categories WHERE id = ?", (category_id,)).fetchone()
    cat_name = cat["name"] if cat else "Неизвестно"

    text = f"📝 Категория: {cat_name}\n💰 Сумма: {amount:.0f}₽"
    if comment:
        text += f"\n💬 Комментарий: {comment}"
    text += "\n\nПодтвердить?"

    await state.update_data(comment=comment)
    await message.answer(text, reply_markup=confirm_kb(category_id, amount))


@router.callback_query(F.data.startswith("confirm_"))
async def cb_confirm(callback: types.CallbackQuery, state: FSMContext):
    _, cat_id_str, amount_str = callback.data.split("_", 2)
    category_id = int(cat_id_str)
    amount = float(amount_str)

    data = await state.get_data()
    comment = data.get("comment", "")

    with closing(get_db()) as db:
        add_expense(db, callback.from_user.id, category_id, amount, comment)
        cat = db.execute("SELECT name FROM categories WHERE id = ?", (category_id,)).fetchone()

    cat_name = cat["name"] if cat else "Неизвестно"
    await state.clear()

    text = f"✅ Расход добавлен!\n📂 {cat_name}\n💰 {amount:.0f}₽"
    if comment:
        text += f"\n💬 {comment}"

    await callback.message.edit_text(text, reply_markup=main_kb())


# ─── История ───
@router.callback_query(F.data == "history")
async def cb_history(callback: types.CallbackQuery):
    with closing(get_db()) as db:
        exps = get_expenses(db, callback.from_user.id, limit=50)
    if not exps:
        await callback.message.edit_text("📭 История пуста.", reply_markup=main_kb())
        return
    await callback.message.edit_text("📋 Последние 50 расходов:", reply_markup=history_kb(exps))


@router.callback_query(F.data.startswith("hist_page_"))
async def cb_hist_page(callback: types.CallbackQuery):
    page = int(callback.data.split("_")[-1])
    with closing(get_db()) as db:
        exps = get_expenses(db, callback.from_user.id, limit=50)
    await callback.message.edit_reply_markup(reply_markup=history_kb(exps, page))


# ─── Удаление истории ───
@router.callback_query(F.data == "delete_history_confirm")
async def cb_delete_history_confirm(callback: types.CallbackQuery):
    await callback.message.edit_text(
        "⚠️ <b>Внимание!</b> Это удалит <b>всю</b> историю расходов без возможности восстановления.\n\n"
        "Ты уверен?",
        reply_markup=delete_history_confirm_kb(),
        parse_mode="HTML",
    )


@router.callback_query(F.data == "delete_history_yes")
async def cb_delete_history_yes(callback: types.CallbackQuery):
    with closing(get_db()) as db:
        deleted = delete_all_expenses(db, callback.from_user.id)
    await callback.message.edit_text(
        f"✅ История удалена. Удалено записей: {deleted}",
        reply_markup=main_kb(),
    )


# ─── Статистика ───
@router.callback_query(F.data == "stats_month")
async def cb_stats_month(callback: types.CallbackQuery):
    with closing(get_db()) as db:
        stats = get_stats(db, callback.from_user.id, days=30)  # текущий месяц ~30 дней
        total = get_total_month(db, callback.from_user.id)
        today = get_total_today(db, callback.from_user.id)

    if not stats:
        await callback.message.edit_text(
            f"📭 За этот месяц расходов нет.\n\n💸 Сегодня: {today:.0f}₽\n📅 За месяц: {total:.0f}₽",
            reply_markup=main_kb(),
        )
        return

    text = f"📊 Статистика за текущий месяц:\n💸 Сегодня: {today:.0f}₽\n📅 За месяц: {total:.0f}₽\n\n"
    await callback.message.edit_text(text, reply_markup=stats_kb(stats, "month"))


@router.callback_query(F.data == "stats_30")
async def cb_stats_30(callback: types.CallbackQuery):
    with closing(get_db()) as db:
        stats = get_stats(db, callback.from_user.id, days=30)
        total = sum(row["total"] for row in stats)

    if not stats:
        await callback.message.edit_text("📭 За 30 дней расходов нет.", reply_markup=main_kb())
        return

    text = f"📈 Статистика за последние 30 дней:\n💸 Итого: {total:.0f}₽\n\n"
    await callback.message.edit_text(text, reply_markup=stats_kb(stats, "30days"))


# ─── Запуск ───
async def main():
    logging.basicConfig(level=logging.INFO)
    init_db()

    bot = Bot(token=BOT_TOKEN)
    # Удаляем вебхук и сбрасываем ожидающие обновления
    await bot.delete_webhook(drop_pending_updates=True)

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    print("🤖 Бот запущен. Нажми Ctrl+C для остановки.")
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())