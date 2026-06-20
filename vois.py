#!/usr/bin/env python3
"""
MP3 → Voice / Text / AI Bot  v5
─────────────────────────────────────────────────────────────────────────────
Этапы:
  1. MP3/WAV/M4A → голосовое сообщение (ffmpeg → OGG Opus)
  2. Голосовое → текст (SaluteSpeech @smartspeech_sber_bot через юзербот)
  3. Текст → структурированный (AI: FavoriteAPI / OpenRouter / FreeModel)

UX-особенности:
  • Кнопки «Назад» на каждом экране
  • Подсказки и описания в каждом шаге FSM
  • Подтверждение деструктивных действий (отвязка, удаление ключа)
  • Разбивка длинных сообщений на части (≤4000 символов)
  • Нормализация URL (добавление https://)
  • При смене провайдера — сброс модели
  • Проверка зависимостей этапов (3 → 2, минимум 1 этап)
  • Блокировка Этапа 2 при пустом аккаунте с чётким пояснением
  • Пагинация моделей: 10/стр. в алфавитном порядке
  • Конкатенация частей «1/2», «2/2» от Sber-бота
  • Автоповтор при высокой нагрузке Sber-бота (кнопка «Повторить»)
"""

import re
import json
import html
import copy
import secrets
import asyncio
import logging
import tempfile
from pathlib import Path

import aiohttp

from telethon import TelegramClient, events, Button
from telethon.errors import SessionPasswordNeededError

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger(__name__)

# ═══════════════════════════════════════════════════════════════════════════
# Пути
# ═══════════════════════════════════════════════════════════════════════════

BASE_DIR     = Path(__file__).resolve().parent
SESSIONS_DIR = BASE_DIR / "sessions"
CFG_FILE     = BASE_DIR / "config.json"
SESSION_FILE = str(BASE_DIR / "voice_bot")

BASE_DIR.mkdir(parents=True, exist_ok=True)
SESSIONS_DIR.mkdir(parents=True, exist_ok=True)

# ═══════════════════════════════════════════════════════════════════════════
# Константы
# ═══════════════════════════════════════════════════════════════════════════

SBER_BOT        = "@smartspeech_sber_bot"
LOAD_KEYWORDS   = ["нагрузка", "попробуй", "попробуйте", "try again", "high load", "перегру"]
PART_RE         = re.compile(r"\s*\d+/\d+\s*$")
MODELS_PER_PAGE = 10
MAX_TG_MSG      = 4000

PROVIDER_URLS = {
    "openrouter": {
        "models": "https://openrouter.ai/api/v1/models",
        "chat":   "https://openrouter.ai/api/v1/chat/completions",
    },
    "freemodel": {
        "models": "https://freemodel.dev/v1/models",
        "chat":   "https://freemodel.dev/api/v1/chat/completions",
    },
}

PROVIDER_NAMES = {
    "favoriteapi": "FavoriteAPI ⚡",
    "openrouter":  "OpenRouter 🌐",
    "freemodel":   "FreeModel 🆓",
}

DEFAULT_PROMPT = (
    "Rewrite the following text to improve its structure and clarity without changing the "
    "meaning. Focus only on organization, flow, and readability. Do not add new information, "
    "opinions, suggestions, or commentary. Preserve all original content but reorganize "
    "sentences and paragraphs if needed for logical order. Provide the rewritten text only, "
    "with no extra explanation."
)

# ═══════════════════════════════════════════════════════════════════════════
# Конфиг и пользовательские данные
# ═══════════════════════════════════════════════════════════════════════════

def _load_cfg() -> dict:
    if CFG_FILE.exists():
        with open(CFG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}

def _save_cfg(c: dict):
    with open(CFG_FILE, "w", encoding="utf-8") as f:
        json.dump(c, f, indent=2, ensure_ascii=False)

cfg = _load_cfg()
API_ID:    int  = cfg["API_ID"]
API_HASH:  str  = cfg["API_HASH"]
BOT_TOKEN: str  = cfg["BOT_TOKEN"]

for _k in ("users", "tokens"):
    if _k not in cfg:
        cfg[_k] = {}
_save_cfg(cfg)

USER_DEFAULTS = {
    "stages": {"mp3_to_voice": True, "voice_to_text": False, "structure": False},
    "has_userbot":      False,
    "phone":            None,
    "token":            None,
    "uses_token":       None,
    "stage3_provider":  None,
    "stage3_api_key":   None,
    "stage3_base_url":  None,
    "stage3_model":     None,
    "stage3_prompt":    DEFAULT_PROMPT,
}

def get_user(uid: int) -> dict:
    key = str(uid)
    if key not in cfg["users"]:
        cfg["users"][key] = copy.deepcopy(USER_DEFAULTS)
        _save_cfg(cfg)
    u = cfg["users"][key]
    for f, v in USER_DEFAULTS.items():
        if f not in u:
            u[f] = copy.deepcopy(v)
    stages = u.setdefault("stages", {})
    for s in ("mp3_to_voice", "voice_to_text", "structure"):
        stages.setdefault(s, USER_DEFAULTS["stages"][s])
    return u

def save_user(uid: int, data: dict):
    cfg["users"][str(uid)] = data
    _save_cfg(cfg)

def make_token(uid: int) -> str:
    u = get_user(uid)
    if u.get("token"):
        return u["token"]
    token = secrets.token_urlsafe(16)
    u["token"] = token
    save_user(uid, u)
    cfg["tokens"][token] = uid
    _save_cfg(cfg)
    return token

def resolve_userbot_uid(uid: int) -> int | None:
    """Возвращает uid владельца активного юзербота (может быть сам uid или владелец ключа)."""
    u = get_user(uid)
    if u.get("has_userbot"):
        return uid
    token = u.get("uses_token")
    if token:
        owner = cfg["tokens"].get(token)
        if owner is not None:
            owner_int = int(owner)
            if get_user(owner_int).get("has_userbot"):
                return owner_int
    return None

def normalize_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url

def split_text(text: str, max_len: int = MAX_TG_MSG) -> list[str]:
    """Разбивает текст на части ≤ max_len символов по границам абзацев."""
    if len(text) <= max_len:
        return [text]
    parts = []
    while text:
        if len(text) <= max_len:
            parts.append(text)
            break
        idx = text.rfind("\n", 0, max_len)
        if idx <= 0:
            idx = max_len
        parts.append(text[:idx])
        text = text[idx:].lstrip("\n")
    return parts

# ═══════════════════════════════════════════════════════════════════════════
# Рантайм — глобальные объекты
# ═══════════════════════════════════════════════════════════════════════════

userbots:    dict[int, TelegramClient] = {}
fsm:         dict[int, dict]           = {}   # uid → {state, data}
user_models: dict[int, list[str]]      = {}   # uid → список моделей

bot = TelegramClient(SESSION_FILE, API_ID, API_HASH)

# ═══════════════════════════════════════════════════════════════════════════
# Тексты главных экранов
# ═══════════════════════════════════════════════════════════════════════════

WELCOME_TEXT = """👋 <b>MP3 → Голос / Текст / AI</b>

Отправь что угодно:

🎵 Аудиофайл — Этап 1 → 2 → 3
🎙 Голосовое — Этап 2 → 3
📄 Текст — Этап 3

—
<b>1</b> — Аудиофайл → голосовое сообщение
<b>2</b> — Голосовое → текст (SaluteSpeech)
<b>3</b> — Текст → структура (AI)

<i>Этапы включаются независимо. Минимум 1 должен быть активен.</i>"""


