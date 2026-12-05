"""
Academy to'lov boti — talaba chek yuboradi, AI o'qiydi, Notion'ga yoziladi.

Oqim:
  /start -> ism (bir marta) -> "To'lov qilish" tugmasi -> faol karta
  -> talaba chek yuboradi -> AI o'qiydi -> tekshiruvlar -> Notion
  -> talabaga tasdiq, shubhali bo'lsa adminga xabar

Karta xabarlari chek kelganda yoki 1 soatdan keyin o'chiriladi.
Chek kelmasa yoki kech kelsa — adminga xabar boradi.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone, timedelta

import requests
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ----------------------------------------------------------------------------
# Sozlamalar
# ----------------------------------------------------------------------------

BOT_TOKEN = os.environ["BOT_TOKEN"]
ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
NOTION_TOKEN = os.environ["NOTION_TOKEN"]

DB_STUDENTS = os.environ["NOTION_STUDENTS_DB"]
DB_PAYMENTS = os.environ["NOTION_PAYMENTS_DB"]
DB_CARDS = os.environ["NOTION_CARDS_DB"]
DB_SALARY = os.environ.get("NOTION_SALARY_DB", "")  # Oylik to'lovlar (bo'sh bo'lsa — o'chiq)

ADMIN_CHAT_ID = int(os.environ["ADMIN_CHAT_ID"])
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-4-5-20251001")

TZ = timezone(timedelta(hours=5))
MAX_CHEK_YOSHI = 30          # kun — bundan eski chek shubhali
KARTA_MUDDATI = 60 * 60      # soniya — karta xabari shuncha turadi (1 soat)

BTN_TOLOV = "💳 To'lov qilish"
BTN_TOLOVLARIM = "📋 Mening to'lovlarim"

MENU = ReplyKeyboardMarkup(
    [[KeyboardButton(BTN_TOLOV)], [KeyboardButton(BTN_TOLOVLARIM)]],
    resize_keyboard=True,
)

# --- admin menyusi ---
BTN_OYLIK = "💼 Oylik to'lash"
BTN_HISOBOT = "📊 Bugungi hisobot"
BTN_TEKSHIRILMAGAN = "🔎 Tekshirilmaganlar"
BTN_KARTALAR = "💳 Kartalar"
BTN_TALABA = "👤 O'quvchi menyusi"
BTN_TUGATDIM = "✅ Tugatdim"

ADMIN_MENU = ReplyKeyboardMarkup(
    [
        [KeyboardButton(BTN_OYLIK)],
        [KeyboardButton(BTN_HISOBOT), KeyboardButton(BTN_TEKSHIRILMAGAN)],
        [KeyboardButton(BTN_KARTALAR), KeyboardButton(BTN_TALABA)],
    ],
    resize_keyboard=True,
)
OYLIK_MENU = ReplyKeyboardMarkup([[KeyboardButton(BTN_TUGATDIM)]], resize_keyboard=True)

RAQAMLAR = ["1️⃣", "2️⃣", "3️⃣", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
log = logging.getLogger("tolov-bot")

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Notion-Version": "2022-06-28",
    "Content-Type": "application/json",
}

ADMIN_USER_ID = int(
    os.environ.get("ADMIN_USER_ID", ADMIN_CHAT_ID if ADMIN_CHAT_ID > 0 else 0)
)

# Xodimlar guruhi. Qo'yilsa — har bir to'lov hisoboti shu yerga boradi, adminga
# esa faqat shubhali cheklar va xodimlar kiritgan o'zgarishlar yetib keladi.
XODIM_CHAT_ID = int(os.environ.get("XODIM_CHAT_ID", "0") or 0)
HISOBOT_CHAT_ID = XODIM_CHAT_ID or ADMIN_CHAT_ID

student_cache: dict[int, dict] = {}
write_lock = asyncio.Lock()
karta_navbat = {"n": 0}  # bir nechta faol karta bo'lsa — navbat bilan ko'rsatish
sorovlar: dict[str, dict] = {}  # tuzatish so'rovlari: page_id -> ma'lumot
oylik_kutish: dict[str, dict] = {}  # tasdiq kutayotgan oylik cheklari: kalit -> ma'lumot

# Bugungi sanoq — faqat xotirada (Railway qayta ishga tushsa noldan boshlanadi)
kunlik: dict = {"sana": None}


def hisob(nom: str) -> None:
    """Bugungi hisobot uchun sanoqni bittaga oshiradi. Yangi kun — yangi sanoq."""
    bugun = datetime.now(TZ).date()
    if kunlik.get("sana") != bugun:
        kunlik.clear()
        kunlik["sana"] = bugun
    kunlik[nom] = kunlik.get(nom, 0) + 1


def bugungi(nom: str) -> int:
    return kunlik.get(nom, 0) if kunlik.get("sana") == datetime.now(TZ).date() else 0


# ----------------------------------------------------------------------------
# Yordamchilar
# ----------------------------------------------------------------------------

def money(value) -> str:
    if value is None:
        return "—"
    try:
        return f"{int(round(float(value))):,}".replace(",", " ")
    except (TypeError, ValueError):
        return str(value)


def sana_matn(iso: str | None) -> str:
    if not iso:
        return "—"
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).strftime("%d.%m.%Y")
    except ValueError:
        return iso[:10]


def toshkent(dt: datetime) -> datetime:
    """Vaqtni Toshkent vaqtiga o'tkazadi. Siljishsiz vaqt Toshkent vaqti deb olinadi."""
    return dt.replace(tzinfo=TZ) if dt.tzinfo is None else dt.astimezone(TZ)


def vaqt_matn(dt: datetime | None) -> str:
    return toshkent(dt).strftime("%d.%m.%Y %H:%M") if dt else "—"


def iso_vaqt(iso: str | None) -> datetime | None:
    """ISO matnni datetime ga aylantiradi ("Z" ham tushuniladi). Xato bo'lsa — None."""
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso.strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def chek_sana_matn(iso: str | None) -> str:
    """Chekdagi sana: soat bo'lsa "kk.oo.yyyy ss:dd", bo'lmasa faqat sana."""
    if not iso:
        return "—"
    if "T" not in iso:
        return sana_matn(iso)
    dt = iso_vaqt(iso)
    return vaqt_matn(dt) if dt else iso[:16]


