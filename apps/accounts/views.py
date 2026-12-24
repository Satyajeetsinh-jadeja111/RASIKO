import base64
import io
import logging

import qrcode
import qrcode.image.svg
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.core import signing
from django.db import transaction
from django.db.models import ProtectedError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST
from django_otp import login as otp_login
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.core import audit
from apps.core.ratelimit import ratelimit
from apps.core.nonpayment_guard import source_identity
from apps.notifications import services as notify

from .forms import AddressForm, LoginForm, OTPForm, ProfileForm, SignupForm
from .models import Address, OneTimeCode, User
from .sms import send_sms

logger = logging.getLogger(__name__)

VERIFY_SALT = "rasiko.email-verify"


def _safe_next(request, default):
    nxt = request.POST.get("next") or request.GET.get("next")
    if nxt and url_has_allowed_host_and_scheme(nxt, {request.get_host()}, require_https=request.is_secure()):
        return nxt
    return default


# Broad IP throttle complements the stricter per-email/IP Axes failure lockout.
@ratelimit("login", limit=60, window=60)
def login_view(request):
    form = LoginForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = authenticate(request, username=form.cleaned_data["username"], password=form.cleaned_data["password"])
        if user is not None:
            # A separate, explicitly enrolled customer factor. Do not create an
            # authenticated session until the delivered code is consumed.
            from .email_login import enrolled
            from .email_login_views import begin_login

            if enrolled(user):
                if begin_login(request, user, _safe_next(request, reverse("storefront:home"))):
                    return redirect("accounts:email_login_verify")
                messages.error(request, _("Verification could not be completed. Please try again later or contact support."))
                return render(request, "accounts/login.html", {"form": form, "next": request.GET.get("next", "")}, status=503)
            login(request, user, backend="apps.accounts.backends.EmailBackend")
            request.session.cycle_key()
            if user.is_dashboard_user:
                audit.log(request, "staff.login", user, "Staff user signed in", include_ip=False)
                notify.admin_event(
                    "security_login",
                    {"user_id": user.pk, "source_ref": audit.security_fingerprint(source_identity(request), "source")},
                )
                if user.requires_2fa:
                    has_device = TOTPDevice.objects.filter(user=user, confirmed=True).exists()
                    return redirect("accounts:2fa_verify" if has_device else "accounts:2fa_setup")
            if user.role in ("head", "seller"):
                return redirect(_safe_next(request, reverse("marketplace:dashboard")))
            return redirect(_safe_next(request, reverse("storefront:home")))
        account_ref = audit.security_fingerprint(form.cleaned_data["username"], "login")
        audit.log(request, "login.failed", summary=f"Failed login account_ref={account_ref}", include_ip=False)
        notify.failed_login(form.cleaned_data["username"], source_identity(request))
        messages.error(request, _("Email or password is incorrect."))
    return render(request, "accounts/login.html", {"form": form, "next": request.GET.get("next", "")})


@require_POST
def logout_view(request):
    logout(request)
    return redirect("storefront:home")


@ratelimit("signup", limit=5, window=300)
def signup_view(request):
    form = SignupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = form.save()
        login(request, user, backend="apps.accounts.backends.EmailBackend")
        token = signing.dumps(user.pk, salt=VERIFY_SALT)
        verify_url = settings.SITE_URL + reverse("accounts:verify_email", args=[token])
        notify.customer_email(user.email, "welcome", {"user": user, "verify_url": verify_url})
        messages.success(request, _("Welcome to Rasiko! Please check your email to verify your address."))
        return redirect(_safe_next(request, reverse("storefront:home")))
    return render(request, "accounts/signup.html", {"form": form})


def verify_email(request, token):
    try:
        pk = signing.loads(token, salt=VERIFY_SALT, max_age=60 * 60 * 24 * 3)
    except signing.BadSignature:
        messages.error(request, _("This verification link is invalid or has expired."))
        return redirect("storefront:home")
    User.objects.filter(pk=pk).update(email_verified=True)
    messages.success(request, _("Your email is verified. Thank you!"))
    return redirect("storefront:home")


