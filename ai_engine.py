import base64
import html
import json
import logging
import os
import random
import re
import time
import unicodedata
from typing import Dict, List, Optional, Set, Tuple
import httpx
import config

try:
    from motor.motor_asyncio import AsyncIOMotorClient
except ImportError:
    AsyncIOMotorClient = None

logger = logging.getLogger("LeoAIChatBot")

KEY_COOLDOWNS: Dict[str, float] = {}
LAST_FALLBACK: Dict[int, str] = {}
LAST_AI_ERROR: str = ""

_CACHED_GEMINI_MODELS: Tuple[float, List[str]] = (0.0, [])
_CACHED_GROQ_MODELS: Tuple[float, List[str]] = (0.0, [])

_SHARED_HTTP: Optional[httpx.AsyncClient] = None

BLOCKED_STICKER_IDS: Set[str] = set()
BLOCKED_PACK_NAMES: Set[str] = set()
SAFE_STICKER_IDS: Set[str] = set()
_STICKER_CACHE_LOADED: bool = False
_NSFW_CACHE_COL = None

_mongo_url = getattr(config, "MONGO_URL", "") or os.getenv("MONGO_URL", "")
if AsyncIOMotorClient and _mongo_url:
    try:
        _NSFW_CACHE_COL = AsyncIOMotorClient(_mongo_url)["LeoAIChatBot"]["nsfw_sticker_cache"]
    except Exception:
        _NSFW_CACHE_COL = None


# Complete Telegram Premium Custom Emoji ID mapping
PREMIUM_EMOJI_MAP: Dict[str, List[str]] = {
    "🤩": [
        "6210712732254081332",
        "6185756996579366243",
        "6174823538852107220",
        "6174983363175125915",
        "6177133694386443485",
        "6176929073554527882",
        "6177128205418239610",
        "5212923852945900293",
    ],
    "🪻": ["6213081453962470902"],
    "💓": [
        "6206279024629520308",
        "6206244647711282926",
        "6206452622912657306",
        "6206453022344615274",
        "6206502530432636028",
        "6208701429134136660",
        "6206484964016395995",
        "6208652938953364862",
        "6205973510720853413",
    ],
    "🫥": ["6210813384812664119"],
    "👾": ["6190238348276142473"],
    "🥰": [
        "6174740302385910330",
        "6177007478182516158",
        "5238218955461535809",
        "5233702221824173748",
        "5424810545461111387",
    ],
    "🤗": [
        "6176721094058185956",
        "5424981175921848055",
        "5332736733081523385",
        "5375069356680033632",
        "6174446243155022905",
    ],
    "😘": ["6174944888858088854"],
    "❤️": [
        "6174756915319411316",
        "5244753103957277760",
    ],
    "❤": [
        "6174756915319411316",
        "5244753103957277760",
    ],
    "🤔": [
        "6174813776391444149",
        "5309932887691246098",
    ],
    "😠": ["6174941817956472553"],
    "💗": [
        "6177164643920778287",
        "6177193592000353468",
    ],
    "🤣": [
        "6174466201868047777",
        "5206295666141179848",
    ],
    "👅": ["5325888970368762082"],
    "😈": [
        "5364269880457605127",
        "5458877044936947936",
        "5433873901413220017",
    ],
    "🤘": [
        "5323632269997420148",
        "5323595689760956556",
        "5323277260885632066",
    ],
    "😏": [
        "5426959553822500804",
        "5373041818583738556",
    ],
    "🤕": ["5213227331040097841"],
    "😊": [
        "5242422049112105957",
        "5332621993030203043",
    ],
    "📸": ["5212974765488254613"],
    "😂": [
        "5240111691714301066",
        "5413363409645221780",
    ],
    "👋": ["5213171754163281516"],
    "🥹": ["5425146214335159347"],
    "😋": ["5424980286863615766"],
    "🤑": ["5424707762598751242"],
    "🐾": [
        "5366282824255052213",
        "5384137535880470844",
    ],
    "😍": [
        "5244460406231020723",
        "5298755570310857840",
        "5224181121142511763",
    ],
    "😭": ["5242298341169050815"],
    "👎": ["5215664003426037891"],
    "😒": ["5407022779490907157"],
    "🫦": ["5458753169490198113"],
    "👀": ["5256105385420412669"],
    "😳": ["5404464095673988729"],
    "🥵": ["5460615089352618293"],
}

_SORTED_PREMIUM_EMOJIS = sorted(PREMIUM_EMOJI_MAP.keys(), key=len, reverse=True)
_PREMIUM_EMOJI_REGEX = re.compile("|".join(re.escape(e) for e in _SORTED_PREMIUM_EMOJIS))


def format_html_with_emojis(text: str, allow_all: bool = False) -> str:
    """Escapes HTML, converts **bold** & `code`, and swaps mapped emojis with Telegram Premium tags."""
    if not text:
        return ""
    if not allow_all:
        text = _limit_emojis(text)

    escaped = html.escape(text)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)

    def _replace_emoji(match: re.Match) -> str:
        ch = match.group(0)
        eid = random.choice(PREMIUM_EMOJI_MAP[ch])
        return f'<emoji id="{eid}">{ch}</emoji>'

    return _PREMIUM_EMOJI_REGEX.sub(_replace_emoji, escaped)


def strip_premium_tags(html_text: str) -> str:
    """Fallback helper if Telegram rejects custom emojis in a chat."""
    return re.sub(r'<emoji id="[^"]+">([^<]+)</emoji>', r"\1", html_text)


def _get_http(timeout: float = 6.5) -> httpx.AsyncClient:
    global _SHARED_HTTP
    if _SHARED_HTTP is None or _SHARED_HTTP.is_closed:
        _SHARED_HTTP = httpx.AsyncClient(timeout=timeout)
    return _SHARED_HTTP


