# This file is auto-generated from the async version.
# Do not edit directly — edit the corresponding file in _async/ instead.

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Generic, TypeVar

from pydantic import BaseModel

if TYPE_CHECKING:
    from discogs_sdk._sync._client import Discogs
_M = TypeVar("_M", bound=BaseModel)


class LazyResource(Generic[_M]):
    """Proxy that defers the HTTP call until explicitly awaited (async)
    or until a data attribute is accessed (sync, via generated code).

    Sub-resource accessors are declared by concrete subclasses as properties, so
    they are typed and never trigger an HTTP call in either variant.

    Names beginning with ``_`` never trigger an HTTP call either: no data field
    starts with one, so the sync proxy raises ``AttributeError`` for them, resolved
    or not, instead of fetching the model to answer a tool's probe.

    Proxies are read-only views. Assigning a name that does not begin with ``_``
    raises ``AttributeError``, before or after resolution, because the value would
    never reach Discogs and would shadow the model's own for every later read.

    The dynamic ``__getattr__`` fallback is hidden from type checkers: the data
    fields a consumer may read are declared on the generated field mixins, so a
    misspelled field is a static error instead of an ``Any``.
    """

    # Declared so subclasses can read them without falling through __getattr__,
    # which is deliberately invisible to type checkers.
    _client: Discogs
    _path: str
    _model_cls: type[_M]
    _params: dict[str, Any] | None
    _cacheable: bool

    def __init__(
        self,
        client: Discogs,
        path: str,
        model_cls: type[_M],
        *,
        params: dict[str, Any] | None = None,
        cacheable: bool = True,
    ) -> None:
        """*cacheable* ``False`` sends the request past the response cache, for a
        resource whose data changes while a cached copy would still be fresh."""
        self._client = client
        self._path = path
        self._model_cls = model_cls
        self._params = params
        self._cacheable = cacheable
        # Written through object.__setattr__ and read through
        # object.__getattribute__: a plain read would recurse through __getattr__.
        object.__setattr__(self, "_resolved", None)

    def _resolve(self) -> _M:
        # Read through object.__getattribute__: a plain attribute read on a subclass
        # that has not finished __init__ would fall through to __getattr__ and fetch.
        resolved = object.__getattribute__(self, "_resolved")
        if resolved is not None:
            return resolved
        return self._fetch()

    def _fetch(self) -> _M:
        client = object.__getattribute__(self, "_client")
        path = object.__getattribute__(self, "_path")
        model_cls = object.__getattribute__(self, "_model_cls")
        params = object.__getattribute__(self, "_params")
        cacheable = object.__getattribute__(self, "_cacheable")
        # Validated inside _send, so a body that fails is never cached and a
        # cached one that fails is never served.
        resolved = client._send(
            "GET",
            client._build_url(path),
            params=params,
            cacheable=cacheable,
            parse=model_cls.model_validate,
            shared_fetch=True,
        )
        object.__setattr__(self, "_resolved", resolved)
        return resolved

    if not TYPE_CHECKING:  # pragma: no branch - always true at runtime

        def __getattr__(self, name: str) -> Any:
            # No data field starts with "_" (Pydantic makes such names private),
            # so a miss on one is a tool's probe (_repr_html_, __deepcopy__,
            # __html__) and must not spend a request.
            if name.startswith("_"):
                raise AttributeError(name)
            # Resolve the model via HTTP and delegate.
            model = self._resolve()
            return getattr(model, name)

        # Hidden from type checkers like __getattr__: a declared __setattr__ would
        # make them accept assignment to any name, misspellings included.

        def __setattr__(self, name: str, value: Any) -> None:
            # An instance attribute would shadow the model for good, since
            # __getattr__ only runs on a miss. SDK state is all "_"-prefixed, and
            # cached_property writes to __dict__ directly, so neither comes here
            # with a public name.
            if not name.startswith("_"):
                raise AttributeError(f"Cannot set '{name}': lazy proxies are read-only")
            object.__setattr__(self, name, value)

        def __getitem__(self, key: str) -> Any:
            resolved = self._resolve()
            getter = getattr(resolved, "__getitem__", None)
            if getter is None:
                raise TypeError(
                    f"'{type(resolved).__name__}' object is not subscriptable"
                )
            return getter(key)

    def __repr__(self) -> str:
        path = object.__getattribute__(self, "_path")
        model_cls = object.__getattribute__(self, "_model_cls")
        resolved = object.__getattribute__(self, "_resolved")
        if resolved is not None:
            return repr(resolved)
        return f"<LazyResource {model_cls.__name__} path={path!r}>"
