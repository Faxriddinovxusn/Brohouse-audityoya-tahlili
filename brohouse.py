import asyncio
import json
import threading
import time
from pathlib import Path
from datetime import datetime
from urllib.parse import quote_plus, unquote_plus

from aiogram import Bot, Dispatcher, types, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.types import BotCommand, ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.context import FSMContext
from aiogram.filters import StateFilter
from aiogram.fsm.state import StatesGroup, State

# ============== Config & env loader ==============
ENV_PATH = Path(__file__).parent / ".env"

def load_env(path=ENV_PATH):
    cfg = {}
    if not path.exists():
        return cfg
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip().strip('\'"').strip()
            if k.strip() and v is not None:
                cfg[k.strip()] = v
    return cfg

env = load_env()
BOT_TOKEN = env.get("BOT_TOKEN", "").strip() or "PUT_YOUR_BOT_TOKEN_HERE"

# MAIN ADMIN: hardcoded here — change to your Telegram numeric ID
BOT_ADMIN_ID = 6028715926  # <-- set your admin id here (integer)

GROUP_CHAT_ID_STR = env.get("GROUP_CHAT_ID", "").strip()
GROUP_CHAT_ID = int(GROUP_CHAT_ID_STR) if GROUP_CHAT_ID_STR and GROUP_CHAT_ID_STR.lstrip("-").isdigit() else None

DATA_FILE = Path(__file__).parent / "data.json"

RETRY_ATTEMPTS = int(env.get("RETRY_ATTEMPTS", "3")) or 3
RETRY_DELAY = float(env.get("RETRY_DELAY", "2")) or 2.0

# ============== Storage (thread-safe JSON) ==============
_lock = threading.RLock()

class Storage:
    def __init__(self, path: Path = DATA_FILE):
        self.path = Path(path)
        self._data = {
            "admins": [],      # list of {"id": int, "added_by": int, "timestamp": float}
            "tariffs": {},     # service -> {"price": float, "note": str}
            "bookings": [],    # list of booking dicts
        }
        self._load()

    def _load(self):
        with _lock:
            if self.path.exists():
                try:
                    with self.path.open("r", encoding="utf-8") as f:
                        self._data = json.load(f)
                except Exception:
                    self._data = {"admins": [], "tariffs": {}, "bookings": []}
            else:
                self._save()

    def _save(self):
        with _lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("w", encoding="utf-8") as f:
                json.dump(self._data, f, indent=2, ensure_ascii=False)

    # Admins
    def is_admin(self, user_id: int) -> bool:
        return any(a["id"] == user_id for a in self._data.get("admins", []))

    def add_admin(self, admin_id: int, added_by: int) -> bool:
        if not self.is_admin(admin_id):
            self._data.setdefault("admins", []).append({"id": admin_id, "added_by": added_by, "timestamp": time.time()})
            self._save()
            return True
        return False

    def remove_admin(self, admin_id: int) -> bool:
        for a in list(self._data.get("admins", [])):
            if a["id"] == admin_id:
                self._data["admins"].remove(a)
                self._save()
                return True
        return False

    def list_admins(self):
        return list(self._data.get("admins", []))

    # Tariffs
    def set_tariff(self, service: str, price: float, note: str = ""):
        self._data.setdefault("tariffs", {})[service] = {"price": price, "note": note or ""}
        self._save()

    def remove_tariff(self, service: str):
        if service in self._data.get("tariffs", {}):
            del self._data["tariffs"][service]
            self._save()

    def list_tariffs(self):
        return dict(self._data.get("tariffs", {}))

    # Bookings
    def add_booking(self, booking: dict) -> int:
        booking_id = int(time.time() * 1000)
        booking["id"] = booking_id
        booking.setdefault("status", "pending")
        booking.setdefault("created_at", time.time())
        self._data.setdefault("bookings", []).append(booking)
        self._save()
        return booking_id

    def update_booking_status(self, booking_id: int, status: str) -> bool:
        for b in self._data.get("bookings", []):
            if b.get("id") == booking_id:
                b["status"] = status
                b["updated_at"] = time.time()
                self._save()
                return True
        return False

    def get_booking(self, booking_id: int):
        for b in self._data.get("bookings", []):
            if b.get("id") == booking_id:
                return b
        return None

    def list_bookings(self):
        return list(self._data.get("bookings", []))

    def stats(self, since_days: int = 7):
        now = time.time()
        since = now - since_days * 24 * 3600
        total = approved = 0
        for b in self._data.get("bookings", []):
            if b.get("created_at", 0) >= since:
                total += 1
                if b.get("status") == "approved":
                    approved += 1
        rate = (approved / total * 100) if total else 0.0
        return {"total": total, "approved": approved, "rate": rate}