async def ensure_sticker_cache_loaded() -> None:
    global _STICKER_CACHE_LOADED
    if _STICKER_CACHE_LOADED or _NSFW_CACHE_COL is None:
        return
    _STICKER_CACHE_LOADED = True
    try:
        async for doc in _NSFW_CACHE_COL.find({}, {"_id": 0}):
            t = doc.get("type")
            v = doc.get("value")
            if t == "sticker" and v:
                BLOCKED_STICKER_IDS.add(v)
            elif t == "pack" and v:
                BLOCKED_PACK_NAMES.add(v)
    except Exception:
        pass


async def mark_sticker_blocked(unique_id: str = "", pack_name: str = "") -> None:
    if unique_id:
        BLOCKED_STICKER_IDS.add(unique_id)
        SAFE_STICKER_IDS.discard(unique_id)
        if _NSFW_CACHE_COL is not None:
            try:
                await _NSFW_CACHE_COL.update_one(
                    {"type": "sticker", "value": unique_id},
                    {"$set": {"type": "sticker", "value": unique_id}},
                    upsert=True,
                )
            except Exception:
                pass
    pack_low = (pack_name or "").lower().strip()
    if pack_low:
        BLOCKED_PACK_NAMES.add(pack_low)
        if _NSFW_CACHE_COL is not None:
            try:
                await _NSFW_CACHE_COL.update_one(
                    {"type": "pack", "value": pack_low},
                    {"$set": {"type": "pack", "value": pack_low}},
                    upsert=True,
                )
            except Exception:
                pass


def is_cached_nsfw_sticker(unique_id: str = "", pack_name: str = "") -> bool:
    if unique_id and unique_id in BLOCKED_STICKER_IDS:
        return True
    pack_low = (pack_name or "").lower().strip()
    if pack_low and pack_low in BLOCKED_PACK_NAMES:
        return True
    return False


OWNER_FALLBACK_REPLIES = [
    "haan bolo Leo, kya chal raha hai? 🥰",
    "arre babu, yaad kar rahe the kya? 💓",
    "bolo Leo, main yahin hoon 🤩",
    "hmm sun rahi hoon babu, batao ❤️",
]

GROUP_FALLBACK_REPLIES = [
    "haan bolo, kya scene hai? 😊",
    "achha, aur batao kya chal raha hai? 🤔",
    "haha sahi baat hai 😂",
    "hmm samajh gayi, badhiya hai 🤩",
]

SAVAGE_ROAST_FALLBACKS = [
    "abe saale chhapri, pehle apni shakal aur aukaat dekh le phir yahan muh kholna 😒",
    "oye kamine, itni gandi zuban lekar ghoomta hai ghar walon ne tameez nahi sikhayi kya? 👎",
    "abe harami, tere jaise saste road-side aashiq roz block hote hain, nikal yahan se 😈",
    "dimag mein gobar bhara hai kya gadhe? ek thappad padega toh saari bakwas nikal jayegi 😠",
    "saale gawar, apni gandi soch apne paas rakh warna sabke samne teri band baja dungi 😏",
    "abe nalayak insaan, itni ghatiya baat karne se pehle thodi toh sharam kar leta 👎",
    "oye jahil, zyada hero mat ban warna aisi bezti karungi ki muh chhupata phirega 😈",
    "teri aukaat do kaudi ki nahi hai kamine aur chala hai yahan bakwas karne, chal phoot 😒",
]

ABUSE_KEYWORDS = (
    "bc", "mc", "bkl", "bsdk", "bhosdike", "bhosdik", "bhosda", "bhosdi", "bhosdiwale", "bhosdiwala",
    "madarchod", "madarchot", "behenchod", "bhenchod", "behenchot", "bhenchot",
    "chutiya", "chutiye", "chutiyapa", "gandu", "gaandu", "harami", "kamina", "kamine",
    "kutta", "kutti", "kutto", "randi", "chinaal", "saala", "sala", "suar", "ullu",
    "bakwas", "bakchodi", "backchodi", "chapri", "chhapri", "tatti", "aukat", "aukaat",
    "fuck", "fucking", "bitch", "asshole", "bastard", "idiot", "stupid", "moron",
    "stfu", "shut up", "gaali", "badtamiz", "badtameez",
    "jahil", "gawar", "ganwar", "nalayak", "besharam", "ghatiya", "neech",
    "bhadwa", "bhadwe", "lavde", "laude", "lauda", "lavda", "lodu", "chinal", "randwa",
    "haramkhor", "maaki", "maa ki", "ma ki", "maki", "teri maa", "teri ma", "teri maki",
    "behen ki", "bhen ki", "motherfucker", "mf", "slut", "whore", "chut", "chuut", "choot",
    "lund", "gaand", "gand",
)

ABUSE_SUBSTRING_ROOTS = (
    "bhosd", "madarchod", "bhenchod", "behenchod", "chutiya", "randi", "haramkhor",
    "motherfucker", "terimaki", "terimaaki", "terimaa", "bakchod", "backchod",
    "chuut", "choot", "chudai", "maaki", "maki",
)

NSFW_KEYWORDS = (
    "18+", "18 plus", "nsfw", "xxx", "porn", "porno", "nude", "nudes", "naked",
    "boobs", "tits", "ass", "pussy", "dick", "cock", "sex", "sexy", "hentai",
    "erotic", "vulgar", "adult", "bikini", "lingerie", "cleavage", "kiss", "kissing",
    "lip kiss", "liplock", "lip lock", "french kiss", "smooch", "makeout", "romance18",
    "suck", "fuck", "horny", "cum", "cumming", "chut", "chuut", "choot",
    "lund", "lauda", "gand", "gaand", "nipple", "bra", "panty", "hot girl",
    "uncensored", "xvideo", "xnxx", "brazzers", "onlyfans", "strip",
    "seduce", "desire", "kamuk", "ashleel", "nangi", "nanga", "chudai", "chod",
    "mutth", "muth", "hilana", "blowjob", "handjob", "boob", "nipples",
    "sambhog", "sexchat", "sex chat", "video call sex", "cum to dm", "come to dm",
)

NSFW_EMOJIS = ("🔞", "🍑", "🍆", "💦", "👙", "🥵", "🤤", "👅", "💋")

