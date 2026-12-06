import asyncio
import logging
import os
import sqlite3
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import hashlib
import re
from datetime import datetime, timezone, timedelta, date
from zoneinfo import ZoneInfo
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, F
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile

load_dotenv()
TOKEN = os.getenv('BOT_TOKEN', '').strip()
ADMIN_ID = int(os.getenv('ADMIN_ID', '0'))
CARD_NUMBER = os.getenv('CARD_NUMBER', '').strip()
SELLER_USERNAME = os.getenv('SELLER_USERNAME', '').strip().lstrip('@')
DB = os.path.join(os.path.dirname(__file__), 'orders.db')
PRICES = {50: 12000, 100: 24500, 250: 61000, 500: 121000}
VIP_PRICES = {50: 8000, 100: 20000, 250: 58000, 500: 117000}
VIP_FEE = 10000
VIP_DAY_PRICES = {days: 10000 + (days - 1) * 5000 for days in range(1, 21)}
TASHKENT = ZoneInfo('Asia/Tashkent')
VIP_BANNER = os.path.join(os.path.dirname(__file__), 'vip_banner.png')
waiting = {}  # user_id -> (kind, stars, amount) pending receipt
active_promos = {}  # user_id -> promo code
reminded_orders = set()
maintenance = False


def connect():
    return sqlite3.connect(DB)


def init_db():
    with connect() as db:
        db.execute('''CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            username TEXT,
            stars INTEGER NOT NULL,
            amount INTEGER NOT NULL,
            receipt_file_id TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL
        )''')
        cols = {r[1] for r in db.execute('PRAGMA table_info(orders)')}
        if 'kind' not in cols:
            db.execute("ALTER TABLE orders ADD COLUMN kind TEXT NOT NULL DEFAULT 'stars'")
        db.execute('CREATE TABLE IF NOT EXISTS vip_users (user_id INTEGER PRIMARY KEY, activated_at TEXT NOT NULL)')
        vip_cols = {r[1] for r in db.execute('PRAGMA table_info(vip_users)')}
        if 'expires_at' not in vip_cols:
            db.execute('ALTER TABLE vip_users ADD COLUMN expires_at TEXT')
        db.execute('CREATE TABLE IF NOT EXISTS known_users (user_id INTEGER PRIMARY KEY, username TEXT)')
        db.execute('CREATE INDEX IF NOT EXISTS idx_known_username ON known_users(username COLLATE NOCASE)')
        db.execute('''CREATE TABLE IF NOT EXISTS promos (
            code TEXT PRIMARY KEY, percent INTEGER NOT NULL, max_uses INTEGER NOT NULL,
            used INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1)''')
        db.execute('''CREATE TABLE IF NOT EXISTS promo_redemptions (
            user_id INTEGER NOT NULL, code TEXT NOT NULL,
            PRIMARY KEY (user_id, code))''')
        order_cols = {r[1] for r in db.execute('PRAGMA table_info(orders)')}
        if 'promo_code' not in order_cols:
            db.execute('ALTER TABLE orders ADD COLUMN promo_code TEXT')
        if 'reminded_at' not in order_cols:
            db.execute('ALTER TABLE orders ADD COLUMN reminded_at TEXT')
        if 'vip_days' not in order_cols:
            db.execute('ALTER TABLE orders ADD COLUMN vip_days INTEGER')


def remember_user(user):
    if user is None:
        return
    with connect() as db:
        db.execute('INSERT INTO known_users(user_id, username) VALUES (?, ?) '
                   'ON CONFLICT(user_id) DO UPDATE SET username=excluded.username',
                   (user.id, user.username or ''))


def vip_expiry(user_id):
    with connect() as db:
        row = db.execute('SELECT expires_at FROM vip_users WHERE user_id=?', (user_id,)).fetchone()
    if not row:
        return None
    if row[0] is None:
        return 'muddatsiz'
    expiry = datetime.fromisoformat(row[0])
    if expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=TASHKENT)
    if datetime.now(TASHKENT) >= expiry:
        with connect() as db:
            db.execute('DELETE FROM vip_users WHERE user_id=? AND expires_at=?', (user_id, row[0]))
        return None
    return expiry.strftime('%d.%m.%Y')


def is_vip(user_id):
    return vip_expiry(user_id) is not None


