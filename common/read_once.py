"""Look each thing up once while a page is being read.

A list works out the same answers row after row: which project this asset is
on, how far that project has got, when this technician was seen working. Each
was a trip to the database, so a list of ten jobs made over five hundred.

While a GET is being answered, ``@read_once`` keeps the answers it has already
worked out, and ``loaded`` hands back related rows the list fetched together.
Neither does anything during a POST, PATCH or DELETE: what is written must
always be read back fresh.
"""
from __future__ import annotations

import contextvars
import functools

_answers = contextvars.ContextVar("read_once", default=None)


class ReadOnceMiddleware:
    """Opens the memory for a read, and drops it with the response."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.method not in ("GET", "HEAD"):
            return self.get_response(request)
        token = _answers.set({})
        try:
            return self.get_response(request)
        finally:
            _answers.reset(token)


def reading() -> bool:
    """Is this a GET being answered? (Nothing is remembered otherwise.)"""
    return _answers.get() is not None


def read_once(key):
    """Work a function's answer out once per read, for each ``key(*args)``.

    The same object is handed to every caller: do not change it. A key of
    None is never kept.
    """
    def wrap(fn):
        @functools.wraps(fn)
        def inner(*args, **kwargs):
            answers = _answers.get()
            found = key(*args, **kwargs) if answers is not None else None
            if found is None:
                return fn(*args, **kwargs)
            slot = (fn.__module__, fn.__qualname__, found)
            if slot not in answers:
                answers[slot] = fn(*args, **kwargs)
            return answers[slot]
        return inner
    return wrap


def loaded(obj, name):
    """The related rows already fetched with ``obj`` for this read, or None.

    In the order the prefetch gave them, which is the model's own unless the
    prefetch said otherwise.
    """
    if _answers.get() is None:
        return None
    rows = getattr(obj, "_prefetched_objects_cache", {}).get(name)
    return None if rows is None else list(rows)