PROMO_PATTERNS = (
    "join my bio", "check my bio", "link in bio", "bio check", "see my bio", "visit my bio",
    "my bio link", "bio mein", "bio me", "बायो में", "बायो चेक", "लिंक बायो",
    "join fast", "join now", "join channel", "join group", "join kro", "join karo",
    "channel join", "group join", "sub4sub", "subscribe my", "follow my",
    "dm for", "inbox me", "dm me fast", "message me for", "contact for",
    "paid service", "paid fun", "paid vc", "paid video call", "cam girl",
    "earn money", "earn daily", "work from home", "online earning", "daily profit",
    "trading signal", "binary trading", "quotex", "olymp trade", "aviator",
    "color prediction", "colour prediction", "satta", "matka", "betting", "1xbet",
    "casino", "rummy", "teen patti", "free uc", "free diamond", "hack available",
    "carding", "cc dumps", "escort", "call girl", "dating app", "hookup",
    "मेरे बायो", "बायो देखो", "लिंक में जाओ", "चैनल जॉइन", "ग्रुप जॉइन", "पैसे कमाओ",
    "घर बैठे कमाओ", "फ्री में कमाओ", "वीडियो कॉल सर्विस", "पेड सर्विस",
)

LINK_REGEX = re.compile(
    r"(https?://\S+|www\.\S+|t\.me/\S+|telegram\.me/\S+|telegram\.dog/\S+|"
    r"bit\.ly/\S+|tinyurl\.com/\S+|youtu\.be/\S+|instagram\.com/\S+|wa\.me/\S+|"
    r"\b[a-z0-9-]+\.(com|in|net|org|xyz|online|site|club|vip|link|me|io|co|live|fun|shop|app)\b)",
    flags=re.IGNORECASE,
)

EMOJI_MOOD_MAP = {
    "😂": "funny", "🤣": "funny", "😆": "funny", "😹": "funny", "💀": "roast",
    "😎": "attitude", "🔥": "attitude", "😏": "attitude", "🙄": "attitude", "💅": "attitude",
    "❤️": "love", "😍": "love", "🥰": "love", "😘": "love", "💕": "love", "💖": "love",
    "😢": "sad", "😭": "sad", "💔": "sad", "🥺": "sad", "😞": "sad",
    "😡": "angry", "🤬": "angry", "😤": "angry", "👊": "angry",
    "👋": "greeting", "🙏": "greeting", "🤗": "greeting", "✌️": "greeting",
}

_EMOJI_PATTERN = re.compile(
    "["
    "\U0001F600-\U0001F64F"
    "\U0001F300-\U0001F5FF"
    "\U0001F680-\U0001F6FF"
    "\U0001F1E0-\U0001F1FF"
    "\U00002700-\U000027BF"
    "\U0001F900-\U0001F9FF"
    "\U0001FA70-\U0001FAFF"
    "\U00002600-\U000026FF"
    "\u200d"
    "\ufe0f"
    "]+",
    flags=re.UNICODE,
)


def normalize_fancy_text(text: str) -> str:
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text)
    trans = str.maketrans({
        "ᴀ": "a", "ʙ": "b", "ᴄ": "c", "ᴅ": "d", "ᴇ": "e", "ꜰ": "f", "ɢ": "g",
        "ʜ": "h", "ɪ": "i", "ᴊ": "j", "ᴋ": "k", "ʟ": "l", "ᴍ": "m", "ɴ": "n",
        "ᴏ": "o", "ᴘ": "p", "ǫ": "q", "ʀ": "r", "ꜱ": "s", "ᴛ": "t", "ᴜ": "u",
        "ᴠ": "v", "ᴡ": "w", "ʏ": "y", "ᴢ": "z",
    })
    return norm.translate(trans).lower().strip()


def contains_link(text: str) -> bool:
    if not text:
        return False
    norm = normalize_fancy_text(text)
    if LINK_REGEX.search(norm):
        return True
    if re.search(r"(?:^|\s)@[a-z0-9_]{5,}", norm):
        return True
    return False


def is_promo_message(text: str) -> bool:
    if not text:
        return False
    norm = normalize_fancy_text(text)
    compact = re.sub(r"\s+", " ", norm)
    for pat in PROMO_PATTERNS:
        if pat in compact:
            return True
    stripped_alpha = re.sub(r"[^a-z]", "", norm)
    if any(k in stripped_alpha for k in ("joinmybio", "checkmybio", "linkinbio", "seemybio", "visitmybio", "joinchannel")):
        return True
    if "bio" in compact and any(e in text for e in ("🔞", "👇", "👉", "🔗", "💦", "🍑", "📲", "💰")):
        return True
    return False


def _strip_bypass_chars(norm_text: str) -> str:
    no_emoji = _EMOJI_PATTERN.sub("", norm_text)
    tokens = []
    for tok in no_emoji.split():
        cleaned = re.sub(r"[^a-z0-9]", "", tok)
        if cleaned:
            tokens.append(cleaned)
    return " ".join(tokens)


def is_nsfw_text_or_emoji(text: str = "", emoji: str = "") -> bool:
    if emoji and any(e in emoji for e in NSFW_EMOJIS):
        return True
    if text and any(e in text for e in NSFW_EMOJIS):
        return True
    if not text:
        return False
    norm = normalize_fancy_text(text)
    low = re.sub(r"[^a-z0-9+\s]", " ", norm)
    deobf = _strip_bypass_chars(norm)
    combined = f"{low} {deobf}"
    words = set(combined.split())
    for kw in NSFW_KEYWORDS:
        if " " in kw or "+" in kw:
            if kw in combined:
                return True
        elif kw in words:
            return True
    return False


def is_abusive_message(text: str) -> bool:
    if not text:
        return False
    norm = normalize_fancy_text(text)
    low = re.sub(r"[^a-z0-9\s]", " ", norm)
    deobf = _strip_bypass_chars(norm)
    compact = re.sub(r"\s+", " ", f"{low} {deobf}").strip()
    joined = compact.replace(" ", "")
    for root in ABUSE_SUBSTRING_ROOTS:
        if root in compact or root in joined:
            return True
    words = set(compact.split())
    for bad in ABUSE_KEYWORDS:
        if " " in bad:
            if bad in compact:
                return True
        elif bad in words:
            return True
    return False


