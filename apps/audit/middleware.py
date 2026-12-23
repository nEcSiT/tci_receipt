import threading

_thread_locals = threading.local()


def get_current_request():
    return getattr(_thread_locals, "request", None)


def get_current_user():
    request = get_current_request()
    if request and hasattr(request, "user") and request.user.is_authenticated:
        return request.user
    return None


from apps.core.utils.security import get_client_ip as _get_client_ip


def get_client_ip(request):
    if not request:
        return None
    ip = _get_client_ip(request)
    return None if ip == "unknown" else ip


class AuditMiddleware:
    """Middleware capturing request context for thread-local audit tracking."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        _thread_locals.request = request
        try:
            response = self.get_response(request)
        finally:
            _thread_locals.request = None
        return response
