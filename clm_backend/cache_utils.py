"""Shared cache helpers: tenant-scoped keys and fail-soft access.

Why this module exists
----------------------
Every cache call site in this codebase currently repeats two things by hand:

1. A ``try/except`` around ``cache.get``/``cache.set``, because a cache outage
   must degrade to a slow response and never to a 500.
2. An f-string that splices ``tenant_id`` into the key.

(2) is the one that matters. While the cache is ``filebased`` on a per-container
tmpfs, a missing tenant segment leaks one tenant's data to another tenant only
within a single Cloud Run instance. The moment the backend becomes a shared
Redis, the same mistake leaks it across the entire fleet, for the whole TTL, to
every tenant. Tenant scoping stops being a convention and becomes a security
boundary, and a security boundary should be one reviewed function rather than N
hand-written f-strings.

So ``tenant_key()`` refuses to build a key without a tenant, instead of quietly
producing a global one.

Usage::

    from clm_backend.cache_utils import tenant_key, cache_get, cache_set

    key = tenant_key('contracts:statistics', request.user.tenant_id)
    payload = cache_get(key)
    if payload is None:
        payload = expensive()
        cache_set(key, payload, ttl=300)

Existing call sites in ``authentication/``, ``contracts/``, ``ai/`` already build
correctly tenant-scoped keys by hand and are not changed here; migrating them
belongs with whoever owns those modules.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable, Iterable, Optional

from django.core.cache import cache

logger = logging.getLogger(__name__)

__all__ = [
    'GlobalCacheKey',
    'MissingTenantError',
    'tenant_key',
    'global_key',
    'cache_get',
    'cache_set',
    'cache_delete',
    'cache_get_or_set',
]

# Memcached (and therefore Django's key validators) reject control characters and
# spaces. Redis and the file backend are laxer, but normalising here keeps a key
# portable across every backend this project can be configured with.
#
# ':' is the segment separator, so it is stripped from every *value* segment. If
# a tenant id or an object id could carry a ':', then ('a', 'b') and ('a:b',)
# would render to the same key and two different scopes would share a cache
# entry. Only the namespace — a developer-written literal like
# 'contracts:statistics' — is allowed to contain one.
_UNSAFE = re.compile(r'[^A-Za-z0-9_.@=+\-]')
_UNSAFE_NAMESPACE = re.compile(r'[^A-Za-z0-9_.:@=+\-]')

# Django's own hard limit for a memcached-compatible key.
_MAX_KEY_LEN = 250


class MissingTenantError(ValueError):
    """Raised when a tenant-scoped key is requested without a tenant id.

    Deliberately not caught inside this module. A cache key with no tenant
    segment is a cross-tenant data leak waiting for a shared backend; failing
    the request is the correct outcome, and the caller almost always already has
    a "no tenant context" error path (see ``authentication.dashboard_views``,
    which 400s on a missing ``tenant_id``).
    """


class GlobalCacheKey(str):
    """Marker for a key that is intentionally NOT tenant-scoped.

    Subclasses ``str`` so it is usable anywhere a key is, while making the
    intent greppable and reviewable. Only correct for values that are genuinely
    process-wide and carry no tenant data — for example an OAuth token obtained
    from a single app-level credential.
    """


def _clean(part: Any, *, is_namespace: bool = False) -> str:
    text = str(part).strip()
    if not text:
        return ''
    pattern = _UNSAFE_NAMESPACE if is_namespace else _UNSAFE
    return pattern.sub('_', text)


def _join(segments: Iterable[str]) -> str:
    key = ':'.join(s for s in segments if s)
    if len(key) > _MAX_KEY_LEN:
        # Truncate the tail, never the tenant segment at the front, and append a
        # short digest so two long keys cannot collide after truncation.
        import hashlib

        digest = hashlib.sha256(key.encode('utf-8')).hexdigest()[:16]
        key = f'{key[: _MAX_KEY_LEN - 17]}:{digest}'
    return key


def tenant_key(namespace: str, tenant_id: Any, *parts: Any, user_id: Any = None) -> str:
    """Build a cache key that cannot be read by another tenant.

    The tenant id is placed immediately after the namespace so that it survives
    any later truncation and so a key prefix scan is always tenant-bounded.

    :param namespace: logical name, e.g. ``'contracts:statistics'``.
    :param tenant_id: required; ``None``/empty raises :class:`MissingTenantError`.
    :param parts: further discriminators (object ids, filter values, page, ...).
    :param user_id: include when the cached payload is filtered by the acting
        user (``created_by``, "my approvals", personal dashboards). Two users in
        the same tenant must not share a key for a per-user result set.
    """
    ns = _clean(namespace, is_namespace=True)
    if not ns:
        raise ValueError('cache namespace is required')

    tenant = _clean(tenant_id)
    if not tenant or tenant.lower() in ('none', 'null'):
        raise MissingTenantError(
            f'refusing to build an unscoped cache key for namespace {namespace!r}: '
            'tenant_id is required. Use global_key() only if the value genuinely '
            'contains no tenant data.'
        )

    segments = [ns, f't={tenant}']
    if user_id is not None:
        user = _clean(user_id)
        if user:
            segments.append(f'u={user}')
    segments.extend(_clean(p) for p in parts)
    return _join(segments)


def global_key(namespace: str, *parts: Any) -> GlobalCacheKey:
    """Build a deliberately fleet-wide key for data that belongs to no tenant.

    Use sparingly and only where the underlying credential or resource is itself
    app-level. Anything derived from tenant-owned rows belongs in
    :func:`tenant_key`.
    """
    ns = _clean(namespace, is_namespace=True)
    if not ns:
        raise ValueError('cache namespace is required')
    return GlobalCacheKey(_join(['global', ns, *(_clean(p) for p in parts)]))


def cache_get(key: str, default: Any = None) -> Any:
    """Read from the cache, treating any backend failure as a miss.

    A cache is an optimisation. If the backend is unreachable, misconfigured, or
    slow enough to time out, the correct behaviour is to recompute — never to
    propagate the error to the client.
    """
    try:
        value = cache.get(key)
    except Exception:
        logger.warning('cache get failed for key=%s; treating as miss', key, exc_info=True)
        return default
    return default if value is None else value


def cache_set(key: str, value: Any, ttl: Optional[int] = None) -> bool:
    """Write to the cache. Returns False if the write did not happen."""
    try:
        if ttl is None:
            cache.set(key, value)
        else:
            cache.set(key, value, ttl)
    except Exception:
        logger.warning('cache set failed for key=%s', key, exc_info=True)
        return False
    return True


def cache_delete(key: str) -> bool:
    """Invalidate one key. Returns False if the delete did not happen."""
    try:
        cache.delete(key)
    except Exception:
        logger.warning('cache delete failed for key=%s', key, exc_info=True)
        return False
    return True


def cache_get_or_set(key: str, producer: Callable[[], Any], ttl: Optional[int] = None) -> Any:
    """Return the cached value, otherwise call ``producer`` and store its result.

    Not ``cache.get_or_set``: that one swallows nothing and raises if the backend
    is down, and it stores ``None`` results. Here a ``None`` from ``producer`` is
    not cached, so a transient empty computation does not get pinned for a TTL.

    No stampede lock. With ``containerConcurrency=1`` an instance serves one
    request at a time, so concurrent duplicate computation is bounded by the
    instance count rather than by request volume, and a lock would cost another
    network round trip to get it.
    """
    value = cache_get(key)
    if value is not None:
        return value

    value = producer()
    if value is not None:
        cache_set(key, value, ttl)
    return value