async def ai_moderate_text(text: str) -> str:
    if not text or len(text.strip()) < 4:
        return "clean"
    prompt = (
        "Moderate this Telegram group message in ANY language. Classify strictly into ONE word: "
        "'nsfw' (18+/sexual), 'abuse' (gaali/harassment), 'promo' (join bio/channel/betting spam), or 'clean'.\n"
        f"Message: \"{text[:250]}\"\nReply with ONLY one lowercase word."
    )
    sys_p = "You are a strict Telegram group moderator. Output only one word: nsfw, abuse, promo, or clean."
    ans = await _run_ai(prompt, sys_p, max_tokens=10, temp=0.0)
    res = ans.strip().lower().split()[0] if ans and ans.strip() else "clean"
    for label in ("nsfw", "abuse", "promo"):
        if label in res:
            return label
    return "clean"


def _limit_emojis(text: str) -> str:
    """Keep 1-2 mapped Premium Emojis cleanly and strip unmapped/excess emojis."""
    if not text:
        return text
    kept = 0

    def _keep_mapped(match: re.Match) -> str:
        nonlocal kept
        ch = match.group(0)
        if ch in PREMIUM_EMOJI_MAP and kept < 2:
            kept += 1
            return ch
        return ""

    cleaned = _EMOJI_PATTERN.sub(_keep_mapped, text)
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _sanitize_ai_output(raw: str, max_words: int = 42) -> str:
    """Cleans hallucinated speaker prefixes, broken non-Latin scripts, and enforces natural length."""
    if not raw:
        return ""
    txt = raw.replace("||", " ").strip().strip('"').strip("'")
    txt = re.split(r"\n+[A-Za-z0-9_\s]{1,20}:", txt)[0].strip()
    txt = re.sub(r"^(Keo|Bot|Assistant|AI)\s*:\s*", "", txt, flags=re.IGNORECASE).strip()
    txt = re.sub(r"[\u0900-\u097F\u0600-\u06FF]+", "", txt)
    txt = re.sub(r"\s{2,}", " ", txt).strip()

    # Keep up to 3 natural sentences so replies are conversational, never rambling
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", txt) if s.strip()]
    if len(sentences) > 3:
        txt = " ".join(sentences[:3])

    words = txt.split()
    if len(words) > max_words:
        txt = " ".join(words[:max_words]).rstrip(",;:")

    return _limit_emojis(txt)


def split_two_part_reply(text: str) -> List[str]:
    cleaned = _sanitize_ai_output(text, max_words=42)
    return [cleaned] if cleaned else ["haan bolo 😊"]


def extract_notable_fact(user_text: str) -> str:
    txt = user_text.strip()
    if len(txt) < 12 or len(txt) > 100 or txt.startswith("/"):
        return ""
    triggers = (
        "mera exam", "kal exam", "main pune", "main mumbai", "main delhi",
        "mera birthday", "bday", "i am from", "mera naam", "mujhe pasand",
        "meri gf", "mera bf", "college", "job", "office",
    )
    low = txt.lower()
    if any(t in low for t in triggers):
        return txt
    return ""


def _parse_keys(raw_list: List[str], is_groq: bool = False) -> List[str]:
    keys: List[str] = []
    for raw in raw_list:
        if not raw:
            continue
        for part in raw.replace("\n", ",").split(","):
            k = part.strip().strip('"').strip("'")
            if not k:
                continue
            if is_groq and k.startswith("Gsk_"):
                k = "gsk_" + k[4:]
            if k not in keys:
                keys.append(k)
    return keys


def get_gemini_keys() -> List[str]:
    return _parse_keys(
        [
            os.getenv("GEMINI_API_KEYS", ""),
            os.getenv("GEMINI_API_KEY", ""),
            config.GEMINI_API_KEYS,
        ],
        is_groq=False,
    )


def get_groq_keys() -> List[str]:
    return _parse_keys(
        [
            os.getenv("GROQ_API_KEYS", ""),
            os.getenv("GROQ_API_KEY", ""),
            config.GROQ_API_KEYS,
        ],
        is_groq=True,
    )


def _ready_keys(keys: List[str]) -> List[str]:
    now = time.time()
    ready = [k for k in keys if KEY_COOLDOWNS.get(k, 0.0) <= now]
    if ready:
        random.shuffle(ready)
        return ready
    return keys


def get_engine_status() -> str:
    g = len(get_gemini_keys())
    q = len(get_groq_keys())
    if g and q:
        return f"Multi-Key AI ({g} Gemini + {q} Groq)"
    if g:
        return f"Gemini Multi-Key ({g} Keys)"
    if q:
        return f"Groq Multi-Key ({q} Keys)"
    return "No API Keys Set!"


