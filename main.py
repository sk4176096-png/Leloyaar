import asyncio
from collections import deque
import json
import logging
import os
import random
import re
import tempfile
import time
from typing import Any, Deque, Dict, List, Tuple
from pyrogram import Client, filters
from pyrogram.enums import ChatAction, ChatMemberStatus, ChatType, MessageEntityType, ParseMode
from pyrogram.errors import FloodWait, RPCError
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
import ai_engine
import config
from database import db

try:
    import vc_player
except Exception as _vc_imp_err:
    vc_player = None
    logging.getLogger("LeoAIChatBot").warning(f"vc_player import skipped: {_vc_imp_err}")

try:
    import edge_tts
except ImportError:
    edge_tts = None

try:
    from motor.motor_asyncio import AsyncIOMotorClient
except ImportError:
    AsyncIOMotorClient = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("LeoAIChatBot")

if not config.API_ID or not config.API_HASH or not config.BOT_TOKEN:
    raise RuntimeError("API_ID, API_HASH, and BOT_TOKEN must be set in Railway Variables!")

app = Client(
    name="LeoAIChatBot",
    api_id=config.API_ID,
    api_hash=config.API_HASH,
    bot_token=config.BOT_TOKEN,
)

BOT_ID: int = 0
BOT_NAME: str = os.getenv("BOT_NAME", "Keo").strip() or "Keo"
BOT_USERNAME: str = ""
LAST_GROUP_REPLY: Dict[int, float] = {}

LAST_TARGETED_USER: Dict[int, Tuple[int, float]] = {}
LAST_USER_REPLY: Dict[Tuple[int, int], float] = {}
RUDE_USER_UNTIL: Dict[int, float] = {}
ADMIN_CACHE: Dict[Tuple[int, int], Tuple[bool, float]] = {}
SPAM_WINDOW: Dict[Tuple[int, int], Deque[float]] = {}
LAST_SPAM_TEXT: Dict[Tuple[int, int], Tuple[str, int, float]] = {}

UPDATES_URL = os.getenv("UPDATES_URL", "https://t.me/Telegram").strip()
SUPPORT_URL = os.getenv("SUPPORT_URL", "https://t.me/Telegram").strip()

VOICE_NAME = os.getenv("TTS_VOICE", "en-IN-NeerjaExpressiveNeural").strip()
VOICE_PITCH = os.getenv("TTS_PITCH", "+18Hz").strip()
VOICE_RATE = os.getenv("TTS_RATE", "+4%").strip()

PERFECT_COOLDOWN = float(os.getenv("CHAT_COOLDOWN", "20.0"))
PER_USER_COOLDOWN = float(os.getenv("PER_USER_COOLDOWN", "15.0"))
PERFECT_REPLY_CHANCE = float(os.getenv("CHAT_REPLY_CHANCE", "0.15"))

MAX_SAVED_STICKERS = int(os.getenv("MAX_SAVED_STICKERS", "35"))
SAVE_STICKER_CHANCE = float(os.getenv("SAVE_STICKER_CHANCE", "0.30"))


DEFAULT_SECURITY: Dict[str, Any] = {
    "anti_spam": True,
    "anti_link": True,
    "nsfw_sticker": True,
    "anti_abuse": True,
    "anti_promo": True,
    "all_stickers": True,
    "approved_users": [],
}


class SecurityManager:
    """Persistent Security settings store (MongoDB + local JSON fallback) per group."""

    def __init__(self) -> None:
        self._file = "group_security.json"
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._col = None
        mongo_url = getattr(config, "MONGO_URL", "") or os.getenv("MONGO_URL", "")
        if AsyncIOMotorClient and mongo_url:
            try:
                client = AsyncIOMotorClient(mongo_url)
                self._col = client["LeoAIChatBot"]["group_security"]
            except Exception as e:
                logger.warning(f"Security Mongo init skipped: {e}")
        self._load_local()

    def _load_local(self) -> None:
        if os.path.exists(self._file):
            try:
                with open(self._file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict):
                        self._cache = data
            except Exception:
                pass

    def _save_local(self) -> None:
        try:
            with open(self._file, "w", encoding="utf-8") as f:
                json.dump(self._cache, f, indent=2)
        except Exception:
            pass

    async def get(self, chat_id: int) -> Dict[str, Any]:
        key = str(chat_id)
        if key not in self._cache and self._col is not None:
            try:
                doc = await self._col.find_one({"chat_id": chat_id})
                if doc:
                    doc.pop("_id", None)
                    doc.pop("chat_id", None)
                    self._cache[key] = doc
            except Exception:
                pass
        merged = dict(DEFAULT_SECURITY)
        merged["approved_users"] = list(DEFAULT_SECURITY["approved_users"])
        if key in self._cache:
            raw = self._cache[key]
            merged.update(raw)
            if "all_stickers" not in raw and "sticker_approve" in raw:
                merged["all_stickers"] = not bool(raw["sticker_approve"])
            merged["approved_users"] = list(raw.get("approved_users", []))
        return merged

    async def _persist(self, chat_id: int, cfg: Dict[str, Any]) -> None:
        key = str(chat_id)
        self._cache[key] = cfg
        self._save_local()
        if self._col is not None:
            try:
                await self._col.update_one(
                    {"chat_id": chat_id},
                    {"$set": {**cfg, "chat_id": chat_id}},
                    upsert=True,
                )
            except Exception:
                pass

    async def toggle(self, chat_id: int, feature: str) -> bool:
        cfg = await self.get(chat_id)
        new_val = not bool(cfg.get(feature, False))
        cfg[feature] = new_val
        await self._persist(chat_id, cfg)
        return new_val

    async def set_all_groups_stickers(self, group_ids: List[int], enabled: bool) -> None:
        for cid in group_ids:
            cfg = await self.get(cid)
            cfg["all_stickers"] = enabled
            await self._persist(cid, cfg)

    async def is_all_stickers_enabled_everywhere(self, group_ids: List[int]) -> bool:
        if not group_ids:
            return True
        for cid in group_ids:
            cfg = await self.get(cid)
            if not cfg.get("all_stickers", True):
                return False
        return True

    async def approve_user(self, chat_id: int, user_id: int) -> None:
        cfg = await self.get(chat_id)
        approved = set(cfg.get("approved_users", []))
        approved.add(int(user_id))
        cfg["approved_users"] = sorted(approved)
        await self._persist(chat_id, cfg)

    async def unapprove_user(self, chat_id: int, user_id: int) -> None:
        cfg = await self.get(chat_id)
        approved = set(cfg.get("approved_users", []))
        approved.discard(int(user_id))
        cfg["approved_users"] = sorted(approved)
        await self._persist(chat_id, cfg)

    async def clear_approvals(self, chat_id: int) -> None:
        cfg = await self.get(chat_id)
        cfg["approved_users"] = []
        await self._persist(chat_id, cfg)


sec_db = SecurityManager()


def is_owner(user_id: int) -> bool:
    return config.OWNER_ID != 0 and user_id == config.OWNER_ID


async def is_group_admin(chat_id: int, user_id: int) -> bool:
    if not user_id:
        return False
    if is_owner(user_id):
        return True
    now = time.time()
    cached = ADMIN_CACHE.get((chat_id, user_id))
    if cached and (now - cached[1]) < 180.0:
        return cached[0]
    try:
        member = await app.get_chat_member(chat_id, user_id)
        ok = member.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)
        ADMIN_CACHE[(chat_id, user_id)] = (ok, now)
        return ok
    except Exception:
        return False


def build_start_text(user_mention: str) -> str:
    return (
        f"**Hey {user_mention}, I'm {BOT_NAME}.**\n\n"
        f"**Tell me about your day, or bring your friends to any group for a round of fun chat. "
        f"We can pick up our chat here whenever you like.**\n\n"
        f"**I reply with sweet vibes, realistic female voice notes, Group Security Guard & fun games! /panel manages controls.**"
    )


