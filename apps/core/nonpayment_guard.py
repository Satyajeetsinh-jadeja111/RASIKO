"""Bound expensive non-payment actions; do not trust spoofable user-agent strings.

Only explicitly allow-listed view names and methods are covered. Checkout,
payments, callbacks/webhooks, product/brand/category pages and sitemap are not
covered. Proxy addresses must be explicitly configured at release.
"""
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
import hashlib
import hmac
import json
import logging

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.core.exceptions import RequestDataTooBig

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Rule:
    methods: tuple
    source: tuple
    global_limit: tuple
    max_bytes: int = 0
    field: str = ""
    target: tuple = (0, 0)
    json_body: bool = False


RULES = {
    # Counts only requests; existing Axes and endpoint limits remain.
    "accounts:login": Rule(("POST",), (25, 60), (240, 60), 16384, "username", (10, 300)),
    "accounts:signup": Rule(("POST",), (6, 600), (60, 60), 16384, "email", (3, 900)),
    "accounts:password_reset": Rule(("POST",), (6, 600), (60, 60), 16384, "email", (3, 900)),
    "accounts:2fa_setup": Rule(("POST",), (15, 300), (180, 60), 16384, "user", (8, 300)),
    "accounts:2fa_verify": Rule(("POST",), (15, 300), (180, 60), 16384, "user", (8, 300)),
    "accounts:email_login_verify": Rule(("POST",), (15, 300), (180, 60), 16384),
    "accounts:email_factor_settings": Rule(("POST",), (15, 300), (180, 60), 16384, "user", (10, 300)),
    "storefront:suggest": Rule(("GET", "HEAD"), (180, 60), (3000, 60)),
    "support:chat_poll": Rule(("GET", "HEAD"), (180, 60), (3000, 60)),
    "support:chat_send": Rule(("POST",), (30, 60), (300, 60), 8192, "user", (30, 60), True),
    "support:chat_handoff": Rule(("POST",), (6, 600), (90, 60), 8192, "", (0, 0), True),
    "support:chat_verify": Rule(("POST",), (8, 600), (120, 60), 8192, "number", (5, 600), True),
}


def _ip(raw):
    try:
        parsed = ip_address(raw or "")
        return getattr(parsed, "ipv4_mapped", None) or parsed
    except ValueError:
        return None


def source_identity(request):
    peer = _ip(request.META.get("REMOTE_ADDR"))
    if peer is None:
        return "unknown"
    trusted = []
    for raw in getattr(settings, "NONPAYMENT_GUARD_TRUSTED_PROXIES", []):
        try:
            trusted.append(ip_network(raw, strict=False))
        except ValueError:
            log.warning("Invalid trusted proxy entry ignored")
    if any(peer in network for network in trusted):
        forwarded = _ip(request.META.get("HTTP_X_REAL_IP"))
        if forwarded is not None:
            peer = forwarded
    # Collapse IPv6 privacy-address rotation to a /64; don't aggregate IPv4 NAT.
    return str(ip_network(f"{peer}/64", strict=False)) if peer.version == 6 else str(peer)


def _key(scope, kind, value):
    value = f"{scope}:{kind}:{value}".encode()
    ident = hmac.new(settings.SECRET_KEY.encode(), value, hashlib.sha256).hexdigest()[:32]
    return f"npguard:v1:{scope}:{kind}:{ident}"


def _over(scope, kind, value, budget):
    limit, seconds = budget
    key = _key(scope, kind, value)
    if cache.add(key, 1, seconds):
        return False
    try:
        return cache.incr(key) > limit
    except ValueError:
        # A key may expire between add and incrementation.
        if cache.add(key, 1, seconds):
            return False
        return cache.incr(key) > limit


def _response(request, rule, status, retry=None):
    msg = {
        400: "Invalid request.",
        413: "Request is too large.",
        429: "Too many attempts. Please wait and try again.",
        503: "Temporarily unable to verify request safety. Please try again shortly.",
    }[status]
    if rule.json_body or request.headers.get("Accept", "").startswith("application/json"):
        response = JsonResponse({"error": msg}, status=status)
    else:
        response = HttpResponse(msg, status=status)
    if retry is not None:
        response["Retry-After"] = str(retry)
    response["Cache-Control"] = "no-store"
    return response


class NonPaymentGuardMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view, args, kwargs):
        if not getattr(settings, "NONPAYMENT_GUARD_ENABLED", True):
            return None
        scope = getattr(getattr(request, "resolver_match", None), "view_name", "")
        rule = RULES.get(scope)
        if rule is None or request.method not in rule.methods:
            return None
        if rule.max_bytes:
            try:
                size = int(request.META.get("CONTENT_LENGTH") or 0)
            except ValueError:
                return _response(request, rule, 400)
            if size < 0:
                return _response(request, rule, 400)
            if size > rule.max_bytes:
                return _response(request, rule, 413)
        try:
            # Reject burst traffic before parsing its form or issuing expensive work.
            if _over(scope, "source", source_identity(request), rule.source):
                return _response(request, rule, 429, rule.source[1])
            if _over(scope, "global", "all", rule.global_limit):
                return _response(request, rule, 429, rule.global_limit[1])
            body = None
            if rule.json_body:
                try:
                    raw = request.body
                    if len(raw) > rule.max_bytes:
                        return _response(request, rule, 413)
                    body = json.loads(raw or "{}")
                except (ValueError, UnicodeError, RequestDataTooBig):
                    return _response(request, rule, 400)
                if not isinstance(body, dict):
                    return _response(request, rule, 400)
            if rule.field == "user":
                value = str(request.user.pk) if request.user.is_authenticated else ""
            elif rule.field and body is not None:
                value = body.get(rule.field, "")
            elif rule.field:
                value = request.POST.get(rule.field, "")
            else:
                value = ""
            if isinstance(value, str):
                value = value.strip().casefold()[:254]
                if value and _over(scope, "target", value, rule.target):
                    return _response(request, rule, 429, rule.target[1])
        except RequestDataTooBig:
            return _response(request, rule, 413)
        except Exception as exc:  # cache or safety infrastructure fail closed on these scopes only
            log.warning("Nonpayment request guard unavailable (%s, %s)", scope, type(exc).__name__)
            return _response(request, rule, 503, 30)
        return None