# ============== Utilities ==============
async def send_with_retry(bot: Bot, chat_id: int, text: str, reply_markup=None, attempts=RETRY_ATTEMPTS, delay=RETRY_DELAY):
    for i in range(attempts):
        try:
            await bot.send_message(chat_id, text, reply_markup=reply_markup)
            return True
        except Exception:
            if i < attempts - 1:
                await asyncio.sleep(delay)
    return False

def validate_phone(s: str) -> bool:
    if not s:
        return False
    s_clean = s.strip().replace(" ", "").replace("-", "")
    # allow leading + and digits
    if s_clean.startswith("+"):
        s_clean = s_clean[1:]
    return s_clean.isdigit() and 6 <= len(s_clean) <= 16

# ============== Keyboards & Inline ==============
def user_menu_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="📝 Bron qilish")]], resize_keyboard=True)

def admin_menu_kb():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Admin qo'shish"), KeyboardButton(text="Admin o'chirish")],
            [KeyboardButton(text="Tariff qo'shish"), KeyboardButton(text="Tariff o'chirish")],
            [KeyboardButton(text="Bronlar"), KeyboardButton(text="Statistika")],
            [KeyboardButton(text="↩️ Orqaga")]
        ],
        resize_keyboard=True
    )

def cancel_kb():
    return ReplyKeyboardMarkup(keyboard=[[KeyboardButton(text="❌ Bekor qilish")]], resize_keyboard=True)

def tariffs_inline_list(tariffs: dict):
    kb = InlineKeyboardMarkup(inline_keyboard=[])
    for service, info in tariffs.items():
        cb = f"book_tariff:{quote_plus(service)}"
        kb.inline_keyboard.append([InlineKeyboardButton(text=f"{service} — {info.get('price')}", callback_data=cb)])
    return kb

def approve_inline(booking_id: int):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Tasdiqlash", callback_data=f"approve:{booking_id}")],
        [InlineKeyboardButton(text="❌ Rad etish", callback_data=f"reject:{booking_id}")]
    ])

# ============== FSM States ==============
class BookingStates(StatesGroup):
    waiting_for_name = State()
    waiting_for_phone = State()
    waiting_for_note = State()
    waiting_for_choose_tariff = State()

class AddAdminStates(StatesGroup):
    waiting_for_id = State()

class RemoveAdminStates(StatesGroup):
    waiting_for_id = State()

class SetTariffStates(StatesGroup):
    waiting_for_service = State()
    waiting_for_price = State()
    waiting_for_note = State()

class RemoveTariffStates(StatesGroup):
    waiting_for_service = State()

# ============== Globals & helpers ==============
store = Storage()
router = Router()

def is_main_admin(user_id: int) -> bool:
    return user_id == BOT_ADMIN_ID

def is_admin(user_id: int) -> bool:
    return is_main_admin(user_id) or store.is_admin(user_id)

# ============== Booking flow (Name -> Phone -> Note -> immediate notify) ==============

@router.message(F.text == "📝 Bron qilish")
async def start_booking(message: types.Message, state: FSMContext):
    await message.answer("👤 Iltimos, ismingizni yuboring:", reply_markup=cancel_kb())
    await state.set_state(BookingStates.waiting_for_name)