def build_start_kb(user_id: int) -> InlineKeyboardMarkup:
    bot_user = BOT_USERNAME or "AkshuBot"
    row2 = [InlineKeyboardButton("All commands", callback_data="all_commands")]
    if is_owner(user_id):
        row2.append(InlineKeyboardButton("Admin Panel", callback_data="open_panel"))
    else:
        row2.append(InlineKeyboardButton("How to use", callback_data="how_to_use"))

    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(f"Chat with {BOT_NAME}", callback_data="chat_with_me")],
            row2,
            [
                InlineKeyboardButton(
                    "Add to a group",
                    url=f"https://t.me/{bot_user}?startgroup=true",
                )
            ],
            [
                InlineKeyboardButton("Updates", url=UPDATES_URL),
                InlineKeyboardButton("Support", url=SUPPORT_URL),
            ],
        ]
    )


async def build_panel_text() -> str:
    groups = await db.get_groups()
    group_ids = [g["chat_id"] for g in groups]
    all_stickers_on = await sec_db.is_all_stickers_enabled_everywhere(group_ids)
    sticker_total = await db.count_stickers()
    auto_chat = await db.get_auto_chat()
    status_icon = "ON" if auto_chat else "OFF"
    sticker_perm_status = (
        "ON (Sab members bina approve ke sticker bhej sakte hain)"
        if all_stickers_on
        else "OFF (Sirf /approve members sticker bhej sakte hain)"
    )
    warn_line = f"\n- **Last AI Warning:** `{ai_engine.LAST_AI_ERROR[:180]}`" if ai_engine.LAST_AI_ERROR else ""
    return (
        f"**{BOT_NAME} — AI Group Chat Control Panel**\n\n"
        f"- **Bot Mode:** Official Bot Token (Zero ID Ban Risk)\n"
        f"- **Connected Groups:** `{len(groups)}`\n"
        f"- **All Members Sticker:** `{sticker_perm_status}`\n"
        f"- **Saved Sticker Bank:** `{sticker_total}/{MAX_SAVED_STICKERS}` max\n"
        f"- **Group Security:** `Instant 18+ Sticker/Media, Gaali, Anti-Link, Anti-Spam & Multi-Lang Promo`\n"
        f"- **Voice Note Engine:** `{'Realistic Female (' + VOICE_NAME + ')' if edge_tts else 'Disabled'}`\n"
        f"- **Real AI Group Chat:** `{status_icon}` ({ai_engine.get_engine_status()})\n"
        f"- **Database:** `{'MongoDB Permanent' if db.use_mongo else 'Local JSON'}`"
        f"{warn_line}\n\n"
        "**Neeche buttons se control karein:**"
    )


async def build_panel_kb() -> InlineKeyboardMarkup:
    auto_chat = await db.get_auto_chat()
    groups = await db.get_groups()
    group_ids = [g["chat_id"] for g in groups]
    all_stickers_on = await sec_db.is_all_stickers_enabled_everywhere(group_ids)

    toggle_label = "Auto AI Chat: ON" if auto_chat else "Auto AI Chat: OFF"
    all_stk_label = f"All Members Sticker: {'ON' if all_stickers_on else 'OFF'}"
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(toggle_label, callback_data="toggle_chat"),
                InlineKeyboardButton("Security", callback_data="sec_menu"),
            ],
            [
                InlineKeyboardButton(all_stk_label, callback_data="toggle_all_stickers"),
            ],
            [
                InlineKeyboardButton("Test AI", callback_data="test_ai"),
                InlineKeyboardButton("Groups List", callback_data="list_groups"),
            ],
            [
                InlineKeyboardButton("Refresh Panel", callback_data="refresh_panel"),
                InlineKeyboardButton("Back to Start", callback_data="back_start"),
            ],
        ]
    )


async def build_security_text(chat_id: int, group_title: str) -> str:
    cfg = await sec_db.get(chat_id)
    b = lambda k: "ON ✅" if cfg.get(k) else "OFF ❌"
    approved_count = len(cfg.get("approved_users", []))
    stk_mode = (
        "ON ✅ (Sab members bina approve ke sticker dal sakte hain)"
        if cfg.get("all_stickers", True)
        else f"OFF ❌ (Sirf `/approve` members — `{approved_count}` approved)"
    )
    return (
        f"**Security Settings — {group_title}**\n\n"
        f"• **All Members Sticker:** {stk_mode}\n"
        f"• **Anti-Spam:** `{b('anti_spam')}` (Flood / repeat spam delete)\n"
        f"• **Anti-Link:** `{b('anti_link')}` (Links, t.me, @channel, forward delete)\n"
        f"• **18+ Sticker/Media:** `{b('nsfw_sticker')}` (Instant 18+ Sticker, Photo, Video, GIF delete)\n"
        f"• **18+ & Gaali Delete:** `{b('anti_abuse')}` (18+ text aur gaali auto-delete)\n"
        f"• **Anti-Promo (All Lang):** `{b('anti_promo')}` ('Join my bio' / promotion in any language delete)\n\n"
        "**Kisi bhi button par click karke ON/OFF karein:**"
    )


async def build_security_kb(chat_id: int, show_back_panel: bool = True) -> InlineKeyboardMarkup:
    cfg = await sec_db.get(chat_id)
    mark = lambda k: "ON" if cfg.get(k) else "OFF"
    rows = [
        [
            InlineKeyboardButton(
                f"All Members Sticker: {mark('all_stickers')}",
                callback_data=f"sectog:{chat_id}:all_stickers",
            ),
        ],
        [
            InlineKeyboardButton(
                f"Anti Spam: {mark('anti_spam')}",
                callback_data=f"sectog:{chat_id}:anti_spam",
            ),
            InlineKeyboardButton(
                f"Anti Link: {mark('anti_link')}",
                callback_data=f"sectog:{chat_id}:anti_link",
            ),
        ],
        [
            InlineKeyboardButton(
                f"18+ Sticker: {mark('nsfw_sticker')}",
                callback_data=f"sectog:{chat_id}:nsfw_sticker",
            ),
            InlineKeyboardButton(
                f"18+ & Gaali: {mark('anti_abuse')}",
                callback_data=f"sectog:{chat_id}:anti_abuse",
            ),
        ],
        [
            InlineKeyboardButton(
                f"Anti Promo: {mark('anti_promo')}",
                callback_data=f"sectog:{chat_id}:anti_promo",
            ),
            InlineKeyboardButton(
                "Reset Approvals",
                callback_data=f"secclearapp:{chat_id}",
            ),
        ],
    ]
    if show_back_panel:
        rows.append([InlineKeyboardButton("Back to Panel", callback_data="open_panel")])
    else:
        rows.append([InlineKeyboardButton("Close", callback_data="secclose")])
    return InlineKeyboardMarkup(rows)


async def _human_typing(chat_id: int, text_hint: str = "") -> None:
    try:
        await app.send_chat_action(chat_id, ChatAction.TYPING)
        word_count = max(1, len(text_hint.split()))
        delay = min(0.95, max(0.35, 0.3 + word_count * 0.03))
        await asyncio.sleep(delay)
    except Exception:
        pass


def _prepare_natural_speech(text: str) -> str:
    clean = text.replace("||", "... ").strip()
    clean = re.sub(r"[*_`~#]", "", clean)
    clean = re.sub(
        r"[\U00010000-\U0010ffff\u2600-\u27bf\u200d\ufe0f]",
        "",
        clean,
        flags=re.UNICODE,
    )
    replacements = {
        r"\bnhi\b": "nahi",
        r"\bkyu\b": "kyun",
        r"\bkya\b": "kyaa",
        r"\bplz\b": "please",
        r"\bu\b": "tum",
        r"\br\b": "ho",
        r"\bmsg\b": "message",
        r"\bgf\b": "girlfriend",
        r"\bbf\b": "boyfriend",
    }
    for pattern, repl in replacements.items():
        clean = re.sub(pattern, repl, clean, flags=re.IGNORECASE)
    return re.sub(r"\s{2,}", " ", clean).strip()