def _stage_icon(on: bool) -> str:
    return "🟢" if on else "⚫️"


def settings_text(uid: int) -> str:
    u = get_user(uid)
    s = u["stages"]
    lines = [
        "⚙️ <b>Настройки обработки</b>",
        "",
        "Нажми на этап, чтобы включить / выключить его.",
        "",
        f"{_stage_icon(s['mp3_to_voice'])} <b>Этап 1</b> — MP3 → Голос",
        f"{_stage_icon(s['voice_to_text'])} <b>Этап 2</b> — Голос → Текст",
        f"{_stage_icon(s['structure'])} <b>Этап 3</b> — Текст → AI",
    ]

    # Блок статуса Этапа 2
    if s["voice_to_text"]:
        lines.append("")
        ub_uid = resolve_userbot_uid(uid)
        if ub_uid is not None:
            if u.get("has_userbot"):
                ph = u.get("phone") or "—"
                lines.append(f"  📱 Аккаунт: <code>{html.escape(ph)}</code> ✅")
            else:
                tok = u.get("uses_token") or ""
                lines.append(f"  🔑 Ключ: <code>…{html.escape(tok[-8:])}</code> ✅")
        else:
            lines.append("  ⚠️ <i>Аккаунт не привязан — Этап 2 не будет работать</i>")

    # Блок статуса Этапа 3
    if s["structure"]:
        lines.append("")
        prov  = u.get("stage3_provider")
        model = u.get("stage3_model")
        if prov and model:
            pname = PROVIDER_NAMES.get(prov, prov)
            mshort = model if len(model) <= 30 else f"…{model[-27:]}"
            lines.append(f"  🤖 {pname} → <code>{html.escape(mshort)}</code> ✅")
        elif prov:
            lines.append(f"  🤖 {PROVIDER_NAMES.get(prov, prov)} ⚠️ <i>модель не выбрана</i>")
        else:
            lines.append("  ⚠️ <i>Провайдер не настроен — Этап 3 не будет работать</i>")

    return "\n".join(lines)


def s3_cfg_text(uid: int) -> str:
    u = get_user(uid)
    prov   = u.get("stage3_provider")
    model  = u.get("stage3_model")
    prompt = u.get("stage3_prompt") or DEFAULT_PROMPT
    is_def_prompt = (prompt == DEFAULT_PROMPT)

    lines = [
        "🤖 <b>Настройки AI (Этап 3)</b>",
        "",
        "Этап 3 структурирует распознанный текст через AI-модель.",
        "Требует активного Этапа 2.",
        "",
    ]
    lines.append(
        f"🔌 Провайдер: <b>{PROVIDER_NAMES.get(prov, prov)}</b>"
        if prov else "🔌 Провайдер: <i>не выбран ⚠️</i>"
    )
    if model:
        lines.append(f"🧠 Модель: <code>{html.escape(model)}</code>")
    else:
        lines.append("🧠 Модель: <i>не выбрана ⚠️</i>")
    lines.append(
        "📄 Промпт: <i>стандартный</i>"
        if is_def_prompt else "✏️ Промпт: <i>кастомный</i>"
    )
    if not prov or not model:
        lines += ["", "⚠️ <i>Настрой провайдера и выбери модель для работы Этапа 3.</i>"]
    return "\n".join(lines)

# ═══════════════════════════════════════════════════════════════════════════
# Клавиатуры
# ═══════════════════════════════════════════════════════════════════════════

def main_kb():
    return [[Button.inline("⚙️ Настройки", b"settings")]]


def settings_kb(uid: int) -> list:
    u = get_user(uid)
    s = u["stages"]
    i1 = _stage_icon(s["mp3_to_voice"])
    i2 = _stage_icon(s["voice_to_text"])
    i3 = _stage_icon(s["structure"])

    rows = [
        [Button.inline(f"{i1}  Этап 1: MP3 → Голос",       b"s1")],
        [Button.inline(f"{i2}  Этап 2: Голос → Текст",      b"s2")],
        [Button.inline(f"{i3}  Этап 3: Текст → AI",          b"s3_tog")],
    ]

    # Аккаунт-блок для Этапа 2
    if s["voice_to_text"]:
        ub_uid = resolve_userbot_uid(uid)
        if ub_uid is not None:
            if u.get("has_userbot"):
                ph = u.get("phone") or "—"
                rows.append([
                    Button.inline(f"📱 {ph}",       b"acc_info"),
                    Button.inline("📋 API-ключ",    b"my_token"),
                    Button.inline("🔓 Отвязать",    b"unlink_confirm"),
                ])
            else:
                tok = u.get("uses_token") or "—"
                rows.append([
                    Button.inline(f"🔑 …{tok[-6:]}",    b"token_info"),
                    Button.inline("❌ Убрать ключ",      b"rm_token_confirm"),
                ])
        else:
            rows.append([
                Button.inline("📱 Привязать аккаунт",   b"link_phone"),
                Button.inline("🔑 Ввести ключ",          b"link_token"),
            ])

    if s["structure"]:
        rows.append([Button.inline("🤖 Настройки AI (Этап 3)", b"s3_cfg")])

    rows.append([Button.inline("« Главное меню", b"main")])
    return rows


def s3_cfg_kb(uid: int) -> list:
    u   = get_user(uid)
    prov  = u.get("stage3_provider")
    model = u.get("stage3_model")
    p_icon = "✏️" if (u.get("stage3_prompt") or DEFAULT_PROMPT) != DEFAULT_PROMPT else "📄"

    prov_label  = PROVIDER_NAMES.get(prov, "не выбран ⚠️") if prov else "не выбран ⚠️"
    model_label = (model if len(model) <= 26 else f"…{model[-23:]}") if model else "не выбрана ⚠️"

    rows = [
        [Button.inline(f"🔌 Провайдер: {prov_label}",   b"s3_prov")],
    ]
    if prov:
        rows.append([Button.inline(f"🧠 Модель: {model_label}", b"s3_model_btn")])
    rows.append([Button.inline(f"{p_icon} Промпт",                b"s3_pmenu")])
    rows.append([Button.inline("« Настройки",                      b"settings")])
    return rows


def provider_kb() -> list:
    return [
        [Button.inline("⚡ FavoriteAPI  (Gemini, бесплатно)",        b"sp_fav")],
        [Button.inline("🌐 OpenRouter  (300+ моделей, sk-or-…)", b"sp_or")],
        [Button.inline("🆓 FreeModel   (бесплатные GPT)",      b"sp_fm")],
        [Button.inline("« Назад",                               b"s3_cfg")],
    ]