def find_target(value):
    if value.isdigit() and int(value) > 0:
        return int(value)
    username = value.lstrip('@').strip()
    if not username:
        return None
    with connect() as db:
        row = db.execute('SELECT user_id FROM known_users WHERE username=? COLLATE NOCASE', (username,)).fetchone()
    return row[0] if row else None


def menu(user_id=None):
    buttons = [[InlineKeyboardButton(text='👑 VIP — 10 000 so‘mdan', callback_data='vip')],
               [InlineKeyboardButton(text='⭐ Telegram Stars', callback_data='catalog')],
               [InlineKeyboardButton(text='👤 VIP profilim', callback_data='profile')],
               [InlineKeyboardButton(text='📦 Buyurtmalarim', callback_data='myorders')],
               [InlineKeyboardButton(text='🎁 Promokod', callback_data='promoinfo')]]
    if SELLER_USERNAME:
        buttons.append([InlineKeyboardButton(text='💬 Sotuvchi bilan bog‘lanish', url=f'https://t.me/{SELLER_USERNAME}')])
    if user_id == ADMIN_ID:
        buttons.append([InlineKeyboardButton(text='⚙️ Admin panel', callback_data='admin')])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def catalog(user_id):
    prices = VIP_PRICES if is_vip(user_id) else PRICES
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f'{stars} ⭐ — {price:,} so‘m', callback_data=f'buy:{stars}')]
        for stars, price in prices.items()
    ] + [[InlineKeyboardButton(text='⬅️ Orqaga', callback_data='home')]])


def seller_keyboard():
    if SELLER_USERNAME and SELLER_USERNAME.lower() != 'telegram_username':
        link = f'https://t.me/{SELLER_USERNAME}'
    elif ADMIN_ID:
        link = f'tg://user?id={ADMIN_ID}'
    else:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='💬 Sotuvchi bilan bog‘lanish', url=link)]
    ])


def vip_label(user_id):
    return '👑 Bu xaridorda VIP bor!' if is_vip(user_id) else '👤 Bu xaridorda VIP yo‘q!'


def moderation(order_id):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='✅ Tasdiqlash', callback_data=f'approve:{order_id}'),
         InlineKeyboardButton(text='❌ Rad etish', callback_data=f'reject:{order_id}')]
    ])


def admin_menu():
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='📋 Kutilayotgan buyurtmalar', callback_data='pending')],
        [InlineKeyboardButton(text='📊 Statistika', callback_data='stats')],
        [InlineKeyboardButton(text='🛠 Texnik rejimni almashtirish', callback_data='maintenance')]
    ])


def is_closed(user_id):
    return maintenance and user_id != ADMIN_ID


dp = Dispatcher()


@dp.message(CommandStart())
async def start(message: Message):
    if is_closed(message.from_user.id):
        await message.answer('🛠 Bot vaqtincha texnik xizmatda.')
        return
    remember_user(message.from_user)
    await message.answer('🛍 FineyShop do‘koniga xush kelibsiz!\n\n👑 VIP a’zolik — 10 000 so‘mdan\n⭐ Telegram Stars\n\n👇 Bo‘limni tanlang:', reply_markup=menu(message.from_user.id))


@dp.callback_query(F.data == 'home')
async def home(call: CallbackQuery):
    await call.answer()
    remember_user(call.from_user)
    await call.message.answer('🏠 Bosh menyu:', reply_markup=menu(call.from_user.id))


@dp.callback_query(F.data == 'profile')
async def profile(call: CallbackQuery):
    await call.answer()
    remember_user(call.from_user)
    expiry = vip_expiry(call.from_user.id)
    status = f'👑 VIP faol\n📅 Tugash muddati: {expiry}' if expiry else '👤 Oddiy foydalanuvchi\nVIP faol emas.'
    with connect() as db:
        total = db.execute('SELECT COUNT(*) FROM orders WHERE user_id=?', (call.from_user.id,)).fetchone()[0]
    await call.message.answer(f'👤 Profilingiz\n\n🆔 ID: {call.from_user.id}\n{status}\n📦 Buyurtmalar soni: {total}', reply_markup=menu(call.from_user.id))