async def _send_female_voice_reply(message: Message, text: str) -> bool:
    if not edge_tts or not text:
        return False
    speech_text = _prepare_natural_speech(text)
    if not speech_text:
        return False
    tmp_path = ""
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=".ogg") as tmp:
            tmp_path = tmp.name
        communicate = edge_tts.Communicate(
            speech_text,
            VOICE_NAME,
            pitch=VOICE_PITCH,
            rate=VOICE_RATE,
        )
        await communicate.save(tmp_path)
        await app.send_chat_action(message.chat.id, ChatAction.RECORD_AUDIO)
        await asyncio.sleep(1.1)
        await message.reply_voice(tmp_path)
        return True
    except Exception as e:
        logger.debug(f"Voice TTS skipped: {e}")
        return False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass


async def _maybe_react(message: Message, is_owner_msg: bool) -> None:
    if random.random() > 0.22:
        return
    emoji = random.choice(["❤️", "😘"]) if is_owner_msg else random.choice(["😊", "😂", "❤️"])
    try:
        await app.send_reaction(message.chat.id, message.id, emoji)
    except Exception:
        pass


async def _send_premium_reply(
    message: Message,
    raw_text: str,
    allow_all_emojis: bool = False,
    reply_markup: InlineKeyboardMarkup | None = None,
    disable_web_page_preview: bool = True,
) -> Message:
    """Sends a reply with Telegram Premium custom emojis, falling back to standard emojis if needed."""
    html_text = ai_engine.format_html_with_emojis(raw_text, allow_all=allow_all_emojis)
    try:
        return await message.reply_text(
            html_text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )
    except RPCError:
        return await message.reply_text(
            ai_engine.strip_premium_tags(html_text),
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
            disable_web_page_preview=disable_web_page_preview,
        )


async def _send_split_reply(message: Message, raw_reply: str, chat_id: int) -> None:
    parts = ai_engine.split_two_part_reply(raw_reply)
    for part in parts[:1]:
        if part.lower().startswith(f"{BOT_NAME.lower()}:"):
            part = part.split(":", 1)[1].strip()
        if not part:
            continue
        await _send_premium_reply(message, part)
        await db.append_chat_message(chat_id, f"{BOT_NAME}: {part}")


async def _auto_remove_warn(warn_msg: Message, delay: float = 4.0) -> None:
    try:
        await asyncio.sleep(delay)
        await warn_msg.delete()
    except Exception:
        pass


async def _delete_with_temp_warn(message: Message, warn_text: str) -> None:
    """Immediately deletes violating message and schedules non-blocking warning cleanup."""
    if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        try:
            await message.delete()
            warn = await app.send_message(message.chat.id, warn_text)
            asyncio.create_task(_auto_remove_warn(warn, 4.0))
        except Exception as e:
            logger.debug(f"Group message delete failed (ensure bot has Delete Messages right): {e}")


def _has_telegram_link_entity(message: Message) -> bool:
    entities = (message.entities or []) + (message.caption_entities or [])
    for ent in entities:
        if ent.type in (MessageEntityType.URL, MessageEntityType.TEXT_LINK, MessageEntityType.MENTION):
            return True
    return False


async def _extract_media_preview(message: Message) -> tuple[bytes, str, str]:
    """
    Extracts lightweight preview image/frame bytes in RAM (never downloads full .webm/.mp4 when thumbnail exists).
    Uses thumbs[-1] (highest resolution small JPEG thumbnail) for accurate & fast 18+ detection.
    """
    try:
        if message.sticker:
            if not message.sticker.is_animated and not message.sticker.is_video:
                bio = await app.download_media(message.sticker.file_id, in_memory=True)
                if bio:
                    return bytes(bio.getbuffer()), "image/webp", "sticker"
            elif message.sticker.thumbs:
                bio = await app.download_media(message.sticker.thumbs[-1].file_id, in_memory=True)
                if bio:
                    return bytes(bio.getbuffer()), "image/jpeg", "sticker"
        elif message.photo:
            bio = await app.download_media(message.photo.file_id, in_memory=True)
            if bio:
                return bytes(bio.getbuffer()), "image/jpeg", "photo"
        elif message.animation:
            if message.animation.thumbs:
                bio = await app.download_media(message.animation.thumbs[-1].file_id, in_memory=True)
                if bio:
                    return bytes(bio.getbuffer()), "image/jpeg", "GIF"
            elif (message.animation.file_size or 0) <= 3_000_000:
                bio = await app.download_media(message.animation.file_id, in_memory=True)
                if bio:
                    mime = message.animation.mime_type or "video/mp4"
                    return bytes(bio.getbuffer()), mime, "GIF"
        elif message.video:
            if message.video.thumbs:
                bio = await app.download_media(message.video.thumbs[-1].file_id, in_memory=True)
                if bio:
                    return bytes(bio.getbuffer()), "image/jpeg", "video"
            elif (message.video.file_size or 0) <= 3_000_000:
                bio = await app.download_media(message.video.file_id, in_memory=True)
                if bio:
                    mime = message.video.mime_type or "video/mp4"
                    return bytes(bio.getbuffer()), mime, "video"
    except Exception as e:
        logger.debug(f"Media download skipped: {e}")
    return b"", "", "media"


# ==============================================================================
# ULTRA-FAST HIGH-PRIORITY 18+ STICKER & MEDIA GUARD (group=-1)
# Runs BEFORE all other handlers for near-instant deletion!
# ==============================================================================
@app.on_message(
    filters.group & ~filters.me & (filters.sticker | filters.photo | filters.animation | filters.video),
    group=-1,
)
async def fast_nsfw_media_guard(_, message: Message):
    chat = message.chat
    if not chat or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    uid = message.from_user.id if message.from_user else 0
    if await is_group_admin(chat.id, uid):
        return

    sec_cfg = await sec_db.get(chat.id)
    if not sec_cfg.get("nsfw_sticker", True):
        return

    sender_name = (
        message.from_user.first_name
        if (message.from_user and message.from_user.first_name)
        else "Member"
    )

    unique_id = message.sticker.file_unique_id if message.sticker else ""
    pack_name = (message.sticker.set_name or "") if message.sticker else ""
    emoji = (message.sticker.emoji or "") if message.sticker else ""
    caption = message.caption or ""
    file_name = ""
    media_label = "media"
    if message.sticker:
        media_label = "sticker"
    elif message.photo:
        media_label = "photo"
    elif message.animation:
        media_label = "GIF"
        file_name = message.animation.file_name or ""
    elif message.video:
        media_label = "video"
        file_name = message.video.file_name or ""

    meta_text = f"{pack_name} {caption} {file_name}".strip()

    # 1. Zero-delay cache & pack-name / emoji check (< 0.05s)
    await ai_engine.ensure_sticker_cache_loaded()
    if (
        ai_engine.is_cached_nsfw_sticker(unique_id, pack_name)
        or ai_engine.is_nsfw_text_or_emoji(meta_text, emoji)
        or ai_engine.is_promo_message(meta_text)
        or ai_engine.contains_link(meta_text)
    ):
        await ai_engine.mark_sticker_blocked(unique_id, pack_name)
        await _delete_with_temp_warn(
            message,
            f"**{sender_name}, group mein 18+ ya promo {media_label} allowed nahi hai!**",
        )
        message.stop_propagation()
        return

    # 2. Download ONLY lightweight thumbnail into RAM & run fast binary Flash-Lite check
    img_bytes, mime_type, detected_type = await _extract_media_preview(message)
    if img_bytes:
        is_18_plus = await ai_engine.fast_check_media_nsfw(
            image_bytes=img_bytes,
            mime_type=mime_type,
            emoji=emoji,
            meta_text=meta_text,
            unique_id=unique_id,
            pack_name=pack_name,
        )
        if is_18_plus:
            await _delete_with_temp_warn(
                message,
                f"**{sender_name}, group mein 18+ {detected_type} allowed nahi hai! Message delete kar diya gaya.**",
            )
            message.stop_propagation()
            return


