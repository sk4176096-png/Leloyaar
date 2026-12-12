import os
from dotenv import load_dotenv

load_dotenv()

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
OWNER_ID = int(os.getenv("OWNER_ID", "0"))
MONGO_URI = os.getenv("MONGO_URI", "").strip()

GEMINI_API_KEYS = os.getenv("GEMINI_API_KEYS", "").strip()
GROQ_API_KEYS = os.getenv("GROQ_API_KEYS", "").strip()

AUTO_CHAT_DEFAULT = os.getenv("AUTO_CHAT", "true").lower() == "true"
CHAT_COOLDOWN = float(os.getenv("CHAT_COOLDOWN", "1.5"))
CHAT_REPLY_CHANCE = float(os.getenv("CHAT_REPLY_CHANCE", "0.85"))
BROADCAST_DELAY = float(os.getenv("BROADCAST_DELAY", "2.0"))

AI_PERSONA = os.getenv(
    "AI_PERSONA",
    "Tum ek normal friendly Indian dost ho jo Telegram group mein casual Hinglish mein real insaan ki tarah baat karta hai.",
).strip()

MONGO_URL = MONGO_URI
STRING_SESSION = os.getenv("STRING_SESSION", "").strip()
# Flexible Music API & Cookie settings for Railway hosting
MUSIC_API_KEY = (
    os.getenv("MUSIC_API_KEY", "").strip()
    or os.getenv("API_KEY", "").strip()
    or os.getenv("VISHAL_API_KEY", "").strip()
    or os.getenv("ARTIST_API_KEY", "").strip()
)
API_KEY = MUSIC_API_KEY

MUSIC_API_URL = (
    os.getenv("MUSIC_API_URL", "").strip()
    or os.getenv("PRIMARY_API_URL", "").strip()
    or os.getenv("API_URL", "").strip()
)
PRIMARY_API_URL = MUSIC_API_URL
API_URL = MUSIC_API_URL
FALLBACK_API_URL = os.getenv("FALLBACK_API_URL", "").strip()

COOKIE_URL = os.getenv("COOKIE_URL", "").strip()
COOKIE_PATH = os.getenv("COOKIE_PATH", "cookies.txt").strip()