def model_page_kb(uid: int, page: int) -> list:
    models = user_models.get(uid, [])
    total  = len(models)
    pages  = max(1, (total + MODELS_PER_PAGE - 1) // MODELS_PER_PAGE)
    start  = page * MODELS_PER_PAGE
    chunk  = models[start: start + MODELS_PER_PAGE]

    rows = []
    for i, m in enumerate(chunk):
        label = m if len(m) <= 35 else f"…{m[-32:]}"
        rows.append([Button.inline(label, f"ms:{start + i}".encode())])

    nav = []
    if page > 0:
        nav.append(Button.inline("◀ Назад",           f"mp:{page-1}".encode()))
    nav.append(Button.inline(f"📄 {page+1}/{pages}",   b"noop"))
    if page < pages - 1:
        nav.append(Button.inline("Вперёд ▶",          f"mp:{page+1}".encode()))
    if nav:
        rows.append(nav)
    rows.append([Button.inline("« Отмена",             b"s3_cfg")])
    return rows


def prompt_menu_kb(uid: int) -> list:
    u = get_user(uid)
    is_def = (u.get("stage3_prompt") or DEFAULT_PROMPT) == DEFAULT_PROMPT
    rows = [[Button.inline("✏️ Изменить промпт", b"s3_pedit")]]
    if not is_def:
        rows.append([Button.inline("🔄 Сбросить на стандартный", b"s3_preset")])
    rows.append([Button.inline("« Настройки AI", b"s3_cfg")])
    return rows

# ═══════════════════════════════════════════════════════════════════════════
# Callback-handlers: навигация
# ═══════════════════════════════════════════════════════════════════════════

@bot.on(events.CallbackQuery(data=b"main"))
async def cb_main(event):
    await event.edit(WELCOME_TEXT, buttons=main_kb(), parse_mode="html")


@bot.on(events.CallbackQuery(data=b"settings"))
async def cb_settings(event):
    uid = event.sender_id
    await event.edit(settings_text(uid), buttons=settings_kb(uid), parse_mode="html")


@bot.on(events.CallbackQuery(data=b"noop"))
async def cb_noop(event):
    await event.answer()

# ═══════════════════════════════════════════════════════════════════════════
# Callback-handlers: тогглы этапов
# ═══════════════════════════════════════════════════════════════════════════

@bot.on(events.CallbackQuery(data=b"s1"))
async def cb_s1(event):
    uid = event.sender_id
    u   = get_user(uid)
    s   = u["stages"]
    new = not s["mp3_to_voice"]

    # Защита: нельзя выключить последний активный этап
    if not new and not s["voice_to_text"] and not s["structure"]:
        await event.answer("⚠️ Нельзя — минимум 1 этап должен быть включён!", alert=True)
        return

    s["mp3_to_voice"] = new
    save_user(uid, u)
    await event.edit(settings_text(uid), buttons=settings_kb(uid), parse_mode="html")
    await event.answer("🟢 Включён" if new else "⚫️ Выключен")


@bot.on(events.CallbackQuery(data=b"s2"))
async def cb_s2(event):
    uid = event.sender_id
    u   = get_user(uid)
    s   = u["stages"]
    new = not s["voice_to_text"]

    if not new and s["structure"]:
        await event.answer("⚠️ Сначала выключи Этап 3 — он зависит от Этапа 2!", alert=True)
        return
    if not new and not s["mp3_to_voice"] and not s["structure"]:
        await event.answer("⚠️ Нельзя — минимум 1 этап должен быть включён!", alert=True)
        return

    s["voice_to_text"] = new
    save_user(uid, u)
    await event.edit(settings_text(uid), buttons=settings_kb(uid), parse_mode="html")

    if new and resolve_userbot_uid(uid) is None:
        await event.answer("🟢 Включён — привяжи аккаунт ниже ⬇️")
    else:
        await event.answer("🟢 Включён" if new else "⚫️ Выключен")


@bot.on(events.CallbackQuery(data=b"s3_tog"))
async def cb_s3_tog(event):
    uid = event.sender_id
    u   = get_user(uid)
    s   = u["stages"]
    new = not s["structure"]

    if new and not s["voice_to_text"]:
        await event.answer("⚠️ Для Этапа 3 нужен Этап 2 — включи его сначала!", alert=True)
        return
    if not new and not s["mp3_to_voice"] and not s["voice_to_text"]:
        await event.answer("⚠️ Нельзя — минимум 1 этап должен быть включён!", alert=True)
        return

    s["structure"] = new
    save_user(uid, u)
    await event.edit(settings_text(uid), buttons=settings_kb(uid), parse_mode="html")
    await event.answer("🟢 Включён — настрой AI ниже ⬇️" if new else "⚫️ Выключен")

# ═══════════════════════════════════════════════════════════════════════════
# Callback-handlers: аккаунт Этапа 2
# ═══════════════════════════════════════════════════════════════════════════

@bot.on(events.CallbackQuery(data=b"link_phone"))
async def cb_link_phone(event):
    uid = event.sender_id
    fsm[uid] = {"state": "phone", "data": {}}
    await event.respond(
        "📱 <b>Привязка Telegram-аккаунта</b>\n\n"
        "Этот аккаунт будет использоваться для отправки голосовых сообщений боту "
        "<code>@smartspeech_sber_bot</code> и получения расшифровки.\n\n"
        "Введи номер телефона:\n"
        "<code>+7XXXXXXXXXX</code>  или  <code>+380XXXXXXXXX</code>\n\n"
        "↩️ Для отмены: /cancel",
        parse_mode="html",
    )


@bot.on(events.CallbackQuery(data=b"link_token"))
async def cb_link_token(event):
    uid = event.sender_id
    fsm[uid] = {"state": "api_key", "data": {}}
    await event.respond(
        "🔑 <b>Ввод API-ключа</b>\n\n"
        "Если у другого пользователя уже привязан аккаунт, он может поделиться ключом.\n"
        "Ключ находится в Настройки → <b>📋 API-ключ</b>.\n\n"
        "Введи ключ ниже:\n\n"
        "↩️ Для отмены: /cancel",
        parse_mode="html",
    )


@bot.on(events.CallbackQuery(data=b"acc_info"))
async def cb_acc_info(event):
    u = get_user(event.sender_id)
    ph = u.get("phone") or "—"
    await event.answer(f"📱 Привязан: {ph}\nНажми «📋 API-ключ» чтобы поделиться.", alert=True)


@bot.on(events.CallbackQuery(data=b"token_info"))
async def cb_token_info(event):
    u = get_user(event.sender_id)
    t = u.get("uses_token") or "—"
    await event.answer(f"🔑 Используемый ключ:\n{t}", alert=True)


@bot.on(events.CallbackQuery(data=b"my_token"))
async def cb_my_token(event):
    uid   = event.sender_id
    token = make_token(uid)
    await event.respond(
        f"📋 <b>Твой API-ключ</b>\n\n"
        f"<code>{token}</code>\n\n"
        f"Передай его другому пользователю. В настройках он введёт его вместо "
        f"своего аккаунта и сможет пользоваться Этапом 2 через твой Telegram.\n\n"
        f"⚠️ <i>Не передавай ключ посторонним — они смогут отправлять сообщения "
        f"от имени твоего аккаунта боту SaluteSpeech.</i>",
        parse_mode="html",
    )


@bot.on(events.CallbackQuery(data=b"unlink_confirm"))
async def cb_unlink_confirm(event):
    uid = event.sender_id
    u   = get_user(uid)
    ph  = u.get("phone") or "—"
    tok = u.get("token")
    warn = ""
    if tok and tok in cfg.get("tokens", {}):
        warn = "\n\n⚠️ <i>Другие пользователи, использующие твой ключ, потеряют доступ к Этапу 2.</i>"
    await event.edit(
        f"🔓 <b>Отвязать аккаунт?</b>\n\n"
        f"Аккаунт: <code>{html.escape(ph)}</code>\n"
        f"Сессия будет удалена с устройства.{warn}",
        buttons=[
            [Button.inline("✅ Да, отвязать", b"unlink_ok"),
             Button.inline("❌ Отмена",        b"settings")],
        ],
        parse_mode="html",
    )


@bot.on(events.CallbackQuery(data=b"unlink_ok"))
async def cb_unlink_ok(event):
    uid = event.sender_id
    if uid in userbots:
        try:
            await userbots[uid].disconnect()
        except Exception:
            pass
        del userbots[uid]
    (SESSIONS_DIR / f"userbot_{uid}.session").unlink(missing_ok=True)
    u = get_user(uid)
    if u.get("token"):
        cfg["tokens"].pop(u["token"], None)
        _save_cfg(cfg)
    u.update({"has_userbot": False, "phone": None, "token": None})
    save_user(uid, u)
    await event.edit(settings_text(uid), buttons=settings_kb(uid), parse_mode="html")
    await event.respond("✅ <b>Аккаунт отвязан.</b> Сессия удалена.", parse_mode="html")


@bot.on(events.CallbackQuery(data=b"rm_token_confirm"))
async def cb_rm_token_confirm(event):
    await event.edit(
        "🔑 <b>Убрать API-ключ?</b>\n\n"
        "Этап 2 перестанет работать до привязки нового аккаунта или ключа.",
        buttons=[
            [Button.inline("✅ Да, убрать", b"rm_token_ok"),
             Button.inline("❌ Отмена",      b"settings")],
        ],
        parse_mode="html",
    )


@bot.on(events.CallbackQuery(data=b"rm_token_ok"))
async def cb_rm_token_ok(event):
    uid = event.sender_id
    u   = get_user(uid)
    u["uses_token"] = None
    save_user(uid, u)
    await event.edit(settings_text(uid), buttons=settings_kb(uid), parse_mode="html")
    await event.respond("✅ <b>Ключ убран.</b>", parse_mode="html")

# ═══════════════════════════════════════════════════════════════════════════
# Callback-handlers: настройки AI (Этап 3)
# ═══════════════════════════════════════════════════════════════════════════

@bot.on(events.CallbackQuery(data=b"s3_cfg"))
async def cb_s3_cfg(event):
    uid = event.sender_id
    await event.edit(s3_cfg_text(uid), buttons=s3_cfg_kb(uid), parse_mode="html")


@bot.on(events.CallbackQuery(data=b"s3_prov"))
async def cb_s3_prov(event):
    await event.edit(
        "🔌 <b>Выбери AI-провайдера</b>\n\n"
        "⚡ <b>FavoriteAPI</b> — публичный сервис (Gemini и др.)\n"
        "🌐 <b>OpenRouter</b> — 300+ моделей: GPT-4, Claude, Llama…\n"
        "🆓 <b>FreeModel</b> — бесплатные GPT-модели\n\n"
        "<i>При смене провайдера выбранная модель будет сброшена.</i>",
        buttons=provider_kb(),
        parse_mode="html",
    )


def _set_provider(uid: int, provider: str):
    """Устанавливает провайдера и сбрасывает модель при смене."""
    u = get_user(uid)
    if u.get("stage3_provider") != provider:
        u["stage3_model"] = None
    u["stage3_provider"] = provider
    save_user(uid, u)


@bot.on(events.CallbackQuery(data=b"sp_fav"))
async def cb_sp_fav(event):
    uid = event.sender_id
    _set_provider(uid, "favoriteapi")
    fsm[uid] = {"state": "s3_url", "data": {"provider": "favoriteapi"}}
    await event.respond(
        "⚡ <b>FavoriteAPI — Шаг 1 из 2</b>\n\n"
        "Введи базовый URL FavoriteAPI:\n\n"
        "Стандартный URL:\n"
        "  <code>https://battalion-unthawed-tucking.ngrok-free.dev</code>\n\n"
        "<i>https:// будет добавлен автоматически если не указан.</i>\n\n"
        "↩️ Для отмены: /cancel",
        parse_mode="html",
    )


@bot.on(events.CallbackQuery(data=b"sp_or"))
async def cb_sp_or(event):
    uid = event.sender_id
    _set_provider(uid, "openrouter")
    fsm[uid] = {"state": "s3_apikey", "data": {"provider": "openrouter"}}
    await event.respond(
        "🌐 <b>OpenRouter — API-ключ</b>\n\n"
        "Получи ключ на <a href='https://openrouter.ai/keys'>openrouter.ai/keys</a>\n\n"
        "Формат: <code>sk-or-v1-…</code>\n\n"
        "↩️ Для отмены: /cancel",
        parse_mode="html",
        link_preview=False,
    )


@bot.on(events.CallbackQuery(data=b"sp_fm"))
async def cb_sp_fm(event):
    uid = event.sender_id
    _set_provider(uid, "freemodel")
    fsm[uid] = {"state": "s3_apikey", "data": {"provider": "freemodel"}}
    await event.respond(
        "🆓 <b>FreeModel — API-ключ</b>\n\n"
        "Введи API-ключ FreeModel:\n\n"
        "↩️ Для отмены: /cancel",
        parse_mode="html",
    )


@bot.on(events.CallbackQuery(data=b"s3_model_btn"))
async def cb_s3_model_btn(event):
    uid = event.sender_id
    u   = get_user(uid)

    if not u.get("stage3_provider") or not u.get("stage3_api_key"):
        await event.answer("⚠️ Сначала выбери провайдера и введи API-ключ!", alert=True)
        return

    # Если список уже есть — сразу показываем
    models = user_models.get(uid)
    if not models:
        await event.answer("⏳ Загружаю список моделей…")
        try:
            models = await fetch_models(uid)
        except Exception as e:
            await event.respond(
                f"❌ <b>Ошибка загрузки моделей:</b>\n<code>{html.escape(str(e)[:400])}</code>",
                parse_mode="html",
            )
            return
        if not models:
            await event.respond(
                "⚠️ <b>Список моделей пуст.</b>\n\n"
                "Проверь API-ключ и провайдера.",
                parse_mode="html",
            )
            return
        user_models[uid] = models

    total = len(models)
    pages = max(1, (total + MODELS_PER_PAGE - 1) // MODELS_PER_PAGE)
    await event.edit(
        f"🧠 <b>Выбор модели</b> · стр. 1/{pages}\n\n"
        f"Всего моделей: <b>{total}</b>  (алфавитный порядок)\n"
        "Выбери модель из списка:",
        buttons=model_page_kb(uid, 0),
        parse_mode="html",
    )


@bot.on(events.CallbackQuery(pattern=rb"^mp:\d+$"))
async def cb_model_page(event):
    uid  = event.sender_id
    page = int(event.data.split(b":")[1])
    models = user_models.get(uid, [])
    total  = len(models)
    pages  = max(1, (total + MODELS_PER_PAGE - 1) // MODELS_PER_PAGE)
    await event.edit(
        f"🧠 <b>Выбор модели</b> · стр. {page+1}/{pages}\n\n"
        f"Всего моделей: <b>{total}</b>\n"
        "Выбери модель из списка:",
        buttons=model_page_kb(uid, page),
        parse_mode="html",
    )


@bot.on(events.CallbackQuery(pattern=rb"^ms:\d+$"))
async def cb_model_select(event):
    uid = event.sender_id
    idx = int(event.data.split(b":")[1])
    models = user_models.get(uid, [])
    if idx >= len(models):
        await event.answer("⚠️ Модель не найдена — обнови список.", alert=True)
        return
    model_id = models[idx]
    u = get_user(uid)
    u["stage3_model"] = model_id
    save_user(uid, u)
    await event.answer(f"✅ Выбрана: {model_id[:40]}")
    await event.edit(s3_cfg_text(uid), buttons=s3_cfg_kb(uid), parse_mode="html")


@bot.on(events.CallbackQuery(data=b"s3_pmenu"))
async def cb_s3_pmenu(event):
    uid = event.sender_id
    u   = get_user(uid)
    cur = u.get("stage3_prompt") or DEFAULT_PROMPT
    is_def = cur == DEFAULT_PROMPT
    status = "📄 <i>стандартный</i>" if is_def else "✏️ <i>кастомный</i>"
    preview = html.escape(cur[:500] + ("…" if len(cur) > 500 else ""))
    await event.edit(
        f"📝 <b>Промпт AI-структурирования</b>\n\n"
        f"Статус: {status}\n\n"
        f"<blockquote expandable>{preview}</blockquote>\n\n"
        f"<i>Промпт — это system-инструкция, которая задаёт, как AI обрабатывает текст.</i>",
        buttons=prompt_menu_kb(uid),
        parse_mode="html",
    )


@bot.on(events.CallbackQuery(data=b"s3_pedit"))
async def cb_s3_pedit(event):
    uid = event.sender_id
    fsm[uid] = {"state": "s3_prompt", "data": {}}
    u   = get_user(uid)
    cur = u.get("stage3_prompt") or DEFAULT_PROMPT
    await event.respond(
        "✏️ <b>Изменение промпта</b>\n\n"
        "Напиши новый промпт — system-инструкцию для AI.\n"
        "Текст пользователя будет добавлен автоматически.\n\n"
        "Текущий промпт:\n"
        f"<blockquote expandable>{html.escape(cur)}</blockquote>\n\n"
        "↩️ Для отмены: /cancel",
        parse_mode="html",
    )


@bot.on(events.CallbackQuery(data=b"s3_preset"))
async def cb_s3_preset(event):
    uid = event.sender_id
    u   = get_user(uid)
    u["stage3_prompt"] = DEFAULT_PROMPT
    save_user(uid, u)
    await event.answer("✅ Промпт сброшен на стандартный.")
    await event.edit(s3_cfg_text(uid), buttons=s3_cfg_kb(uid), parse_mode="html")

# ═══════════════════════════════════════════════════════════════════════════
# Команды (/start, /settings, /cancel)
# ═══════════════════════════════════════════════════════════════════════════

@bot.on(events.NewMessage(pattern=r"^/start$"))
async def cmd_start(event):
    await event.reply(WELCOME_TEXT, buttons=main_kb(), parse_mode="html")


@bot.on(events.NewMessage(pattern=r"^/settings$"))
async def cmd_settings(event):
    uid = event.sender_id
    await event.reply(settings_text(uid), buttons=settings_kb(uid), parse_mode="html")


@bot.on(events.NewMessage(pattern=r"^/cancel$"))
async def cmd_cancel(event):
    uid = event.sender_id
    if uid in fsm:
        d  = fsm.pop(uid).get("data", {})
        ub = d.get("ub")
        if ub:
            try:
                await ub.disconnect()
            except Exception:
                pass
        await event.reply(
            "❌ <b>Действие отменено.</b>\n\n"
            "Вернись к настройкам: /settings",
            parse_mode="html",
        )
    else:
        await event.reply("ℹ️ <i>Нет активного действия для отмены.</i>", parse_mode="html")

# ═══════════════════════════════════════════════════════════════════════════
# Утилиты аудио
# ═══════════════════════════════════════════════════════════════════════════

def _is_audio(msg) -> bool:
    if msg.audio:
        return True
    if msg.document:
        name = (msg.file.name or "").lower()
        mime = (msg.file.mime_type or "").lower()
        return mime.startswith("audio/") or name.endswith(
            (".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".opus")
        )
    return False


async def _ffmpeg_to_ogg(inp: str, out: str):
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-y", "-i", inp,
        "-ac", "1", "-ar", "48000", "-c:a", "libopus", "-b:a", "64k",
        out,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(err.decode(errors="ignore")[-1500:])

# ═══════════════════════════════════════════════════════════════════════════
# Этап 2: транскрипция через Sber
# ═══════════════════════════════════════════════════════════════════════════

def _is_load_error(text: str) -> bool:
    tl = text.lower()
    return any(kw in tl for kw in LOAD_KEYWORDS)


def _parse_part_info(text: str) -> tuple[int, int] | None:
    m = re.search(r"\b(\d+)/(\d+)\s*$", text)
    return (int(m.group(1)), int(m.group(2))) if m else None


async def sber_transcribe(uid: int, voice_path: str) -> str:
    ub_uid = resolve_userbot_uid(uid)
    if ub_uid is None:
        raise RuntimeError("Аккаунт не привязан — настрой в /settings → Этап 2")
    ub = userbots.get(ub_uid)
    if ub is None:
        raise RuntimeError("Сессия юзербота недоступна — перепривяжи аккаунт")

    parts:       dict[int, str] = {}
    total_parts: int            = 1

    async with ub.conversation(SBER_BOT, timeout=600) as conv:
        await conv.send_file(voice_path, voice_note=True)
        waiting_for_edit = False  # True после «Аудиосообщение принято!»
        while True:
            try:
                if waiting_for_edit:
                    # Sber редактирует своё первое сообщение — ждём edit-события
                    resp = await conv.get_edit(timeout=120)
                else:
                    resp = await conv.get_response(timeout=30)
            except asyncio.TimeoutError:
                break

            text = resp.text or ""
            if not text:
                continue

            # Начальное подтверждение — бот отредактирует это сообщение позже
            if "аудиосообщение принято" in text.lower():
                log.info("Sber: аудио принято, ждём редактирования…")
                waiting_for_edit = True
                continue

            if _is_load_error(text):
                # Автоматически жмём кнопку повтора
                if resp.buttons:
                    try:
                        await resp.click(0)
                        log.info("Sber высокая нагрузка — нажата кнопка повтора")
                    except Exception as e:
                        log.warning(f"Не удалось нажать кнопку повтора: {e}")
                waiting_for_edit = False  # после retry снова новое сообщение
                continue

            info = _parse_part_info(text)
            if info:
                cur, tot = info
                total_parts = tot
                parts[cur] = PART_RE.sub("", text).strip()
            else:
                parts[1]    = text
                total_parts = 1

            if all(i in parts for i in range(1, total_parts + 1)):
                break

    if not parts:
        return "(текст не получен)"
    return "\n\n".join(parts[i] for i in sorted(parts))

# ═══════════════════════════════════════════════════════════════════════════
# Этап 3: AI-структурирование
# ═══════════════════════════════════════════════════════════════════════════

async def fetch_models(uid: int) -> list[str]:
    u        = get_user(uid)
    provider = u.get("stage3_provider")
    api_key  = u.get("stage3_api_key")
    base_url = u.get("stage3_base_url")

    headers = {"Authorization": f"Bearer {api_key}"}
    timeout = aiohttp.ClientTimeout(total=20)

    if provider == "favoriteapi":
        url = f"{base_url}/api/v1/models"
    else:
        info = PROVIDER_URLS.get(provider, {})
        url  = info.get("models")
        if not url:
            raise RuntimeError(f"URL для получения моделей не найден (провайдер: {provider})")

    async with aiohttp.ClientSession() as sess:
        async with sess.get(url, headers=headers, timeout=timeout) as resp:
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} при загрузке моделей")
            data  = await resp.json(content_type=None)
            items = data.get("data") or data.get("models") or []
            if not items:
                return []
            if isinstance(items[0], dict):
                return sorted(
                    m.get("id") or m.get("name") or ""
                    for m in items
                    if m.get("id") or m.get("name")
                )
            return sorted(str(m) for m in items)


async def ai_structure(uid: int, text: str) -> str:
    u        = get_user(uid)
    provider = u.get("stage3_provider")
    api_key  = u.get("stage3_api_key")
    model    = u.get("stage3_model")
    prompt   = u.get("stage3_prompt") or DEFAULT_PROMPT
    base_url = u.get("stage3_base_url")

    if not provider or not api_key:
        raise RuntimeError("AI не настроен. Открой /settings → Этап 3 → Провайдер")
    if not model:
        raise RuntimeError("Модель не выбрана. Открой /settings → Этап 3 → Модель")

    messages = [
        {"role": "system", "content": prompt},
        {"role": "user",   "content": text},
    ]
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type":  "application/json",
    }
    timeout = aiohttp.ClientTimeout(total=120)

    if provider == "favoriteapi":
        url  = f"{base_url}/api/v1/chat"
        body = {"messages": messages, "model": model}
    else:
        info = PROVIDER_URLS.get(provider, {})
        url  = info.get("chat")
        if not url:
            raise RuntimeError(f"URL чата не найден (провайдер: {provider})")
        body = {"model": model, "messages": messages}

    async with aiohttp.ClientSession() as sess:
        async with sess.post(url, headers=headers, json=body, timeout=timeout) as resp:
            if resp.status != 200:
                body_text = await resp.text()
                raise RuntimeError(f"HTTP {resp.status}: {body_text[:300]}")
            data = await resp.json(content_type=None)
            return data["choices"][0]["message"]["content"]

# ═══════════════════════════════════════════════════════════════════════════
# Основной конвейер обработки
# start_from: 1=аудиофайл, 2=голосовое, 3=текст
# ═══════════════════════════════════════════════════════════════════════════

async def process_pipeline(
    msg,
    uid:         int,
    start_from:  int = 1,
    direct_text: str = None,
):
    u  = get_user(uid)
    s  = u["stages"]
    # Этап активен только если включён И до него есть путь
    s1 = s.get("mp3_to_voice")  and start_from == 1
    s2 = s.get("voice_to_text") and start_from <= 2
    s3 = s.get("structure")

    # ── Предварительные проверки ──────────────────────────────────────────
    if start_from == 2 and not s2:
        hint = ("Этап 3 работает только с текстом из Этапа 2."
                if s3 else "Включи Этап 2 в /settings.")
        await msg.reply(
            f"⚠️ <b>Голосовое сообщение</b>\n\n"
            f"Для распознавания нужен Этап 2.\n{hint}",
            parse_mode="html",
        )
        return

    if start_from == 3 and not s3:
        await msg.reply(
            "⚠️ Для структурирования текста нужен <b>Этап 3</b>.\n"
            "Включи его в /settings.",
            parse_mode="html",
        )
        return

    if not s1 and not s2 and not s3:
        await msg.reply("⚠️ Все подходящие этапы выключены. Включи нужные в /settings.")
        return

    status_msg     = await msg.reply("⏳ <b>Начинаю обработку…</b>", parse_mode="html")
    extracted_text = direct_text

    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            ogg   = tmp_p / "voice.ogg"

            if start_from <= 2:
                fname = getattr(msg.file, "name", None) or (
                    "voice.ogg" if start_from == 2 else "input.mp3"
                )
                inp = tmp_p / fname
                await msg.download_media(file=str(inp))

            # ── Этап 1 ──────────────────────────────────────────────────
            if s1:
                await status_msg.edit("🎵 <b>Этап 1</b> — конвертирую в голосовое…",
                                      parse_mode="html")
                await _ffmpeg_to_ogg(str(inp), str(ogg))
                await msg.client.send_message(
                    msg.chat_id,
                    "🎵 <b>Этап 1 — Голосовое сообщение:</b>",
                    parse_mode="html",
                    reply_to=msg.id,
                )
                await msg.client.send_file(
                    msg.chat_id, file=str(ogg),
                    voice_note=True, reply_to=msg.id,
                )
                if s2 or s3:
                    await status_msg.edit(
                        "✅ <b>Этап 1</b> готов.\n⏳ Перехожу к Этапу 2…",
                        parse_mode="html",
                    )
                else:
                    await status_msg.delete()
                    return

            # ── Этап 2 ──────────────────────────────────────────────────
            if s2:
                if resolve_userbot_uid(uid) is None:
                    await status_msg.edit(
                        "⚠️ <b>Этап 2</b> — аккаунт не привязан.\n\n"
                        "Открой /settings → привяжи аккаунт или введи ключ.",
                        parse_mode="html",
                    )
                    return

                label = "распознаю голосовое" if start_from == 2 else "отправляю в SaluteSpeech"
                await status_msg.edit(
                    f"📝 <b>Этап 2</b> — {label}…",
                    parse_mode="html",
                )

                if not ogg.exists():
                    await _ffmpeg_to_ogg(str(inp), str(ogg))

                extracted_text = await sber_transcribe(uid, str(ogg))

                chunks = split_text(extracted_text)
                await msg.client.send_message(
                    msg.chat_id,
                    "📝 <b>Этап 2 — Распознанный текст:</b>",
                    parse_mode="html",
                    reply_to=msg.id,
                )
                for chunk in chunks:
                    await msg.client.send_message(
                        msg.chat_id,
                        f"<blockquote expandable>{html.escape(chunk)}</blockquote>",
                        parse_mode="html",
                        reply_to=msg.id,
                    )

                if s3:
                    await status_msg.edit(
                        "✅ <b>Этап 2</b> готов.\n⏳ Перехожу к Этапу 3…",
                        parse_mode="html",
                    )
                else:
                    await status_msg.delete()
                    return

            # ── Этап 3 ──────────────────────────────────────────────────
            if s3:
                if not extracted_text:
                    await status_msg.edit(
                        "⚠️ <b>Этап 3</b> — нет текста.\n\n"
                        "Включи Этап 2 или отправь текст напрямую.",
                        parse_mode="html",
                    )
                    return

                u2 = get_user(uid)
                if not u2.get("stage3_provider") or not u2.get("stage3_model"):
                    await status_msg.edit(
                        "⚠️ <b>Этап 3</b> — AI не настроен.\n\n"
                        "Открой /settings → <b>🤖 Настройки AI</b>.",
                        parse_mode="html",
                    )
                    return

                src = "текст" if start_from == 3 else "результат Этапа 2"
                await status_msg.edit(
                    f"✨ <b>Этап 3</b> — структурирую {src} через AI…",
                    parse_mode="html",
                )
                structured = await ai_structure(uid, extracted_text)

                chunks = split_text(structured)
                await msg.client.send_message(
                    msg.chat_id,
                    "✨ <b>Этап 3 — Структурированный текст:</b>",
                    parse_mode="html",
                    reply_to=msg.id,
                )
                for chunk in chunks:
                    await msg.client.send_message(
                        msg.chat_id,
                        html.escape(chunk),
                        parse_mode="html",
                        reply_to=msg.id,
                    )
                await status_msg.delete()

    except Exception as exc:
        log.exception("process_pipeline error")
        await status_msg.edit(
            f"❌ <b>Ошибка обработки:</b>\n\n"
            f"<code>{html.escape(str(exc)[:600])}</code>",
            parse_mode="html",
        )

# ═══════════════════════════════════════════════════════════════════════════
# FSM — конечный автомат ввода
# ═══════════════════════════════════════════════════════════════════════════

async def _finish_userbot_link(event, uid: int, ub: TelegramClient, phone: str):
    """Сохраняет юзербот и сообщает пользователю об успехе."""
    userbots[uid] = ub
    u = get_user(uid)
    u.update({"has_userbot": True, "phone": phone})
    save_user(uid, u)
    fsm.pop(uid, None)
    await event.reply(
        f"✅ <b>Аккаунт привязан!</b>\n\n"
        f"📱 Номер: <code>{html.escape(phone)}</code>\n\n"
        "Этап 2 готов к работе.\n"
        "Можешь поделиться ключом: /settings → <b>📋 API-ключ</b>",
        buttons=settings_kb(uid),
        parse_mode="html",
    )


async def handle_fsm(event, uid: int, state: dict):
    step = state["state"]
    text = (event.message.text or "").strip()

    # ── Ввод ключа другого пользователя ──────────────────────
    if step == "api_key":
        owner_id = cfg["tokens"].get(text)
        if owner_id is None:
            await event.reply(
                "❌ <b>Ключ не найден.</b>\n\n"
                "Убедись, что скопировал его без лишних пробелов и переносов.\n\n"
                "↩️ Для отмены: /cancel",
                parse_mode="html",
            )
            return
        owner_int = int(owner_id)
        if not get_user(owner_int).get("has_userbot"):
            await event.reply(
                "❌ <b>Аккаунт по этому ключу был отвязан.</b>\n\n"
                "Попроси нового ключа от другого пользователя.\n\n"
                "↩️ Попробуй снова: /settings",
                parse_mode="html",
            )
            fsm.pop(uid, None)
            return
        u = get_user(uid)
        u["uses_token"] = text
        save_user(uid, u)
        fsm.pop(uid, None)
        await event.reply(
            "✅ <b>Ключ принят!</b>\nЭтап 2 готов к работе.",
            buttons=settings_kb(uid),
            parse_mode="html",
        )

    # ── Телефон ───────────────────────────────────────────────
    elif step == "phone":
        if not re.match(r"^\+\d{7,15}$", text):
            await event.reply(
                "⚠️ <b>Неверный формат.</b>\n\n"
                "Введи номер в формате <code>+7XXXXXXXXXX</code>\n"
                "(только цифры, знак + обязателен)\n\n"
                "↩️ Для отмены: /cancel",
                parse_mode="html",
            )
            return
        sess = str(SESSIONS_DIR / f"userbot_{uid}")
        ub = TelegramClient(sess, API_ID, API_HASH)
        await ub.connect()
        try:
            res = await ub.send_code_request(text)
            state.update({
                "state": "code",
                "data":  {"phone": text, "hash": res.phone_code_hash, "ub": ub},
            })
            await event.reply(
                f"📨 <b>Код отправлен</b> на <code>{html.escape(text)}</code>\n\n"
                "Введи код <b>со слэшем</b>, например:\n"
                "<code>44/547</code>\n\n"
                "Слэш нужен, чтобы Telegram не заблокировал код.\n"
                "<i>Код приходит в переписку Telegram (вкладка «Все чаты»), не SMS.</i>\n\n"
                "↩️ Для отмены: /cancel",
                parse_mode="html",
            )
        except Exception as e:
            await ub.disconnect()
            fsm.pop(uid, None)
            await event.reply(
                f"❌ <b>Ошибка отправки кода:</b>\n"
                f"<code>{html.escape(str(e)[:300])}</code>\n\n"
                "Проверь номер и попробуй снова: /settings",
                parse_mode="html",
            )

    # ── Код подтверждения ─────────────────────────────────────
    elif step == "code":
        d  = state["data"]
        ub: TelegramClient = d["ub"]
        try:
            code = text.replace("/", "").strip()
            await ub.sign_in(d["phone"], code, phone_code_hash=d["hash"])
            await _finish_userbot_link(event, uid, ub, d["phone"])
        except SessionPasswordNeededError:
            state["state"] = "password"
            await event.reply(
                "🔐 <b>Двухфакторная аутентификация (2FA)</b>\n\n"
                "На этом аккаунте включён пароль 2FA.\n"
                "Введи пароль от своего Telegram-аккаунта:\n\n"
                "↩️ Для отмены: /cancel",
                parse_mode="html",
            )
        except Exception as e:
            err = str(e)
            if any(w in err.lower() for w in ("invalid", "wrong", "incorrect")):
                await event.reply(
                    "❌ <b>Неверный код.</b>\n\nВведи код ещё раз или нажми /cancel.",
                    parse_mode="html",
                )
            elif "expired" in err.lower():
                # Код устарел — автоматически запрашиваем новый
                try:
                    res = await ub.send_code_request(d["phone"])
                    state["data"]["hash"] = res.phone_code_hash
                    await event.reply(
                        "⏰ <b>Код устарел.</b> Отправил новый\n"
                        f"на <code>{html.escape(d['phone'])}</code>\n\n"
                        "Введи новый код со слэшем, например:\n"
                        "<code>44/547</code>\n\n"
                        "↩️ Для отмены: /cancel",
                        parse_mode="html",
                    )
                except Exception as e2:
                    await ub.disconnect()
                    fsm.pop(uid, None)
                    await event.reply(
                        f"❌ Код устарел, повторная отправка не удалась.\n"
                        f"<code>{html.escape(str(e2)[:200])}</code>\n\n"
                        "Попробуй снова: /settings",
                        parse_mode="html",
                    )
            else:
                await ub.disconnect()
                fsm.pop(uid, None)
                await event.reply(
                    f"❌ <b>Ошибка:</b>\n<code>{html.escape(err[:300])}</code>",
                    parse_mode="html",
                )

    # ── Пароль 2FA ────────────────────────────────────────────
    elif step == "password":
        d  = state["data"]
        ub: TelegramClient = d["ub"]
        try:
            await ub.sign_in(password=text)
            await _finish_userbot_link(event, uid, ub, d["phone"])
        except Exception as e:
            err = str(e)
            if any(w in err.lower() for w in ("invalid", "wrong", "password", "incorrect")):
                await event.reply(
                    "❌ <b>Неверный пароль 2FA.</b>\n\nПопробуй ещё раз или нажми /cancel.",
                    parse_mode="html",
                )
            else:
                await ub.disconnect()
                fsm.pop(uid, None)
                await event.reply(
                    f"❌ <b>Ошибка:</b>\n<code>{html.escape(err[:300])}</code>",
                    parse_mode="html",
                )

    # ── URL FavoriteAPI ───────────────────────────────────────
    elif step == "s3_url":
        url = normalize_url(text)
        if not url or not url.startswith(("http://", "https://")):
            await event.reply(
                "⚠️ Введи корректный URL:\n"
                "<code>https://xxx.trycloudflare.com</code>\n\n"
                "↩️ Для отмены: /cancel",
                parse_mode="html",
            )
            return
        state["data"]["base_url"] = url
        state["state"] = "s3_apikey"
        await event.reply(
            f"✅ URL принят: <code>{html.escape(url)}</code>\n\n"
            "⚡ <b>FavoriteAPI — Шаг 2 из 2</b>\n\n"
            "Введи API-ключ (<code>fa_sk_…</code>):\n\n"
            "↩️ Для отмены: /cancel",
            parse_mode="html",
        )

    # ── API-ключ провайдера AI ────────────────────────────────
    elif step == "s3_apikey":
        provider = state["data"].get("provider")
        base_url = state["data"].get("base_url")
        u = get_user(uid)
        u["stage3_provider"] = provider
        u["stage3_api_key"]  = text
        if base_url:
            u["stage3_base_url"] = base_url
        save_user(uid, u)

        loading = await event.reply("⏳ <b>Ключ получен — загружаю список моделей…</b>",
                                    parse_mode="html")
        try:
            models = await fetch_models(uid)
        except Exception as e:
            fsm.pop(uid, None)
            await loading.edit(
                f"❌ <b>Ошибка загрузки моделей:</b>\n"
                f"<code>{html.escape(str(e)[:400])}</code>\n\n"
                "Проверь ключ и URL провайдера. Изменить: /settings → Этап 3",
                parse_mode="html",
            )
            return

        if not models:
            fsm.pop(uid, None)
            await loading.edit(
                "⚠️ <b>Список моделей пуст.</b>\n\n"
                "Проверь правильность ключа и провайдера.",
                parse_mode="html",
            )
            return

        user_models[uid] = models
        fsm.pop(uid, None)
        total = len(models)
        pages = max(1, (total + MODELS_PER_PAGE - 1) // MODELS_PER_PAGE)
        await loading.edit(
            f"✅ <b>Ключ принят!</b> Найдено моделей: <b>{total}</b>",
            parse_mode="html",
        )
        await event.respond(
            f"🧠 <b>Выбор модели</b> · стр. 1/{pages}\n\n"
            "Выбери модель из списка:",
            buttons=model_page_kb(uid, 0),
        )

    # ── Кастомный промпт ─────────────────────────────────────
    elif step == "s3_prompt":
        if len(text) < 10:
            await event.reply(
                "⚠️ Промпт слишком короткий (минимум 10 символов).\n"
                "Напиши более развёрнутую инструкцию для AI:\n\n"
                "↩️ Для отмены: /cancel",
                parse_mode="html",
            )
            return
        u = get_user(uid)
        u["stage3_prompt"] = text
        save_user(uid, u)
        fsm.pop(uid, None)
        await event.reply(
            "✅ <b>Промпт сохранён!</b>",
            buttons=s3_cfg_kb(uid),
            parse_mode="html",
        )

# ═══════════════════════════════════════════════════════════════════════════
# Роутер входящих сообщений
# ═══════════════════════════════════════════════════════════════════════════

@bot.on(events.Album)
async def album_handler(event):
    uid   = event.sender_id
    tasks = [process_pipeline(msg, uid, start_from=1)
             for msg in event.messages if _is_audio(msg)]
    if not tasks:
        await event.reply(
            "⚠️ В альбоме нет аудиофайлов.\n\n"
            "Поддерживаются: MP3, WAV, M4A, OGG, FLAC, AAC",
        )
    else:
        await asyncio.gather(*tasks)
    raise events.StopPropagation


@bot.on(events.NewMessage(incoming=True))
async def msg_router(event):
    msg  = event.message
    if not msg:
        return
    uid  = event.sender_id
    text = (msg.text or "").strip()

    if text.startswith("/"):
        return

    # FSM перехватывает текстовые ответы
    if uid in fsm and text:
        await handle_fsm(event, uid, fsm[uid])
        return

    # ── Голосовое сообщение → Этап 2 → [Этап 3] ──────────────────────────
    if msg.voice:
        u = get_user(uid)
        s = u["stages"]
        if not s.get("voice_to_text"):
            tip = ("\n<i>Этап 3 работает только с текстом — нужен Этап 2 для распознавания.</i>"
                   if s.get("structure") else "")
            await event.reply(
                f"⚠️ <b>Голосовое сообщение</b>\n\n"
                f"Включи Этап 2 (распознавание речи) в /settings.{tip}",
                parse_mode="html",
            )
            return
        await process_pipeline(msg, uid, start_from=2)
        return

    # ── Аудиофайл → Этап 1 → [Этап 2] → [Этап 3] ────────────────────────
    if msg.audio or msg.document:
        if _is_audio(msg):
            await process_pipeline(msg, uid, start_from=1)
        else:
            await event.reply(
                "⚠️ <b>Неподдерживаемый тип файла.</b>\n\n"
                "Поддерживаются аудиофайлы: MP3, WAV, M4A, OGG, FLAC, AAC",
                parse_mode="html",
            )
        return

    # ── Текст → Этап 3 ───────────────────────────────────────────────────
    if text:
        u = get_user(uid)
        s = u["stages"]
        if s.get("structure"):
            await process_pipeline(msg, uid, start_from=3, direct_text=text)
        else:
            await event.reply(
                "🎵 Отправь аудиофайл или голосовое сообщение.\n\n"
                "<i>Для структурирования текста включи Этап 3 в /settings.</i>",
                parse_mode="html",
            )

# ═══════════════════════════════════════════════════════════════════════════
# Восстановление юзерботов при старте
# ═══════════════════════════════════════════════════════════════════════════

async def restore_userbots():
    for uid_str, u in list(cfg.get("users", {}).items()):
        if not u.get("has_userbot"):
            continue
        uid  = int(uid_str)
        sess = str(SESSIONS_DIR / f"userbot_{uid}")
        ub   = TelegramClient(sess, API_ID, API_HASH)
        try:
            await ub.connect()
            if await ub.is_user_authorized():
                userbots[uid] = ub
                log.info(f"Юзербот восстановлен: uid={uid} phone={u.get('phone')}")
            else:
                await ub.disconnect()
                u["has_userbot"] = False
                _save_cfg(cfg)
                log.warning(f"Сессия юзербота uid={uid} устарела — помечена как отвязанная")
        except Exception as e:
            log.warning(f"Не удалось восстановить юзербот uid={uid}: {e}")

# ═══════════════════════════════════════════════════════════════════════════
# Точка входа
# ═══════════════════════════════════════════════════════════════════════════

async def main():
    await restore_userbots()
    await bot.start(bot_token=BOT_TOKEN)
    log.info("Бот запущен ✅")
    await bot.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