def davomiylik(soniya: float) -> str:
    """Vaqt oralig'ini o'qiladigan qilib yozadi: "4 kun", "2 soat 25 daqiqa"."""
    daqiqa = int(soniya // 60)
    kun, daqiqa = divmod(daqiqa, 24 * 60)
    soat, daqiqa = divmod(daqiqa, 60)
    if kun:
        return f"{kun} kun" + (f" {soat} soat" if soat else "")
    if soat:
        return f"{soat} soat" + (f" {daqiqa} daqiqa" if daqiqa else "")
    return f"{daqiqa} daqiqa"


def kechikish(chek_iso: str | None, qabul: datetime | None) -> str:
    """Chekdagi sana bilan qabul qilingan sana orasi 1 kundan oshsa — "⏰ 4 kun kech"."""
    chek = iso_vaqt(chek_iso) if chek_iso and "T" in chek_iso else None
    if chek is None and chek_iso:
        try:  # faqat sana bo'lsa — kun boshidan hisoblaymiz
            chek = datetime.fromisoformat(chek_iso[:10])
        except ValueError:
            chek = None
    if not chek or not qabul:
        return ""
    farq = (toshkent(qabul) - toshkent(chek)).total_seconds()
    return f"⏰ {davomiylik(farq)} kech" if farq > 24 * 3600 else ""


def oxirgi4(karta: str | None) -> str:
    raqamlar = re.sub(r"\D", "", karta or "")
    return raqamlar[-4:] if len(raqamlar) >= 4 else ""


def notion_id(page: dict) -> str:
    """
    Notion'ning avtomatik ID raqamini oladi (unique_id turidagi ustun).
    Prefiks qo'yilgan bo'lsa u ham qo'shiladi: "INV-42". Ustun topilmasa — "".
    Ustun nomiga bog'lanmaymiz, shuning uchun Notion'da nomi o'zgarsa ham ishlaydi.
    """
    for prop in (page.get("properties") or {}).values():
        if prop.get("type") != "unique_id":
            continue
        qiymat = prop.get("unique_id") or {}
        raqam = qiymat.get("number")
        if raqam is None:
            return ""
        prefiks = qiymat.get("prefix")
        return f"{prefiks}-{raqam}" if prefiks else str(raqam)
    return ""


def invoice_matn(
    ism: str, username: str | None, summa, sana: str | None, qabul: datetime | None, idr: str
) -> str:
    """
    Talabaga beriladigan invoice — xodimga uzatish uchun mo'ljallangan.
    sana — chekdagi sana (AI o'qigan), qabul — bot chekni olgan payt.
    """
    nik = f" (@{username})" if username else ""
    satrlar = [
        "#invoice",
        "",
        f"👤 {ism}{nik}",
        f"💰 Summa: {money(summa)} so'm",
        f"📅 Chekdagi sana: {chek_sana_matn(sana)}",
        f"📥 Qabul qilingan sana: {vaqt_matn(qabul)}",
    ]
    if idr:
        satrlar.append(f"🧾 ID: {idr}")
    satrlar += [
        "",
        "✅ To'lovingiz qabul qilindi!",
        "",
        "Summa to'g'ri o'qildimi? Agar noto'g'ri bo'lsa, quyidagi tugma orqali "
        "to'g'rilab qo'yishingiz mumkin — biz tekshirib tasdiqlaymiz.",
        "",
        "📤 Ushbu #invoice ni adminga yuboring.",
    ]
    return "\n".join(satrlar)


def notion_sana(iso: str | None) -> dict | None:
    """
    Notion uchun date property. Chekdagi vaqt Toshkent vaqti hisoblanadi.

    Notion qoidasi: time_zone berilsa, start ichida UTC siljishi (+05:00 yoki Z)
    bo'lmasligi kerak. Sana vaqtsiz bo'lsa — time_zone umuman berilmaydi.
    """
    if not iso:
        return None

    matn = iso.strip()
    if "T" not in matn:
        return {"start": matn[:10]}  # faqat sana — vaqt mintaqasi ma'nosiz

    # mavjud siljishni olib tashlaymiz: AI "Z" yoki "+05:00" qo'shib yuborishi mumkin
    sana_qism, _, vaqt_qism = matn.partition("T")
    vaqt_qism = re.split(r"[Zz+]|(?<=\d)-(?=\d\d:)", vaqt_qism)[0]

    bolak = vaqt_qism.split(":")
    while len(bolak) < 3:
        bolak.append("00")
    vaqt = ":".join(b.zfill(2)[:2] for b in bolak[:3])

    return {"start": f"{sana_qism[:10]}T{vaqt}", "time_zone": "Asia/Tashkent"}


def txt(prop: dict) -> str:
    return "".join(p.get("plain_text", "") for p in (prop.get("rich_text") or []))


def title_txt(prop: dict) -> str:
    return "".join(p.get("plain_text", "") for p in (prop.get("title") or []))


def rt(value):
    return {"rich_text": [{"text": {"content": str(value)[:1900]}}] if value else []}


# ----------------------------------------------------------------------------
# AI
# ----------------------------------------------------------------------------

SYSTEM_PROMPT = """You read payment receipts from Uzbekistan (bank apps, payment
services, PDF receipts). Receipts come from many different banks and apps, in
Uzbek, Russian or English, in any layout.

Work in two steps and output both.

STEP 1 — Read everything. Inside <transkript></transkript>, transcribe every
piece of text you can see, line by line, exactly as written, including labels,
amounts, names, card numbers, button captions, status text and timestamps.

STEP 2 — Extract. Inside <json></json>, output one JSON object with these keys:

{
  "chek_emas": boolean,
  "holat": string,            // "muvaffaqiyatli" | "tasdiqlanmagan" | "muvaffaqiyatsiz"
  "summa": number|null,       // amount that reached the RECIPIENT
  "komissiya": number|null,
  "bank": string|null,
  "sana": string|null,        // "YYYY-MM-DDTHH:MM" or "YYYY-MM-DD"
  "yuboruvchi": string|null,
  "qabul_kartasi": string|null,
  "qabul_ism": string|null,
  "tranzaksiya_id": string|null,
  "ishonch": number,          // 0.0-1.0
  "izoh": string|null         // short note in Uzbek if something is unclear
}

Rules:
- "summa" is what the recipient receives. If both an amount and a larger "with
  commission" / "total debited" figure are shown, take the smaller one and put
  the difference in "komissiya".
- Amounts are plain numbers: "450 000,00 UZS" -> 450000.
- If the screen is a pre-transfer confirmation form (a button like "O'tkazish",
  "Перевести", "Confirm" still waiting to be pressed), set "holat" to
  "tasdiqlanmagan".
- Missing field -> null. Never invent, never guess a year that is not shown.
- "ishonch" below 0.8 means a human should check it.
- Output nothing outside the two tags."""


def call_claude(file_bytes: bytes, media_type: str) -> dict:
    b64 = base64.standard_b64encode(file_bytes).decode()
    block_type = "document" if media_type == "application/pdf" else "image"

    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={
            "x-api-key": ANTHROPIC_API_KEY,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        json={
            "model": CLAUDE_MODEL,
            "max_tokens": 2000,
            "system": SYSTEM_PROMPT,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": block_type,
                            "source": {
                                "type": "base64",
                                "media_type": media_type,
                                "data": b64,
                            },
                        },
                        {"type": "text", "text": "Read this receipt."},
                    ],
                }
            ],
        },
        timeout=120,
    )
    r.raise_for_status()
    text = "".join(b.get("text", "") for b in r.json().get("content", []))

    match = re.search(r"<json>(.*?)</json>", text, re.S)
    if not match:
        raise ValueError(f"JSON topilmadi: {text[:300]}")

    data = json.loads(match.group(1).strip())
    tr = re.search(r"<transkript>(.*?)</transkript>", text, re.S)
    data["_transkript"] = tr.group(1).strip() if tr else ""
    return data


# ----------------------------------------------------------------------------
# Notion
# ----------------------------------------------------------------------------

def nq(db_id: str, filter_=None, sorts=None, limit=100) -> list:
    body: dict = {"page_size": min(limit, 100)}
    if filter_:
        body["filter"] = filter_
    if sorts:
        body["sorts"] = sorts
    r = requests.post(
        f"https://api.notion.com/v1/databases/{db_id}/query",
        headers=NOTION_HEADERS,
        json=body,
        timeout=30,
    )
    r.raise_for_status()
    return r.json()["results"]


def nq_hammasi(db_id: str, filter_=None, sorts=None, chegara=2000) -> list:
    """nq ning sahifalab o'qiydigan varianti — 100 tadan ko'p qator kerak bo'lganda."""
    natija, cursor = [], None
    while len(natija) < chegara:
        body: dict = {"page_size": 100}
        if filter_:
            body["filter"] = filter_
        if sorts:
            body["sorts"] = sorts
        if cursor:
            body["start_cursor"] = cursor
        r = requests.post(
            f"https://api.notion.com/v1/databases/{db_id}/query",
            headers=NOTION_HEADERS,
            json=body,
            timeout=30,
        )
        r.raise_for_status()
        javob = r.json()
        natija += javob["results"]
        if not javob.get("has_more"):
            break
        cursor = javob.get("next_cursor")
    return natija


def ncreate(db_id: str, props: dict) -> dict:
    r = requests.post(
        "https://api.notion.com/v1/pages",
        headers=NOTION_HEADERS,
        json={
            "parent": {"type": "database_id", "database_id": db_id},
            "properties": props,
        },
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def nget(page_id: str) -> dict:
    r = requests.get(
        f"https://api.notion.com/v1/pages/{page_id}", headers=NOTION_HEADERS, timeout=30
    )
    r.raise_for_status()
    return r.json()


def summani_yangilash(page_id: str, yangi_summa: float, kim: str) -> None:
    """Summani yangilaydi, eski qiymatni Izohga yozib qo'yadi."""
    page = nget(page_id)
    p = page["properties"]
    eski = p.get("Summa", {}).get("number")
    eski_izoh = txt(p.get("Izoh", {}))
    qayd = f"summa {money(eski)} dan {money(yangi_summa)} ga o'zgartirildi ({kim})"
    nupdate(
        page_id,
        {
            "Summa": {"number": yangi_summa},
            "Izoh": rt(f"{eski_izoh}; {qayd}" if eski_izoh else qayd),
        },
    )


async def yangilangan_invoice(context, page_id: str) -> None:
    """
    Summa o'zgargach talabaga yangi invoice yuboradi — eskisi qo'lida qolib,
    xodimda ikki xil raqam paydo bo'lmasligi uchun.
    """
    try:
        page = await asyncio.to_thread(nget, page_id)
    except Exception:
        log.exception("Yangi invoice uchun qator o'qilmadi")
        return

    p = page["properties"]
    tg_id = txt(p.get("Telegram ID", {})).strip()
    if not tg_id.lstrip("-").isdigit():
        return

    student = await asyncio.to_thread(get_student, int(tg_id))
    ism = (student or {}).get("ism") or title_txt(p.get("Ism", {}))

    matn = invoice_matn(
        ism,
        (student or {}).get("username"),
        p.get("Summa", {}).get("number"),
        (p.get("Sana", {}).get("date") or {}).get("start"),
        iso_vaqt(page.get("created_time")),
        notion_id(page),
    )

    try:
        await context.bot.send_message(
            int(tg_id),
            "♻️ Summa to'g'rilandi. Yangilangan invoice:\n\n"
            + matn
            + "\n\n⚠️ Oldingi invoice bekor — xodimga shuni yuboring.",
        )
    except Exception:
        log.exception("Yangi invoice yuborilmadi")


def nupdate(page_id: str, props: dict) -> dict:
    r = requests.patch(
        f"https://api.notion.com/v1/pages/{page_id}",
        headers=NOTION_HEADERS,
        json={"properties": props},
        timeout=30,
    )
    r.raise_for_status()
    return r.json()


def upload_file(file_bytes: bytes, filename: str, content_type: str) -> str | None:
    try:
        r = requests.post(
            "https://api.notion.com/v1/file_uploads",
            headers=NOTION_HEADERS,
            json={"filename": filename, "content_type": content_type},
            timeout=30,
        )
        r.raise_for_status()
        info = r.json()
        url = info.get("upload_url") or (
            f"https://api.notion.com/v1/file_uploads/{info['id']}/send"
        )
        r2 = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {NOTION_TOKEN}",
                "Notion-Version": "2022-06-28",
            },
            files={"file": (filename, file_bytes, content_type)},
            timeout=120,
        )
        r2.raise_for_status()
        return info["id"]
    except Exception as exc:
        log.warning("Fayl yuklanmadi: %s", exc)
        return None