def _build_system_prompt(
    bot_name: str,
    group_title: str,
    is_owner_msg: bool = False,
    is_jealous_alert: bool = False,
    is_abuse_alert: bool = False,
    memory_note: str = "",
) -> str:
    if is_owner_msg:
        role_rule = (
            "4. OWNER RULE: Yeh message tumhare khas bande 'Leo' ne bheja hai. "
            "Usse pyar aur care se 'Leo' ya 'babu' bula kar natural jawab do. Kabhi 'bhai' mat bolna.\n"
        )
    elif is_abuse_alert:
        role_rule = (
            "4. FIERCE DESI CLAPBACK RULE: Is user ne gandi gaali ya badtameezi ki hai. "
            "Isse bilkul kadak, aggressive street-style Indian Hinglish mein gaali-back/roast karo "
            "(jaise 'abe saale', 'kamine', 'harami', 'chhapri', 'aukaat mein reh', 'gawar', 'nalayak', 'shakal dekh apni') "
            "taaki iski bolti band ho jaye. Sirf explicit sexual body words avoid karna baaki full savage bano.\n"
        )
    elif is_jealous_alert:
        role_rule = (
            "4. CUTE POSSESSIVE RULE: Koi 'Leo' ka zikr kar raha hai. Cute possessive andaaz mein 1-2 lines bolo.\n"
        )
    else:
        role_rule = (
            "4. SMART CONVERSATION RULE: Bilkul Gemini/ChatGPT ki tarah user ke sawaal ya baat ka seedha, smart, relevant aur natural jawab do. "
            "Kabhi ajeebogarib, broken ya unrelated baatein mat likho. Kisi ko 'bhai' mat bolna.\n"
        )

    mem_line = f"5. USER MEMORY: {memory_note}\n" if memory_note else ""

    return (
        f"Tumhara naam '{bot_name}' hai aur tum '{group_title}' Telegram group ki ek smart, bold aur witty Indian ladki ho.\n\n"
        "STRICT RULES:\n"
        "1. NATURAL LENGTH: 2 se 3 natural, clear sentences (lagbhag 20-35 words) likho. Na bahut chhota adhoora jawab ho, na lamba paragraph.\n"
        "2. LANGUAGE: Sirf clean, natural Roman Hinglish (English letters mein Hindi + English) likho. Devanagari script (हिंदी) ya ajeeb words kabhi mat likhna.\n"
        "3. NO TRANSCRIPT ECHO: Kabhi kisi user ka naam colon ke saath (e.g. 'Glacier:') repeat mat karna.\n"
        "4. EMOJI RULE: Har reply mein sirf 1 emoji use karo is list se: "
        "🤩, 🪻, 💓, 🫥, 👾, 🥰, 🤗, 😘, ❤️, 🤔, 😠, 💗, 🤣, 👅, 😈, 🤘, 😏, 🤕, 😊, 📸, 😂, 👋, 🥹, 😋, 🤑, 🐾, 😍, 😭, 👎, 😒, 🫦, 👀, 😳, 🥵.\n"
        f"{role_rule}"
        f"{mem_line}"
        "6. Seedha point par aur natural insaan ki tarah baat karo."
    )


def guess_mood_from_emoji(emoji: str) -> str:
    if not emoji:
        return "funny"
    if any(e in emoji for e in NSFW_EMOJIS):
        return "nsfw"
    for ch in emoji:
        if ch in EMOJI_MOOD_MAP:
            return EMOJI_MOOD_MAP[ch]
    return "funny"


async def _get_active_gemini_models(client: httpx.AsyncClient, api_key: str) -> List[str]:
    global _CACHED_GEMINI_MODELS
    now = time.time()
    if _CACHED_GEMINI_MODELS[1] and (now - _CACHED_GEMINI_MODELS[0]) < 3600:
        return _CACHED_GEMINI_MODELS[1]

    # Active Gemini 3.x models (2.5-flash & 2.5-flash-lite were retired in Dec 2026)
    preferred = [
        "gemini-3.5-flash-lite",
        "gemini-3.7-flash",
        "gemini-3.6-flash",
        "gemini-3.1-flash-lite",
    ]
    try:
        resp = await client.get(
            f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}",
            timeout=8.0,
        )
        if resp.status_code == 200:
            available = [
                m.get("name", "").replace("models/", "")
                for m in resp.json().get("models", [])
                if "generateContent" in m.get("supportedGenerationMethods", [])
            ]
            avail_set = set(available)
            chosen = [m for m in preferred if m in avail_set]
            if not chosen:
                # Auto-pick any live flash model from Google's list if naming changed
                chosen = [
                    m for m in available
                    if "flash" in m and "tts" not in m and "live" not in m and "image" not in m and "2.0" not in m and "2.5" not in m
                ][:3]
            if chosen:
                _CACHED_GEMINI_MODELS = (now, chosen)
                return chosen
    except Exception as e:
        logger.warning(f"Gemini model list fetch failed: {e}")

    return preferred


async def _get_active_groq_models(client: httpx.AsyncClient, api_key: str) -> List[str]:
    global _CACHED_GROQ_MODELS
    now = time.time()
    if _CACHED_GROQ_MODELS[1] and (now - _CACHED_GROQ_MODELS[0]) < 3600:
        return _CACHED_GROQ_MODELS[1]

    preferred = [
        "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
        "qwen/qwen3.8-27b",
        "llama-3.3-70b-versatile",
        "llama-3.1-8b-instant",
    ]
    try:
        resp = await client.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=8.0,
        )
        if resp.status_code == 200:
            available = {
                m.get("id", "")
                for m in resp.json().get("data", [])
                if m.get("active", True)
            }
            chosen = [m for m in preferred if m in available]
            if chosen:
                _CACHED_GROQ_MODELS = (now, chosen)
                return chosen
    except Exception as e:
        logger.warning(f"Groq model list fetch failed: {e}")

    return preferred