async def _check_group_security(
    message: Message,
    chat_id: int,
    uid: int,
    sender_name: str,
    is_admin_user: bool,
) -> bool:
    if is_admin_user:
        return False

    actor_id = uid or (message.sender_chat.id if message.sender_chat else 0)
    if not actor_id:
        return False

    cfg = await sec_db.get(chat_id)
    now = time.time()

    # 1. Anti-Spam
    if cfg.get("anti_spam"):
        dq = SPAM_WINDOW.setdefault((chat_id, actor_id), deque(maxlen=8))
        dq.append(now)
        if len(dq) >= 6 and (now - dq[0]) <= 6.0:
            await _delete_with_temp_warn(
                message,
                f"**{sender_name}, group mein spam mat karo! Message delete kar diya gaya.**",
            )
            return True
        txt_norm = ai_engine.normalize_fancy_text(message.text or message.caption or "")
        if txt_norm:
            prev_txt, count, prev_ts = LAST_SPAM_TEXT.get((chat_id, actor_id), ("", 0, 0.0))
            if txt_norm == prev_txt and (now - prev_ts) <= 25.0:
                count += 1
            else:
                count = 1
            LAST_SPAM_TEXT[(chat_id, actor_id)] = (txt_norm, count, now)
            if count >= 3:
                await _delete_with_temp_warn(
                    message,
                    f"**{sender_name}, baar-baar ek hi spam message mat bhejo!**",
                )
                return True

    # 2. Sticker Permission Check
    if message.sticker and (not cfg.get("all_stickers", True)):
        approved_list = cfg.get("approved_users", [])
        if uid not in approved_list:
            await _delete_with_temp_warn(
                message,
                f"**{sender_name}, abhi sticker sirf approved members ke liye ON hai! Admin se `/approve` lein.**",
            )
            return True

    # 3. Anti-Link
    raw_content = f"{message.text or ''} {message.caption or ''}".strip()
    if cfg.get("anti_link"):
        is_forwarded_channel = bool(message.forward_from_chat)
        if is_forwarded_channel or _has_telegram_link_entity(message) or ai_engine.contains_link(raw_content):
            await _delete_with_temp_warn(
                message,
                f"**{sender_name}, group mein links ya channel forward allowed nahi hai!**",
            )
            return True

    # 4. Text checks: 18+ text, Gaali (Anti-Abuse), and Multi-Language Promotion
    if raw_content:
        if cfg.get("anti_abuse"):
            if ai_engine.is_nsfw_text_or_emoji(raw_content) or ai_engine.is_abusive_message(raw_content):
                await _delete_with_temp_warn(
                    message,
                    f"**{sender_name}, apni gandi zuban aur 18+ kachra group se bahar rakh! Message delete kar diya.**",
                )
                return True

        if cfg.get("anti_promo"):
            if ai_engine.is_promo_message(raw_content):
                await _delete_with_temp_warn(
                    message,
                    f"**{sender_name}, group mein promotion ya 'join bio' spam allowed nahi hai!**",
                )
                return True

        if cfg.get("anti_abuse") or cfg.get("anti_promo"):
            has_non_ascii = any(ord(ch) > 127 for ch in raw_content)
            suspicious_hint = any(
                w in ai_engine.normalize_fancy_text(raw_content)
                for w in ("bio", "join", "dm", "inbox", "link", "channel", "paid", "call", "sex", "18")
            )
            if has_non_ascii or suspicious_hint:
                verdict = await ai_engine.ai_moderate_text(raw_content)
                if verdict in ("nsfw", "abuse") and cfg.get("anti_abuse"):
                    await _delete_with_temp_warn(
                        message,
                        f"**{sender_name}, group mein 18+ ya abusive language allowed nahi hai!**",
                    )
                    return True
                if verdict == "promo" and cfg.get("anti_promo"):
                    await _delete_with_temp_warn(
                        message,
                        f"**{sender_name}, group mein kisi bhi language mein promotion allowed nahi hai!**",
                    )
                    return True

    return False


async def _process_and_reply_media(
    message: Message,
    sender_name: str,
    should_reply: bool,
    is_owner_msg: bool,
    scan_18_plus: bool = True,
) -> None:
    emoji = message.sticker.emoji if (message.sticker and message.sticker.emoji) else ""
    set_name = message.sticker.set_name if (message.sticker and message.sticker.set_name) else ""
    unique_id = message.sticker.file_unique_id if message.sticker else ""
    caption = message.caption or ""
    file_name = ""
    media_label = "media"
    if message.sticker:
        media_label = "sticker"
    elif message.photo:
        media_label = "photo"
    elif message.animation:
        media_label = "GIF"
        file_name = message.animation.file_name or ""
    elif message.video:
        media_label = "video"
        file_name = message.video.file_name or ""

    meta_text = f"{set_name} {caption} {file_name}".strip()

    if scan_18_plus and (
        ai_engine.is_cached_nsfw_sticker(unique_id, set_name)
        or ai_engine.is_nsfw_text_or_emoji(meta_text, emoji)
        or ai_engine.is_promo_message(meta_text)
        or ai_engine.contains_link(meta_text)
    ):
        await ai_engine.mark_sticker_blocked(unique_id, set_name)
        if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            await _delete_with_temp_warn(
                message,
                f"**{sender_name}, group mein 18+ ya promo {media_label} allowed nahi hai!**",
            )
        else:
            await message.reply_text("chhee, aise 18+ stickers ya media mat bhejo")
        return

    if not should_reply and message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    img_bytes, mime_type, detected_type = await _extract_media_preview(message)
    mood, desc, witty_reply = await ai_engine.scan_media_safety(
        image_bytes=img_bytes,
        mime_type=mime_type,
        emoji=emoji,
        meta_text=meta_text,
        media_type=detected_type,
        bot_name=BOT_NAME,
        is_owner_msg=is_owner_msg,
        unique_id=unique_id,
        pack_name=set_name,
    )

    if scan_18_plus and mood == "nsfw":
        if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
            await _delete_with_temp_warn(
                message,
                f"**{sender_name}, group mein 18+ {detected_type} allowed nahi hai! Message delete kar diya gaya.**",
            )
        else:
            await message.reply_text("chhee, aise 18+ stickers ya media mat bhejo")
        return

    file_id = message.sticker.file_id if message.sticker else ""
    if (
        message.sticker
        and file_id
        and unique_id
        and mood not in ("nsfw", "unverified")
        and should_reply
        and random.random() < SAVE_STICKER_CHANCE
    ):
        total_saved = await db.count_stickers()
        if total_saved < MAX_SAVED_STICKERS:
            await db.save_sticker(unique_id, file_id, mood, desc)

    if not should_reply:
        return

    await db.append_chat_message(
        message.chat.id,
        f"{sender_name}: [{detected_type}: {desc or mood}]",
    )

    matched_sticker_id = (
        await db.get_matching_sticker(mood, exclude_unique_id=unique_id)
        if message.sticker
        else ""
    )
    try:
        if matched_sticker_id:
            await asyncio.sleep(1.0)
            await message.reply_sticker(matched_sticker_id)
            await db.append_chat_message(message.chat.id, f"{BOT_NAME}: [Sent {mood} sticker]")
        else:
            await _human_typing(message.chat.id, witty_reply)
            await _send_premium_reply(message, witty_reply)
            await db.append_chat_message(message.chat.id, f"{BOT_NAME}: {witty_reply}")
    except FloodWait as fw:
        await asyncio.sleep(fw.value + 1)
    except Exception as e:
        logger.debug(f"Media reply skipped: {e}")


@app.on_message(filters.command("start"))
async def cmd_start(_, message: Message):
    if message.chat.type != ChatType.PRIVATE:
        await message.reply_text(
            f"**Hey! Main {BOT_NAME} hoon — group mein mujhe mention ya reply karo, main baat karungi!**"
        )
        return

    user = message.from_user
    mention = user.mention if user else "Dost"
    uid = user.id if user else 0
    await message.reply_text(
        build_start_text(mention),
        reply_markup=build_start_kb(uid),
        disable_web_page_preview=True,
    )