@router.message(StateFilter(BookingStates.waiting_for_name))
async def booking_name(message: types.Message, state: FSMContext):
    if message.text == "❌ Bekor qilish":
        await state.clear()
        kb = admin_menu_kb() if is_admin(message.from_user.id) else user_menu_kb()
        await message.answer("✅ Bekor qilindi.", reply_markup=kb)
        return
    await state.update_data(name=message.text.strip())
    await message.answer("📞 Telefon raqamingizni yuboring (masalan: +998901234567):", reply_markup=cancel_kb())
    await state.set_state(BookingStates.waiting_for_phone)

@router.message(StateFilter(BookingStates.waiting_for_phone))
async def booking_phone(message: types.Message, state: FSMContext):
    if message.text == "❌ Bekor qilish":
        await state.clear()
        kb = admin_menu_kb() if is_admin(message.from_user.id) else user_menu_kb()
        await message.answer("✅ Bekor qilindi.", reply_markup=kb)
        return
    if not validate_phone(message.text):
        await message.answer("❌ Telefon noto'g'ri. Iltimos +998901234567 formatida yuboring yoki to'g'ri raqam kiriting.")
        return
    await state.update_data(phone=message.text.strip())
    await message.answer("📝 Iltimos, izoh qoldiring (xizmat nomi, vaqt yoki qo'shimcha ma'lumot):", reply_markup=cancel_kb())
    await state.set_state(BookingStates.waiting_for_note)

@router.message(StateFilter(BookingStates.waiting_for_note))
async def booking_note(message: types.Message, state: FSMContext):
    # Cancel handling
    if message.text == "❌ Bekor qilish":
        await state.clear()
        kb = admin_menu_kb() if is_admin(message.from_user.id) else user_menu_kb()
        await message.answer("✅ Bekor qilindi.", reply_markup=kb)
        return

    # Update note and immediately finalize booking, notify group
    await state.update_data(note=message.text.strip())
    data = await state.get_data()

    booking = {
        "user_id": message.from_user.id,
        "user_name": data.get("name") or message.from_user.full_name or "Noma'lum",
        "user_username": message.from_user.username or "noma_lum",
        "phone": data.get("phone", ""),
        "note": data.get("note", ""),
        "tariff": None,
        "status": "pending"
    }

    bid = store.add_booking(booking)
    # Clear FSM to finish flow
    await state.clear()

    # Notify group immediately with approve inline keyboard
    if GROUP_CHAT_ID:
        admin_text = (
            f"📋 <b>Yangi bron #{bid}</b>\n"
            f"👤 <b>Ism:</b> {booking['user_name']}\n"
            f"📞 <b>Telefon:</b> {booking['phone']}\n"
            f"💬 <b>Izoh:</b> {booking['note']}\n"
            f"🔗 <b>Username:</b> @{booking['user_username']}"
        )
        await send_with_retry(message.bot, GROUP_CHAT_ID, admin_text, reply_markup=approve_inline(bid))

    kb = admin_menu_kb() if is_admin(message.from_user.id) else user_menu_kb()
    await message.answer(f"✅ Bron #{bid} saqlandi. Adminlar guruhga xabar yuborildi.", reply_markup=kb)