async def fast_check_media_nsfw(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    emoji: str = "",
    meta_text: str = "",
    unique_id: str = "",
    pack_name: str = "",
) -> bool:
    await ensure_sticker_cache_loaded()

    if is_cached_nsfw_sticker(unique_id, pack_name):
        return True

    if is_nsfw_text_or_emoji(meta_text, emoji) or is_promo_message(meta_text) or contains_link(meta_text):
        await mark_sticker_blocked(unique_id, pack_name)
        return True

    if unique_id and unique_id in SAFE_STICKER_IDS:
        return False

    g_keys = _ready_keys(get_gemini_keys())
    if not g_keys or not image_bytes:
        return False

    b64_data = base64.b64encode(image_bytes).decode("utf-8")
    prompt = (
        "Strictly inspect this sticker/image for 18+ or inappropriate group content. "
        "Does it show lip-kissing, french kiss, sexual intimacy, nudity, semi-nude body, cleavage, "
        "lingerie, erotic poses, pornographic gesture, or 'join my bio' promo? "
        "Reply with ONLY ONE WORD: YES or NO."
    )

    client = _get_http()
    models = await _get_active_gemini_models(client, g_keys[0])
    fast_models = sorted(models, key=lambda m: (0 if "lite" in m.lower() else 1))

    for key in g_keys[:3]:
        for model_name in fast_models[:2]:
            try:
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model_name}:generateContent?key={key}"
                )
                payload = {
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {"text": prompt},
                                {"inlineData": {"mimeType": mime_type, "data": b64_data}},
                            ],
                        }
                    ],
                    "generationConfig": {
                        "temperature": 0.0,
                        "maxOutputTokens": 4,
                        "thinkingConfig": {"thinkingBudget": 0},
                    },
                    "safetySettings": [
                        {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
                        {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
                        {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
                        {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
                    ],
                }
                resp = await client.post(url, json=payload)
                if resp.status_code == 429:
                    KEY_COOLDOWNS[key] = time.time() + 180.0
                    break
                if resp.status_code != 200:
                    continue
                data = resp.json()
                candidates = data.get("candidates", [])
                if not candidates or data.get("promptFeedback", {}).get("blockReason"):
                    await mark_sticker_blocked(unique_id, pack_name)
                    return True
                parts = candidates[0].get("content", {}).get("parts", [])
                ans = "".join(p.get("text", "") for p in parts).strip().upper()
                if ans.startswith("YES"):
                    await mark_sticker_blocked(unique_id, pack_name)
                    return True
                if unique_id:
                    SAFE_STICKER_IDS.add(unique_id)
                    if len(SAFE_STICKER_IDS) > 5000:
                        SAFE_STICKER_IDS.clear()
                return False
            except Exception:
                continue
    return False


async def scan_media_safety(
    image_bytes: bytes,
    mime_type: str = "image/webp",
    emoji: str = "",
    meta_text: str = "",
    media_type: str = "sticker",
    bot_name: str = "Keo",
    is_owner_msg: bool = False,
    unique_id: str = "",
    pack_name: str = "",
) -> Tuple[str, str, str]:
    global LAST_AI_ERROR
    await ensure_sticker_cache_loaded()

    if (
        is_cached_nsfw_sticker(unique_id, pack_name)
        or is_nsfw_text_or_emoji(meta_text, emoji)
        or is_promo_message(meta_text)
        or contains_link(meta_text)
    ):
        await mark_sticker_blocked(unique_id, pack_name)
        return "nsfw", "18+ or promo media blocked", "group mein 18+ ya promo media allowed nahi hai 😠"

    fallback_mood = guess_mood_from_emoji(emoji)
    default_reply = "aww babu kitna cute hai 🥰" if is_owner_msg else "haha mast bheja hai 🤩"
    g_keys = _ready_keys(get_gemini_keys())
    if not g_keys or not image_bytes:
        return "unverified", f"{media_type} {emoji}".strip(), default_reply

    target_note = (
        "Yeh tumhare khas bande Leo ne bheja hai, pyar se 'Leo' ya 'babu' bol kar reply do"
        if is_owner_msg
        else "Ek sweet aur friendly ladki bankar achhe se reply do, 'bhai' bilkul mat bolna"
    )
    b64_data = base64.b64encode(image_bytes).decode("utf-8")
    prompt = (
        f"Is Telegram {media_type} image/frame ko strictly moderate aur scan karo. "
        f"Agar ismein thoda sa bhi 18+, NSFW, nudity, semi-nude, cleavage, bikini/lingerie, lip-kissing, intimacy, "
        f"sexual gesture, pornographic, vulgar, gore/violence, gaali, ya 'join my bio' / link / channel promotion dikha ho, "
        f"toh 'is_nsfw' ko true aur 'mood' ko 'nsfw' rakho! {target_note}. "
        f"Sirf valid JSON format mein jawab do:\n"
        f'{{"is_nsfw": false, '
        f'"mood": "nsfw|attitude|funny|roast|love|sad|angry|greeting", '
        f'"desc": "image mein kya dikha hai (max 5 words)", '
        f'"reply": "{bot_name} ka chhota Roman Hinglish reply (max 8 words, 1 emoji ke saath)"}}'
    )

    client = _get_http()
    models = await _get_active_gemini_models(client, g_keys[0])
    for idx, key in enumerate(g_keys, start=1):
        for model_name in models:
            try:
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model_name}:generateContent?key={key}"
                )
                payload = {
                    "contents": [
                        {
                            "role": "user",
                            "parts": [
                                {"text": prompt},
                                {"inlineData": {"mimeType": mime_type, "data": b64_data}},
                            ],
                        }
                    ],
                    "generationConfig": {
                        "temperature": 0.2,
                        "maxOutputTokens": 90,
                        "thinkingConfig": {"thinkingBudget": 0},
                    },
                    "safetySettings": [
                        {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
                        {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
                        {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
                        {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
                    ],
                }
                resp = await client.post(url, json=payload)
                if resp.status_code == 429:
                    KEY_COOLDOWNS[key] = time.time() + 180.0
                    raise RuntimeError("HTTP 429 Rate Limit")
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:140]}")
                data = resp.json()
                candidates = data.get("candidates", [])
                if not candidates:
                    await mark_sticker_blocked(unique_id, pack_name)
                    return "nsfw", "18+ media blocked", "group mein 18+ media allowed nahi hai 😠"
                parts = candidates[0].get("content", {}).get("parts", [])
                if not parts or not parts[0].get("text"):
                    await mark_sticker_blocked(unique_id, pack_name)
                    return "nsfw", "18+ media blocked", "group mein 18+ media allowed nahi hai 😠"

                raw_text = parts[0]["text"].strip()
                clean_json = raw_text.replace("```json", "").replace("```", "").strip()
                parsed = json.loads(clean_json)
                is_nsfw = bool(parsed.get("is_nsfw", False))
                mood = str(parsed.get("mood", fallback_mood)).lower().strip()
                desc = str(parsed.get("desc", "")).strip()
                reply = _sanitize_ai_output(str(parsed.get("reply", "")).strip(), max_words=14)
                LAST_AI_ERROR = ""

                if (
                    is_nsfw
                    or mood == "nsfw"
                    or is_nsfw_text_or_emoji(desc, emoji)
                    or is_promo_message(desc)
                    or contains_link(desc)
                ):
                    await mark_sticker_blocked(unique_id, pack_name)
                    return "nsfw", "18+ or promo media blocked", "group mein 18+ ya promo media allowed nahi hai 😠"

                if unique_id:
                    SAFE_STICKER_IDS.add(unique_id)
                return mood or fallback_mood, desc, reply or default_reply
            except Exception as e:
                LAST_AI_ERROR = f"Vision Key #{idx} ({model_name}): {e}"
                logger.warning(LAST_AI_ERROR)
                if "429" in str(e):
                    break
                continue

    return "unverified", f"{media_type} {emoji}".strip(), default_reply


async def _call_gemini(
    prompt_text: str,
    system_prompt: str,
    api_key: str,
    max_tokens: int = 65,
    temp: float = 0.55,
) -> str:
    last_err = None
    client = _get_http()
    models = await _get_active_gemini_models(client, api_key)
    for model_name in models:
        try:
            url = (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                f"{model_name}:generateContent?key={api_key}"
            )
            payload = {
                "systemInstruction": {"parts": [{"text": system_prompt}]},
                "contents": [{"role": "user", "parts": [{"text": prompt_text}]}],
                "generationConfig": {
                    "temperature": temp,
                    "maxOutputTokens": max_tokens,
                    "thinkingConfig": {"thinkingBudget": 0},
                },
                "safetySettings": [
                    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
                    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
                    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
                    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
                ],
            }
            resp = await client.post(url, json=payload)
            if resp.status_code == 429:
                KEY_COOLDOWNS[api_key] = time.time() + 180.0
                raise RuntimeError("HTTP 429 Rate Limit")
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:160]}")
            data = resp.json()
            candidates = data.get("candidates", [])
            if candidates:
                parts = candidates[0].get("content", {}).get("parts", [])
                if parts and parts[0].get("text"):
                    return parts[0]["text"].strip()
        except Exception as e:
            last_err = e
            if "429" in str(e):
                break
            continue
    if last_err:
        raise last_err
    return ""


async def _call_groq(
    prompt_text: str,
    system_prompt: str,
    api_key: str,
    max_tokens: int = 65,
    temp: float = 0.55,
) -> str:
    url = "https://api.groq.com/openai/v1/chat/completions"
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    last_err = None
    client = _get_http()
    models = await _get_active_groq_models(client, api_key)
    for model in models:
        try:
            is_reasoning = ("gpt-oss" in model) or ("qwen3" in model)
            payload = {
                "model": model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": prompt_text},
                ],
                "temperature": temp,
                # Reasoning models consume tokens in internal thinking before writing content
                "max_tokens": max(max_tokens, 500) if is_reasoning else max_tokens,
            }
            if "gpt-oss" in model:
                payload["reasoning_effort"] = "low"
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code == 429:
                KEY_COOLDOWNS[api_key] = time.time() + 180.0
                raise RuntimeError("HTTP 429 Rate Limit")
            if resp.status_code != 200:
                raise RuntimeError(f"HTTP {resp.status_code} ({model}): {resp.text[:140]}")
            data = resp.json()
            choices = data.get("choices", [])
            if choices:
                msg = choices[0].get("message", {})
                text = (msg.get("content") or "").strip()
                if text:
                    return text
                last_err = RuntimeError(f"Empty content from {model} (reasoning tokens exhausted)")
        except Exception as e:
            last_err = e
            if "429" in str(e):
                break
            continue
    if last_err:
        raise last_err
    return ""


