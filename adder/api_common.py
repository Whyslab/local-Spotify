"""Вход по ключу и мелочи, нужные всем маршрутам."""

import secrets

from fastapi import (
    HTTPException,
    Security,
)
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from . import (
    config,
)

security = HTTPBearer(auto_error=False)


def verify_token(credentials: HTTPAuthorizationCredentials = Security(security)) -> bool:
    """Verify API token (Problem #19).

    config.py refuses to start the app at all if API_TOKEN is unset, so
    there is no "no token configured" case to allow through here.
    secrets.compare_digest avoids leaking the token via a timing side
    channel on the comparison.
    """
    if not _token_matches(credentials):
        raise HTTPException(status_code=401, detail="Invalid or missing API token")
    return True


def _token_matches(credentials: HTTPAuthorizationCredentials | None) -> bool:
    # Байты, а не строки: compare_digest на строке с не-ASCII символом бросает
    # TypeError, и кривой заголовок давал 500 вместо 401.
    return credentials is not None and secrets.compare_digest(
        credentials.credentials.encode(), config.API_TOKEN.encode()
    )


def _one_line(text: str) -> str:
    """Text from the page, fit for the journal: everything unprintable escaped,
    so a "\n" in it cannot add a line that looks like the service's own, and
    bidi or zero-width characters cannot make a line read other than it is.
    The journal formatter escapes only line breaks: tags keep their NBSP."""
    return "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in text)
