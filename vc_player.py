import asyncio
import logging
import os
import re
import sys
import types
from typing import Any, Dict, List, Optional, Tuple

from pyrogram import Client
from pyrogram.errors import FloodWait, InviteHashExpired, UserAlreadyParticipant
import pyrogram.errors as _pyro_errors
from pyrogram.errors import RPCError as _PyroRPCError

# Compatibility shim: py-tgcalls 2.x imports legacy Groupcall* error classes removed in newer Pyrogram
for _legacy_err in (
    "GroupcallForbidden",
    "GroupcallNotModified",
    "GroupcallAlreadyStarted",
    "GroupcallInvalid",
    "GroupcallJoinMissing",
):
    if not hasattr(_pyro_errors, _legacy_err):
        setattr(_pyro_errors, _legacy_err, type(_legacy_err, (_PyroRPCError,), {}))

import pyrogram.raw.functions.phone as _pyro_raw_phone
import pyrogram.raw.types as _pyro_raw_types
from pyrogram.raw.core import TLObject as _PyroTLObject


def _make_compat_tl_class(cls_name: str, base_cls: Any = _PyroTLObject):
    slots_tuple = tuple(getattr(base_cls, "__slots__", ()))
    need_dict = "__dict__" not in slots_tuple

    def _tl_init(self, *args, **kwargs):
        for idx, val in enumerate(args):
            setattr(self, f"_arg{idx}", val)
        for k, v in kwargs.items():
            setattr(self, k, v)
        if not hasattr(self, "block"):
            try:
                setattr(self, "block", None)
            except AttributeError:
                pass

    ns: Dict[str, Any] = {
        "__init__": _tl_init,
        "write": lambda self, *a, **kw: b"",
    }
    if need_dict:
        ns["__slots__"] = ("__dict__", "block")

    return type(f"_Compat_{cls_name}", (base_cls,), ns)


class _CompatRawModule(types.ModuleType):
    """Dynamically synthesizes or wraps Telegram raw TL classes imported by py-tgcalls."""

    def __init__(self, real_mod: types.ModuleType):
        super().__init__(real_mod.__name__)
        self.__dict__.update(real_mod.__dict__)
        self._real_mod = real_mod

    def __getattr__(self, name: str):
        if hasattr(self._real_mod, name):
            val = getattr(self._real_mod, name)
            if isinstance(val, type):
                wrapped = _make_compat_tl_class(name, val)
                setattr(self._real_mod, name, wrapped)
                setattr(self, name, wrapped)
                return wrapped
            return val
        if name.startswith("__") and name.endswith("__"):
            raise AttributeError(name)
        synth_cls = _make_compat_tl_class(name)
        setattr(self._real_mod, name, synth_cls)
        setattr(self, name, synth_cls)
        return synth_cls


if not isinstance(sys.modules.get("pyrogram.raw.functions.phone"), _CompatRawModule):
    _pyro_raw_phone = _CompatRawModule(_pyro_raw_phone)
    sys.modules["pyrogram.raw.functions.phone"] = _pyro_raw_phone
if not isinstance(sys.modules.get("pyrogram.raw.types"), _CompatRawModule):
    _pyro_raw_types = _CompatRawModule(_pyro_raw_types)
    sys.modules["pyrogram.raw.types"] = _pyro_raw_types


def _apply_raw_phone_compat():
    import pyrogram.raw.functions as _raw_funcs_pkg

    phone_mod = sys.modules.get("pyrogram.raw.functions.phone")
    if phone_mod is None:
        return

    real_mod = getattr(phone_mod, "_real_mod", phone_mod)
    for _cls_name in (
        "JoinGroupCall",
        "LeaveGroupCall",
        "CreateGroupCall",
        "EditGroupCallTitle",
        "GetGroupCallChainBlocks",
        "InviteConferenceCallParticipant",
        "CreateConferenceCall",
    ):
        _cls = getattr(real_mod, _cls_name, None) or getattr(phone_mod, _cls_name, None)
        if isinstance(_cls, type):
            wrapped = _make_compat_tl_class(_cls_name, _cls)
            setattr(real_mod, _cls_name, wrapped)
            setattr(phone_mod, _cls_name, wrapped)

    setattr(_raw_funcs_pkg, "phone", phone_mod)


_apply_raw_phone_compat()

from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config

logger = logging.getLogger("LeoAIChatBot.VC")

try:
    import yt_dlp
except ImportError:
    yt_dlp = None

_PYTGCALLS_VER = 0
PyTgCalls = None
MediaStream = None
AudioQuality = None
AudioPiped = None
StreamAudioEnded = None