@app.on_message(filters.command(["panel", "help"]))
async def cmd_panel(_, message: Message):
    if message.chat.type != ChatType.PRIVATE:
        await message.reply_text(f"**Main {BOT_NAME} hoon! Group mein `/security` se security buttons kholein.**")
        return
    if message.from_user and not is_owner(message.from_user.id):
        await message.reply_text(
            f"**{BOT_NAME} Commands:**\n"
            "**• /start — Main menu kholein**\n"
            "**• /security — Group security buttons (Admins)**\n"
            "**• /approve — Member ko sticker permission dein (Admins)**\n"
            "**• /roast — Light-hearted funny joke**\n"
            "**• /ship — Love meter check karein**\n"
            "**• /td — Truth ya Dare khelein**"
        )
        return
    await message.reply_text(await build_panel_text(), reply_markup=await build_panel_kb())


@app.on_message(filters.command("security"))
async def cmd_security(_, message: Message):
    uid = message.from_user.id if message.from_user else 0
    if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP):
        if not await is_group_admin(message.chat.id, uid):
            await message.reply_text("**Sirf group admins ya owner Security settings badal sakte hain.**")
            return
        title = message.chat.title or "This Group"
        await message.reply_text(
            await build_security_text(message.chat.id, title),
            reply_markup=await build_security_kb(message.chat.id, show_back_panel=False),
        )
        return

    if not is_owner(uid):
        await message.reply_text("**Apne group mein `/security` likh kar buttons kholein.**")
        return

    groups = await db.get_groups()
    if not groups:
        await message.reply_text("**Abhi koi group connected nahi hai. Pehle mujhe kisi group mein add karein!**")
        return
    if len(groups) == 1:
        g = groups[0]
        await message.reply_text(
            await build_security_text(g["chat_id"], g["title"]),
            reply_markup=await build_security_kb(g["chat_id"], show_back_panel=True),
        )
        return

    btns = [
        [InlineKeyboardButton(g["title"][:32], callback_data=f"secgrp:{g['chat_id']}")]
        for g in groups[:20]
    ]
    btns.append([InlineKeyboardButton("Back to Panel", callback_data="open_panel")])
    await message.reply_text(
        "**Kis group ki Security settings kholni hain? Neeche choose karein:**",
        reply_markup=InlineKeyboardMarkup(btns),
    )


@app.on_message(filters.group & filters.command(["approve", "unapprove"]))
async def cmd_sticker_approve(_, message: Message):
    uid = message.from_user.id if message.from_user else 0
    if not await is_group_admin(message.chat.id, uid):
        await message.reply_text("**Sirf group admins ya owner sticker permission de sakte hain.**")
        return

    target_user = None
    target_id = 0
    target_name = "Member"

    if message.reply_to_message and message.reply_to_message.from_user:
        target_user = message.reply_to_message.from_user
        target_id = target_user.id
        target_name = target_user.first_name or "Member"
    elif len(message.command) >= 2 and message.command[1].isdigit():
        target_id = int(message.command[1])
        target_name = f"User `{target_id}`"

    if not target_id:
        await message.reply_text(
            "**Usage:** Kisi member ke message par reply karke `/approve` (ya `/unapprove`) likhein."
        )
        return

    cmd = message.command[0].lower()
    if cmd == "approve":
        await sec_db.approve_user(message.chat.id, target_id)
        await message.reply_text(
            f"**{target_name} ko is group mein stickers bhejne ki permission (Approve) mil gayi!**"
        )
    else:
        await sec_db.unapprove_user(message.chat.id, target_id)
        await message.reply_text(
            f"**{target_name} ki sticker permission hata di gayi.**"
        )


@app.on_message(filters.command("ai", prefixes=["/", "."]))
async def cmd_ai(_, message: Message):
    query = ""
    if len(message.command) > 1:
        query = message.text.split(None, 1)[1].strip()
    elif message.reply_to_message and (message.reply_to_message.text or message.reply_to_message.caption):
        query = (message.reply_to_message.text or message.reply_to_message.caption).strip()

    if not query:
        await _send_premium_reply(
            message,
            "**Usage:** `/ai <sawaal>` (ya `.ai <sawaal>`) likhein ya kisi message par reply karke `/ai` likhein 🤔",
        )
        return

    uid = message.from_user.id if message.from_user else 0
    owner_flag = is_owner(uid)
    sender_name = "Leo" if owner_flag else (
        message.from_user.first_name if (message.from_user and message.from_user.first_name) else "Dost"
    )
    chat_title = (
        message.chat.title
        if message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP) and message.chat.title
        else "Private DM"
    )
    history = await db.append_chat_message(message.chat.id, f"{sender_name}: {query}")
    mem_text = await db.get_user_memory_text(uid) if uid else ""

    reply_text = await ai_engine.generate_reply(
        history=history,
        sender_name=sender_name,
        user_text=query,
        bot_name=BOT_NAME,
        group_title=chat_title,
        chat_id=message.chat.id,
        is_owner_msg=owner_flag,
        memory_note=mem_text,
    )
    await _human_typing(message.chat.id, reply_text)
    await _send_split_reply(message, reply_text, message.chat.id)


@app.on_message(filters.command("emojis", prefixes=["/", "."]))
async def cmd_emojis(_, message: Message):
    unique_emojis = [e for e in ai_engine.PREMIUM_EMOJI_MAP.keys() if e != "❤"]
    total_ids = sum(len(v) for k, v in ai_engine.PREMIUM_EMOJI_MAP.items() if k != "❤")
    sample = " ".join(unique_emojis)
    await _send_premium_reply(
        message,
        f"**Mapped Premium Emojis ({len(unique_emojis)} Emojis / {total_ids} Custom IDs):**\n\n{sample}",
        allow_all_emojis=True,
    )


@app.on_message(filters.command(["roast", "ship", "td"]))
async def cmd_fun_games(_, message: Message):
    cmd = message.command[0].lower()
    sender = message.from_user.first_name if message.from_user else "Tum"
    target1 = sender
    target2 = "Group Member"

    if message.reply_to_message and message.reply_to_message.from_user:
        target1 = message.reply_to_message.from_user.first_name or target1
    elif len(message.command) >= 2:
        target1 = message.command[1]
        if len(message.command) >= 3:
            target2 = message.command[2]

    await _human_typing(message.chat.id, "game reply")
    reply = await ai_engine.generate_game_reply(cmd, target1, target2, bot_name=BOT_NAME)
    await _send_premium_reply(message, reply)


@app.on_message(filters.group & filters.new_chat_members)
async def on_member_join(_, message: Message):
    if not await db.get_auto_chat():
        return
    for member in message.new_chat_members:
        if member.id == BOT_ID:
            await message.reply_text(f"Hello sabko! Main {BOT_NAME} aa gayi hoon, ab mast baatein karenge.")
            return
        name = member.first_name or "Naya Member"
        msg = await ai_engine.generate_welcome_bye("welcome", name, bot_name=BOT_NAME)
        await _human_typing(message.chat.id, msg)
        await _send_premium_reply(message, msg)
        break


@app.on_message(filters.group & filters.left_chat_member)
async def on_member_left(_, message: Message):
    if not await db.get_auto_chat() or not message.left_chat_member:
        return
    if message.left_chat_member.id == BOT_ID:
        return
    name = message.left_chat_member.first_name or "Member"
    msg = await ai_engine.generate_welcome_bye("bye", name, bot_name=BOT_NAME)
    await _human_typing(message.chat.id, msg)
    await _send_premium_reply(message, msg)


async def _find_group_title(chat_id: int) -> str:
    for g in await db.get_groups():
        if g["chat_id"] == chat_id:
            return g["title"]
    try:
        c = await app.get_chat(chat_id)
        return c.title or f"Group {chat_id}"
    except Exception:
        return f"Group {chat_id}"



@app.on_message(filters.command(["vcstatus", "vc"], prefixes=["/", "."]))
async def cmd_vc_status(_, message: Message):
    if vc_player is None:
        await message.reply_text("❌ `vc_player.py` load nahi hua hai.")
        return
    import shutil
    ff_ok = "Installed ✅" if shutil.which("ffmpeg") else "Missing ❌ (Dockerfile/ffmpeg add karein)"
    yt_ok = "Installed ✅" if vc_player.yt_dlp is not None else "Missing ❌ (requirements.txt update karein)"
    tg_ok = f"v{vc_player._PYTGCALLS_VER} ✅" if vc_player._PYTGCALLS_VER else "Missing ❌ (requirements.txt update karein)"
    ck_ok = "Found ✅" if os.path.exists("cookies.txt") else "Not set (Optional)"
    await message.reply_text(
        f"**VC Assistant Diagnostics:**\n\n"
        f"• **Assistant Status:** `{vc_player.ASSISTANT_INFO}`\n"
        f"• **PyTgCalls:** `{tg_ok}`\n"
        f"• **yt-dlp:** `{yt_ok}`\n"
        f"• **FFmpeg:** `{ff_ok}`\n"
        f"• **cookies.txt:** `{ck_ok}`"
    )