@login_required
def account_home(request):
    from apps.orders.models import Order
    from apps.promotions.models import coin_balance

    from .email_login import eligible
    orders = Order.objects.filter(user=request.user).order_by("-placed_at")[:20]
    return render(
        request,
        "accounts/account.html",
        {
            "orders": orders,
            "coins": coin_balance(request.user),
            "addresses": request.user.addresses.filter(is_archived=False),
            "can_manage_email_factor": eligible(request.user),
        },
    )


@login_required
def profile_edit(request):
    old_phone = request.user.phone
    form = ProfileForm(request.POST or None, instance=request.user)
    if request.method == "POST" and form.is_valid():
        user = form.save(commit=False)
        if user.phone != old_phone:
            user.phone_verified = False
        user.save()
        messages.success(request, _("Profile saved."))
        return redirect("accounts:home")
    return render(request, "accounts/profile.html", {"form": form})


@login_required
def address_edit(request, public_id=None):
    address = (
        get_object_or_404(Address, public_id=public_id, user=request.user, is_archived=False) if public_id else None
    )
    form = AddressForm(request.POST or None, instance=address)
    if request.method == "POST" and form.is_valid():
        obj = form.save(commit=False)
        obj.user = request.user
        obj.save()
        if obj.is_default:
            request.user.addresses.exclude(pk=obj.pk).update(is_default=False)
        messages.success(request, _("Address saved."))
        return redirect(_safe_next(request, reverse("accounts:home")))
    return render(request, "accounts/address_form.html", {"form": form, "address": address})


@login_required
@require_POST
def address_delete(request, public_id):
    address = get_object_or_404(Address, public_id=public_id, user=request.user, is_archived=False)
    try:
        address.delete()
    except ProtectedError:  # used by a past order: keep it for that order, hide it from the customer
        address.is_archived, address.is_default = True, False
        address.save(update_fields=["is_archived", "is_default"])
    messages.success(request, _("Address removed."))
    return redirect(_safe_next(request, reverse("accounts:home")))


def _clean_phone(raw):
    digits = "".join(c for c in (raw or "") if c.isdigit())[-10:]
    return digits if len(digits) == 10 and digits[0] in "6789" else ""


@login_required
@ratelimit("otp", limit=8, window=600)
def phone_verify(request):
    """Verify the mobile number before a first Cash on Delivery order.

    The code goes by SMS when an SMS provider is on, otherwise to the account's email address (sent at once,
    not queued, so it arrives while the customer waits).
    """
    from apps.core.integrations import is_enabled

    user = request.user
    back = _safe_next(request, reverse("accounts:home"))
    if user.phone_verified:
        messages.info(request, _("Your mobile number is already verified."))
        return redirect(back)
    suggested = user.phone or next(
        (a.phone for a in user.addresses.filter(is_archived=False) if _clean_phone(a.phone)), ""
    )
    form = OTPForm(request.POST if request.POST.get("action") == "check" else None)
    if request.method == "POST" and request.POST.get("action") == "send":
        phone = _clean_phone(request.POST.get("phone") or user.phone)
        if not phone:
            messages.error(request, _("Enter a valid 10-digit Indian mobile number."))
            return redirect(request.get_full_path())
        if phone != user.phone:
            user.phone, user.phone_verified = phone, False
            user.save(update_fields=["phone", "phone_verified"])
        code = OneTimeCode.issue(OneTimeCode.Purpose.PHONE_VERIFY, phone)
        # SMS OTP service on: the code goes to the mobile. Off (or the SMS failed): it goes to the email.
        if is_enabled("sms") and send_sms(phone, f"Your Rasiko verification code is {code}", otp=code):
            messages.success(request, _("We sent a 6-digit code by SMS to %(p)s.") % {"p": phone})
        else:
            if is_enabled("sms"):
                logger.warning("SMS OTP delivery failed; email fallback attempted")
            sent, error = notify.send_email_now(user.email, "otp", {"user": user, "code": code})
            if sent:
                messages.success(
                    request,
                    _("We emailed a 6-digit code to %(e)s. Check your inbox and spam folder.") % {"e": user.email},
                )
            elif settings.DEBUG:
                messages.warning(
                    request,
                    _("Developer mode: email is not set up (%(err)s). Your code is %(code)s.")
                    % {"err": error, "code": code},
                )
            else:
                messages.error(
                    request,
                    _("We couldn't send the code right now. Please try again later or choose another payment method."),
                )
        return redirect(request.get_full_path())
    if request.method == "POST" and request.POST.get("action") == "check" and form.is_valid():
        if user.phone and OneTimeCode.verify(OneTimeCode.Purpose.PHONE_VERIFY, user.phone, form.cleaned_data["code"]):
            user.phone_verified = True
            user.save(update_fields=["phone_verified"])
            messages.success(request, _("Mobile number verified. You can now pay with Cash on Delivery."))
            return redirect(back)
        messages.error(request, _("That code is not right or has expired."))
    return render(
        request,
        "accounts/phone_verify.html",
        {
            "form": form,
            "phone": user.phone or suggested,
            "sends_sms": is_enabled("sms"),
            "next": _safe_next(request, ""),
        },
    )