def _ensure_pytgcalls_loaded() -> bool:
    global _PYTGCALLS_VER, PyTgCalls, MediaStream, AudioQuality, AudioPiped, StreamAudioEnded
    if _PYTGCALLS_VER != 0 and PyTgCalls is not None:
        return True
    try:
        from pytgcalls import PyTgCalls as _PyTgCalls
        from pytgcalls.types import MediaStream as _MediaStream, AudioQuality as _AudioQuality
        PyTgCalls = _PyTgCalls
        MediaStream = _MediaStream
        AudioQuality = _AudioQuality
        _PYTGCALLS_VER = 2
        try:
            from pytgcalls.types import Update as _TgUpdate
            StreamAudioEnded = _TgUpdate
        except Exception:
            StreamAudioEnded = None
        return True
    except ImportError:
        try:
            from pytgcalls import PyTgCalls as _PyTgCalls
            from pytgcalls.types.input_stream import AudioPiped as _AudioPiped
            from pytgcalls.types.stream import StreamAudioEnded as _StreamAudioEnded
            PyTgCalls = _PyTgCalls
            AudioPiped = _AudioPiped
            StreamAudioEnded = _StreamAudioEnded
            _PYTGCALLS_VER = 1
            return True
        except ImportError:
            _PYTGCALLS_VER = 0
            return False


assistant: Optional[Client] = None
call_py: Optional[Any] = None
_bot_client: Optional[Client] = None
ASSISTANT_READY: bool = False
ASSISTANT_INFO: str = "Not Configured"

VC_QUEUES: Dict[int, List[Dict[str, str]]] = {}
VC_ACTIVE: Dict[int, bool] = {}


def _resolve_raw_cookie_url(url: str) -> str:
    url = (url or "").strip()
    low = url.lower()
    parts = [p for p in (url.split("?")[0].rstrip("/").split("/")) if p]
    paste_id = parts[-1] if parts else ""
    if "pastebin.com/" in low and "/raw/" not in low and paste_id:
        return f"https://pastebin.com/raw/{paste_id}"
    if "batbin.me/" in low and "/raw/" not in low and paste_id:
        return f"https://batbin.me/raw/{paste_id}"
    return url


def _fetch_cookies_from_url_sync(cookie_path: str) -> bool:
    cookie_url = (
        os.getenv("COOKIE_URL", "").strip()
        or str(getattr(config, "COOKIE_URL", "") or "").strip()
    )
    if not cookie_url:
        return False
    try:
        import requests
    except ImportError:
        return False

    raw_url = _resolve_raw_cookie_url(cookie_url)
    try:
        resp = requests.get(
            raw_url,
            timeout=15,
            headers={"User-Agent": "Mozilla/5.0 (compatible; LeoCookieFetcher/1.0)"},
        )
        resp.raise_for_status()
        content = (resp.text or "").strip()
        if "# Netscape" not in content and len(content) < 80:
            logger.warning("COOKIE_URL returned empty/invalid cookie content.")
            return False
        with open(cookie_path, "w", encoding="utf-8", newline="\n") as f:
            f.write(content + "\n")
        logger.info("Fetched cookies.txt from COOKIE_URL.")
        return True
    except Exception as e:
        logger.warning(f"Failed fetching COOKIE_URL ({raw_url}): {e}")
        return False


def _prepare_cookies_file() -> Optional[str]:
    cookie_path = str(getattr(config, "COOKIE_PATH", "") or "cookies.txt").strip() or "cookies.txt"
    env_cookies = os.getenv("YT_COOKIES", "").strip()
    if env_cookies:
        if "\\n" in env_cookies and "\n" not in env_cookies:
            env_cookies = env_cookies.replace("\\n", "\n")
        if env_cookies.startswith('"') and env_cookies.endswith('"'):
            env_cookies = env_cookies[1:-1]
        try:
            with open(cookie_path, "w", encoding="utf-8", newline="\n") as f:
                f.write(env_cookies.strip() + "\n")
            logger.info("Wrote cookies.txt from YT_COOKIES environment variable.")
        except Exception as e:
            logger.warning(f"Could not write cookies.txt from YT_COOKIES: {e}")

    if not (os.path.exists(cookie_path) and os.path.getsize(cookie_path) > 20):
        _fetch_cookies_from_url_sync(cookie_path)

    return cookie_path if os.path.exists(cookie_path) and os.path.getsize(cookie_path) > 20 else None