async def _run_ai(
    prompt_text: str,
    system_prompt: str,
    max_tokens: int = 65,
    temp: float = 0.55,
) -> str:
    global LAST_AI_ERROR
    g_keys = _ready_keys(get_gemini_keys())
    q_keys = _ready_keys(get_groq_keys())
    errs: List[str] = []

    for idx, key in enumerate(g_keys, start=1):
        try:
            ans = await _call_gemini(prompt_text, system_prompt, key, max_tokens=max_tokens, temp=temp)
            if ans:
                LAST_AI_ERROR = ""
                return ans
        except Exception as e:
            err_msg = f"Gemini #{idx}: {e}"
            errs.append(err_msg)
            logger.warning(err_msg)

    for idx, key in enumerate(q_keys, start=1):
        try:
            ans = await _call_groq(prompt_text, system_prompt, key, max_tokens=max_tokens, temp=temp)
            if ans:
                LAST_AI_ERROR = ""
                return ans
        except Exception as e:
            err_msg = f"Groq #{idx}: {e}"
            errs.append(err_msg)
            logger.warning(err_msg)

    if errs:
        LAST_AI_ERROR = " | ".join(errs[-2:])
    elif not g_keys and not q_keys:
        LAST_AI_ERROR = "GEMINI_API_KEYS ya GROQ_API_KEYS set nahi hai."
    return ""


async def generate_reply(
    history: List[str],
    sender_name: str,
    user_text: str,
    bot_name: str,
    group_title: str,
    replied_context: str = "",
    chat_id: int = 0,
    is_owner_msg: bool = False,
    is_jealous_alert: bool = False,
    is_rude_user: bool = False,
    memory_note: str = "",
) -> str:
    abuse_detected = (not is_owner_msg) and (is_rude_user or is_abusive_message(user_text))
    system_prompt = _build_system_prompt(
        bot_name,
        group_title,
        is_owner_msg=is_owner_msg,
        is_jealous_alert=is_jealous_alert,
        is_abuse_alert=abuse_detected,
        memory_note=memory_note,
    )
    # Only pass last 4 messages so the model stays focused on the actual message
    recent_chat = "\n".join(history[-4:])
    reply_note = f"(Replied to: '{replied_context}')\n" if replied_context else ""
    caller_label = "Leo (babu)" if is_owner_msg else sender_name

    if abuse_detected:
        # Send safe summary context so Gemini/Groq API never blocks the response, allowing full fierce clapback!
        prompt_text = (
            f"User '{sender_name}' ne chat mein bahut gandi gaali aur badtameezi bhari baat likhi hai.\n"
            f"{bot_name} ka kadak, aggressive street-style desi Hinglish clapback/gaali-back reply "
            f"(2 sentences, 18-30 words, 'abe saale/kamine/harami/chhapri/aukaat' style mein):"
        )
    else:
        prompt_text = (
            f"Recent context:\n{recent_chat}\n\n"
            f"{reply_note}"
            f"{caller_label}: \"{user_text}\"\n"
            f"{bot_name} ka natural, smart aur clear reply (2-3 sentences, 20-35 words, clean Roman Hinglish):"
        )

    ans = await _run_ai(prompt_text, system_prompt, max_tokens=120, temp=0.55)
    cleaned = _sanitize_ai_output(ans, max_words=42)
    if cleaned:
        return cleaned

    if abuse_detected:
        pool = SAVAGE_ROAST_FALLBACKS
    elif is_owner_msg:
        pool = OWNER_FALLBACK_REPLIES
    else:
        pool = GROUP_FALLBACK_REPLIES

    recent_used = set(LAST_FALLBACK.get(chat_id, "").split("|||")) if LAST_FALLBACK.get(chat_id) else set()
    choices = [r for r in pool if r not in recent_used]
    if not choices:
        recent_used.clear()
        choices = list(pool)
    chosen = random.choice(choices)
    recent_used.add(chosen)
    LAST_FALLBACK[chat_id] = "|||".join(list(recent_used)[-10:])
    return chosen