# ---- Two-factor authentication (TOTP) for Owner / Manager ----------------------


@login_required
@transaction.atomic
def twofa_setup(request):
    user = request.user
    # Serialize enrollment per account and never let password-only sessions
    # replace an already-enrolled authenticator. Verified rotation is preserved.
    User.objects.select_for_update().get(pk=user.pk)
    from .email_login import enrolled
    if user.role == User.Role.CUSTOMER and enrolled(user):
        messages.error(request, _("Use your verified email sign-in settings before enrolling another factor."))
        return redirect("accounts:email_factor_settings")
    confirmed = list(TOTPDevice.objects.select_for_update().filter(user=user, confirmed=True))
    if confirmed and not user.is_verified():
        return redirect("accounts:2fa_verify")
    device = TOTPDevice.objects.filter(user=user, confirmed=False).first() or TOTPDevice.objects.create(
        user=user, name="Authenticator app", confirmed=False
    )
    form = OTPForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        # Rotating an existing authenticator requires the verified session,
        # current password, and a fresh code from the existing authenticator.
        may_rotate = not confirmed or (
            user.check_password(request.POST.get("current_password", ""))
            and any(old_device.verify_token(request.POST.get("existing_code", "")) for old_device in confirmed)
        )
        if may_rotate and device.verify_token(form.cleaned_data["code"]):
            device.confirmed = True
            device.save()
            TOTPDevice.objects.filter(user=user).exclude(pk=device.pk).delete()
            otp_login(request, device)
            audit.log(request, "staff.2fa_enabled", user, "2FA enabled", include_ip=False)
            messages.success(request, _("Two-factor authentication is on."))
            return redirect("dashboard:home")
        messages.error(request, _("Verification did not match. Try the current code and, when replacing, your current password and old authenticator code."))
    img = qrcode.make(device.config_url, image_factory=qrcode.image.svg.SvgPathImage, box_size=8)
    buf = io.BytesIO()
    img.save(buf)
    qr_data = "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()
    secret = base64.b32encode(bytes.fromhex(device.key)).decode()
    return render(request, "accounts/2fa_setup.html", {"form": form, "qr": qr_data, "secret": secret, "rotation": bool(confirmed)})


@login_required
@ratelimit("2fa", limit=8, window=300)
def twofa_verify(request):
    form = OTPForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        for device in TOTPDevice.objects.filter(user=request.user, confirmed=True):
            if device.verify_token(form.cleaned_data["code"]):
                otp_login(request, device)
                return redirect(
                    _safe_next(
                        request,
                        reverse(
                            "marketplace:dashboard" if request.user.role in ("head", "seller") else "dashboard:home"
                        ),
                    )
                )
        audit.log(request, "staff.2fa_failed", request.user, "Wrong 2FA code", include_ip=False)
        messages.error(request, _("That code did not match."))
    return render(request, "accounts/2fa_verify.html", {"form": form})
