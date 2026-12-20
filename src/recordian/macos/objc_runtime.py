"""Minimal libobjc bindings through ``ctypes.CFUNCTYPE``.

``CFUNCTYPE`` gives every signature its own callable, so no thread ever restyles the shared
``CDLL.objc_msgSend`` attribute that another thread may be calling (that race crashes natively).
Nothing here mutates attributes on a shared library object.
"""

from __future__ import annotations

import ctypes
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

# ctypes._CData exists only in the type stubs, so these aliases are for checkers and never evaluated.
if TYPE_CHECKING:
    from ctypes import _CData  # type: ignore[attr-defined]

    _CType = type[_CData]
    _Signature = tuple[_CType, ...]
else:
    _CType = _Signature = Any

_BOUND: dict[tuple[object, ...], Callable[..., int | None]] = {}
OBJECT: _CType = ctypes.c_void_p
INTEGER: _CType = ctypes.c_uint64  # NSUInteger / NSInteger come back in the full x0 register


def _pointer(found: int | None) -> int | None:
    return int(found) if found is not None else None


def _bind(name: str, restype: _CType, argtypes: _Signature) -> Callable[..., int | None]:
    """``objc_msgSend`` (or friend) with exactly this ABI; each signature is bound once."""
    key = (name, restype, tuple(argtypes))
    bound = _BOUND.get(key)
    if bound is None:
        library = ctypes.CDLL("/usr/lib/libobjc.dylib")
        address = ctypes.cast(getattr(library, name), ctypes.c_void_p).value
        bound = _BOUND[key] = ctypes.CFUNCTYPE(restype, *argtypes)(address)
    return bound


def get_class(name: bytes) -> int | None:
    """Look up an Objective-C class, or ``None`` when it is not registered."""
    return _pointer(_bind("objc_getClass", OBJECT, (ctypes.c_char_p,))(name))


def selector(name: bytes) -> int | None:
    return _pointer(_bind("sel_registerName", OBJECT, (ctypes.c_char_p,))(name))


def send(receiver: int, name: bytes, *arguments: tuple[_CType, object]) -> int | None:
    """``objc_msgSend`` returning an object (or NULL). Arguments are ``(ctypes type, value)`` pairs."""
    found = _bind("objc_msgSend", OBJECT, (OBJECT, OBJECT, *(kind for kind, _ in arguments)))(
        receiver, selector(name), *(value for _, value in arguments)
    )
    return _pointer(found)


def send_integer(receiver: int, name: bytes, *arguments: tuple[_CType, object]) -> int:
    """``objc_msgSend`` returning an integer (``NSUInteger`` and friends)."""
    found = _bind("objc_msgSend", INTEGER, (OBJECT, OBJECT, *(kind for kind, _ in arguments)))(
        receiver, selector(name), *(value for _, value in arguments)
    )
    return int(found)
