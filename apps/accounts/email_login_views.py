"""Separate owner enrollment setting and customer login/enrollment endpoints."""
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods
from django.core.exceptions import PermissionDenied

from apps.core import audit
from apps.dashboard.permissions import dash
from . import email_login as service
from .models import EmailLoginChallenge as Challenge, EmailLoginPolicy

LOGIN_KEY = "np_email_login_pending"
NEXT_KEY = "np_email_login_next"
SETTINGS_KEY = "np_email_factor_pending"
GENERIC = "Verification could not be completed. Please try again later or contact Rasiko support."


def begin_login(request, user, next_url):
    # Anonymous cart contents survive session rotation, as in regular login.
    # A previously authenticated browser must not remain logged in as a different user.
    if request.user.is_authenticated:
        from django.contrib.auth import logout
        logout(request)
    request.session.pop(LOGIN_KEY, None)
    request.session.pop(NEXT_KEY, None)
    request.session.cycle_key()
    ch = service.issue(request, user, Challenge.Purpose.LOGIN)
    if not ch:
        return False
    request.session[LOGIN_KEY] = str(ch.pk)
    request.session[NEXT_KEY] = next_url
    return True


@never_cache
@require_http_methods(["GET", "POST"])
def verify_login(request):
    ch = service.pending(request, LOGIN_KEY, (Challenge.Purpose.LOGIN,))
    if not ch:
        request.session.pop(LOGIN_KEY, None)
        request.session.pop(NEXT_KEY, None)
        messages.error(request, GENERIC)
        return redirect("accounts:login")
    if request.method == "POST":
        if request.POST.get("action") == "resend":
            replacement = service.issue(request, ch.user, Challenge.Purpose.LOGIN)
            if replacement:
                request.session[LOGIN_KEY] = str(replacement.pk)
                messages.success(request, "A new code was sent.")
            else:
                messages.error(request, GENERIC)
            return redirect("accounts:email_login_verify")
        user = service.consume(request, ch, request.POST.get("code"))
        if user:
            dest = request.session.pop(NEXT_KEY, "/")
            request.session.pop(LOGIN_KEY, None)
            login(request, user, backend="apps.accounts.backends.EmailBackend")
            request.session.cycle_key()
            if not url_has_allowed_host_and_scheme(dest, {request.get_host()}, require_https=request.is_secure()):
                dest = "/"
            return redirect(dest)
        messages.error(request, "Invalid or expired code.")
        return redirect("accounts:email_login_verify")
    return render(request, "accounts/email_login_verify.html")


@login_required
@never_cache
@require_http_methods(["GET", "POST"])
def factor_settings(request):
    user = request.user
    if not service.eligible(user):
        raise PermissionDenied
    active = service.enrolled(user)
    enabled = EmailLoginPolicy.allows_enrollment()
    ch = service.pending(request, SETTINGS_KEY, (Challenge.Purpose.ENROLL, Challenge.Purpose.DISABLE))
    if ch and ch.user_id != user.pk:
        ch = None
    if request.method == "POST":
        action = request.POST.get("action")
        if action in ("enable", "disable"):
            purpose = Challenge.Purpose.ENROLL if action == "enable" else Challenge.Purpose.DISABLE
            if not user.check_password(request.POST.get("password", "")):
                messages.error(request, GENERIC)
            elif (active and action == "enable") or (not active and action == "disable"):
                messages.error(request, GENERIC)
            else:
                replacement = service.issue(request, user, purpose)
                if replacement:
                    request.session[SETTINGS_KEY] = str(replacement.pk)
                    messages.success(request, "Verification code sent to your verified email.")
                else:
                    messages.error(request, GENERIC)
        elif action == "verify" and ch:
            if service.consume(request, ch, request.POST.get("code")):
                request.session.pop(SETTINGS_KEY, None)
                messages.success(request, "Email sign-in setting updated.")
            else:
                messages.error(request, "Invalid or expired code.")
        else:
            messages.error(request, GENERIC)
        return redirect("accounts:email_factor_settings")
    return render(
        request, "accounts/email_factor_settings.html",
        {"active": active, "enrollment_enabled": enabled, "challenge": ch},
    )


@dash("owner")
@never_cache
@require_http_methods(["GET", "POST"])
def admin_policy(request):
    if not request.user.is_verified():
        raise PermissionDenied
    if request.method == "POST":
        action = request.POST.get("action")
        if action not in ("enable", "disable"):
            raise PermissionDenied
        state = action == "enable"
        # Only permit explicit owner enrollment choice. Existing enrollment is not downgraded.
        policy, _ = EmailLoginPolicy.objects.update_or_create(pk=1, defaults={"enrollment_enabled": state})
        audit.log(request, "settings.email_login", policy, "Email OTP enrollment policy updated",
                  changes={"enrollment_enabled": state}, include_ip=False)
        messages.success(request, "Email sign-in enrollment policy saved.")
        return redirect("dashboard:email_login_policy")
    return render(request, "dashboard/email_login_policy.html",
                  {"enrollment_enabled": EmailLoginPolicy.allows_enrollment()})