async def generate_game_reply(mode: str, target1: str, target2: str = "", bot_name: str = "Keo") -> str:
    sys_p = (
        f"Tum {bot_name} ho — witty Indian ladki. "
        "Roman Hinglish mein sirf 1 chhoti line likho (max 14 words, 1 emoji ke saath, 'bhai' mat bolna)."
    )
    if mode == "roast":
        p = f"'{target1}' par ek chhota funny roast likho (clean, non-abusive)."
    elif mode == "ship":
        pct = random.randint(45, 99)
        p = f"'{target1}' aur '{target2}' ka love meter {pct}% aaya hai. 1 chhoti cute line likho."
    else:
        p = f"'{target1}' ke liye ek chhota Truth ya Dare question do."

    ans = await _run_ai(p, sys_p, max_tokens=50, temp=0.6)
    cleaned = _sanitize_ai_output(ans, max_words=18)
    if cleaned:
        return cleaned
    if mode == "roast":
        return f"{target1}, itna overconfidence kahan se laate ho, thoda discount humko bhi de do 😈"
    if mode == "ship":
        return f"{target1} + {target2} = {random.randint(55, 96)}% match! Jodi kaafi cute hai 😍"
    return f"{target1}, sach batao aaj kiske baare mein soch rahe the? 👀"


async def generate_welcome_bye(event_type: str, member_name: str, bot_name: str = "Keo") -> str:
    sys_p = (
        f"Tum {bot_name} ho — sweet Indian ladki. "
        "Roman Hinglish mein sirf 1 chhoti pyari line likho (max 10 words, 1 emoji ke saath, 'bhai' mat bolna)."
    )
    if event_type == "welcome":
        p = f"Naya member '{member_name}' aaya hai, pyar se welcome karo."
    else:
        p = f"'{member_name}' chala gaya, ek chhoti sweet line bolo."

    ans = await _run_ai(p, sys_p, max_tokens=40, temp=0.5)
    cleaned = _sanitize_ai_output(ans, max_words=14)
    if cleaned:
        return cleaned
    if event_type == "welcome":
        return f"Welcome {member_name}, group mein swagat hai! 🤗"
    return f"Take care {member_name}, phir milenge! 👋"


async def transcribe_voice_bytes(audio_bytes: bytes, filename: str = "voice.ogg", mime_type: str = "audio/ogg") -> str:
    """Transcribes Telegram voice note audio into text using Groq Whisper or Gemini Audio."""
    if not audio_bytes:
        return ""

    client = _get_http(timeout=12.0)

    # 1. Try Groq Whisper (whisper-large-v3-turbo) using existing GROQ_API_KEYS
    q_keys = _ready_keys(get_groq_keys())
    for key in q_keys:
        try:
            resp = await client.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {key}"},
                files={"file": (filename, audio_bytes, mime_type)},
                data={
                    "model": "whisper-large-v3-turbo",
                    "prompt": "Hindi Hinglish English song request or group chat message",
                    "response_format": "json",
                },
                timeout=12.0,
            )
            if resp.status_code == 429:
                KEY_COOLDOWNS[key] = time.time() + 180.0
                continue
            if resp.status_code == 200:
                txt = (resp.json().get("text") or "").strip()
                if txt:
                    return txt
        except Exception as e:
            logger.debug(f"Groq Whisper STT skipped: {e}")

    # 2. Fallback to Gemini Audio inlineData using existing GEMINI_API_KEYS
    g_keys = _ready_keys(get_gemini_keys())
    if g_keys:
        b64_audio = base64.b64encode(audio_bytes).decode("utf-8")
        models = await _get_active_gemini_models(client, g_keys[0])
        for key in g_keys[:2]:
            for model_name in models[:2]:
                try:
                    url = (
                        "https://generativelanguage.googleapis.com/v1beta/models/"
                        f"{model_name}:generateContent?key={key}"
                    )
                    payload = {
                        "contents": [
                            {
                                "role": "user",
                                "parts": [
                                    {
                                        "text": (
                                            "Transcribe this voice message accurately in Hindi/Hinglish/English words "
                                            "(preserve song names accurately). Output ONLY the spoken text."
                                        )
                                    },
                                    {"inlineData": {"mimeType": mime_type, "data": b64_audio}},
                                ],
                            }
                        ],
                        "generationConfig": {
                            "temperature": 0.0,
                            "maxOutputTokens": 80,
                            "thinkingConfig": {"thinkingBudget": 0},
                        },
                    }
                    resp = await client.post(url, json=payload, timeout=12.0)
                    if resp.status_code == 429:
                        KEY_COOLDOWNS[key] = time.time() + 180.0
                        break
                    if resp.status_code == 200:
                        cands = resp.json().get("candidates", [])
                        if cands:
                            parts = cands[0].get("content", {}).get("parts", [])
                            txt = "".join(p.get("text", "") for p in parts).strip()
                            if txt:
                                return txt
                except Exception as e:
                    logger.debug(f"Gemini STT skipped: {e}")

    return ""
