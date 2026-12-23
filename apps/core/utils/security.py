"""Shared security utilities for client IP resolution, atomic rate limiting, and export sanitization."""

from django.conf import settings
from django.core.cache import cache

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def get_client_ip(request) -> str:
    """
    Returns the client IP address for rate limiting and audit logging.
    Only trusts X-Forwarded-For when USE_X_FORWARDED_FOR is enabled, and selects
    the entry at TRUSTED_PROXY_COUNT hops from the right so spoofed leftmost
    headers cannot bypass controls.
    """
    if not request:
        return "unknown"

    remote_addr = request.META.get("REMOTE_ADDR") or "unknown"
    if not getattr(settings, "USE_X_FORWARDED_FOR", False):
        return remote_addr

    forwarded_for = request.META.get("HTTP_X_FORWARDED_FOR", "")
    if not forwarded_for:
        return remote_addr

    parts = [part.strip() for part in forwarded_for.split(",") if part.strip()]
    if not parts:
        return remote_addr

    trusted_hops = max(1, int(getattr(settings, "TRUSTED_PROXY_COUNT", 1)))
    if len(parts) >= trusted_hops:
        return parts[-trusted_hops]
    return parts[0]


def increment_rate_limit(key: str, timeout: int) -> int:
    """
    Atomically increments a rate-limit counter in Django cache and returns the new count.
    Uses cache.add() + cache.incr() to avoid lost-update races on Redis/Memcached.
    """
    if cache.add(key, 1, timeout=timeout):
        return 1
    try:
        return cache.incr(key)
    except ValueError:
        # Key expired between add() and incr()
        if cache.add(key, 1, timeout=timeout):
            return 1
        return cache.get(key, 1)


def is_rate_limited(key: str, limit: int, timeout: int) -> bool:
    """Increments the counter and returns True if the request exceeds `limit` within `timeout` seconds."""
    count = increment_rate_limit(key, timeout)
    return count > limit


def sanitize_csv_cell(value):
    """
    Neutralizes spreadsheet formula injection in CSV exports by prefixing
    dangerous leading characters (=, +, -, @, tab, CR) with a single quote.
    Numeric types are returned unchanged.
    """
    if value is None or isinstance(value, (int, float)):
        return value
    text = str(value)
    if text and text[0] in _CSV_FORMULA_PREFIXES:
        return f"'{text}"
    return value