@app.on_message(filters.group & filters.command(["play", "vplay"], prefixes=["/", "."]))
async def cmd_vc_play(_, message: Message):
    if vc_player is None:
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        await message.reply_text("**Usage:** `/play <song name>` ya group mein likhein: `yala song play kar do vc per`")
        return
    sender = message.from_user.first_name if (message.from_user and message.from_user.first_name) else "Member"
    await vc_player.handle_vc_play(message, parts[1].strip(), sender)


@app.on_message(filters.group & filters.command(["pause", "resume", "skip", "stop", "end"], prefixes=["/", "."]))
async def cmd_vc_controls(_, message: Message):
    if vc_player is None:
        return
    cmd = (message.command[0] if message.command else "stop").lower()
    if cmd == "end":
        cmd = "stop"
    await vc_player.handle_vc_control(message.chat.id, cmd, reply_target=message)


@app.on_callback_query()
async def on_panel_cb(_, query: CallbackQuery):
    if vc_player is not None and (query.data or "").startswith("vc_"):
        await vc_player.handle_vc_callback(query)
        return
    data = query.data or ""
    user = query.from_user
    uid = user.id if user else 0
    mention = user.mention if user else "Dost"
    in_group = query.message and query.message.chat.type in (ChatType.GROUP, ChatType.SUPERGROUP)

    if data == "chat_with_me":
        await query.answer(f"{BOT_NAME} ready hai!")
        greet = (
            f"**Haan babu {mention}, bolo kya haal hai? Kuch bhi likho ya voice bhejo!**"
            if is_owner(uid)
            else f"**Haan {mention}, bolo kya haal hai? Kuch likho ya sticker bhejo, achhe se baat karenge!**"
        )
        await query.message.reply_text(greet)
        return

    if data == "all_commands":
        await query.answer()
        cmd_text = (
            f"**{BOT_NAME} — All Commands**\n\n"
            "**• /start — Start screen & menu**\n"
            "**• /security — Group Security buttons (All Members Sticker, Anti-Spam, Anti-Link, 18+, Promo)**\n"
            "**• /approve — Reply karke member ko sticker permission dein**\n"
            "**• /unapprove — Member ki sticker permission hatayein**\n"
            "**• /roast @user — Funny joke**\n"
            "**• /ship @u1 @u2 — Love compatibility**\n"
            "**• /td — Truth or Dare**\n"
            "**• /panel — Admin control panel**\n"
            "**• /broadcast <msg> — Broadcast to all groups**\n\n"
            "**Tip: 'bol kar sunao' likho ya voice note bhejo, main female voice note mein jawab dungi!**"
        )
        await query.message.edit_text(
            cmd_text,
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Back", callback_data="back_start")]]
            ),
        )
        return

    if data == "how_to_use":
        await query.answer()
        await query.message.edit_text(
            f"**How to use {BOT_NAME}:**\n\n"
            "**1. Add to a group button par click karke mujhe apne group mein add karein aur Delete Messages permission dein.**\n"
            "**2. Group mein `/security` likh kar All Members Sticker, Anti-Spam, Anti-Link, 18+ Delete aur Anti-Promo buttons set karein!**",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("Back", callback_data="back_start")]]
            ),
        )
        return

    if data == "back_start":
        await query.answer()
        await query.message.edit_text(
            build_start_text(mention),
            reply_markup=build_start_kb(uid),
            disable_web_page_preview=True,
        )
        return

    if data == "secclose":
        await query.answer("Closed")
        try:
            await query.message.delete()
        except Exception:
            pass
        return

    if data == "sec_menu":
        if not is_owner(uid):
            await query.answer("Sirf Leo use kar sakta hai.", show_alert=True)
            return
        groups = await db.get_groups()
        if not groups:
            await query.answer("Abhi koi group connected nahi hai!", show_alert=True)
            return
        await query.answer()
        if len(groups) == 1:
            g = groups[0]
            await query.message.edit_text(
                await build_security_text(g["chat_id"], g["title"]),
                reply_markup=await build_security_kb(g["chat_id"], show_back_panel=True),
            )
            return
        btns = [
            [InlineKeyboardButton(g["title"][:32], callback_data=f"secgrp:{g['chat_id']}")]
            for g in groups[:20]
        ]
        btns.append([InlineKeyboardButton("Back to Panel", callback_data="open_panel")])
        await query.message.edit_text(
            "**Kis group ki Security settings kholni hain? Choose karein:**",
            reply_markup=InlineKeyboardMarkup(btns),
        )
        return

    if data.startswith("secgrp:"):
        if not is_owner(uid):
            await query.answer("Sirf Leo use kar sakta hai.", show_alert=True)
            return
        target_cid = int(data.split(":", 1)[1])
        g_title = await _find_group_title(target_cid)
        await query.answer()
        await query.message.edit_text(
            await build_security_text(target_cid, g_title),
            reply_markup=await build_security_kb(target_cid, show_back_panel=True),
        )
        return

    if data.startswith("sectog:"):
        _, cid_str, feat = data.split(":", 2)
        target_cid = int(cid_str)
        allowed = is_owner(uid) or (in_group and await is_group_admin(target_cid, uid))
        if not allowed:
            await query.answer("Sirf group admin ya Leo badal sakta hai!", show_alert=True)
            return
        new_state = await sec_db.toggle(target_cid, feat)
        g_title = await _find_group_title(target_cid)
        label = "All Members Sticker" if feat == "all_stickers" else feat.replace("_", " ").title()
        await query.answer(f"{label}: {'ON' if new_state else 'OFF'}")
        await query.message.edit_text(
            await build_security_text(target_cid, g_title),
            reply_markup=await build_security_kb(target_cid, show_back_panel=not in_group),
        )
        return

    if data.startswith("secclearapp:"):
        target_cid = int(data.split(":", 1)[1])
        allowed = is_owner(uid) or (in_group and await is_group_admin(target_cid, uid))
        if not allowed:
            await query.answer("Sirf group admin ya Leo reset kar sakta hai!", show_alert=True)
            return
        await sec_db.clear_approvals(target_cid)
        g_title = await _find_group_title(target_cid)
        await query.answer("Saari individual approvals clear kar di gayi!", show_alert=True)
        await query.message.edit_text(
            await build_security_text(target_cid, g_title),
            reply_markup=await build_security_kb(target_cid, show_back_panel=not in_group),
        )
        return

    if not is_owner(uid):
        await query.answer("Sirf Leo use kar sakta hai.", show_alert=True)
        return

    if data == "open_panel":
        await query.answer()
        await query.message.edit_text(await build_panel_text(), reply_markup=await build_panel_kb())
    elif data == "toggle_chat":
        curr = await db.get_auto_chat()
        await db.set_auto_chat(not curr)
        await query.answer(f"Auto AI Chat {'OFF' if curr else 'ON'} kar diya gaya!")
        await query.message.edit_text(await build_panel_text(), reply_markup=await build_panel_kb())
    elif data == "toggle_all_stickers":
        groups = await db.get_groups()
        group_ids = [g["chat_id"] for g in groups]
        if not group_ids:
            await query.answer("Abhi koi group connected nahi hai!", show_alert=True)
            return
        curr_all = await sec_db.is_all_stickers_enabled_everywhere(group_ids)
        new_all = not curr_all
        await sec_db.set_all_groups_stickers(group_ids, new_all)
        msg_toast = (
            "All Members Sticker: ON (Sab members bina approve ke sticker dal sakte hain!)"
            if new_all
            else "All Members Sticker: OFF (Sirf /approve members sticker dal sakte hain!)"
        )
        await query.answer(msg_toast, show_alert=True)
        await query.message.edit_text(await build_panel_text(), reply_markup=await build_panel_kb())
    elif data == "test_ai":
        await query.answer("AI test ho raha hai...")
        sample = await ai_engine.generate_reply(
            history=["Rahul: aaj mausam mast hai"],
            sender_name="Leo",
            user_text="kya kar rahi ho?",
            bot_name=BOT_NAME,
            group_title="Test Group",
            chat_id=0,
            is_owner_msg=True,
        )
        status = (
            f"Warning: `{ai_engine.LAST_AI_ERROR[:180]}`"
            if ai_engine.LAST_AI_ERROR
            else "Status: Real AI 100% Working!"
        )
        await query.message.reply_text(f"**AI Sample Reply:** {sample}\n\n{status}")
    elif data == "list_groups":
        groups = await db.get_groups()
        if not groups:
            await query.answer("Abhi koi group connected nahi hai.", show_alert=True)
            return
        lines = [f"{i}. {g['title']} (`{g['chat_id']}`)" for i, g in enumerate(groups[:30], 1)]
        await query.message.reply_text("**Connected Groups:**\n\n" + "\n".join(lines))
        await query.answer()
    elif data == "refresh_panel":
        await query.message.edit_text(await build_panel_text(), reply_markup=await build_panel_kb())
        await query.answer("Updated!")