def vc_controls_keyboard(webpage_url: Optional[str] = None) -> InlineKeyboardMarkup:
    rows = [
        [
            InlineKeyboardButton("⏸ Pause", callback_data="vc_pause"),
            InlineKeyboardButton("▶️ Resume", callback_data="vc_resume"),
        ],
        [
            InlineKeyboardButton("⏭ Skip", callback_data="vc_skip"),
            InlineKeyboardButton("⏹ Stop", callback_data="vc_stop"),
        ],
    ]
    if webpage_url and webpage_url.startswith(("http://", "https://")):
        rows.append([InlineKeyboardButton("🎧 Watch / Source", url=webpage_url)])
    return InlineKeyboardMarkup(rows)


async def start_assistant(bot_app: Client) -> bool:
    global assistant, call_py, _bot_client, ASSISTANT_READY, ASSISTANT_INFO
    _bot_client = bot_app

    raw_session = (
        os.getenv("STRING_SESSION", "")
        or os.getenv("ASSISTANT_SESSION", "")
        or getattr(config, "STRING_SESSION", "")
    )
    session_str = re.sub(r"\s+", "", raw_session).strip('"').strip("'")
    if not session_str:
        ASSISTANT_READY = False
        ASSISTANT_INFO = "STRING_SESSION not set"
        logger.info("VC Assistant skipped: STRING_SESSION not set in Railway Variables.")
        return False

    if not _ensure_pytgcalls_loaded() or PyTgCalls is None:
        ASSISTANT_READY = False
        ASSISTANT_INFO = "py-tgcalls not installed"
        logger.warning("VC Assistant skipped: py-tgcalls library is not installed.")
        return False

    if yt_dlp is None:
        ASSISTANT_READY = False
        ASSISTANT_INFO = "yt-dlp not installed"
        logger.warning("VC Assistant skipped: yt-dlp library is not installed.")
        return False

    _prepare_cookies_file()

    try:
        assistant = Client(
            name="KeoVCAssistant",
            api_id=config.API_ID,
            api_hash=config.API_HASH,
            session_string=session_str,
            in_memory=True,
        )
        _apply_raw_phone_compat()
        call_py = PyTgCalls(assistant)

        if _PYTGCALLS_VER == 2:
            @call_py.on_update()
            async def _on_stream_update(_, update):
                cls_name = type(update).__name__
                if "StreamAudioEnded" in cls_name or "StreamEnded" in cls_name:
                    cid = getattr(update, "chat_id", None)
                    if cid:
                        await _play_next_in_queue(cid)
        elif _PYTGCALLS_VER == 1 and StreamAudioEnded is not None:
            @call_py.on_stream_end()
            async def _on_stream_end_v1(_, update):
                cid = getattr(update, "chat_id", None)
                if cid:
                    await _play_next_in_queue(cid)

        await assistant.start()
        await call_py.start()
        _apply_raw_phone_compat()
        me = await assistant.get_me()
        ASSISTANT_READY = True
        ASSISTANT_INFO = f"Active ({me.first_name} | ID: {me.id})"
        logger.info(f"VC Assistant started successfully: {ASSISTANT_INFO}")
        return True
    except Exception as e:
        ASSISTANT_READY = False
        ASSISTANT_INFO = f"Error: {e}"
        logger.error(f"Failed to start VC Assistant: {e}")
        return False


