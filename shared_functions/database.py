from pymongo import AsyncMongoClient

from shared_functions.state import DbState, transition

DB_ALERT_CHANNEL_ID = 722466252815073350

_mongo_client: AsyncMongoClient | None = None
_db = None


async def connect_db(uri: str, db_name: str = "kac_chan") -> tuple[str, str | None]:
    """Connect to MongoDB and verify with a ping. Returns (status, error_reason)."""
    global _mongo_client, _db

    if not uri or uri == "your_mongodb_connection_string_here":
        transition("db", DbState.UNCONFIGURED, "MONGO_URI missing")
        print("[DB] MONGO_URI not set in env file — MongoDB connection is missing.")
        return "missing", "MONGO_URI is not set in the env file."

    transition("db", DbState.CONNECTING, db_name)
    try:
        _mongo_client = AsyncMongoClient(uri, serverSelectionTimeoutMS=5000)
        await _mongo_client.admin.command("ping")
        _db = _mongo_client[db_name]
        transition("db", DbState.CONNECTED, db_name)
        print(f"[DB] Connected to MongoDB ({db_name})")
        return "connected", None
    except Exception as e:
        transition("db", DbState.DOWN, str(e)[:80])
        print(f"[DB] MongoDB connection is down: {e}")
        if _mongo_client is not None:
            await _mongo_client.close()
        _mongo_client = None
        _db = None
        return "down", str(e)


async def check_db_on_startup(
    client,
    uri: str,
    db_name: str = "kac_chan",
    alert_channel_id: int = DB_ALERT_CHANNEL_ID,
) -> bool:
    """First startup job: verify MongoDB is reachable and alert Discord if missing or down."""
    status, reason = await connect_db(uri, db_name)
    if status == "connected":
        return True

    from bot_functions.ui import v2_error, v2_warning

    if status == "missing":
        alert_view = v2_warning(
            "MongoDB connection is **missing** (`MONGO_URI` is not set).",
            title="Database Alert",
        )
    else:
        import re as _re
        safe_reason = _re.sub(r"(mongodb(?:\+srv)?://)[^@\s]+@", r"\1***@", str(reason or "Unknown error"))
        alert_view = v2_error(
            f"MongoDB connection is **down**.\n```{safe_reason[:400]}```",
            title="Database Alert",
        )

    try:
        channel = client.get_channel(alert_channel_id) or await client.fetch_channel(alert_channel_id)
        await channel.send(view=alert_view)
    except Exception as e:
        print(f"[DB] Could not send DB alert to channel {alert_channel_id}: {e}")

    return False


def get_db():
    """Return the active MongoDB database handle (or None if not connected)."""
    return _db


async def close_db():
    """Close the MongoDB client cleanly."""
    global _mongo_client, _db
    if _mongo_client is not None:
        await _mongo_client.close()
        _mongo_client = None
        _db = None
