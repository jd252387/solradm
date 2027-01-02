import aiohttp
from aiohttp import BasicAuth

from solradm.config import settings

_session: aiohttp.ClientSession | None = None


def get_session() -> aiohttp.ClientSession:
    global _session
    if _session is None or _session.closed:
        auth = settings.get("auth")
        _session = aiohttp.ClientSession(auth=BasicAuth(auth.user, auth.password) if auth else None)
    return _session


def get_initialized_session() -> aiohttp.ClientSession:
    return _session


def get_initialized_sesssion() -> aiohttp.ClientSession:
    """Backward compatible misspelled alias."""
    return get_initialized_session()
