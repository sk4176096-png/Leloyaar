import json
import os
import random
from typing import Any, Dict, List, Optional
import config

try:
    from motor.motor_asyncio import AsyncIOMotorClient
except ImportError:
    AsyncIOMotorClient = None


class Database:
    """Stores groups, chat history, sticker bank, permanent user memories, and settings."""

    def __init__(self, json_path: str = "data.json"):
        self.json_path = json_path
        self.use_mongo = bool(config.MONGO_URI and AsyncIOMotorClient)
        if self.use_mongo:
            self.client = AsyncIOMotorClient(config.MONGO_URI)
            self.db = self.client["LeoAIChatBot"]
            self.groups_col = self.db["groups"]
            self.history_col = self.db["chat_history"]
            self.settings_col = self.db["settings"]
            self.stickers_col = self.db["stickers"]
            self.memories_col = self.db["user_memories"]
        else:
            self._ensure_json()

    def _ensure_json(self):
        if not os.path.exists(self.json_path):
            with open(self.json_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "groups": [],
                        "chat_history": {},
                        "stickers": [],
                        "user_memories": {},
                        "settings": {"auto_chat": config.AUTO_CHAT_DEFAULT},
                    },
                    f,
                    indent=2,
                )

    def _read_json(self) -> Dict[str, Any]:
        self._ensure_json()
        with open(self.json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        data.setdefault("groups", [])
        data.setdefault("chat_history", {})
        data.setdefault("stickers", [])
        data.setdefault("user_memories", {})
        data.setdefault("settings", {"auto_chat": config.AUTO_CHAT_DEFAULT})
        return data

    def _write_json(self, data: Dict[str, Any]):
        with open(self.json_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)

    async def get_auto_chat(self) -> bool:
        if self.use_mongo:
            doc = await self.settings_col.find_one({"key": "auto_chat"})
            if doc is not None:
                return bool(doc.get("value", config.AUTO_CHAT_DEFAULT))
            return config.AUTO_CHAT_DEFAULT
        return bool(self._read_json()["settings"].get("auto_chat", config.AUTO_CHAT_DEFAULT))

    async def set_auto_chat(self, enabled: bool) -> None:
        if self.use_mongo:
            await self.settings_col.update_one(
                {"key": "auto_chat"}, {"$set": {"value": enabled}}, upsert=True
            )
        else:
            data = self._read_json()
            data["settings"]["auto_chat"] = enabled
            self._write_json(data)

    async def register_group(self, chat_id: int, title: str) -> None:
        doc = {"chat_id": chat_id, "title": title}
        if self.use_mongo:
            await self.groups_col.update_one(
                {"chat_id": chat_id}, {"$set": doc}, upsert=True
            )
        else:
            data = self._read_json()
            data["groups"] = [g for g in data["groups"] if g["chat_id"] != chat_id]
            data["groups"].append(doc)
            self._write_json(data)

    async def get_groups(self) -> List[Dict[str, Any]]:
        if self.use_mongo:
            return await self.groups_col.find({}, {"_id": 0}).to_list(length=2000)
        return self._read_json().get("groups", [])

    async def append_chat_message(self, chat_id: int, line: str, max_len: int = 20) -> List[str]:
        if self.use_mongo:
            await self.history_col.update_one(
                {"chat_id": chat_id},
                {"$push": {"messages": {"$each": [line], "$slice": -max_len}}},
                upsert=True,
            )
            doc = await self.history_col.find_one({"chat_id": chat_id}, {"_id": 0, "messages": 1})
            return doc.get("messages", []) if doc else [line]

        data = self._read_json()
        key = str(chat_id)
        msgs = data["chat_history"].get(key, [])
        msgs.append(line)
        data["chat_history"][key] = msgs[-max_len:]
        self._write_json(data)
        return data["chat_history"][key]

    async def save_sticker(self, file_unique_id: str, file_id: str, mood: str, desc: str = "") -> None:
        doc = {
            "file_unique_id": file_unique_id,
            "file_id": file_id,
            "mood": mood.lower().strip() or "funny",
            "desc": desc[:100],
        }
        if self.use_mongo:
            await self.stickers_col.update_one(
                {"file_unique_id": file_unique_id}, {"$set": doc}, upsert=True
            )
        else:
            data = self._read_json()
            data["stickers"] = [s for s in data["stickers"] if s.get("file_unique_id") != file_unique_id]
            data["stickers"].append(doc)
            self._write_json(data)

    async def get_matching_sticker(self, mood: str, exclude_unique_id: str = "") -> Optional[str]:
        mood = mood.lower().strip() or "funny"
        if self.use_mongo:
            matches = await self.stickers_col.find(
                {"mood": mood, "file_unique_id": {"$ne": exclude_unique_id}},
                {"_id": 0, "file_id": 1},
            ).to_list(length=100)
            if matches:
                return random.choice(matches)["file_id"]
            any_stickers = await self.stickers_col.find(
                {"file_unique_id": {"$ne": exclude_unique_id}},
                {"_id": 0, "file_id": 1},
            ).to_list(length=100)
            if any_stickers:
                return random.choice(any_stickers)["file_id"]
            return None

        stickers = [
            s for s in self._read_json().get("stickers", [])
            if s.get("file_unique_id") != exclude_unique_id
        ]
        mood_matches = [s for s in stickers if s.get("mood") == mood]
        if mood_matches:
            return random.choice(mood_matches)["file_id"]
        if stickers:
            return random.choice(stickers)["file_id"]
        return None

    async def count_stickers(self) -> int:
        if self.use_mongo:
            return await self.stickers_col.count_documents({})
        return len(self._read_json().get("stickers", []))

    async def add_user_memory(self, user_id: int, name: str, fact: str) -> None:
        fact = fact.strip()[:120]
        if not fact:
            return
        if self.use_mongo:
            await self.memories_col.update_one(
                {"user_id": user_id},
                {
                    "$set": {"name": name},
                    "$push": {"facts": {"$each": [fact], "$slice": -4}},
                },
                upsert=True,
            )
            return

        data = self._read_json()
        key = str(user_id)
        entry = data["user_memories"].get(key, {"name": name, "facts": []})
        entry["name"] = name
        if fact not in entry["facts"]:
            entry["facts"].append(fact)
            entry["facts"] = entry["facts"][-4:]
        data["user_memories"][key] = entry
        self._write_json(data)

    async def get_user_memory_text(self, user_id: int) -> str:
        if self.use_mongo:
            doc = await self.memories_col.find_one({"user_id": user_id}, {"_id": 0})
            if doc and doc.get("facts"):
                return f"{doc.get('name', 'User')}: " + "; ".join(doc["facts"])
            return ""

        entry = self._read_json().get("user_memories", {}).get(str(user_id))
        if entry and entry.get("facts"):
            return f"{entry.get('name', 'User')}: " + "; ".join(entry["facts"])
        return ""


db = Database()