# Tariff selection callback (kept but not used by the immediate-flow)
@router.callback_query(F.data.startswith("book_tariff:"))
async def book_tariff_cb(cb: types.CallbackQuery, state: FSMContext):
    if not cb.data:
        return
    try:
        _, encoded = cb.data.split(":", 1)
        service = unquote_plus(encoded)
    except Exception:
        await cb.answer("Xato xizmat", show_alert=True)
        return

    data = await state.get_data()
    if not data.get("name") or not data.get("phone") or "note" not in data:
        await cb.answer("Iltimos, avvalo bron qilish uchun start qiling.", show_alert=True)
        return

    booking = {
        "user_id": cb.from_user.id,
        "user_name": data.get("name") or cb.from_user.full_name or "Noma'lum",
        "user_username": cb.from_user.username or "noma_lum",
        "phone": data.get("phone", ""),
        "note": data.get("note", ""),
        "tariff": service,
        "status": "pending"
    }
    bid = store.add_booking(booking)
    await state.clear()

    # Notify group immediately with approve inline
    if GROUP_CHAT_ID:
        admin_text = (
            f"📋 <b>Yangi bron #{bid}</b>\n"
            f"👤 <b>Ism:</b> {booking['user_name']}\n"
            f"📞 <b>Telefon:</b> {booking['phone']}\n"
            f"💬 <b>Izoh:</b> {booking['note']}\n"
            f"🛎️ <b>Xizmat:</b> {booking['tariff']}\n"
            f"🔗 <b>Username:</b> @{booking['user_username']}"
        )
        await send_with_retry(cb.message.bot, GROUP_CHAT_ID, admin_text, reply_markup=approve_inline(bid))

    kb = admin_menu_kb() if is_admin(cb.from_user.id) else user_menu_kb()
    await cb.message.answer(f"✅ Bron #{bid} saqlandi. Xizmat: {service}", reply_markup=kb)
    try:
        await cb.answer("Bron yuborildi")
    except Exception:
        pass

# ----------------- Booking approve/reject handlers for admins (inline) -----------------
@router.callback_query(F.data.startswith("approve:"))
async def approve_booking_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer("❌ Sizda ruxsat yo'q", show_alert=True)
        return
    _, bid_str = cb.data.split(":", 1)
    try:
        bid = int(bid_str)
    except ValueError:
        await cb.answer("Xato ID", show_alert=True)
        return
    booking = store.get_booking(bid)
    if not booking:
        await cb.answer("Bron topilmadi", show_alert=True)
        return
    store.update_booking_status(bid, "approved")
    await cb.message.edit_text(f"✅ Bron #{bid} tasdiqlandi")
    await send_with_retry(cb.message.bot, booking["user_id"], f"✅ Sizning bron #{bid} tasdiqlandi.\nIzoh: {booking.get('note','')}")
    await cb.answer("Tasdiqlandi")

@router.callback_query(F.data.startswith("reject:"))
async def reject_booking_cb(cb: types.CallbackQuery):
    if not is_admin(cb.from_user.id):
        await cb.answer("❌ Sizda ruxsat yo'q", show_alert=True)
        return
    _, bid_str = cb.data.split(":", 1)
    try:
        bid = int(bid_str)
    except ValueError:
        await cb.answer("Xato ID", show_alert=True)
        return
    booking = store.get_booking(bid)
    if not booking:
        await cb.answer("Bron topilmadi", show_alert=True)
        return
    store.update_booking_status(bid, "rejected")
    await cb.message.edit_text(f"❌ Bron #{bid} rad etildi")
    await send_with_retry(cb.message.bot, booking["user_id"], f"❌ Sizning bron #{bid} rad etildi.\nIzoh: {booking.get('note','')}")
    await cb.answer("Rad etildi")

# ============== Admin-only handlers (tariff, admin management, bookings list, stats) ==============

@router.message(F.text == "Admin qo'shish")
async def admin_add_admin_start(message: types.Message, state: FSMContext):
    if not is_main_admin(message.from_user.id):
        await message.answer("❌ Faqat asosiy admin bu amalni bajarishi mumkin.")
        return
    await message.answer("Yangi admin ID sini yuboring:", reply_markup=cancel_kb())
    await state.set_state(AddAdminStates.waiting_for_id)