def get_student(tg_id: int) -> dict | None:
    if tg_id in student_cache:
        return student_cache[tg_id]
    rows = nq(
        DB_STUDENTS,
        {"property": "Telegram ID", "rich_text": {"equals": str(tg_id)}},
        limit=1,
    )
    if not rows:
        return None
    info = {
        "page_id": rows[0]["id"],
        "ism": title_txt(rows[0]["properties"].get("Ism", {})),
        "username": txt(rows[0]["properties"].get("Username", {})).lstrip("@"),
    }
    student_cache[tg_id] = info
    return info


def create_student(tg_id: int, ism: str, username: str, profil: str) -> dict:
    page = ncreate(
        DB_STUDENTS,
        {
            "Ism": {"title": [{"text": {"content": ism[:200]}}]},
            "Telegram ID": rt(tg_id),
            "Username": rt(f"@{username}" if username else ""),
            "Profil nomi": rt(profil),
        },
    )
    info = {"page_id": page["id"], "ism": ism, "username": username}
    student_cache[tg_id] = info
    return info


def get_cards() -> dict:
    """Kartalarni har safar Notion'dan o'qiydi — kesh yo'q, o'zgarish darhol ko'rinadi."""
    faol, eski = [], []
    for row in nq(DB_CARDS, limit=50):
        p = row["properties"]
        karta = {
            "page_id": row["id"],
            "raqam": title_txt(p.get("Karta raqami", {})),
            "egasi": txt(p.get("Egasi", {})),
            "bank": txt(p.get("Bank", {})),
        }
        if not karta["raqam"]:
            continue
        holat = (p.get("Holati", {}).get("select") or {}).get("name")
        if holat == "Faol":
            faol.append(karta)
        elif holat == "Eski":
            eski.append(karta)

    # tartib doimiy bo'lishi uchun — navbat to'g'ri aylanishi kerak
    faol.sort(key=lambda k: k["raqam"])
    return {"faol": faol, "eski": eski}


def karta_topish(cards: dict, qabul_raqam: str | None) -> dict | None:
    """Chekdagi qabul kartasi bazadagi qaysi kartaga mos kelishini topadi."""
    oxiri = oxirgi4(qabul_raqam)
    if not oxiri:
        return None
    for karta in cards.get("faol", []) + cards.get("eski", []):
        if oxirgi4(karta["raqam"]) == oxiri:
            return karta
    return None


def find_duplicate(
    file_hash: str, tranzaksiya_id: str | None, db_id: str = DB_PAYMENTS
) -> dict | None:
    rows = nq(
        db_id, {"property": "Fayl izi", "rich_text": {"equals": file_hash}}, limit=1
    )
    if rows:
        return rows[0]

    tid = (tranzaksiya_id or "").strip()
    if tid:
        rows = nq(
            db_id,
            {"property": "Tranzaksiya ID", "rich_text": {"equals": tid}},
            limit=1,
        )
        if rows:
            return rows[0]
    return None


def bir_kunda_takror(tg_id: int, summa, sana: str | None) -> dict | None:
    """Shu talabadan shu kuni aynan shu summa allaqachon kelganmi?"""
    if summa is None or not sana:
        return None
    rows = nq(
        DB_PAYMENTS,
        {
            "and": [
                {"property": "Telegram ID", "rich_text": {"equals": str(tg_id)}},
                {"property": "Summa", "number": {"equals": float(summa)}},
                {"property": "Sana", "date": {"equals": sana[:10]}},
            ]
        },
        limit=1,
    )
    return rows[0] if rows else None


def izoh_qoshish(page_id: str, eski_izoh: str, qoshimcha: str) -> None:
    matn = f"{eski_izoh}; {qoshimcha}" if eski_izoh else qoshimcha
    nupdate(page_id, {"Izoh": rt(matn)})


# ----------------------------------------------------------------------------
# Tekshiruvlar
# ----------------------------------------------------------------------------

def tekshir(data: dict, tg_id: int) -> tuple[list[str], dict | None, dict | None]:
    """(muammolar ro'yxati, bir kundagi takror yozuv, topilgan karta)"""
    muammolar = []
    cards = get_cards()

    if data.get("holat") != "muvaffaqiyatli":
        muammolar.append("to'lov tasdiqlanmagan yoki muvaffaqiyatsiz")

    if (data.get("ishonch") or 0) < 0.8:
        muammolar.append("chek aniq o'qilmadi")

    if data.get("summa") is None:
        muammolar.append("summa topilmadi")

    sana = data.get("sana")
    if not sana:
        muammolar.append("chekda sana yo'q")
    else:
        try:
            d = datetime.fromisoformat(sana.replace("Z", "+00:00"))
            if d.tzinfo is None:
                d = d.replace(tzinfo=TZ)
            yosh = (datetime.now(TZ) - d).days
            if yosh > MAX_CHEK_YOSHI:
                muammolar.append(f"chek {yosh} kun oldingi")
        except ValueError:
            muammolar.append("sana noto'g'ri formatda")

    karta = karta_topish(cards, data.get("qabul_kartasi"))
    qabul = oxirgi4(data.get("qabul_kartasi"))
    if qabul:
        if not karta:
            muammolar.append(f"boshqa kartaga tushgan (...{qabul})")
        elif karta not in cards.get("faol", []):
            muammolar.append("eski kartaga to'langan")

    takror = bir_kunda_takror(tg_id, data.get("summa"), sana)
    if takror:
        muammolar.append("shu talabadan bugun aynan shu summa allaqachon kelgan")

    return muammolar, takror, karta


# ----------------------------------------------------------------------------
# Karta xabarlarini boshqarish
# ----------------------------------------------------------------------------

async def kartani_tozalash(context, chat_id: int, user_data: dict, taskni_bekor=True):
    for mid in user_data.pop("karta_msg_ids", []):
        try:
            await context.bot.delete_message(chat_id, mid)
        except Exception:
            pass

    task = user_data.pop("karta_task", None)
    if task and taskni_bekor:
        task.cancel()

    user_data.pop("chek_kutilmoqda", None)


async def karta_taymeri(context, chat_id: int, user_data: dict):
    try:
        await asyncio.sleep(KARTA_MUDDATI)
    except asyncio.CancelledError:
        return
    await kartani_tozalash(context, chat_id, user_data, taskni_bekor=False)

    # chek kelmadi — adminga xabar
    berilgan = user_data.get("karta_berilgan") or {}
    try:
        await context.bot.send_message(
            ADMIN_CHAT_ID,
            "🕐 Chek kelmadi\n\n"
            f"👤 {berilgan.get('kim', chat_id)}\n"
            f"💳 Karta berildi: {vaqt_matn(berilgan.get('vaqt'))}"
            f" ({berilgan.get('karta', '—')})\n"
            f"⏳ {davomiylik(KARTA_MUDDATI)} ichida chek yuborilmadi",
        )
    except Exception:
        log.exception("'Chek kelmadi' xabari yuborilmadi")
    hisob("chek_kelmadi")


async def adminga_rad(
    context, message, sarlavha: str, satrlar: list[str], tur: str = "boshqa"
) -> None:
    """
    Qabul qilinmagan chek haqida adminga xabar va chek faylining o'zi.
    Xatosi talabaga ta'sir qilmasligi kerak — shuning uchun hammasi try ichida.
    tur — bugungi hisobot uchun: kech / oqilmadi / chek_emas / takroriy / notion.
    """
    hisob("rad")
    hisob(f"rad_{tur}")
    user = message.from_user
    nik = f" (@{user.username})" if user.username else ""
    student = student_cache.get(user.id) or {}
    ism = student.get("ism") or " ".join(filter(None, [user.first_name, user.last_name]))
    matn = "\n".join([sarlavha, "", f"👤 {ism}{nik}", *satrlar])
    try:
        await context.bot.send_message(ADMIN_CHAT_ID, matn[:4000])
        if message.photo:
            await context.bot.send_photo(ADMIN_CHAT_ID, message.photo[-1].file_id)
        elif message.document:
            await context.bot.send_document(ADMIN_CHAT_ID, message.document.file_id)
    except Exception:
        log.exception("Adminga rad xabari yuborilmadi")


