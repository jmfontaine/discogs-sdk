"""Result types for the OAuth 1.0a flow.

They live outside the generated variants so the sync and async helpers return
the very same classes, and so ``discogs_sdk.oauth`` can annotate both.

Every field carries a credential (``authorize_url`` embeds the request token),
so each is left out of ``repr()`` and ``str()``: printing or logging a token
object, or a traceback that shows one, exposes nothing. The fields stay
readable as attributes and still take part in equality.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class RequestToken:
    authorize_url: str = field(repr=False)
    oauth_token_secret: str = field(repr=False)
    oauth_token: str = field(repr=False)


@dataclass
class AccessToken:
    oauth_token: str = field(repr=False)
    oauth_token_secret: str = field(repr=False)