@app.on_message(filters.command("testai") & filters.private)
async def cmd_testai(_, message: Message):
    if message.from_user and not is_owner(message.from_user.id):
        return
    sample = await ai_engine.generate_reply(
        history=["Rahul: aaj mausam mast hai"],
        sender_name="Leo",
        user_text="kya kar rahi ho?",
        bot_name=BOT_NAME,
        group_title="Test Group",
        chat_id=0,
        is_owner_msg=True,
    )
    status = (
        f"Warning: `{ai_engine.LAST_AI_ERROR[:180]}`"
        if ai_engine.LAST_AI_ERROR
        else "Status: Real AI 100% Working!"
    )
    await message.reply_text(f"**AI Sample Reply:** {sample}\n\n{status}")


@app.on_message(filters.command("broadcast") & filters.private)
async def cmd_broadcast(_, message: Message):
    if message.from_user and not is_owner(message.from_user.id):
        return
    if not message.reply_to_message and len(message.command) < 2:
        await message.reply_text("Usage: `/broadcast Hello sabko!` ya kisi message par reply karke `/broadcast` likhein.")
        return

    groups = await db.get_groups()
    if not groups:
        await message.reply_text("Abhi koi group registered nahi hai.")
        return

    status_msg = await message.reply_text(f"Broadcasting to {len(groups)} groups...")
    sent, failed = 0, 0
    text_to_send = message.text.split(None, 1)[1] if len(message.command) > 1 else ""

    for g in groups:
        cid = g["chat_id"]
        try:
            if message.reply_to_message:
                await message.reply_to_message.copy(cid)
            else:
                await app.send_message(cid, text_to_send)
            sent += 1
            await asyncio.sleep(config.BROADCAST_DELAY)
        except FloodWait as fw:
            await asyncio.sleep(fw.value + 1)
        except Exception:
            failed += 1

    await status_msg.edit_text(f"Broadcast Complete!\n- Sent: `{sent}`\n- Failed: `{failed}`")


@app.on_message(filters.private & (filters.sticker | filters.photo | filters.animation | filters.video))
async def private_sticker_or_photo(_, message: Message):
    uid = message.from_user.id if message.from_user else 0
    sender_name = message.from_user.first_name if (message.from_user and message.from_user.first_name) else "Dost"
    await _process_and_reply_media(
        message,
        sender_name,
        should_reply=True,
        is_owner_msg=is_owner(uid),
        scan_18_plus=True,
    )


@app.on_message(filters.private & filters.voice)
async def private_voice_reply(_, message: Message):
    uid = message.from_user.id if message.from_user else 0
    owner_flag = is_owner(uid)
    sender_name = "Leo" if owner_flag else (message.from_user.first_name if message.from_user else "Dost")
    reply_text = await ai_engine.generate_reply(
        history=[],
        sender_name=sender_name,
        user_text="Ek voice message bheja hai",
        bot_name=BOT_NAME,
        group_title="Private DM",
        chat_id=message.chat.id,
        is_owner_msg=owner_flag,
    )
    sent_voice = await _send_female_voice_reply(message, reply_text)
    if not sent_voice:
        await _human_typing(message.chat.id, reply_text)
        await _send_split_reply(message, reply_text, message.chat.id)


@app.on_message(filters.private & filters.text & ~filters.command(["start", "panel", "help", "security", "testai", "broadcast", "roast", "ship", "td", "ai", "emojis"]))
async def private_ai_chat(_, message: Message):
    if not message.text:
        return
    chat_id = message.chat.id
    uid = message.from_user.id if message.from_user else 0
    owner_flag = is_owner(uid)
    sender_name = "Leo" if owner_flag else (message.from_user.first_name if message.from_user else "Dost")

    fact = ai_engine.extract_notable_fact(message.text)
    if fact and uid:
        await db.add_user_memory(uid, sender_name, fact)
    mem_text = await db.get_user_memory_text(uid) if uid else ""

    history = await db.append_chat_message(chat_id, f"{sender_name}: {message.text}")
    replied_context = ""
    if message.reply_to_message and message.reply_to_message.text:
        replied_context = message.reply_to_message.text[:120]

    dm_abuse = ai_engine.is_abusive_message(message.text)
    reply_text = await ai_engine.generate_reply(
        history=history,
        sender_name=sender_name,
        user_text=message.text,
        bot_name=BOT_NAME,
        group_title="Private DM",
        replied_context=replied_context,
        chat_id=chat_id,
        is_owner_msg=owner_flag and (not dm_abuse),
        is_rude_user=dm_abuse,
        memory_note=mem_text,
    )

    low = message.text.lower()
    wants_voice = any(w in low for w in ("bol kar", "voice", "awaaz", "audio", "sunao"))
    if wants_voice and await _send_female_voice_reply(message, reply_text):
        await db.append_chat_message(chat_id, f"{BOT_NAME}: [Voice Note]")
        return

    try:
        await _human_typing(chat_id, reply_text)
        await _send_split_reply(message, reply_text, chat_id)
    except Exception as e:
        logger.debug(f"DM reply skipped: {e}")