# ----------------------------------------------------------------------------
# Handlerlar
# ----------------------------------------------------------------------------

async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if admin_rejimida(update, context):
        await admin_menyusi(update, context)
        return
    student = await asyncio.to_thread(get_student, user.id)

    if student:
        await update.message.reply_text(
            f"👋 Assalomu alaykum, {student['ism']}!\n\n"
            f"To'lov qilish uchun pastdagi tugmadan foydalaning. 👇",
            reply_markup=MENU,
        )
        return

    context.user_data["kutilmoqda"] = "ism"
    await update.message.reply_text(
        "👋 Assalomu alaykum!\n\n"
        "Ro'yxatdan o'tish uchun ism va familiyangizni yozing.\n\n"
        "✍️ Masalan: Aziza Karimova"
    )


async def on_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    matn = (update.message.text or "").strip()

    if admin_rejimida(update, context) and await admin_matni(update, context, matn):
        return

    if matn == BTN_TOLOV:
        await show_card(update, context)
        return

    if matn == BTN_TOLOVLARIM:
        await show_payments(update, context)
        return

    if await tuzatishni_qabul_qilish(update, context, matn):
        return

    if context.user_data.get("kutilmoqda") == "ism":
        if (
            len(matn) < 3
            or len(matn) > 60
            or not re.search(r"[A-Za-zА-Яа-яЎўҚқҒғҲҳ]{2}", matn)
        ):
            await update.message.reply_text(
                "✍️ Iltimos, ism va familiyangizni to'liq yozing.\n\n"
                "Masalan: Aziza Karimova"
            )
            return

        try:
            student = await asyncio.to_thread(
                create_student,
                user.id,
                matn,
                user.username or "",
                " ".join(filter(None, [user.first_name, user.last_name])),
            )
        except Exception:
            log.exception("Ro'yxatga yozishda xato")
            await update.message.reply_text(
                "⚠️ Xatolik yuz berdi. Iltimos, birozdan keyin qaytadan urinib ko'ring."
            )
            return

        context.user_data.pop("kutilmoqda", None)
        await update.message.reply_text(
            f"✅ Rahmat, {student['ism']}!\n\n"
            f"Ro'yxatdan o'tdingiz. To'lov qilish uchun pastdagi tugmadan "
            f"foydalaning. 👇",
            reply_markup=MENU,
        )
        return

    student = await asyncio.to_thread(get_student, user.id)
    if not student:
        context.user_data["kutilmoqda"] = "ism"
        await update.message.reply_text(
            "✍️ Avval ism va familiyangizni yozing.\n\nMasalan: Aziza Karimova"
        )
        return

    await update.message.reply_text(
        "👇 To'lov qilish uchun pastdagi tugmadan foydalaning.", reply_markup=MENU
    )