@router.message(StateFilter(AddAdminStates.waiting_for_id))
async def admin_add_admin_receive(message: types.Message, state: FSMContext):
    if message.text == "❌ Bekor qilish":
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=admin_menu_kb())
        return
    try:
        new_id = int(message.text.strip())
    except ValueError:
        await message.answer("❌ ID noto'g'ri. Raqam yuboring.")
        return
    if store.add_admin(new_id, added_by=message.from_user.id):
        await message.answer(f"✅ Admin qo'shildi: {new_id}", reply_markup=admin_menu_kb())
    else:
        await message.answer("❌ Bu foydalanuvchi allaqachon admin.", reply_markup=admin_menu_kb())
    await state.clear()

@router.message(F.text == "Admin o'chirish")
async def admin_remove_admin_start(message: types.Message, state: FSMContext):
    if not is_main_admin(message.from_user.id):
        await message.answer("❌ Faqat asosiy admin bu amalni bajarishi mumkin.")
        return
    admins = store.list_admins()
    if not admins:
        await message.answer("Qo'shimcha adminlar mavjud emas.", reply_markup=admin_menu_kb())
        return
    text = "Qo'shimcha adminlar:\n"
    for a in admins:
        text += f"• ID: {a['id']}\n"
    text += "\nO'chirmoqchi bo'lgan admin ID sini yuboring:"
    await message.answer(text, reply_markup=cancel_kb())
    await state.set_state(RemoveAdminStates.waiting_for_id)

@router.message(StateFilter(RemoveAdminStates.waiting_for_id))
async def admin_remove_admin_receive(message: types.Message, state: FSMContext):
    if message.text == "❌ Bekor qilish":
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=admin_menu_kb())
        return
    try:
        rem_id = int(message.text.strip())
    except ValueError:
        await message.answer("❌ ID noto'g'ri.")
        return
    if store.remove_admin(rem_id):
        await message.answer("✅ Admin o'chirildi.", reply_markup=admin_menu_kb())
    else:
        await message.answer("❌ Admin topilmadi.", reply_markup=admin_menu_kb())
    await state.clear()

# Tariff (add)
@router.message(F.text == "Tariff qo'shish")
async def admin_set_tariff_start(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("❌ Sizda ruxsat yo'q.")
        return
    await message.answer("Xizmat nomini yuboring (masalan: Soch kesish):", reply_markup=cancel_kb())
    await state.set_state(SetTariffStates.waiting_for_service)

@router.message(StateFilter(SetTariffStates.waiting_for_service))
async def admin_set_tariff_service(message: types.Message, state: FSMContext):
    if message.text == "❌ Bekor qilish":
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=admin_menu_kb())
        return
    await state.update_data(service=message.text.strip())
    await message.answer("Narxni yuboring (raqam):", reply_markup=cancel_kb())
    await state.set_state(SetTariffStates.waiting_for_price)

@router.message(StateFilter(SetTariffStates.waiting_for_price))
async def admin_set_tariff_price(message: types.Message, state: FSMContext):
    if message.text == "❌ Bekor qilish":
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=admin_menu_kb())
        return
    try:
        price = float(message.text.strip())
    except ValueError:
        await message.answer("❌ Narx noto'g'ri. Raqam yuboring.")
        return
    await state.update_data(price=price)
    await message.answer("Ixtiyoriy izoh (yoki ❌ Bekor qilish):", reply_markup=cancel_kb())
    await state.set_state(SetTariffStates.waiting_for_note)

@router.message(StateFilter(SetTariffStates.waiting_for_note))
async def admin_set_tariff_note(message: types.Message, state: FSMContext):
    if message.text == "❌ Bekor qilish":
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=admin_menu_kb())
        return
    data = await state.get_data()
    service = data.get("service")
    price = data.get("price")
    note = message.text.strip()
    store.set_tariff(service, price, note)
    await message.answer(f"✅ Tariff o'rnatildi: {service} — {price}", reply_markup=admin_menu_kb())
    await state.clear()