def detect_vc_command(text: str, allow_without_vc: bool = False) -> Optional[Tuple[str, str]]:
    if not text:
        return None
    raw = text.strip()
    if len(raw) > 160:
        return None
    low = raw.lower()
    has_vc_word = bool(re.search(r"\b(vc|voice\s*chat|voicechat|call)\b", low))
    has_music_noun = bool(re.search(r"\b(song|songs|gaana|gana|music|track|dj)\b", low))
    if not has_vc_word and not allow_without_vc:
        bot_addressed = bool(re.search(r"^\s*(hey\s+|oye\s+|arre\s+)?keo\b", low))
        if not (bot_addressed and has_music_noun):
            return None

    if re.search(r"\b(stop|band|ruk|end|leave|nikal)\b", low) and (has_vc_word or has_music_noun):
        return ("stop", "")
    if re.search(r"\b(skip|next|agla|badlo|change)\b", low) and (has_vc_word or has_music_noun):
        return ("skip", "")
    if re.search(r"\b(pause|roko|rukja)\b", low) and (has_vc_word or has_music_noun):
        return ("pause", "")
    if re.search(r"\b(resume|unpause|wapas\s*chalao|continue)\b", low) and (has_vc_word or has_music_noun):
        return ("resume", "")

    has_play_word = bool(re.search(r"\b(play|bajao|baja|chalao|chala|sunao|suna|lagao|laga)\b", low))
    if not has_play_word:
        return None
    if not has_vc_word and not (has_music_noun or re.search(r"\b(play|bajao|chalao|lagao)\b", low)):
        return None

    cleaned = re.sub(r"@[A-Za-z0-9_]+", " ", raw)
    cleaned = re.sub(r"^\s*(hey\s+|oye\s+|arre\s+|ji\s+)?keo\b[,:\s-]*", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\b(on\s+the\s+vc|in\s+the\s+vc|on\s+vc|in\s+vc|vc\s+par|vc\s+per|vc\s+pe|vc\s+mein|vc\s+me|voice\s*chat\s*(par|per|pe|mein|me)?|vc)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\b(please|pls|plz|zara|ek|koi|achha|accha|badhiya|mast|new|naya|sa|si|yeh|ye|wo|woh|wala|wali|"
        r"song|songs|gaana|gana|music|audio|track|dj|"
        r"play|kar\s*do|kardo|kar\s*de|karde|karna|karo|kariye|bajao|baja\s*do|bajado|baja\s*de|"
        r"chalao|chala\s*do|chalado|sunao|suna\s*do|lagao|laga\s*do)\b",
        " ",
        cleaned,
        flags=re.IGNORECASE,
    )
    song_query = re.sub(r"\s{2,}", " ", cleaned).strip(" ,.!?-")
    return ("play", song_query) if len(song_query) >= 2 else None


def _pick_best_media_url(info: Dict[str, Any]) -> str:
    direct = info.get("url")
    if isinstance(direct, str) and direct.startswith(("http://", "https://")):
        return direct
    for key in ("requested_formats", "formats"):
        items = info.get(key)
        if isinstance(items, list):
            for fmt in reversed(items):
                u = fmt.get("url")
                if isinstance(u, str) and u.startswith(("http://", "https://")) and fmt.get("acodec") != "none":
                    return u
            for fmt in reversed(items):
                u = fmt.get("url")
                if isinstance(u, str) and u.startswith(("http://", "https://")):
                    return u
    return ""


def _resolve_search_target(query: str, cookie_file: Optional[str]) -> Tuple[str, str, int]:
    q = query.strip()
    if re.match(r"^https?://", q, flags=re.IGNORECASE):
        return q, q, 0
    search_opts: Dict[str, Any] = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
    }
    if cookie_file:
        search_opts["cookiefile"] = cookie_file

    for sq in (f"ytsearch1:{q}", f"ytsearch1:{q} song audio"):
        try:
            with yt_dlp.YoutubeDL(search_opts) as ydl:
                res = ydl.extract_info(sq, download=False)
                if isinstance(res, dict) and res.get("entries"):
                    entry = res["entries"][0]
                    vid_id = entry.get("id") or ""
                    w_url = entry.get("url") or entry.get("webpage_url") or ""
                    if vid_id and (not w_url or not w_url.startswith("http")):
                        w_url = f"https://www.youtube.com/watch?v={vid_id}"
                    if w_url:
                        return w_url, entry.get("title") or q, int(entry.get("duration") or 0)
        except Exception:
            continue
    return f"ytsearch1:{q}", q, 0


def _get_music_api_config() -> Tuple[str, str, str]:
    api_key = (
        os.getenv("MUSIC_API_KEY", "").strip()
        or os.getenv("API_KEY", "").strip()
        or os.getenv("VISHAL_API_KEY", "").strip()
        or os.getenv("ARTIST_API_KEY", "").strip()
        or str(getattr(config, "MUSIC_API_KEY", "") or "").strip()
        or str(getattr(config, "API_KEY", "") or "").strip()
    )
    primary_url = (
        os.getenv("MUSIC_API_URL", "").strip()
        or os.getenv("PRIMARY_API_URL", "").strip()
        or os.getenv("API_URL", "").strip()
        or str(getattr(config, "MUSIC_API_URL", "") or "").strip()
        or str(getattr(config, "PRIMARY_API_URL", "") or "").strip()
    ).rstrip("/")
    fallback_url = (
        os.getenv("FALLBACK_API_URL", "").strip()
        or str(getattr(config, "FALLBACK_API_URL", "") or "").strip()
    ).rstrip("/")
    return api_key, primary_url, fallback_url