async def show_card(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    chat_id = update.effective_chat.id

    student = await asyncio.to_thread(get_student, user.id)
    if not student:
        context.user_data["kutilmoqda"] = "ism"
        await update.message.reply_text(
            "✍️ Avval ism va familiyangizni yozing.\n\nMasalan: Aziza Karimova"
        )
        return

    # oldingi karta xabarlari bo'lsa — o'chiramiz
    await kartani_tozalash(context, chat_id, context.user_data)

    try:
        cards = await asyncio.to_thread(get_cards)
    except Exception:
        log.exception("Kartalarni o'qishda xato")
        await update.message.reply_text(
            "⚠️ Xatolik yuz berdi. Iltimos, birozdan keyin qaytadan urinib ko'ring."
        )
        return

    faol_kartalar = cards.get("faol", [])
    if not faol_kartalar:
        log.error("Kartalar bazasida 'Faol' karta yo'q!")
        await update.message.reply_text(
            "⚠️ Hozircha to'lov kartasi mavjud emas.\n"
            "Iltimos, administratorga murojaat qiling."
        )
        return

    # navbat bilan: har safar keyingi faol karta
    faol = faol_kartalar[karta_navbat["n"] % len(faol_kartalar)]
    karta_navbat["n"] += 1

    satrlar = ["💳 To'lov kartasi", ""]
    if faol["egasi"]:
        satrlar.append(f"👤 Karta egasi: {faol['egasi']}")
    if faol["bank"]:
        satrlar.append(f"🏦 Bank: {faol['bank']}")
    satrlar += ["", "👇 Raqamni bosib nusxalang"]

    m1 = await update.message.reply_text("\n".join(satrlar))
    m2 = await update.message.reply_text(
        f"`{faol['raqam']}`", parse_mode="MarkdownV2"
    )
    m3 = await update.message.reply_text(
        "📄 To'lovni amalga oshirgach, chekni shu yerga yuboring.\n\n"
        "⏳ Chekni 1 soat ichida yuboring — karta raqami o'zgarishi mumkin.\n\n"
        "✅ Eng yaxshisi — bank ilovasidan chekni PDF qilib yuklab, "
        "shu faylni yuborish. Bunda ma'lumotlar aniq o'qiladi.\n"
        "📸 Imkoni bo'lmasa, screenshot ham bo'ladi."
    )

    context.user_data["karta_msg_ids"] = [m1.message_id, m2.message_id, m3.message_id]
    context.user_data["chek_kutilmoqda"] = True
    # vaqt tugagach ham saqlanadi — kech chek kelsa adminga aytish uchun
    nik = f" (@{user.username})" if user.username else ""
    context.user_data["karta_berilgan"] = {
        "vaqt": datetime.now(TZ),
        "karta": f"{faol['bank'] or 'karta'} ...{oxirgi4(faol['raqam'])}",
        "kim": f"{student['ism']}{nik}",
    }
    context.user_data["karta_task"] = asyncio.create_task(
        karta_taymeri(context, chat_id, context.user_data)
    )


async def show_payments(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    student = await asyncio.to_thread(get_student, user.id)
    if not student:
        context.user_data["kutilmoqda"] = "ism"
        await update.message.reply_text(
            "✍️ Avval ism va familiyangizni yozing.\n\nMasalan: Aziza Karimova"
        )
        return

    try:
        rows = await asyncio.to_thread(
            nq,
            DB_PAYMENTS,
            {"property": "Telegram ID", "rich_text": {"equals": str(user.id)}},
            [{"property": "Sana", "direction": "ascending"}],
            100,
        )
    except Exception:
        log.exception("To'lovlarni o'qishda xato")
        await update.message.reply_text("⚠️ Xatolik yuz berdi. Keyinroq urinib ko'ring.")
        return

    if not rows:
        await update.message.reply_text(
            "📋 Hozircha to'lovlaringiz yo'q.", reply_markup=MENU
        )
        return

    satrlar, jami = [], 0.0
    for i, row in enumerate(rows):
        p = row["properties"]
        summa = p.get("Summa", {}).get("number")
        sana = (p.get("Sana", {}).get("date") or {}).get("start")
        jami += summa or 0
        belgi = RAQAMLAR[i] if i < len(RAQAMLAR) else f"{i + 1}."
        satrlar.append(f"{belgi} {money(summa)} so'm — {sana_matn(sana)}")

    await update.message.reply_text(
        "📋 Sizning to'lovlaringiz\n\n"
        + "\n".join(satrlar)
        + f"\n\n💰 Jami: {money(jami)} so'm",
        reply_markup=MENU,
    )


async def chek_faylini_olish(context, message) -> tuple[bytes, str, str] | None:
    """Telegram'dan chek faylini yuklab oladi. Yaroqsiz bo'lsa — javob yozib, None."""
    if message.photo:
        tg_file = await context.bot.get_file(message.photo[-1].file_id)
        file_bytes = bytes(await tg_file.download_as_bytearray())
        return file_bytes, "image/jpeg", f"chek_{message.message_id}.jpg"

    doc = message.document
    mt = (doc.mime_type or "").lower()
    if mt not in ("application/pdf", "image/jpeg", "image/png", "image/webp"):
        await message.reply_text("📄 Faqat PDF yoki rasm yuboring.")
        return None
    if doc.file_size and doc.file_size > 18 * 1024 * 1024:
        await message.reply_text("📸 Fayl juda katta. Kichikroq rasm yuboring.")
        return None
    tg_file = await context.bot.get_file(doc.file_id)
    file_bytes = bytes(await tg_file.download_as_bytearray())
    return file_bytes, mt, doc.file_name or f"chek_{message.message_id}"


async def on_receipt(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    message = update.message
    chat_id = update.effective_chat.id

    # --- admin: oylik cheki yoki ogohlantirish ---
    if admin_rejimida(update, context):
        if context.user_data.get("rejim") == "oylik":
            await oylik_cheki(update, context)
        else:
            await message.reply_text(
                "💼 Oylik cheki bo'lsa, avval \"💼 Oylik to'lash\" tugmasini bosing.",
                reply_markup=ADMIN_MENU,
            )
        return

    student = await asyncio.to_thread(get_student, user.id)
    if not student:
        context.user_data["kutilmoqda"] = "ism"
        await message.reply_text(
            "✍️ Avval ism va familiyangizni yozing.\n\nMasalan: Aziza Karimova"
        )
        return

    qabul = toshkent(message.date)  # bot chekni olgan payt

    if not context.user_data.get("chek_kutilmoqda"):
        await message.reply_text(
            "⏳ Vaqt tugadi — karta raqami eskirgan bo'lishi mumkin.\n\n"
            "💳 \"To'lov qilish\" tugmasini bosib, yangi kartani oling. 👇",
            reply_markup=MENU,
        )
        berilgan = context.user_data.get("karta_berilgan")
        if berilgan:
            kech = davomiylik((qabul - berilgan["vaqt"]).total_seconds() - KARTA_MUDDATI)
            satrlar = [
                f"💳 Karta berilgan: {vaqt_matn(berilgan['vaqt'])} ({berilgan['karta']})",
                f"📥 Chek yuborildi: {vaqt_matn(qabul)} ({kech} kech)",
            ]
        else:
            satrlar = [
                "💳 Karta berilgan vaqti noma'lum "
                "(karta so'ralmagan yoki bot qayta ishga tushgan)",
                f"📥 Chek yuborildi: {vaqt_matn(qabul)}",
            ]
        await adminga_rad(context, message, "⛔ Kech chek — qabul qilinmadi", satrlar, "kech")
        return

    # --- fayl ---
    fayl = await chek_faylini_olish(context, message)
    if not fayl:
        return
    file_bytes, media_type, filename = fayl

    kutish = await message.reply_text("⏳ Chekingiz tekshirilmoqda...")

    try:
        data = await asyncio.to_thread(call_claude, file_bytes, media_type)
    except Exception:
        log.exception("AI xatosi")
        await kutish.edit_text(
            "⚠️ Chekni o'qib bo'lmadi.\n\nIltimos, qaytadan yuboring."
        )
        await adminga_rad(
            context, message, "⚠️ Chek o'qilmadi — qabul qilinmadi",
            [f"📥 Chek yuborildi: {vaqt_matn(qabul)}", "Sabab: AI chekni o'qiy olmadi"],
            "oqilmadi",
        )
        return

    log.info("Transkript (%s): %s", student["ism"], data.get("_transkript", "")[:400])

    if data.get("chek_emas"):
        await kutish.edit_text(
            "❌ Bu to'lov chekiga o'xshamadi\n\n"
            "📄 Iltimos, to'lov chekini yuboring — bank ilovasidan PDF qilib "
            "yuklang yoki screenshot oling."
        )
        await adminga_rad(
            context, message, "❌ Chek emas — qabul qilinmadi",
            [f"📥 Yuborildi: {vaqt_matn(qabul)}", "Sabab: AI bu faylni to'lov cheki deb topmadi"],
            "chek_emas",
        )
        return

    file_hash = hashlib.sha256(file_bytes).hexdigest()[:40]

    async with write_lock:
        try:
            duplicate = await asyncio.to_thread(
                find_duplicate, file_hash, data.get("tranzaksiya_id")
            )
        except Exception:
            log.exception("Dublikat tekshiruvida xato")
            duplicate = None

        if duplicate:
            await kutish.edit_text(
                "♻️ Bu chek avval yuborilgan\n\nYangi to'lov uchun yangi chek yuboring."
            )
            eski_id = notion_id(duplicate) if isinstance(duplicate, dict) else ""
            await adminga_rad(
                context, message, "♻️ Takroriy chek — qabul qilinmadi",
                [
                    f"📥 Yuborildi: {vaqt_matn(qabul)}",
                    "Sabab: bu chek avval yuborilgan"
                    + (f" (ID: {eski_id})" if eski_id else ""),
                ],
                "takroriy",
            )
            return

        try:
            muammolar, takror, karta = await asyncio.to_thread(tekshir, data, user.id)
        except Exception:
            log.exception("Tekshiruvda xato")
            muammolar, takror, karta = [], None, None

        izoh = "; ".join(muammolar)
        if data.get("izoh"):
            izoh = f"{izoh}; {data['izoh']}" if izoh else data["izoh"]

        props = {
            "Ism": {"title": [{"text": {"content": student["ism"][:200]}}]},
            "O'quvchi": {"relation": [{"id": student["page_id"]}]},
            "Telegram ID": rt(user.id),
            "Summa": {"number": data.get("summa")},
            "Izoh": rt(izoh),
            "Tranzaksiya ID": rt(data.get("tranzaksiya_id")),
            "Fayl izi": rt(file_hash),
            "Qabul kartasi": rt(data.get("qabul_kartasi")),
        }
        if karta:
            props["Karta"] = {"relation": [{"id": karta["page_id"]}]}
        sana_prop = notion_sana(data.get("sana"))
        if sana_prop:
            props["Sana"] = {"date": sana_prop}

        upload_id = await asyncio.to_thread(
            upload_file, file_bytes, filename, media_type
        )
        if upload_id:
            props["Chek"] = {
                "files": [
                    {
                        "type": "file_upload",
                        "file_upload": {"id": upload_id},
                        "name": filename,
                    }
                ]
            }

        try:
            page = await asyncio.to_thread(ncreate, DB_PAYMENTS, props)
        except Exception:
            log.exception("Notion yozishda xato")
            await kutish.edit_text(
                "⚠️ Xatolik yuz berdi.\n\nIltimos, birozdan keyin qaytadan yuboring."
            )
            await adminga_rad(
                context, message, "⚠️ Notion'ga yozilmadi — qabul qilinmadi",
                [
                    f"📥 Yuborildi: {vaqt_matn(qabul)}",
                    f"💰 Summa: {money(data.get('summa'))} so'm",
                    "Sabab: Notion xatosi (Railway logida batafsil)",
                ],
                "notion",
            )
            return

        # takroriy bo'lsa — eski yozuvga ham eslatma
        if takror:
            try:
                await asyncio.to_thread(
                    izoh_qoshish,
                    takror["id"],
                    txt(takror["properties"].get("Izoh", {})),
                    "shu kuni shu summa ikkinchi marta kelgan",
                )
            except Exception:
                log.exception("Eski yozuvga izoh yozilmadi")

    # --- karta xabarlarini o'chirish ---
    await kartani_tozalash(context, chat_id, context.user_data)
    context.user_data.pop("karta_berilgan", None)  # chek keldi — eslab qolish shart emas

    pid = page["id"].replace("-", "")
    idr = notion_id(page)

    await kutish.edit_text(
        invoice_matn(
            student["ism"], user.username, data.get("summa"), data.get("sana"), qabul, idr
        ),
        reply_markup=InlineKeyboardMarkup(
            [[InlineKeyboardButton("✏️ Summani o'zgartirish", callback_data=f"t:{pid}")]]
        ),
    )

    # --- hisobot: xodimlar guruhiga (yoki guruh bo'lmasa — adminga) ---
    nik = f" (@{user.username})" if user.username else ""
    karta_matn = (
        f"{karta['bank'] or 'karta'} ...{oxirgi4(karta['raqam'])}"
        if karta
        else (data.get("qabul_kartasi") or "—")
    )
    shubhali = bool(muammolar)
    if shubhali:
        hisob("shubhali")
    sarlavha = "⚠️ Yangi to'lov — tekshirish kerak" if shubhali else "✅ Yangi to'lov"
    kech = kechikish(data.get("sana"), qabul)
    matn = (
        f"{sarlavha}\n\n"
        f"👤 O'quvchi: {student['ism']}{nik}\n"
        f"💰 Summa: {money(data.get('summa'))} so'm\n"
        f"📅 Chekdagi sana: {chek_sana_matn(data.get('sana'))}\n"
        f"📥 Qabul qilingan sana: {vaqt_matn(qabul)}{'  ' + kech if kech else ''}\n"
        f"🏦 Bank: {data.get('bank') or '—'}\n"
        f"💳 Karta: {karta_matn}"
    )
    if data.get("komissiya"):
        matn += f"\n🧾 Komissiya: {money(data['komissiya'])} so'm"
    if muammolar:
        matn += f"\n\n❗️ Sabab: {', '.join(muammolar)}"

    bayroq = "1" if shubhali else "0"
    tugmalar = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Tekshirildi", callback_data=f"v:{pid}:{bayroq}"),
                InlineKeyboardButton(
                    "✏️ Summani o'zgartirish", callback_data=f"a:{pid}:{bayroq}"
                ),
            ]
        ]
    )

    try:
        await context.bot.send_message(HISOBOT_CHAT_ID, matn, reply_markup=tugmalar)
        if message.photo:
            await context.bot.send_photo(HISOBOT_CHAT_ID, message.photo[-1].file_id)
        elif message.document:
            await context.bot.send_document(HISOBOT_CHAT_ID, message.document.file_id)
    except Exception:
        log.exception("Hisobot yuborilmadi")

    # shubhali bo'lsa — adminga ham nusxa (xodimlar guruhi alohida bo'lsa)
    if shubhali and XODIM_CHAT_ID and ADMIN_CHAT_ID != XODIM_CHAT_ID:
        try:
            await context.bot.send_message(
                ADMIN_CHAT_ID, matn + "\n\n(nusxa — xodimlar guruhiga ham yuborildi)"
            )
        except Exception:
            log.exception("Adminga nusxa yuborilmadi")