# Tariff remove
@router.message(F.text == "Tariff o'chirish")
async def admin_remove_tariff_start(message: types.Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        await message.answer("❌ Sizda ruxsat yo'q.")
        return
    tariffs = store.list_tariffs()
    if not tariffs:
        await message.answer("❌ Tariflar mavjud emas.", reply_markup=admin_menu_kb())
        return
    text = "Tariflar:\n"
    for s, info in tariffs.items():
        text += f"• {s} — {info.get('price')} ({info.get('note','')})\n"
    text += "\nO'chirmoqchi bo'lgan xizmat nomini yuboring:"
    await message.answer(text, reply_markup=cancel_kb())
    await state.set_state(RemoveTariffStates.waiting_for_service)

@router.message(StateFilter(RemoveTariffStates.waiting_for_service))
async def admin_remove_tariff_receive(message: types.Message, state: FSMContext):
    if message.text == "❌ Bekor qilish":
        await state.clear()
        await message.answer("Bekor qilindi.", reply_markup=admin_menu_kb())
        return
    service = message.text.strip()
    store.remove_tariff(service)
    await message.answer("✅ Tariff o'chirildi (agar mavjud bo'lsa).", reply_markup=admin_menu_kb())
    await state.clear()

# Bookings list
@router.message(F.text == "Bronlar")
async def admin_list_bookings(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("❌ Sizda ruxsat yo'q.")
        return
    bookings = store.list_bookings()
    if not bookings:
        await message.answer("Bronlar mavjud emas.", reply_markup=admin_menu_kb())
        return
    text = "📋 Bronlar:\n\n"
    for b in sorted(bookings, key=lambda x: x.get("created_at"), reverse=True):
        created = datetime.fromtimestamp(b['created_at']).strftime('%d.%m.%Y %H:%M')
        text += f"#{b['id']} — {b.get('user_name')} — {b.get('note')}\nStatus: {b.get('status')} — {created}\n\n"
    await message.answer(text, reply_markup=admin_menu_kb())

# Statistics
@router.message(F.text == "Statistika")
async def admin_stats(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("❌ Sizda ruxsat yo'q.")
        return
    s7 = store.stats(since_days=7)
    s30 = store.stats(since_days=30)
    text = (
        f"📊 Statistika:\n\n"
        f"Oxirgi 7 kun — jami: {s7['total']}, tasdiq: {s7['approved']}, foiz: {s7['rate']:.1f}%\n"
        f"Oxirgi 30 kun — jami: {s30['total']}, tasdiq: {s30['approved']}, foiz: {s30['rate']:.1f}%"
    )
    await message.answer(text, reply_markup=admin_menu_kb())

# Admin back button
@router.message(F.text == "↩️ Orqaga")
async def admin_back(message: types.Message):
    if not is_admin(message.from_user.id):
        await message.answer("❌ Sizda ruxsat yo'q.")
        return
    await message.answer("Admin menyu:", reply_markup=admin_menu_kb())

# Start handler (shows either admin keyboard or user keyboard)
@router.message(F.text.in_({"/start", "start", "Start"}))
async def handle_start_text(message: types.Message):
    kb = admin_menu_kb() if is_admin(message.from_user.id) else user_menu_kb()
    await message.answer("👋 Brohouse botga xush kelibsiz.", reply_markup=kb)

@router.message()
async def catch_all(message: types.Message):
    if message.text and message.text.startswith("/"):
        await message.reply("Iltimos menyudagi tugmalar orqali amal bajaring.")
    # otherwise ignore benign text

# ============== Main: setup and polling ==============
async def main():
    if BOT_TOKEN == "PUT_YOUR_BOT_TOKEN_HERE" or not BOT_TOKEN:
        print("❌ BOT_TOKEN is not set. Update .env.")
        return

    print(f"✅ Starting bot. Main admin ID = {BOT_ADMIN_ID}")
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    # set basic commands (optional)
    await bot.set_my_commands([
        BotCommand(command="start", description="Botni ishga tushirish"),
    ])

    try:
        print("🚀 Bot starting (polling). Deleting any webhook ...")
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())

    