def get_music_api_status() -> str:
    api_key, primary_url, fallback_url = _get_music_api_config()
    if not api_key and not primary_url:
        return "Not Set (yt-dlp + cookies)"
    masked = f"{api_key[:4]}***{api_key[-3:]}" if len(api_key) > 7 else ("Set" if api_key else "No Key")
    endpoint = primary_url or "Default Endpoint"
    fb = " + Fallback" if fallback_url else ""
    return f"Configured ({masked} @ {endpoint}{fb})"


def _parse_api_stream_payload(data: Any, fallback_query: str) -> Optional[Dict[str, str]]:
    if isinstance(data, list) and data:
        data = data[0]
    if not isinstance(data, dict):
        return None

    for container_key in ("data", "result", "stream", "track", "info"):
        nested = data.get(container_key)
        if isinstance(nested, dict):
            # Merge top-level fields if nested lacks title/duration
            merged = {**data, **nested}
            data = merged
            break

    stream_url = ""
    for k in ("stream_url", "download_url", "audio_url", "url", "link", "direct_url"):
        val = data.get(k)
        if isinstance(val, str) and val.startswith(("http://", "https://")):
            stream_url = val.strip()
            break

    if not stream_url:
        return None

    title = (
        data.get("title")
        or data.get("name")
        or data.get("song_name")
        or fallback_query
    )
    dur_raw = data.get("duration") or data.get("length") or 0
    if isinstance(dur_raw, str) and ":" in dur_raw:
        dur_str = dur_raw
    else:
        try:
            dur_sec = int(float(dur_raw or 0))
        except Exception:
            dur_sec = 0
        if dur_sec > 0:
            mins, secs = divmod(dur_sec, 60)
            dur_str = f"{mins}:{secs:02d}"
        else:
            dur_str = "Live"

    webpage_url = data.get("webpage_url") or data.get("yt_url") or data.get("watch_url") or stream_url
    return {
        "title": str(title),
        "url": stream_url,
        "webpage_url": str(webpage_url),
        "duration": dur_str,
    }