def kim(user) -> str:
    """Tugmani bosgan odamning ko'rinadigan nomi."""
    ism = " ".join(filter(None, [user.first_name, user.last_name])) or str(user.id)
    return f"{ism} (@{user.username})" if user.username else ism


def xodimmi(query) -> bool:
    """Tugmani bosishga ruxsat bormi: admin yoki xodimlar guruhidagi odam."""
    if ADMIN_USER_ID and query.from_user.id == ADMIN_USER_ID:
        return True
    if XODIM_CHAT_ID and query.message and query.message.chat_id == XODIM_CHAT_ID:
        return True
    if not ADMIN_USER_ID and not XODIM_CHAT_ID:
        return True
    return False


async def adminga_xabar(context, qayerdan_chat_id: int, matn: str) -> None:
    """Xodimlar guruhida qilingan ishni adminga bildiradi."""
    if not XODIM_CHAT_ID or qayerdan_chat_id != XODIM_CHAT_ID:
        return  # ish adminning o'zida bo'lgan — takror xabar kerak emas
    try:
        await context.bot.send_message(ADMIN_CHAT_ID, matn[:4000])
    except Exception:
        log.exception("Adminga xabar yuborilmadi")


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    user = query.from_user
    amal, _, qolgan = query.data.partition(":")

    # --- admin: oylik chekini tasdiqlash / summani o'zgartirish ---
    if amal in ("oy", "oe"):
        await oylik_tugma(update, context, amal, qolgan)
        return

    # --- talaba: summani o'zgartirmoqchi ---
    if amal == "t":
        context.user_data["tuzatish"] = qolgan
        await query.answer()
        await query.message.reply_text(
            "✏️ To'g'ri summani yozing (faqat raqam).\n\n"
            "Masalan: 450000\n\n"
            "Bekor qilish uchun: /bekor"
        )
        return

    # --- xodim yoki admin: summani to'g'rilash ---
    if amal == "a":
        if not xodimmi(query):
            await query.answer("Sizda ruxsat yo'q", show_alert=True)
            return
        page_id, _, bayroq = qolgan.partition(":")
        context.user_data["admin_tuzatish"] = {
            "page_id": page_id,
            "shubhali": bayroq == "1",
            "chat_id": query.message.chat_id,
            "message_id": query.message.message_id,
            "matn": query.message.text or "",
        }
        await query.answer()
        await query.message.reply_text(
            "✏️ Yangi summani yozing (faqat raqam).\n\nBekor qilish uchun: /bekor"
        )
        return

    # --- xodim yoki admin: tekshirildi ---
    if amal == "v":
        if not xodimmi(query):
            await query.answer("Sizda ruxsat yo'q", show_alert=True)
            return

        page_id, _, bayroq = qolgan.partition(":")
        ism = kim(user)
        try:
            await asyncio.to_thread(
                nupdate,
                page_id,
                {"Tekshirildi": {"checkbox": True}, "Kim tekshirdi": rt(ism)},
            )
        except Exception as exc:
            await query.answer(f"Xato: {exc}"[:180], show_alert=True)
            return

        await query.answer("Belgilandi")
        await query.edit_message_text((query.message.text or "") + f"\n\n✅ {ism} tekshirdi")

        if bayroq == "1":
            await adminga_xabar(
                context,
                query.message.chat_id,
                f"✅ Shubhali chek tekshirildi\n\n"
                f"👤 Xodim: {ism}\n\n"
                f"{query.message.text or ''}",
            )
        return

    # --- talaba so'rovini tasdiqlash yoki rad etish ---
    if amal in ("ok", "no"):
        if not xodimmi(query):
            await query.answer("Sizda ruxsat yo'q", show_alert=True)
            return

        sorov = sorovlar.pop(qolgan, None)
        if not sorov:
            await query.answer("So'rov topilmadi yoki allaqachon hal qilingan", show_alert=True)
            return

        ism = kim(user)

        if amal == "no":
            await query.answer("Rad etildi")
            await query.edit_message_text(
                (query.message.text or "") + f"\n\n❌ {ism} rad etdi"
            )
            await adminga_xabar(
                context,
                query.message.chat_id,
                f"❌ Talaba so'rovi rad etildi\n\n"
                f"👤 Xodim: {ism}\n\n{query.message.text or ''}",
            )
            try:
                await context.bot.send_message(
                    sorov["chat_id"],
                    "❌ Summani o'zgartirish so'rovingiz rad etildi.\n\n"
                    "Savol bo'lsa, administratorga murojaat qiling.",
                )
            except Exception:
                log.exception("Talabaga xabar yuborilmadi")
            return

        try:
            await asyncio.to_thread(
                summani_yangilash,
                sorov["page_id"],
                sorov["yangi"],
                f"talaba so'rovi, tasdiqladi: {ism}",
            )
        except Exception as exc:
            await query.answer(f"Xato: {exc}"[:180], show_alert=True)
            sorovlar[qolgan] = sorov
            return

        await query.answer("Tasdiqlandi")
        await query.edit_message_text(
            (query.message.text or "") + f"\n\n✅ {ism} tasdiqladi"
        )
        await adminga_xabar(
            context,
            query.message.chat_id,
            f"✅ Talaba so'rovi tasdiqlandi\n\n"
            f"👤 Xodim: {ism}\n"
            f"💰 Yangi summa: {money(sorov['yangi'])} so'm\n\n{query.message.text or ''}",
        )
        await yangilangan_invoice(context, sorov["page_id"])


async def tuzatishni_qabul_qilish(update, context, matn: str) -> bool:
    """Tuzatish rejimidagi matnni qayta ishlaydi. True — matn ishlatildi."""
    user = update.effective_user

    holat = context.user_data.get("admin_tuzatish")
    if holat:
        raqam = re.sub(r"\D", "", matn)
        if not raqam:
            await update.message.reply_text("Faqat raqam yozing. Masalan: 450000")
            return True

        ism = kim(user)
        yangi = int(raqam)
        try:
            await asyncio.to_thread(summani_yangilash, holat["page_id"], yangi, ism)
        except Exception as exc:
            await update.message.reply_text(f"⚠️ Yangilab bo'lmadi: {exc}")
            return True

        context.user_data.pop("admin_tuzatish", None)
        await update.message.reply_text(f"✅ Summa yangilandi: {money(yangi)} so'm")

        # hisobot xabarini yangilaymiz — kim o'zgartirgani ko'rinib tursin
        yangi_matn = (
            f"{holat['matn']}\n\n✏️ {ism} o'zgartirdi: {money(yangi)} so'm"
        )
        try:
            await context.bot.edit_message_text(
                chat_id=holat["chat_id"],
                message_id=holat["message_id"],
                text=yangi_matn[:4000],
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ Tekshirildi",
                                callback_data=f"v:{holat['page_id']}:"
                                f"{'1' if holat['shubhali'] else '0'}",
                            )
                        ]
                    ]
                ),
            )
        except Exception:
            log.exception("Hisobot xabari yangilanmadi")

        await adminga_xabar(
            context,
            holat["chat_id"],
            f"✏️ Summa o'zgartirildi\n\n"
            f"👤 Xodim: {ism}\n"
            f"💰 Yangi summa: {money(yangi)} so'm\n\n{holat['matn']}",
        )

        await yangilangan_invoice(context, holat["page_id"])
        return True

    page_id = context.user_data.get("tuzatish")
    if page_id:
        raqam = re.sub(r"\D", "", matn)
        if not raqam:
            await update.message.reply_text(
                "Faqat raqam yozing. Masalan: 450000\n\nBekor qilish uchun: /bekor"
            )
            return True

        student = await asyncio.to_thread(get_student, user.id)
        try:
            page = await asyncio.to_thread(nget, page_id)
            eski = page["properties"].get("Summa", {}).get("number")
        except Exception:
            eski = None

        sorovlar[page_id] = {
            "page_id": page_id,
            "chat_id": update.effective_chat.id,
            "yangi": int(raqam),
        }
        context.user_data.pop("tuzatish", None)

        await update.message.reply_text(
            "📨 So'rovingiz yuborildi.\n\nTekshirib tasdiqlangach, sizga xabar beramiz."
        )

        nik = f" (@{user.username})" if user.username else ""
        try:
            await context.bot.send_message(
                HISOBOT_CHAT_ID,
                f"✏️ Summani tuzatish so'rovi\n\n"
                f"👤 {student['ism'] if student else user.id}{nik}\n"
                f"🤖 AI o'qigan: {money(eski)} so'm\n"
                f"🙋 Talaba aytgan: {money(int(raqam))} so'm",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton("✅ Tasdiqlash", callback_data=f"ok:{page_id}"),
                            InlineKeyboardButton("❌ Rad etish", callback_data=f"no:{page_id}"),
                        ]
                    ]
                ),
            )
        except Exception:
            log.exception("So'rov yuborilmadi")
        return True

    return False


