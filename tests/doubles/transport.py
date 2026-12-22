"""Transport failures ``httpx2`` can raise, as definitions each test builds from."""

from __future__ import annotations

from dataclasses import dataclass

import httpx2


@dataclass(frozen=True)
class TransportCause:
    """One ``httpx2`` transport failure, built fresh by each test that raises it.

    Raising an exception stores its traceback on the instance, so a shared instance
    would carry state from whichever test raised it last.
    """

    error: type[httpx2.RequestError]
    message: str

    def build(self) -> httpx2.RequestError:
        return self.error(self.message)


def cause_id(cause: TransportCause) -> str:
    return cause.error.__name__


# Transport failures a fresh attempt can cure, and ones that repeat on every attempt.
TRANSIENT_CAUSES = [
    TransportCause(httpx2.ConnectError, "Connection refused"),
    TransportCause(httpx2.ReadTimeout, "Timed out reading response"),
    TransportCause(
        httpx2.RemoteProtocolError, "Server disconnected without sending a response."
    ),
]
DETERMINISTIC_CAUSES = [
    TransportCause(httpx2.ProxyError, "407 Proxy Authentication Required"),
    TransportCause(
        httpx2.UnsupportedProtocol, "Request URL has an unsupported protocol"
    ),
    TransportCause(httpx2.LocalProtocolError, "Illegal header value"),
    TransportCause(httpx2.DecodingError, "Error -3 while decompressing data"),
    TransportCause(httpx2.TooManyRedirects, "Exceeded maximum allowed redirects."),
]


def request_error_classes(
    cls: type[httpx2.RequestError] = httpx2.RequestError,
) -> list[type[httpx2.RequestError]]:
    """*cls* and every ``httpx2`` subclass of it: each one the SDK maps."""
    found = [cls]
    for subclass in cls.__subclasses__():
        if subclass.__module__.startswith("httpx2"):
            found += request_error_classes(subclass)
    return found
