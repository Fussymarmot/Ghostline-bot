import aiosqlite


class Storage:
    def __init__(self, path):
        self.path = str(path)

    async def initialize(self) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """CREATE TABLE IF NOT EXISTS business_connections (
                    connection_id TEXT PRIMARY KEY,
                    owner_id INTEGER NOT NULL,
                    enabled INTEGER NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            await db.execute(
                """CREATE TABLE IF NOT EXISTS allowed_chats (
                    chat_id INTEGER PRIMARY KEY,
                    title TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
            )
            await db.commit()

    async def save_connection(self, connection_id: str, owner_id: int, enabled: bool) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """INSERT INTO business_connections(connection_id, owner_id, enabled)
                   VALUES (?, ?, ?)
                   ON CONFLICT(connection_id) DO UPDATE SET
                     owner_id=excluded.owner_id,
                     enabled=excluded.enabled,
                     updated_at=CURRENT_TIMESTAMP""",
                (connection_id, owner_id, int(enabled)),
            )
            await db.commit()

    async def is_enabled(self, connection_id: str, owner_id: int) -> bool:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT 1 FROM business_connections WHERE connection_id=? AND owner_id=? AND enabled=1",
                (connection_id, owner_id),
            ) as cursor:
                return await cursor.fetchone() is not None

    async def is_known(self, connection_id: str) -> bool:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT 1 FROM business_connections WHERE connection_id=?", (connection_id,)
            ) as cursor:
                return await cursor.fetchone() is not None

    async def set_chat(self, chat_id: int, title: str, enabled: bool) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """INSERT INTO allowed_chats(chat_id, title, enabled)
                   VALUES (?, ?, ?)
                   ON CONFLICT(chat_id) DO UPDATE SET title=excluded.title,
                     enabled=excluded.enabled, updated_at=CURRENT_TIMESTAMP""",
                (chat_id, title, int(enabled)),
            )
            await db.commit()

    async def is_chat_allowed(self, chat_id: int) -> bool:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT 1 FROM allowed_chats WHERE chat_id=? AND enabled=1", (chat_id,)
            ) as cursor:
                return await cursor.fetchone() is not None

    async def list_chats(self) -> list[tuple[int, str]]:
        async with aiosqlite.connect(self.path) as db:
            async with db.execute(
                "SELECT chat_id, title FROM allowed_chats WHERE enabled=1 ORDER BY title"
            ) as cursor:
                return await cursor.fetchall()