# ----------------------------------------------------------------------------
# Admin menyusi
# ----------------------------------------------------------------------------

def adminmi(update: Update) -> bool:
    """Admin o'zining shaxsiy chatidami? Guruhlarda admin menyusi ko'rsatilmaydi."""
    chat = update.effective_chat
    user = update.effective_user
    return bool(
        ADMIN_USER_ID and user and user.id == ADMIN_USER_ID
        and chat and chat.type == "private"
    )


def admin_rejimida(update: Update, context) -> bool:
    """Admin, va "O'quvchi menyusi" ga o'tmagan."""
    return adminmi(update) and context.user_data.get("rejim") != "talaba"


async def admin_menyusi(update: Update, context, matn: str = "") -> None:
    await update.effective_message.reply_text(
        matn or "🛠 Admin menyusi. Kerakli bo'limni tanlang. 👇",
        reply_markup=ADMIN_MENU,
    )


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not adminmi(update):
        return  # boshqalarga bu buyruq yo'qdek
    context.user_data.pop("rejim", None)
    await admin_menyusi(update, context)


async def admin_matni(update: Update, context, matn: str) -> bool:
    """Admin yozgan matnni qayta ishlaydi. True — matn ishlatildi."""
    if matn == BTN_OYLIK:
        if not DB_SALARY:
            await admin_menyusi(
                update, context, "⚠️ Oylik bazasi ulanmagan (NOTION_SALARY_DB bo'sh)."
            )
            return True
        context.user_data["rejim"] = "oylik"
        context.user_data["oylik_soni"] = 0
        await update.message.reply_text(
            "💼 Oylik cheklarini yuboring — bittalab yoki bir nechtasini birdan.\n\n"
            "Har bir chekdan keyin summani tasdiqlaysiz.\n"
            f"Tugatgach \"{BTN_TUGATDIM}\" ni bosing.",
            reply_markup=OYLIK_MENU,
        )
        return True

    if matn == BTN_TUGATDIM:
        soni = context.user_data.pop("oylik_soni", 0)
        context.user_data.pop("rejim", None)
        kutayotgan = sum(
            1 for v in oylik_kutish.values() if v["chat_id"] == update.effective_chat.id
        )
        qism = [f"✅ Oylik cheklari tugadi. Yuborilgan: {soni} ta."]
        if kutayotgan:
            qism.append(f"⏳ {kutayotgan} ta chek hali tasdiqlanmagan — tugmasini bosing.")
        await admin_menyusi(update, context, "\n".join(qism))
        return True

    if matn == BTN_HISOBOT:
        await bugungi_hisobot(update, context)
        return True

    if matn == BTN_TEKSHIRILMAGAN:
        await tekshirilmaganlar(update, context)
        return True

    if matn == BTN_KARTALAR:
        await kartalar_royxati(update, context)
        return True

    if matn == BTN_TALABA:
        context.user_data["rejim"] = "talaba"
        await update.message.reply_text(
            "👤 O'quvchi menyusi. Admin menyusiga qaytish: /admin",
            reply_markup=MENU,
        )
        return True

    if context.user_data.get("oylik_tuzatish"):
        await oylik_summa_tuzatish(update, context, matn)
        return True

    # xodimlar guruhidagi "summani o'zgartirish" — admin shaxsiy chatda ham bosishi mumkin
    if await tuzatishni_qabul_qilish(update, context, matn):
        return True

    if context.user_data.get("rejim") == "oylik":
        await update.message.reply_text(
            f"📄 Chek yuboring yoki \"{BTN_TUGATDIM}\" ni bosing.", reply_markup=OYLIK_MENU
        )
        return True

    await admin_menyusi(update, context)
    return True


# --- oylik ---

def oylik_matn(info: dict) -> str:
    satrlar = [
        f"👤 {info['ism']}",
        f"💰 Summa: {money(info['summa'])} so'm",
        f"📅 Chekdagi sana: {chek_sana_matn(info['data'].get('sana'))}",
        f"📥 Qabul qilingan sana: {vaqt_matn(info['qabul'])}",
    ]
    karta = info["data"].get("qabul_kartasi")
    if karta:
        satrlar.append(f"💳 Karta: {karta}")
    if info["data"].get("holat") not in (None, "muvaffaqiyatli"):
        satrlar.append("⚠️ Chek yakunlanmagan to'lovga o'xshaydi — tekshiring")
    return "\n".join(satrlar)


async def oylik_cheki(update: Update, context) -> None:
    message = update.message
    fayl = await chek_faylini_olish(context, message)
    if not fayl:
        return
    file_bytes, media_type, filename = fayl

    kutish = await message.reply_text("⏳ Oylik cheki o'qilmoqda...")
    try:
        data = await asyncio.to_thread(call_claude, file_bytes, media_type)
    except Exception:
        log.exception("Oylik cheki: AI xatosi")
        await kutish.edit_text("⚠️ Chekni o'qib bo'lmadi. Qaytadan yuboring.")
        return

    log.info("Oylik transkript: %s", data.get("_transkript", "")[:400])
    if data.get("chek_emas"):
        await kutish.edit_text("❌ Bu to'lov chekiga o'xshamadi.")
        return

    file_hash = hashlib.sha256(file_bytes).hexdigest()[:40]
    if any(v["hash"] == file_hash for v in oylik_kutish.values()):
        await kutish.edit_text("♻️ Bu chek allaqachon yuborilgan — tasdiqlashni kutyapti.")
        return
    try:
        dub = await asyncio.to_thread(
            find_duplicate, file_hash, data.get("tranzaksiya_id"), DB_SALARY
        )
    except Exception:
        log.exception("Oylik dublikat tekshiruvida xato")
        dub = None
    if dub:
        await kutish.edit_text(
            f"♻️ Bu chek avval yozilgan (ID: {notion_id(dub) or '—'}). Qayta yozilmadi."
        )
        return

    kalit = file_hash[:16]
    info = {
        "hash": file_hash,
        "data": data,
        "ism": (data.get("qabul_ism") or "").strip() or "Noma'lum",
        "summa": data.get("summa"),
        "ai_summa": data.get("summa"),
        "qabul": toshkent(message.date),
        "fayl": (file_bytes, filename, media_type),
        "chat_id": kutish.chat_id,
        "message_id": kutish.message_id,
    }
    oylik_kutish[kalit] = info
    context.user_data["oylik_soni"] = context.user_data.get("oylik_soni", 0) + 1

    await kutish.edit_text(
        "💼 Oylik cheki o'qildi\n\n" + oylik_matn(info) + "\n\nSumma to'g'ri o'qildimi?",
        reply_markup=InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("✅ To'g'ri", callback_data=f"oy:{kalit}"),
                    InlineKeyboardButton("✏️ O'zgartirish", callback_data=f"oe:{kalit}"),
                ]
            ]
        ),
    )


def oylik_yozish(info: dict) -> dict:
    """Oylik chekini Notion'ga yozadi (bloklovchi — asyncio.to_thread orqali chaqiriladi)."""
    data = info["data"]
    izohlar = []
    if data.get("izoh"):
        izohlar.append(data["izoh"])
    if info["summa"] != info["ai_summa"]:
        izohlar.append(
            f"AI {money(info['ai_summa'])} deb o'qigan, admin {money(info['summa'])} ga tuzatdi"
        )
    if data.get("holat") not in (None, "muvaffaqiyatli"):
        izohlar.append("chek yakunlanmagan to'lovga o'xshaydi")

    props = {
        "Ism": {"title": [{"text": {"content": info["ism"][:200]}}]},
        "Summa": {"number": info["summa"]},
        "Qabul qilingan sana": {
            "date": {
                "start": info["qabul"].strftime("%Y-%m-%dT%H:%M:%S"),
                "time_zone": "Asia/Tashkent",
            }
        },
        "Bank": rt(data.get("bank")),
        "Qabul kartasi": rt(data.get("qabul_kartasi")),
        "Tranzaksiya ID": rt(data.get("tranzaksiya_id")),
        "Fayl izi": rt(info["hash"]),
        "Izoh": rt("; ".join(izohlar)),
    }
    sana_prop = notion_sana(data.get("sana"))
    if sana_prop:
        props["Chekdagi sana"] = {"date": sana_prop}

    file_bytes, filename, media_type = info["fayl"]
    upload_id = upload_file(file_bytes, filename, media_type)
    if upload_id:
        props["Chek"] = {
            "files": [
                {"type": "file_upload", "file_upload": {"id": upload_id}, "name": filename}
            ]
        }
    return ncreate(DB_SALARY, props)


