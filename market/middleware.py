import logging
import os
import sys

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect

from . import maintenance
from .models import PageView, SiteSettings
from .recommend import BOTS, visitor_id
from .security import privacy_hash
from .throttle import limited
from .verification import is_email_verified
from collections import deque
import threading


_pv_buffer = deque(maxlen=500)
_pv_lock = threading.Lock()

def _flush_pageviews():
    import time
    while True:
        time.sleep(10)
        with _pv_lock:
           batch = list(_pv_buffer)
           _pv_buffer.clear()
           if not batch:
               continue
        try:
            PageView.objects.bulk_create(batch, ignore_conflicts=True)
        except Exception:
            logger.exception("PageView batch flush failed")

def _start_flusher():
    import os, sys
    if "test" in sys.argv or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    if not getattr(_start_flusher, "_started", False):
        _start_flusher._started = True
        threading.Thread(target=_flush_pageviews, daemon=True).start()

SKIP = ("/static/", "/media/", "/favicon.ico")
logger = logging.getLogger(__name__)



class IPBlockMiddleware:
    """Rejects request from blocked IP hashes (cached)."""

    SKIP = ("/static/", "/media/", "/healtz")

    def __init__(self, get_response):

        self.get_response = get_response

    def __call__(self, request):

        if getattr(request.user, "is_staff", False):
            return self.get_response(request)

        if any(request.path.startswith(p) for p in self.SKIP):
            return self.get_response(request)

        from django.core.cache import cache
        blocked = cache.get("blocked_ips")
        if blocked is None:
            from .models import BlockedIP
            from django.db.models import Q
            from django.utils import timezone

            now = timezone.now()
            blocked = frozenset(
                BlockedIP.objects
                .filter(is_active=True)
                .values_list("ip_hash", flat=True)
            )
            cache.set("blocked_ips", blocked, 60)

        from.security import ip_hash as _hash
        current = _hash(request)
        if current and current in blocked:
            from django.http import HttpResponse
            return HttpResponse(
                "<h1>Access denied</h1>"
                "<p>Your network has been blocked. "
                "If you believe this is an error, email support@ksoko.co.ke</p>",
                status=403,
                content_type="text/html",
            )

        return self.get_response(request)


class UploadSizeLimitMiddleware:
    """
    Blocks massive payloads before they are parsed into memory.
    This stops a 2GB upload from crashing the server (Denial of Service).
    """

    def __init__(self, get_response):
        self.get_response = get_response
        # Default to 10MB if not set in settings
        self.max_size = getattr(settings, 'DATA_UPLOAD_MAX_MEMORY_SIZE', 10 * 1024 * 1024)

    def __call__(self, request):
        content_length = request.META.get('CONTENT_LENGTH')

        if content_length:
            try:
                # Convert the header value to an integer
                if int(content_length) > self.max_size:
                    return JsonResponse(
                        {"error": "Request payload too large. Maximum size is 10MB."},
                        status=413
                    )
            except (ValueError, TypeError):
                # If the header is malformed, let Django handle it normally
                pass

        return self.get_response(request)


class AccountGuardMiddleware:
    """Signed-in users must have a verified email, and staff sessions end after a period of inactivity."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = request.user
        if user.is_authenticated and not request.path.startswith(SKIP):
           sec = getattr(user, "security", None)
           if sec and sec.is_banned and not user.is_staff:
               if request.method == "POST" and not request.path.startswith("/accounts/logout/"):
                 return HttpResponse(
                     "Your account is suspended. Contact support@ksoko.co.ke .",
                     status=403
                 )

               if not is_email_verified(user):
                   logout(request)
                   messages.error(request, "please confirm your email address first. Sign in again and we'll send you a code.")
                   return redirect("login")
               if user.is_staff:
                   request.session.set_expiry(settings.STAFF_SESSION_SECONDS)

        return self.get_response(request)



class TrafficMiddleware:
    """Records one PageView per successful HTML page load, for the admin dashboard."""

    def __init__(self, get_response):
        self.get_response = get_response
        self.enabled =(
            os.environ.get("LOAD_TESTING") != "1"
            and "test" not in sys.argv
            and not os.environ.get("PYTEST_CURRENT_TEST") 
           )
    _start_flusher
        

    def __call__(self, request):
        response = self.get_response(request)
        try:
            self.record(request, response)
        except Exception:  # analytics must never break the site
            pass
        return response

    def record(self, request, response):
        if not self.enabled:
            return
        if request.method != "GET" or response.status_code != 200:
            return
        admin_path = "/" + settings.ADMIN_URL
        if request.path.startswith(SKIP + (admin_path, "/manage/")) or request.user.is_staff:
            return
        if not response.get("Content-Type", "").startswith("text/html"):
            return
        if BOTS.search(request.META.get("HTTP_USER_AGENT", "")):
            return
        if limited(request, "pageview", 120, 60):        # a flood from one address can't fill the database
            return
        if not request.session.session_key:
            request.session.save()
        match = request.resolver_match
        listing_id = match.kwargs.get("pk") if match and match.url_name == "listing_detail" else None

        pv = PageView(
           path=request.path[:300],
           user=request.user if request.user.is_authenticated else None,
           session_key=privacy_hash("sess", request.session.session_key or ""),
           visitor_id=visitor_id(request),
           listing_id=listing_id,
       )
        with _pv_lock:
            _pv_buffer.append(pv)

class MaintenanceMiddleware:
    """Runs housekeeping at most once a minute (and once an hour) without needing cron."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        for key, ttl, task in (("maint-minute", 60, maintenance.run_minutely), ("maint-hour", 3600, maintenance.run_hourly)):
            if cache.add(key, 1, ttl):
                try:
                    task()
                except Exception:
                    logger.exception("Maintenance task %s failed", getattr(task, "__name__", task))
        return self.get_response(request)


class HealthCheckMiddleware:
    """Answers the host's health check (/healthz/) before anything else, so it never trips host or HTTPS checks."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path == "/healthz/":
            try:
                SiteSettings.objects.exists()       # fails if the database is down or migrations haven't been applied
            except Exception as exc:
                logger.error("Health check failed, so Render will not send traffic here: %s", exc)
                return HttpResponse("not ready: database or migrations", status=503, content_type="text/plain")
            return HttpResponse("ok", content_type="text/plain")
        return self.get_response(request)