@dp.callback_query(F.data == 'promoinfo')
async def promo_info(call: CallbackQuery):
    await call.answer()
    await call.message.answer('🎁 Promokodni faollashtirish uchun yozing:\n/promo KOD\n\nMasalan: /promo STARS10\nPromokod keyingi Stars xaridingizga qo‘llanadi.')


@dp.message(Command('promo'))
async def activate_promo(message: Message):
    remember_user(message.from_user)
    parts = (message.text or '').split()
    if len(parts) != 2:
        await message.answer('🎁 Namuna: /promo STARS10')
        return
    code = parts[1].upper()
    with connect() as db:
        row = db.execute('SELECT percent, max_uses, used, enabled FROM promos WHERE code=?', (code,)).fetchone()
        used = db.execute('SELECT 1 FROM promo_redemptions WHERE user_id=? AND code=?', (message.from_user.id, code)).fetchone()
    if not row or not row[3] or row[2] >= row[1] or used:
        await message.answer('❌ Promokod mavjud emas, tugagan yoki oldin ishlatilgan.')
        return
    active_promos[message.from_user.id] = code
    await message.answer(f'🎁 {code} faollashtirildi! Chegirma: {row[0]}%.\n⭐ Katalogdan Stars tanlang.')


@dp.message(Command('addpromo'))
async def add_promo(message: Message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    parts = (message.text or '').split()
    if len(parts) != 4 or not re.fullmatch(r'[A-Za-z0-9_-]{3,24}', parts[1]):
        await message.answer('Namuna: /addpromo STARS10 10 50\n10% chegirma, 50 marta ishlatish mumkin.')
        return
    try:
        percent, limit = int(parts[2]), int(parts[3])
    except ValueError:
        await message.answer('Foiz va limit son bo‘lishi kerak.')
        return
    if not 1 <= percent <= 50 or not 1 <= limit <= 100000:
        await message.answer('Foiz 1–50, limit 1–100000 oralig‘ida bo‘lsin.')
        return
    with connect() as db:
        db.execute('INSERT OR REPLACE INTO promos(code, percent, max_uses, used, enabled) VALUES (?, ?, ?, 0, 1)', (parts[1].upper(), percent, limit))
    await message.answer(f'✅ {parts[1].upper()} promokodi yaratildi: {percent}% / {limit} ta.')


@dp.message(Command('delpromo'))
async def del_promo(message: Message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    parts = (message.text or '').split()
    if len(parts) != 2:
        await message.answer('Namuna: /delpromo STARS10')
        return
    with connect() as db:
        db.execute('UPDATE promos SET enabled=0 WHERE code=?', (parts[1].upper(),))
    await message.answer('✅ Promokod o‘chirildi.')


@dp.callback_query(F.data == 'stats')
async def statistics(call: CallbackQuery):
    await call.answer()
    if call.from_user.id != ADMIN_ID:
        return
    with connect() as db:
        users = db.execute('SELECT COUNT(*) FROM known_users').fetchone()[0]
        total = db.execute('SELECT COUNT(*) FROM orders').fetchone()[0]
        pending = db.execute("SELECT COUNT(*) FROM orders WHERE status='pending'").fetchone()[0]
        approved = db.execute("SELECT COUNT(*) FROM orders WHERE status='approved'").fetchone()[0]
        rejected = db.execute("SELECT COUNT(*) FROM orders WHERE status='rejected'").fetchone()[0]
        amount = db.execute("SELECT COALESCE(SUM(amount),0) FROM orders WHERE status='approved'").fetchone()[0]
        vip_ids = [r[0] for r in db.execute('SELECT user_id FROM vip_users')]
        promos = db.execute('SELECT COUNT(*) FROM promos WHERE enabled=1').fetchone()[0]
    active_vips = sum(is_vip(uid) for uid in vip_ids)
    await call.message.answer(f'📊 FineyShop statistikasi\n\n👥 Foydalanuvchilar: {users}\n👑 Faol VIP: {active_vips}\n📦 Jami buyurtma: {total}\n⏳ Kutilmoqda: {pending}\n✅ Tasdiqlandi: {approved}\n❌ Rad etildi: {rejected}\n💰 Tasdiqlangan buyurtmalar summasi: {amount:,} so‘m\n🎁 Faol promokodlar: {promos}\n\n⚠️ Bu summa bank tushumini avtomatik tasdiqlamaydi.')


@dp.callback_query(F.data == 'catalog')
async def show_catalog(call: CallbackQuery):
    await call.answer()
    if is_closed(call.from_user.id):
        await call.message.answer('🛠 Bot vaqtincha texnik xizmatda.')
        return
    await call.message.answer(('👑 VIP narxlar:' if is_vip(call.from_user.id) else '⭐ Oddiy narxlar (VIP bilan arzonroq):'), reply_markup=catalog(call.from_user.id))


@dp.callback_query(F.data == 'vip')
async def vip_page(call: CallbackQuery):
    await call.answer()
    if is_closed(call.from_user.id):
        await call.message.answer('🛠 Bot vaqtincha texnik xizmatda.')
        return
    active = is_vip(call.from_user.id)
    expires = vip_expiry(call.from_user.id)
    caption = ('👑 STARS VIP\n\n'
               '✨ VIP narxlari: 1 kun — 10 000 so‘mdan\n'
               '⭐ 50 — 8 000 so‘m\n'
               '⭐ 100 — 20 000 so‘m\n'
               '⭐ 250 — 58 000 so‘m\n'
               '⭐ 500 — 117 000 so‘m\n\n'
               + (f'✅ Sizda VIP faol! Muddati: {expires}' if active else '💎 VIP oling va chegirmalardan foydalaning!'))
    buttons = [
        [InlineKeyboardButton(text='👑 VIP muddatini tanlash', callback_data='buyvip')],
        [InlineKeyboardButton(text='⭐ Katalog', callback_data='catalog')],
        [InlineKeyboardButton(text='⬅️ Bosh menyu', callback_data='home')]
    ]
    markup = InlineKeyboardMarkup(inline_keyboard=buttons)
    if os.path.isfile(VIP_BANNER):
        await call.message.answer_photo(FSInputFile(VIP_BANNER), caption=caption, reply_markup=markup)
    else:
        await call.message.answer(caption, reply_markup=markup)


def vip_days_keyboard():
    buttons = []
    for day in range(1, 21, 2):
        buttons.append([
            InlineKeyboardButton(text=f'{d} kun — {VIP_DAY_PRICES[d]:,} so‘m', callback_data=f'vipdays:{d}')
            for d in (day, day + 1)
        ])
    buttons.append([InlineKeyboardButton(text='⬅️ VIP bo‘limi', callback_data='vip')])
    return InlineKeyboardMarkup(inline_keyboard=buttons)


@dp.callback_query(F.data == 'buyvip')
async def buy_vip(call: CallbackQuery):
    await call.answer()
    if is_closed(call.from_user.id):
        await call.message.answer('🛠 Bot vaqtincha texnik xizmatda.')
        return
    await call.message.answer(
        '👑 VIP muddatini tanlang\n\n'
        '1 kun — 10 000 so‘m\n'
        'Har keyingi kun uchun +5 000 so‘m.\n'
        '20 kungacha tanlash mumkin.\n\n'
        '👇 Avval muddatni tanlang, keyin karta raqami chiqadi:',
        reply_markup=vip_days_keyboard()
    )


@dp.callback_query(F.data.startswith('vipdays:'))
async def choose_vip_days(call: CallbackQuery):
    await call.answer()
    if is_closed(call.from_user.id):
        await call.message.answer('🛠 Bot vaqtincha texnik xizmatda.')
        return
    try:
        days = int(call.data.split(':', 1)[1])
    except (ValueError, IndexError):
        return
    if days not in VIP_DAY_PRICES:
        await call.message.answer('Noto‘g‘ri muddat tanlandi.')
        return
    if not CARD_NUMBER or not ADMIN_ID:
        await call.message.answer('To‘lov hali sozlanmagan. Admin bilan bog‘laning.')
        return
    amount = VIP_DAY_PRICES[days]
    waiting[call.from_user.id] = ('vip', 0, amount, days)
    await call.message.answer(
        f'👑 VIP muddati: {days} kun\n'
        f'💰 To‘lov: {amount:,} so‘m\n'
        f'💳 Karta: {CARD_NUMBER}\n\n'
        'To‘lovni amalga oshirgach, chek rasmini yuboring.\n'
        'Admin tekshirib tasdiqlagandan so‘ng VIP faollashadi.\n'
        'Bekor qilish: /cancel'
    )


@dp.callback_query(F.data.startswith('buy:'))
async def buy(call: CallbackQuery):
    await call.answer()
    if is_closed(call.from_user.id):
        await call.message.answer('🛠 Bot vaqtincha texnik xizmatda.')
        return
    stars = int(call.data.split(':')[1])
    if stars not in PRICES:
        return
    if not CARD_NUMBER:
        await call.message.answer('To‘lov hozircha sozlanmagan. Admin bilan bog‘laning.')
        return
    amount = (VIP_PRICES if is_vip(call.from_user.id) else PRICES)[stars]
    code = active_promos.get(call.from_user.id)
    promo_note = ''
    if code:
        with connect() as db:
            promo = db.execute('SELECT percent, max_uses, used, enabled FROM promos WHERE code=?', (code,)).fetchone()
            used = db.execute('SELECT 1 FROM promo_redemptions WHERE user_id=? AND code=?', (call.from_user.id, code)).fetchone()
        if promo and promo[3] and promo[2] < promo[1] and not used:
            amount = amount * (100 - promo[0]) // 100
            promo_note = f'🎁 Promokod: {code} (-{promo[0]}%)\n'
        else:
            active_promos.pop(call.from_user.id, None)
    waiting[call.from_user.id] = ('stars', stars, amount)
    await call.message.answer(
        f'⭐ {stars} Stars\n{promo_note}💰 {amount:,} so‘m\n'
        f'💳 Karta: {CARD_NUMBER}\n\n'
        'To‘lov qilganingizdan so‘ng chek rasmini shu chatga yuboring.\n'
        'Bekor qilish: /cancel'
    )


@dp.message(Command('cancel'))
async def cancel(message: Message):
    waiting.pop(message.from_user.id, None)
    await message.answer('Buyurtma bekor qilindi.', reply_markup=menu())


@dp.message(F.photo)
async def receipt(message: Message, bot: Bot):
    user_id = message.from_user.id
    remember_user(message.from_user)
    if is_closed(user_id):
        await message.answer('🛠 Bot vaqtincha texnik xizmatda.')
        return
    pending_item = waiting.get(user_id)
    if not pending_item:
        await message.answer('Avval katalogdan Stars paketini tanlang.', reply_markup=menu())
        return
    if not ADMIN_ID:
        await message.answer('Admin sozlanmagan. Keyinroq urinib ko‘ring.')
        return
    kind, stars, amount = pending_item[:3]
    vip_days = pending_item[3] if kind == 'vip' and len(pending_item) > 3 else None
    file_id = message.photo[-1].file_id
    with connect() as db:
        cur = db.execute('''INSERT INTO orders
            (user_id, username, stars, amount, receipt_file_id, status, created_at, kind, vip_days)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
            (user_id, message.from_user.username or '', stars, amount, file_id,
             'pending', datetime.now(timezone.utc).isoformat(), kind, vip_days))
        order_id = cur.lastrowid
    if kind == 'stars':
        code = active_promos.pop(user_id, None)
        if code:
            with connect() as db:
                promo = db.execute('SELECT max_uses, used, enabled FROM promos WHERE code=?', (code,)).fetchone()
                already = db.execute('SELECT 1 FROM promo_redemptions WHERE user_id=? AND code=?', (user_id, code)).fetchone()
                if promo and promo[2] and promo[1] < promo[0] and not already:
                    db.execute('INSERT INTO promo_redemptions(user_id, code) VALUES (?, ?)', (user_id, code))
                    db.execute('UPDATE promos SET used=used+1 WHERE code=?', (code,))
                    db.execute('UPDATE orders SET promo_code=? WHERE id=?', (code, order_id))
    waiting.pop(user_id, None)
    await message.answer(f'🧾 Buyurtma #{order_id} uchun chek qabul qilindi.\n⏳ Admin to‘lovni tekshiradi. Tasdiqlash xabari shu yerga keladi.', reply_markup=menu(user_id))
    customer_type = '👑 VIP a’zolikni sotib olish' if kind == 'vip' else vip_label(user_id)
    item_text = f'👑 VIP a’zolik — {vip_days or 1} kun' if kind == 'vip' else f'⭐ {stars} Stars'
    caption = (f'🔔 YANGI BUYURTMA — #{order_id}\n\n'
               f'👤 Xaridor ID: {user_id}\n'
               f'📱 Username: @{message.from_user.username or "mavjud_emas"}\n'
               f'🏷 Xaridor holati: {customer_type}\n'
               f'📦 Mahsulot: {item_text}\n'
               f'💰 TO‘LANISHI KERAK: {amount:,} so‘m\n\n'
               '⚠️ Chekni bankdagi haqiqiy tushum bilan solishtiring.\n'
               'To‘lov tushgan bo‘lsa, «Tasdiqlash»ni bosing.\n'
               'Stars xaridorga qo‘lda yuboriladi.')
    try:
        await bot.send_photo(ADMIN_ID, file_id, caption=caption, reply_markup=moderation(order_id))
    except Exception:
        logging.exception('Admin notification failed')
        await message.answer('⚠️ Chek saqlandi, ammo adminga xabar yuborilmadi. Sotuvchi bilan bog‘laning.', reply_markup=seller_keyboard())


@dp.callback_query(F.data == 'myorders')
async def my_orders(call: CallbackQuery):
    await call.answer()
    with connect() as db:
        rows = db.execute('SELECT id, stars, status, kind, amount, created_at FROM orders WHERE user_id=? ORDER BY id DESC LIMIT 10',
                          (call.from_user.id,)).fetchall()
    if not rows:
        await call.message.answer('Hozircha buyurtmalaringiz yo‘q.')
        return
    labels = {'pending': '⏳ Tekshirilmoqda', 'approved': '✅ Tasdiqlangan', 'rejected': '❌ Rad etilgan', 'delivered': '📦 Yetkazildi'}
    lines = ['📦 Oxirgi 10 ta buyurtmangiz:']
    for oid, stars, status, kind, amount, created in rows:
        lines.append(f'\n#{oid} — {"👑 VIP" if kind == "vip" else str(stars) + " ⭐"}\n💰 {amount:,} so‘m | {labels.get(status, status)}')
    await call.message.answer('\n'.join(lines))


@dp.callback_query(F.data == 'admin')
async def admin_callback(call: CallbackQuery):
    await call.answer()
    if call.from_user.id != ADMIN_ID:
        return
    await call.message.answer('🔐 Admin panel', reply_markup=admin_menu())


@dp.message(Command('givevip'))
async def give_vip(message: Message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    parts = (message.text or '').split()
    if len(parts) != 3:
        await message.answer('👑 Namuna: /givevip @username 22.11.2026\n'
                             'Yoki: /givevip 123456789 22.11.2026')
        return
    target_id = find_target(parts[1])
    if target_id is None:
        await message.answer('❌ Foydalanuvchi topilmadi. U avval botga /start yuborsin, '
                             'yoki uning Telegram ID raqamini yozing.')
        return
    try:
        end_day = datetime.strptime(parts[2], '%d.%m.%Y').date()
    except ValueError:
        await message.answer('❌ Sana noto‘g‘ri. Namuna: 22.11.2026')
        return
    if end_day < datetime.now(TASHKENT).date():
        await message.answer('❌ O‘tib ketgan sanaga VIP berib bo‘lmaydi.')
        return
    expires = datetime.combine(end_day + timedelta(days=1), datetime.min.time(), tzinfo=TASHKENT)
    with connect() as db:
        db.execute('INSERT OR REPLACE INTO vip_users (user_id, activated_at, expires_at) VALUES (?, ?, ?)',
                   (target_id, datetime.now(timezone.utc).isoformat(), expires.isoformat()))
    await message.answer(f'✅ {parts[1]} (ID: {target_id}) uchun VIP {end_day:%d.%m.%Y} '
                         'kuni 23:59 gacha faollashtirildi!')
    try:
        await message.bot.send_message(target_id,
            f'👑 Sizga VIP berildi!\n📅 Amal qilish muddati: {end_day:%d.%m.%Y} 23:59 (Toshkent).\n'
            'Muddati tugagach, oddiy narxlar avtomatik qo‘llanadi.')
    except Exception:
        logging.info('VIP berildi, lekin foydalanuvchiga xabar yuborilmadi: %s', target_id)


@dp.message(Command('removevip'))
async def remove_vip(message: Message):
    if message.from_user.id != ADMIN_ID or not ADMIN_ID:
        return
    parts = (message.text or '').split()
    if len(parts) != 2:
        await message.answer('VIP olib tashlash: /removevip @username yoki /removevip USER_ID')
        return
    target_id = find_target(parts[1])
    if target_id is None:
        await message.answer('❌ Foydalanuvchi topilmadi. Avval botga /start yuborsin.')
        return
    with connect() as db:
        db.execute('DELETE FROM vip_users WHERE user_id=?', (target_id,))
    await message.answer(f'✅ {parts[1]} foydalanuvchining VIP holati olib tashlandi.')


@dp.message(Command('admin'))
async def admin(message: Message):
    if message.from_user.id != ADMIN_ID:
        return
    await message.answer(f'🔐 Admin panel\n👑 VIP berish: /givevip @username 22.11.2026\nVIP olish: /removevip @username\n🎁 Promokod: /addpromo STARS10 10 50\nPromokodni o‘chirish: /delpromo STARS10\nTexnik rejim: {"YOQILGAN" if maintenance else "O‘CHIRILGAN"}', reply_markup=admin_menu())


@dp.callback_query(F.data == 'pending')
async def pending(call: CallbackQuery, bot: Bot):
    await call.answer()
    if call.from_user.id != ADMIN_ID:
        return
    with connect() as db:
        rows = db.execute('SELECT id, user_id, stars, amount, receipt_file_id, kind, vip_days FROM orders WHERE status=? ORDER BY id LIMIT 20', ('pending',)).fetchall()
    if not rows:
        await call.message.answer('Kutilayotgan buyurtma yo‘q.')
    for oid, uid, stars, amount, file_id, kind, vip_days in rows:
        await bot.send_photo(ADMIN_ID, file_id, caption=(f'🔔 KUTILAYOTGAN BUYURTMA #{oid}\n'
                       f'👤 Xaridor ID: {uid}\n'
                       f'🏷 Holati: {"👑 VIP a’zolik sotib olish" if kind == "vip" else vip_label(uid)}\n'
                       f'📦 Mahsulot: {f"VIP — {vip_days or 1} kun" if kind == "vip" else str(stars) + " Stars"}\n'
                       f'💰 To‘lanishi kerak: {amount:,} so‘m\n'
                       '⚠️ Bankdagi tushumni tekshiring.'), reply_markup=moderation(oid))


@dp.callback_query(F.data == 'maintenance')
async def toggle_maintenance(call: CallbackQuery):
    global maintenance
    await call.answer()
    if call.from_user.id != ADMIN_ID:
        return
    maintenance = not maintenance
    await call.message.answer(f'🛠 Texnik rejim: {"YOQILDI" if maintenance else "O‘CHIRILDI"}')


@dp.callback_query(F.data.startswith(('approve:', 'reject:')))
async def decide(call: CallbackQuery, bot: Bot):
    if call.from_user.id != ADMIN_ID:
        await call.answer('Faqat admin uchun.', show_alert=True)
        return
    action, order_id_text = call.data.split(':', 1)
    order_id = int(order_id_text)
    with connect() as db:
        row = db.execute('SELECT user_id, stars, status, kind, vip_days FROM orders WHERE id=?', (order_id,)).fetchone()
        if not row or row[2] != 'pending':
            await call.answer('Buyurtma allaqachon ko‘rib chiqilgan.', show_alert=True)
            return
        new_status = 'approved' if action == 'approve' else 'rejected'
        db.execute('UPDATE orders SET status=? WHERE id=? AND status=?', (new_status, order_id, 'pending'))
        if action == 'approve' and row[3] == 'vip':
            days = row[4] or 1
            now = datetime.now(TASHKENT)
            old = db.execute('SELECT expires_at FROM vip_users WHERE user_id=?', (row[0],)).fetchone()
            base = now
            if old and old[0]:
                old_expiry = datetime.fromisoformat(old[0])
                if old_expiry.tzinfo is None:
                    old_expiry = old_expiry.replace(tzinfo=TASHKENT)
                if old_expiry > now:
                    base = old_expiry
            elif old and old[0] is None:
                base = None
            if base is not None:
                expires_at = (base + timedelta(days=days)).isoformat()
                db.execute('INSERT OR REPLACE INTO vip_users (user_id, activated_at, expires_at) VALUES (?, ?, ?)',
                           (row[0], now.isoformat(), expires_at))
    await call.answer('Saqlandi!')
    await call.message.answer