async def oylik_saqlash(context, kalit: str) -> None:
    """Tasdiqlangan oylik chekini yozadi va chekdagi xabarni natija bilan almashtiradi."""
    info = oylik_kutish.pop(kalit, None)
    if not info:
        return
    async with write_lock:
        try:
            dub = await asyncio.to_thread(
                find_duplicate, info["hash"], info["data"].get("tranzaksiya_id"), DB_SALARY
            )
            if dub:
                natija = f"♻️ Bu chek avval yozilgan (ID: {notion_id(dub) or '—'})."
            else:
                page = await asyncio.to_thread(oylik_yozish, info)
                natija = f"✅ Notion'ga yozildi · ID {notion_id(page) or '—'}"
        except Exception:
            log.exception("Oylik Notion'ga yozilmadi")
            oylik_kutish[kalit] = info  # qayta urinish uchun qaytaramiz
            natija = "⚠️ Notion'ga yozilmadi. Birozdan keyin tugmani qayta bosing."
            await context.bot.send_message(info["chat_id"], natija)
            return

    try:
        await context.bot.edit_message_text(
            chat_id=info["chat_id"],
            message_id=info["message_id"],
            text="💼 Oylik cheki\n\n" + oylik_matn(info) + f"\n\n{natija}",
        )
    except Exception:
        log.exception("Oylik xabari yangilanmadi")
        await context.bot.send_message(info["chat_id"], natija)


async def oylik_tugma(update: Update, context, amal: str, kalit: str) -> None:
    query = update.callback_query
    if not adminmi(update):
        await query.answer("Sizda ruxsat yo'q", show_alert=True)
        return
    if kalit not in oylik_kutish:
        await query.answer(
            "Bu chek allaqachon yozilgan yoki bot qayta ishga tushgan — chekni qayta yuboring.",
            show_alert=True,
        )
        return

    if amal == "oy":
        if oylik_kutish[kalit]["summa"] is None:
            await query.answer("Summa o'qilmadi — \"O'zgartirish\" ni bosib yozing.", show_alert=True)
            return
        await query.answer("Yozilmoqda...")
        await oylik_saqlash(context, kalit)
        return

    context.user_data["oylik_tuzatish"] = kalit
    await query.answer()
    await query.message.reply_text(
        "✏️ To'g'ri summani yozing (faqat raqam).\n\nMasalan: 3000000\n\nBekor qilish: /bekor"
    )


async def oylik_summa_tuzatish(update: Update, context, matn: str) -> None:
    raqam = re.sub(r"\D", "", matn)
    if not raqam:
        await update.message.reply_text("Faqat raqam yozing. Masalan: 3000000")
        return
    kalit = context.user_data.pop("oylik_tuzatish")
    info = oylik_kutish.get(kalit)
    if not info:
        await update.message.reply_text("⚠️ Bu chek topilmadi — qayta yuboring.")
        return
    info["summa"] = int(raqam)
    await oylik_saqlash(context, kalit)


# --- hisobotlar ---

async def bugungi_hisobot(update: Update, context) -> None:
    bugun = datetime.now(TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    filtr = {"timestamp": "created_time", "created_time": {"on_or_after": bugun.isoformat()}}
    try:
        tolovlar = await asyncio.to_thread(nq_hammasi, DB_PAYMENTS, filtr)
        oyliklar = (
            await asyncio.to_thread(nq_hammasi, DB_SALARY, filtr) if DB_SALARY else []
        )
    except Exception:
        log.exception("Bugungi hisobot: Notion xatosi")
        await update.message.reply_text("⚠️ Xatolik yuz berdi. Keyinroq urinib ko'ring.")
        return

    def jami(rows):
        return sum(r["properties"].get("Summa", {}).get("number") or 0 for r in rows)

    rad_turlari = [
        ("kech", "kech"), ("chek_emas", "chek emas"), ("oqilmadi", "o'qilmadi"),
        ("takroriy", "takroriy"), ("notion", "Notion xatosi"),
    ]
    tafsil = ", ".join(
        f"{nom}: {bugungi('rad_' + k)}" for k, nom in rad_turlari if bugungi("rad_" + k)
    )
    satrlar = [
        f"📊 Bugun, {bugun.strftime('%d.%m.%Y')}",
        "",
        f"✅ Qabul qilingan: {len(tolovlar)} ta · {money(jami(tolovlar))} so'm",
        f"⚠️ Shulardan shubhali: {bugungi('shubhali')} ta",
        f"⛔ Rad etilgan cheklar: {bugungi('rad')} ta" + (f" ({tafsil})" if tafsil else ""),
        f"🕐 Karta olib, chek yubormaganlar: {bugungi('chek_kelmadi')} ta",
    ]
    if DB_SALARY:
        satrlar.append(f"💼 Oylik to'langan: {len(oyliklar)} ta · {money(jami(oyliklar))} so'm")
    satrlar += ["", "ℹ️ Shubhali, rad etilgan va chek yubormaganlar soni bot qayta ishga tushganda noldan boshlanadi."]
    await update.message.reply_text("\n".join(satrlar), reply_markup=ADMIN_MENU)


async def tekshirilmaganlar(update: Update, context) -> None:
    try:
        rows = await asyncio.to_thread(
            nq_hammasi,
            DB_PAYMENTS,
            {"property": "Status", "status": {"equals": "Tekshirilmagan"}},
            [{"timestamp": "created_time", "direction": "descending"}],
        )
    except Exception:
        log.exception("Tekshirilmaganlar: Notion xatosi")
        await update.message.reply_text("⚠️ Xatolik yuz berdi. Keyinroq urinib ko'ring.")
        return

    if not rows:
        await update.message.reply_text("✅ Tekshirilmagan to'lov yo'q.", reply_markup=ADMIN_MENU)
        return

    jami = sum(r["properties"].get("Summa", {}).get("number") or 0 for r in rows)
    satrlar = [f"🔎 Tekshirilmagan: {len(rows)} ta · {money(jami)} so'm", ""]
    for r in rows[:30]:
        p = r["properties"]
        idr = notion_id(r)
        sana = (p.get("Sana", {}).get("date") or {}).get("start")
        satrlar.append(
            f"{'#' + idr + ' ' if idr else ''}{title_txt(p.get('Ism', {})) or '—'} — "
            f"{money(p.get('Summa', {}).get('number'))} — {chek_sana_matn(sana)}"
        )
    if len(rows) > 30:
        satrlar += ["", f"… va yana {len(rows) - 30} ta (Notion'da ko'ring)"]
    await update.message.reply_text("\n".join(satrlar)[:4000], reply_markup=ADMIN_MENU)


async def kartalar_royxati(update: Update, context) -> None:
    try:
        cards = await asyncio.to_thread(get_cards)
    except Exception:
        log.exception("Kartalar: Notion xatosi")
        await update.message.reply_text("⚠️ Xatolik yuz berdi. Keyinroq urinib ko'ring.")
        return

    def qator(k):
        qism = [k["raqam"], k["bank"], k["egasi"]]
        return " · ".join(x for x in qism if x)

    satrlar = ["💳 Faol kartalar:"]
    satrlar += [f"• {qator(k)}" for k in cards["faol"]] or ["— yo'q"]
    if cards["eski"]:
        satrlar += ["", "🗂 Eski kartalar:"] + [f"• {qator(k)}" for k in cards["eski"]]
    satrlar += ["", "Kartani o'zgartirish — Notion'dagi Kartalar bazasida."]
    await update.message.reply_text("\n".join(satrlar), reply_markup=ADMIN_MENU)


async def cmd_bekor(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("tuzatish", None)
    context.user_data.pop("admin_tuzatish", None)
    context.user_data.pop("oylik_tuzatish", None)
    menyu = ADMIN_MENU if admin_rejimida(update, context) else MENU
    if menyu is ADMIN_MENU:
        context.user_data.pop("rejim", None)
    await update.message.reply_text("Bekor qilindi.", reply_markup=menyu)


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    await update.effective_message.reply_text(
        f"Chat ID: {chat.id}\nSizning ID: {update.effective_user.id}"
    )


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("XATO: %s", context.error, exc_info=context.error)


def main() -> None:
    app = Application.builder().token(BOT_TOKEN).build()
    app.add_error_handler(on_error)

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("bekor", cmd_bekor))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.ALL, on_receipt))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))

    log.info("To'lov boti ishga tushdi")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
