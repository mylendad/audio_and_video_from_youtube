from datetime import datetime
from typing import Optional, Dict, Any
from .pg_client import AsyncPostgresClient

import logging

GET_USER = """
    SELECT user_id, username, chat_id, last_updated_date FROM users WHERE user_id = $1;
"""

INSERT_USER = """
    INSERT INTO users (user_id, username, chat_id, last_updated_date)
    VALUES ($1, $2, $3, $4)
    ON CONFLICT (user_id) DO NOTHING;
"""

UPDATE_DATE = """
    UPDATE users SET last_updated_date = $1 WHERE user_id = $2;
"""

GET_USERS = """
    SELECT user_id, username, chat_id, last_updated_date FROM users
    ORDER BY last_updated_date DESC
    LIMIT $1 OFFSET $2;
"""

COUNT_USERS = """
    SELECT COUNT(*) AS count FROM users;
"""

COUNT_ACTIVE_USERS = """
    SELECT COUNT(*) AS count FROM users WHERE last_updated_date >= $1;
"""

SEARCH_USERS = """
    SELECT user_id, username, chat_id, last_updated_date FROM users
    WHERE CAST(user_id AS TEXT) LIKE $1 OR username ILIKE $1
    ORDER BY last_updated_date DESC
    LIMIT $2;
"""

GET_ALL_USERS = """
    SELECT user_id, username, chat_id, last_updated_date FROM users;
"""

GET_STATE_VALUE = """
    SELECT value FROM bot_state WHERE key = $1;
"""

SET_STATE_VALUE = """
    INSERT INTO bot_state (key, value) VALUES ($1, $2)
    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
"""

logger = logging.getLogger(__name__)


def _row_to_user(row: Any) -> Dict[str, Any]:
    return {
        "user_id": row["user_id"],
        "username": row["username"],
        "chat_id": row["chat_id"],
        "last_updated_date": datetime.fromtimestamp(row["last_updated_date"]),
    }

class AsyncUserActioner:
    def __init__(self, db: AsyncPostgresClient):
        self.db = db

    async def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        result = await self.db.fetch(GET_USER, (user_id,))
        if not result:
            logger.info(f"Пользователь {user_id} не найден")
            return None
        row = result[0]
        return _row_to_user(row)

    async def list_users(self, limit: int = 10, offset: int = 0) -> list[Dict[str, Any]]:
        rows = await self.db.fetch(GET_USERS, (limit, offset))
        return [_row_to_user(row) for row in rows]

    async def count_users(self) -> int:
        result = await self.db.fetch(COUNT_USERS, ())
        return int(result[0]["count"]) if result else 0

    async def count_active_users(self, since: datetime) -> int:
        result = await self.db.fetch(COUNT_ACTIVE_USERS, (int(since.timestamp()),))
        return int(result[0]["count"]) if result else 0

    async def search_users(self, query: str, limit: int = 10) -> list[Dict[str, Any]]:
        rows = await self.db.fetch(SEARCH_USERS, (f"%{query}%", limit))
        return [_row_to_user(row) for row in rows]

    async def create_user(self, user_id: int, username: str, chat_id: int, last_updated_date: datetime) -> None:
        logger.info(f"Создание пользователя: id={user_id}")
        await self.db.execute(INSERT_USER, (
            user_id, 
            username, 
            chat_id, 
            int(last_updated_date.timestamp())
    ))

    async def update_date(self, user_id: int, update_date: datetime) -> None:
        logger.info(f"Обновление времени пользователя {user_id} -> {update_date.isoformat()}")
        await self.db.execute(UPDATE_DATE, (int(update_date.timestamp()), user_id))

    async def all_users(self) -> list[Dict[str, Any]]:
        rows = await self.db.fetch(GET_ALL_USERS, ())
        return [_row_to_user(row) for row in rows]

    async def get_state_value(self, key: str) -> Optional[int]:
        result = await self.db.fetch(GET_STATE_VALUE, (key,))
        if not result:
            return None
        return int(result[0]["value"])

    async def set_state_value(self, key: str, value: int) -> None:
        await self.db.execute(SET_STATE_VALUE, (key, value))