def _extract_music_api_stream_sync(query: str) -> Optional[Dict[str, str]]:
    api_key, primary_url, fallback_url = _get_music_api_config()
    if not api_key and not primary_url:
        return None
    try:
        import requests
    except ImportError:
        return None

    bases = [u for u in (primary_url, fallback_url) if u]
    if not bases:
        return None

    q_clean = query.strip()
    is_url = bool(re.match(r"^https?://", q_clean, flags=re.IGNORECASE))

    for base in bases:
        candidate_requests: List[Tuple[str, Dict[str, Any]]] = []
        if is_url:
            candidate_requests.extend([
                (f"{base}/download", {"url": q_clean, "type": "audio", "api_key": api_key, "key": api_key}),
                (f"{base}/stream", {"url": q_clean, "type": "audio", "api_key": api_key, "key": api_key}),
                (f"{base}/song", {"url": q_clean, "api_key": api_key, "key": api_key}),
            ])
        else:
            candidate_requests.extend([
                (f"{base}/search", {"q": q_clean, "query": q_clean, "api_key": api_key, "key": api_key}),
                (f"{base}/play", {"query": q_clean, "q": q_clean, "api_key": api_key, "key": api_key}),
                (f"{base}/song", {"query": q_clean, "q": q_clean, "api_key": api_key, "key": api_key}),
                (f"{base}/download", {"query": q_clean, "type": "audio", "api_key": api_key, "key": api_key}),
            ])

        headers = {"User-Agent": "Mozilla/5.0 (compatible; LeoMusicClient/1.0)"}
        if api_key:
            headers["x-api-key"] = api_key
            headers["Authorization"] = f"Bearer {api_key}"

        for endpoint, params in candidate_requests:
            clean_params = {k: v for k, v in params.items() if v}
            try:
                resp = requests.get(endpoint, params=clean_params, headers=headers, timeout=15)
                if resp.status_code != 200:
                    continue
                ctype = (resp.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype or resp.text.lstrip().startswith(("{", "[")):
                    parsed = _parse_api_stream_payload(resp.json(), q_clean)
                    if parsed:
                        logger.info(f"Resolved stream via Music API ({endpoint}): {parsed['title']}")
                        return parsed
            except Exception as e:
                logger.debug(f"Music API candidate failed ({endpoint}): {e}")
                continue

    return None


def _extract_media_stream_sync(query: str) -> Dict[str, str]:
    api_track = _extract_music_api_stream_sync(query)
    if api_track is not None:
        return api_track
    return _extract_yt_stream_sync(query)

def _extract_yt_stream_sync(query: str) -> Dict[str, str]:
    if yt_dlp is None:
        raise RuntimeError("yt-dlp installed nahi hai.")
    cookie_file = _prepare_cookies_file()
    target_url, fallback_title, fallback_dur = _resolve_search_target(query, cookie_file)

    base_opts: Dict[str, Any] = {
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "source_address": "0.0.0.0",
        "ignore_no_formats_error": True,
    }
    cookie_modes: List[Optional[str]] = ([cookie_file] if cookie_file else []) + [None]
    client_sets = [["web_safari"], ["tv_embedded"], ["mweb"], ["android_vr"], ["ios"], ["android", "web"]]

    attempts: List[Dict[str, Any]] = []
    for ck in cookie_modes:
        ck_opt = {"cookiefile": ck} if ck else {}
        for clients in client_sets:
            attempts.append({
                **base_opts,
                **ck_opt,
                "format": "bestaudio/best/best/worst",
                "extractor_args": {"youtube": {"player_client": clients}},
            })

    last_err: Optional[Exception] = None
    for opts in attempts:
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(target_url, download=False)
                if isinstance(info, dict) and info.get("entries"):
                    info = info["entries"][0]
                if not isinstance(info, dict):
                    continue
                stream_url = _pick_best_media_url(info)
                if not stream_url:
                    last_err = RuntimeError("Playable stream URL nahi mila.")
                    continue
                dur_sec = int(info.get("duration") or fallback_dur or 0)
                mins, secs = divmod(dur_sec, 60)
                return {
                    "title": info.get("title") or fallback_title or query,
                    "url": stream_url,
                    "webpage_url": info.get("webpage_url") or target_url,
                    "duration": f"{mins}:{secs:02d}" if dur_sec else "Live",
                }
        except Exception as e:
            last_err = e
            continue

    raise RuntimeError(str(last_err) if last_err else "Audio stream URL nahi mil paya.")


async def _can_assistant_resolve(chat_id: int) -> bool:
    if assistant is None:
        return False
    try:
        if hasattr(assistant, "resolve_peer"):
            await assistant.resolve_peer(chat_id)
        else:
            await assistant.get_chat(chat_id)
        return True
    except Exception:
        return False


async def _warm_peer_cache(chat_id: int) -> None:
    """Populates Pyrogram in-memory peer cache (access_hash) for assistant & bot clients."""
    if _bot_client is not None:
        try:
            await _bot_client.get_chat(chat_id)
        except Exception:
            pass

    if assistant is None:
        return

    if await _can_assistant_resolve(chat_id):
        return

    # 1. Scan assistant dialogs (active & archived) so supergroup access_hash enters storage
    for folder_id in (0, 1):
        try:
            async for dialog in assistant.get_dialogs(folder_id=folder_id):
                if dialog.chat and dialog.chat.id == chat_id:
                    break
        except TypeError:
            try:
                async for dialog in assistant.get_dialogs():
                    if dialog.chat and dialog.chat.id == chat_id:
                        break
            except Exception:
                pass
            break
        except Exception:
            pass
        if await _can_assistant_resolve(chat_id):
            return

    # 2. For -100... supergroups, try channels.GetChannels and get_chat_history
    s_id = str(chat_id)
    if s_id.startswith("-100") and len(s_id) > 4:
        try:
            channel_id = int(s_id[4:])
            from pyrogram.raw.functions.channels import GetChannels as _RawGetChannels
            from pyrogram.raw.types import InputChannel as _RawInputChannel

            await assistant.invoke(
                _RawGetChannels(id=[_RawInputChannel(channel_id=channel_id, access_hash=0)])
            )
        except Exception:
            pass
        if await _can_assistant_resolve(chat_id):
            return

        try:
            async for _ in assistant.get_chat_history(chat_id, limit=1):
                break
        except Exception:
            pass
        if await _can_assistant_resolve(chat_id):
            return

    # 3. Export invite link via bot and inspect/join via assistant to cache peer
    if _bot_client is not None:
        try:
            invite_link = await _bot_client.export_chat_invite_link(chat_id)
            try:
                await assistant.get_chat(invite_link)
            except Exception:
                pass
            if not await _can_assistant_resolve(chat_id):
                try:
                    await assistant.join_chat(invite_link)
                except UserAlreadyParticipant:
                    pass
                except FloodWait as fw:
                    logger.warning(f"FloodWait during peer warm join: {fw.value}s")
                except Exception:
                    pass
        except Exception:
            pass

    try:
        await assistant.get_chat(chat_id)
    except Exception:
        pass


async def _ensure_assistant_in_group(chat_id: int) -> Tuple[bool, str]:
    if not assistant or not _bot_client:
        return False, "Assistant ID initialize nahi hui hai."

    await _warm_peer_cache(chat_id)

    already_member = False
    try:
        me = await assistant.get_me()
        member = await _bot_client.get_chat_member(chat_id, me.id)
        status_str = str(getattr(member, "status", "")).upper()
        if "BANNED" in status_str or "KICKED" in status_str or "LEFT" in status_str:
            already_member = False
        else:
            already_member = True
    except Exception:
        already_member = False

    if not already_member:
        try:
            invite_link = await _bot_client.export_chat_invite_link(chat_id)
            await assistant.join_chat(invite_link)
            await asyncio.sleep(1.2)
            already_member = True
        except UserAlreadyParticipant:
            already_member = True
        except FloodWait as fw:
            return False, f"Assistant par Telegram FloodWait hai ({fw.value}s baad try karein)."
        except InviteHashExpired:
            return False, "Group invite link expired hai, Assistant ko manually group mein add karein."
        except Exception as e:
            return False, (
                f"Assistant ID group mein join nahi ho paayi ({e}). "
                "Kripya Keo Bot ko 'Invite Users via Link' admin permission dein ya Assistant ko manually add karein."
            )

    await _warm_peer_cache(chat_id)

    if not await _can_assistant_resolve(chat_id):
        try:
            me = await assistant.get_me()
            asst_tag = f"@{me.username}" if getattr(me, "username", None) else f"{me.first_name} (`{me.id}`)"
        except Exception:
            asst_tag = "Assistant ID"
        return False, (
            f"Assistant ID ({asst_tag}) is group (`{chat_id}`) ko resolve nahi kar pa rahi hai. "
            "Check karein ki Assistant ID block/ban na ho, aur Assistant ID se group mein 1 message bhej kar dobara `/play` karein."
        )

    return True, ""


async def _start_stream(chat_id: int, track: Dict[str, str]) -> None:
    if not call_py:
        raise RuntimeError("PyTgCalls active nahi hai.")
    _apply_raw_phone_compat()
    await _warm_peer_cache(chat_id)
    stream_url = track["url"]
    try:
        if _PYTGCALLS_VER == 2:
            stream = MediaStream(stream_url, audio_parameters=AudioQuality.HIGH)
            await call_py.play(chat_id, stream)
        else:
            stream = AudioPiped(stream_url)
            try:
                await call_py.join_group_call(chat_id, stream)
            except Exception:
                await call_py.change_stream(chat_id, stream)
    except Exception as e:
        if "Peer id invalid" in str(e):
            await _warm_peer_cache(chat_id)
            if _PYTGCALLS_VER == 2:
                stream = MediaStream(stream_url, audio_parameters=AudioQuality.HIGH)
                await call_py.play(chat_id, stream)
            else:
                stream = AudioPiped(stream_url)
                await call_py.join_group_call(chat_id, stream)
        else:
            raise
    VC_ACTIVE[chat_id] = True


async def _play_next_in_queue(chat_id: int) -> Optional[Dict[str, str]]:
    q = VC_QUEUES.get(chat_id, [])
    if q:
        q.pop(0)
    if not q:
        VC_ACTIVE[chat_id] = False
        if call_py:
            try:
                if _PYTGCALLS_VER == 2:
                    await call_py.leave_call(chat_id)
                else:
                    await call_py.leave_group_call(chat_id)
            except Exception:
                pass
        return None

    next_track = q[0]
    try:
        await _start_stream(chat_id, next_track)
        if _bot_client:
            await _bot_client.send_message(
                chat_id,
                f"⏭ **Next Song Playing on VC:**\n"
                f"🎵 **{next_track['title']}** (`{next_track['duration']}`)\n"
                f"👤 Requested by: {next_track['requester']}",
                reply_markup=vc_controls_keyboard(next_track.get('webpage_url')),
            )
        return next_track
    except Exception as e:
        logger.warning(f"Failed playing next track in {chat_id}: {e}")
        return await _play_next_in_queue(chat_id)


async def handle_vc_play(message: Message, query: str, requester_name: str) -> None:
    chat_id = message.chat.id
    if not ASSISTANT_READY or not call_py:
        await message.reply_text(
            "⚠️ **VC Assistant ID abhi connected nahi hai!**\n"
            "Railway Variables mein `STRING_SESSION` add karein taaki Assistant ID VC join karke gaana play kar sake."
        )
        return

    status_msg = await message.reply_text(f"🔎 **Searching & connecting Assistant to VC:** `{query}`...")

    ok, err_msg = await _ensure_assistant_in_group(chat_id)
    if not ok:
        await status_msg.edit_text(f"❌ {err_msg}")
        return

    try:
        loop = asyncio.get_running_loop()
        track = await loop.run_in_executor(None, _extract_media_stream_sync, query)
        track["requester"] = requester_name
    except Exception as e:
        await status_msg.edit_text(f"❌ **Song nahi mila ya YouTube block aaya:** `{e}`")
        return

    q = VC_QUEUES.setdefault(chat_id, [])
    if VC_ACTIVE.get(chat_id) and q:
        q.append(track)
        await status_msg.edit_text(
            f"➕ **Queue mein add kar diya (#{len(q)}):**\n"
            f"🎵 **{track['title']}** (`{track['duration']}`)\n"
            f"👤 Requested by: {requester_name}",
            reply_markup=vc_controls_keyboard(track.get('webpage_url')),
        )
        return

    q.clear()
    q.append(track)
    try:
        await _start_stream(chat_id, track)
        await status_msg.edit_text(
            f"🎶 **Assistant VC par Play kar rahi hai!**\n\n"
            f"🎵 **Song:** {track['title']}\n"
            f"⏱ **Duration:** `{track['duration']}`\n"
            f"👤 **Requested by:** {requester_name}",
            reply_markup=vc_controls_keyboard(track.get('webpage_url')),
        )
    except Exception as e:
        q.clear()
        VC_ACTIVE[chat_id] = False
        err_str = str(e)
        if "NoActiveGroupCall" in err_str or "GROUPCALL_NOT_FOUND" in err_str:
            await status_msg.edit_text(
                "❌ **Group mein abhi Voice Chat (VC) ON nahi hai!**\n"
                "Pehle group ka Voice Chat start karein, phir gaana play bolein."
            )
        elif "Peer id invalid" in err_str:
            await status_msg.edit_text(
                f"❌ **Assistant ID is group (`{chat_id}`) ka peer resolve nahi kar pa rahi hai.**\n"
                "Assistant ID ko group mein add karke ek baar group mein message/VC check karein, ya check karein ki Assistant ID group se banned/restricted na ho."
            )
        else:
            await status_msg.edit_text(f"❌ **VC par play karne mein error aaya:** `{err_str[:180]}`")


async def handle_vc_control(chat_id: int, action: str, reply_target: Optional[Message] = None) -> str:
    if not ASSISTANT_READY or not call_py:
        msg = "⚠️ VC Assistant active nahi hai (`STRING_SESSION` set nahi hai)."
        if reply_target:
            await reply_target.reply_text(msg)
        return msg

    try:
        if action == "pause":
            await call_py.pause_stream(chat_id)
            msg = "⏸ **VC Music Pause kar diya gaya hai.**"
        elif action == "resume":
            await call_py.resume_stream(chat_id)
            msg = "▶️ **VC Music Resume kar diya gaya hai.**"
        elif action == "skip":
            nxt = await _play_next_in_queue(chat_id)
            msg = f"⏭ **Skipped! Ab baj raha hai:** {nxt['title']}" if nxt else "⏹ **Queue khatam ho gayi, Assistant VC se nikal gayi.**"
        else:
            VC_QUEUES.pop(chat_id, None)
            VC_ACTIVE[chat_id] = False
            if _PYTGCALLS_VER == 2:
                await call_py.leave_call(chat_id)
            else:
                await call_py.leave_group_call(chat_id)
            msg = "⏹ **Music band kar diya aur Assistant VC se leave ho gayi.**"
    except Exception as e:
        msg = f"⚠️ VC action fail hua: `{e}`"

    if reply_target:
        await reply_target.reply_text(msg)
    return msg


async def handle_vc_callback(query: CallbackQuery) -> bool:
    data = query.data or ""
    if not query.message:
        await query.answer("Invalid chat.", show_alert=True)
        return True

    chat_id = query.message.chat.id
    action = ""

    if data.startswith("vc_"):
        action = data.replace("vc_", "", 1)
    elif data.startswith("ADMIN "):
        payload = data.replace("ADMIN ", "", 1)
        parts = payload.split("|", 1)
        act_raw = parts[0].strip().lower()
        if len(parts) == 2:
            try:
                chat_id = int(parts[1].strip())
            except ValueError:
                pass
        action = act_raw
    else:
        return False

    res = await handle_vc_control(chat_id, action)
    await query.answer(res.replace("*", "").replace("`", "")[:180], show_alert=False)
    if action == "stop":
        try:
            await query.message.edit_text(res)
        except Exception:
            pass
    return True