@app.on_message(filters.group & ~filters.me)
async def group_ai_chat(_, message: Message):
    chat = message.chat
    if not chat or chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return

    title = chat.title or f"Group {chat.id}"
    await db.register_group(chat.id, title)
    if vc_player is not None and getattr(vc_player, "assistant", None) is not None:
        try:
            if not await vc_player._can_assistant_resolve(chat.id):
                asyncio.create_task(vc_player._warm_peer_cache(chat.id))
        except Exception:
            pass

    uid = message.from_user.id if message.from_user else 0
    owner_flag = is_owner(uid)
    sender_name = "Leo" if owner_flag else (
        message.from_user.first_name if (message.from_user and message.from_user.first_name) else "Member"
    )

    if message.text and message.text.startswith("/"):
        return

    admin_user = await is_group_admin(chat.id, uid)

    # Run Security Guard first (Anti-Spam, All Members Sticker, Anti-Link, 18+ Text, Gaali, Multi-Lang Promo)
    if await _check_group_security(message, chat.id, uid, sender_name, admin_user):
        return

    is_replied = bool(
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id == BOT_ID
    )

    # Stickers/Photos/GIFs/Videos: fast_nsfw_media_guard (group=-1) already deleted 18+ media!
    if message.sticker or message.photo or message.animation or message.video:
        sec_cfg = await sec_db.get(chat.id)
        scan_18_plus = bool(sec_cfg.get("nsfw_sticker", True)) and (not admin_user)
        auto_on = await db.get_auto_chat()
        now = time.time()
        user_gap_ok = (now - LAST_USER_REPLY.get((chat.id, uid), 0.0)) >= PER_USER_COOLDOWN
        should_reply = auto_on and (
            is_replied
            or (
                user_gap_ok
                and random.random() < (PERFECT_REPLY_CHANCE * 0.5)
                and (now - LAST_GROUP_REPLY.get(chat.id, 0.0) >= PERFECT_COOLDOWN)
            )
        )
        if should_reply:
            LAST_GROUP_REPLY[chat.id] = now
            if uid:
                LAST_TARGETED_USER[chat.id] = (uid, now)
                LAST_USER_REPLY[(chat.id, uid)] = now
            await _process_and_reply_media(
                message,
                sender_name,
                should_reply=True,
                is_owner_msg=owner_flag,
                scan_18_plus=scan_18_plus,
            )
        return

    if message.voice:
        voice_transcript = ""
        try:
            if (message.voice.file_size or 0) <= 4_000_000:
                bio = await app.download_media(message.voice.file_id, in_memory=True)
                if bio:
                    voice_transcript = await ai_engine.transcribe_voice_bytes(
                        bytes(bio.getbuffer()),
                        filename="voice.ogg",
                        mime_type=message.voice.mime_type or "audio/ogg",
                    )
        except Exception as e:
            logger.debug(f"Voice note STT skipped: {e}")

        # 1. Check if user spoke a VC song command in the voice note (e.g. "Koi song play kar do chaiyya chaiyya")
        if voice_transcript and vc_player is not None:
            vc_intent = vc_player.detect_vc_command(voice_transcript, allow_without_vc=True)
            if vc_intent:
                vc_action, vc_query = vc_intent
                if vc_action == "play" and vc_query:
                    await vc_player.handle_vc_play(message, vc_query, sender_name)
                else:
                    await vc_player.handle_vc_control(chat.id, vc_action, reply_target=message)
                return

        if not await db.get_auto_chat():
            return
        now = time.time()
        voice_mentions_bot = bool(
            voice_transcript
            and (
                BOT_NAME.lower() in voice_transcript.lower()
                or (BOT_USERNAME and BOT_USERNAME.lower() in voice_transcript.lower())
            )
        )
        if is_replied or voice_mentions_bot or owner_flag or (now - LAST_GROUP_REPLY.get(chat.id, 0.0) >= PERFECT_COOLDOWN):
            LAST_GROUP_REPLY[chat.id] = now
            if uid:
                LAST_TARGETED_USER[chat.id] = (uid, now)
                LAST_USER_REPLY[(chat.id, uid)] = now
            spoken_prompt = (
                f"[Voice Note mein bola]: {voice_transcript}"
                if voice_transcript
                else "Group mein voice message bheja hai"
            )
            reply_text = await ai_engine.generate_reply(
                history=[],
                sender_name=sender_name,
                user_text=spoken_prompt,
                bot_name=BOT_NAME,
                group_title=title,
                chat_id=chat.id,
                is_owner_msg=owner_flag,
            )
            if not await _send_female_voice_reply(message, reply_text):
                await _human_typing(chat.id, reply_text)
                await _send_split_reply(message, reply_text, chat.id)
        return

    if not message.text:
        return

    # Check if user asked to play/control music on VC (e.g. "yala song play kar do vc per")
    if vc_player is not None:
        vc_intent = vc_player.detect_vc_command(message.text)
        if vc_intent:
            vc_action, vc_query = vc_intent
            if vc_action == "play" and vc_query:
                await vc_player.handle_vc_play(message, vc_query, sender_name)
            else:
                await vc_player.handle_vc_control(chat.id, vc_action, reply_target=message)
            return

    if uid:
        fact = ai_engine.extract_notable_fact(message.text)
        if fact:
            await db.add_user_memory(uid, sender_name, fact)

    history = await db.append_chat_message(chat.id, f"{sender_name}: {message.text}")

    if not await db.get_auto_chat():
        return

    txt_lower = message.text.lower()
    is_mentioned = (
        BOT_NAME.lower() in txt_lower
        or (BOT_USERNAME and f"@{BOT_USERNAME.lower()}" in txt_lower)
    )

    now = time.time()
    same_user_recent = bool(uid and (now - LAST_USER_REPLY.get((chat.id, uid), 0.0)) < PER_USER_COOLDOWN)

    # Only treat message as directed to bot if explicitly replied, mentioned by name/@username, or .ai
    is_dot_ai = txt_lower.startswith(".ai")
    targeted_at_bot = is_replied or is_mentioned or is_dot_ai

    raw_abuse = (not owner_flag) and ai_engine.is_abusive_message(message.text)
    if raw_abuse and targeted_at_bot and uid:
        RUDE_USER_UNTIL[uid] = now + 900.0

    user_is_rude = bool(uid and RUDE_USER_UNTIL.get(uid, 0.0) > now)
    abuse_for_bot = (not owner_flag) and targeted_at_bot and (raw_abuse or user_is_rude)

    if raw_abuse and not targeted_at_bot:
        return

    if same_user_recent and not (targeted_at_bot or owner_flag):
        return

    # Owner messages only trigger when replying to bot, mentioning Keo, or not replying to someone else
    replied_to_other = bool(
        message.reply_to_message
        and message.reply_to_message.from_user
        and message.reply_to_message.from_user.id != BOT_ID
    )
    owner_direct = owner_flag and (targeted_at_bot or not replied_to_other)

    is_jealous_alert = False
    explicit_trigger = targeted_at_bot or owner_direct

    words_count = len(message.text.strip().split())
    random_chime = (
        PERFECT_REPLY_CHANCE > 0
        and words_count >= 3
        and not message.reply_to_message
        and (now - LAST_GROUP_REPLY.get(chat.id, 0.0) >= PERFECT_COOLDOWN)
        and random.random() < PERFECT_REPLY_CHANCE
    )

    if not (explicit_trigger or random_chime):
        return

    if not (is_replied or is_mentioned or abuse_for_bot) and (now - LAST_GROUP_REPLY.get(chat.id, 0.0) < PERFECT_COOLDOWN):
        return

    LAST_GROUP_REPLY[chat.id] = now
    if uid:
        LAST_TARGETED_USER[chat.id] = (uid, now)
        LAST_USER_REPLY[(chat.id, uid)] = now

    if not abuse_for_bot:
        asyncio.create_task(_maybe_react(message, owner_flag))

    replied_context = ""
    if message.reply_to_message and message.reply_to_message.text:
        replied_context = message.reply_to_message.text[:120]

    mem_text = await db.get_user_memory_text(uid) if uid else ""

    reply_text = await ai_engine.generate_reply(
        history=history,
        sender_name=sender_name,
        user_text=message.text,
        bot_name=BOT_NAME,
        group_title=title,
        replied_context=replied_context,
        chat_id=chat.id,
        is_owner_msg=owner_flag,
        is_jealous_alert=is_jealous_alert,
        is_rude_user=abuse_for_bot,
        memory_note=mem_text,
    )

    wants_voice = (is_mentioned or is_replied) and (not abuse_for_bot) and any(
        w in txt_lower for w in ("bol kar", "voice", "awaaz", "audio", "sunao")
    )
    if wants_voice and await _send_female_voice_reply(message, reply_text):
        await db.append_chat_message(chat.id, f"{BOT_NAME}: [Voice Note]")
        return

    try:
        await _human_typing(chat.id, reply_text)
        await _send_split_reply(message, reply_text, chat.id)
    except FloodWait as fw:
        await asyncio.sleep(fw.value + 1)
    except Exception as e:
        logger.debug(f"Reply skipped in {chat.id}: {e}")


async def main():
    global BOT_ID, BOT_NAME, BOT_USERNAME
    await app.start()
    me = await app.get_me()
    BOT_ID = me.id
    BOT_NAME = os.getenv("BOT_NAME", "Keo").strip() or me.first_name or "Keo"
    BOT_USERNAME = me.username or ""
    await ai_engine.ensure_sticker_cache_loaded()
    if vc_player is not None:
        await vc_player.start_assistant(app)
    logger.info(f"Started {BOT_NAME} (@{BOT_USERNAME}) [ID: {BOT_ID}]")
    await asyncio.Event().wait()


if __name__ == "__main__":
    app.run(main())
