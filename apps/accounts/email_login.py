"""Optional, customer-only email second factor using the configured SMTP backend.

No plaintext code in application database, session, Celery task, weblog or
EmailLog. All state and quotas are separate from existing order and phone OTP.
"""
from datetime import timedelta
import hashlib
import hmac
import logging
import secrets
from uuid import UUID

from django.conf import settings
from django.core.mail import EmailMessage, get_connection
from django.db import transaction
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice

from .models import CustomerEmailFactor, EmailLoginChallenge as Challenge, EmailLoginPolicy, User

log = logging.getLogger(__name__)
MAX_ATTEMPTS = 5
LIFETIME = timedelta(minutes=5)
COOLDOWN = timedelta(seconds=60)
SEND_WINDOW = timedelta(minutes=15)
MAX_SENDS = 3


def _ref(label, value):
    return hmac.new(settings.SECRET_KEY.encode(), f"email-login:{label}:{value}".encode(), hashlib.sha256).hexdigest()


def email_ref(user):
    return _ref("email", user.email.strip().casefold())


def eligible(user):
    return bool(
        user.is_active and user.email_verified and user.email
        and user.role == User.Role.CUSTOMER and not user.is_staff and not user.is_superuser
        and not user.is_dashboard_user and not user.requires_2fa
        and not TOTPDevice.objects.filter(user=user, confirmed=True).exists()
    )


def enrolled(user):
    return CustomerEmailFactor.objects.filter(user=user).exists()


def _permitted(user, purpose):
    if not eligible(user):
        return False
    factor = CustomerEmailFactor.objects.filter(user=user).first()
    if purpose == Challenge.Purpose.ENROLL:
        return factor is None and EmailLoginPolicy.allows_enrollment()
    return factor is not None and secrets.compare_digest(factor.email_ref, email_ref(user))


def _session_ref(request):
    if request.session.session_key is None:
        request.session.create()
    return _ref("session", request.session.session_key)


def _digest(ch, code):
    return _ref("code", f"{ch.public_id}:{ch.session_ref}:{ch.email_ref}:{code}")


def _deliver(user, code):
    """One synchronous message. Existing backend resolves configured SMTP normally."""
    try:
        if settings.EMAIL_BACKEND.endswith("DashboardSMTPBackend"):
            from apps.core.integrations import get_config
            from apps.notifications.backends import DashboardSMTPBackend, from_address
            cfg = get_config("smtp")
            if not cfg:
                return False
            # Do not permit plaintext SMTP transport for authentication codes.
            if (cfg.get("use_tls") or "yes") != "yes":
                return False
            connection = DashboardSMTPBackend()
            sender = from_address(cfg)
        else:
            connection = get_connection()
            sender = settings.DEFAULT_FROM_EMAIL
        message = EmailMessage(
            "Your Rasiko verification code",
            f"Your Rasiko verification code is {code}. It expires in 5 minutes. "
            "Do not share this code. If you did not request it, ignore this email.",
            sender, [user.email], connection=connection,
        )
        return message.send(fail_silently=False) == 1
    except Exception as exc:  # never include recipient, code, credentials or SMTP reply text
        log.warning("Email login code delivery unavailable (%s)", type(exc).__name__)
        return False


def issue(request, user, purpose):
    """Return a delivered challenge or None. Rate quota includes failed send attempts."""
    now = timezone.now()
    session_ref = _session_ref(request)
    with transaction.atomic():
        current = User.objects.select_for_update().get(pk=user.pk)
        if not _permitted(current, purpose) or not secrets.compare_digest(
            current.get_session_auth_hash(), user.get_session_auth_hash()
        ):
            return None
        recent = Challenge.objects.filter(user=current, created_at__gte=now-SEND_WINDOW)
        if recent.count() >= MAX_SENDS or recent.filter(created_at__gte=now-COOLDOWN).exists():
            return None
        # Shared source and site-wide send budgets prevent a collection of
        # independently enrolled accounts from exhausting the existing mail service.
        from apps.core.nonpayment_guard import _over, source_identity
        try:
            if _over("email_otp_send", "source", source_identity(request), (8, 600)):
                return None
            if _over("email_otp_send", "global", "all", (30, 60)):
                return None
        except Exception as exc:
            log.warning("Email login send budget unavailable (%s)", type(exc).__name__)
            return None
        # Bounded per-account retention; release checklist includes daily global purge.
        Challenge.objects.filter(user=current, created_at__lt=now-timedelta(days=1)).delete()
        code = f"{secrets.randbelow(1_000_000):06d}"
        ch = Challenge(
            user=current, purpose=purpose, session_ref=session_ref, email_ref=email_ref(current),
            password_ref=current.get_session_auth_hash(), expires_at=now+LIFETIME,
        )
        ch.code_digest = _digest(ch, code)
        ch.save(force_insert=True)
    delivered = _deliver(current, code)
    with transaction.atomic():
        latest = User.objects.select_for_update().get(pk=current.pk)
        ch = Challenge.objects.select_for_update().get(pk=ch.pk)
        if delivered and _permitted(latest, purpose) and secrets.compare_digest(
            latest.get_session_auth_hash(), ch.password_ref
        ) and ch.expires_at > timezone.now():
            # Invalidate prior challenges for this purpose and session only after delivery.
            Challenge.objects.filter(
                user=latest, purpose=purpose, session_ref=session_ref, state=Challenge.State.SENT
            ).exclude(pk=ch.pk).update(state=Challenge.State.USED)
            ch.state = Challenge.State.SENT
            ch.sent_at = timezone.now()
            ch.save(update_fields=["state", "sent_at"])
            return ch
        ch.state = Challenge.State.FAILED
        ch.save(update_fields=["state"])
        return None


def pending(request, session_key, purposes):
    raw = request.session.get(session_key)
    if not raw:
        return None
    try:
        uid = UUID(str(raw))
    except (ValueError, TypeError):
        return None
    ch = Challenge.objects.select_related("user").filter(pk=uid, purpose__in=purposes).first()
    if (
        ch is None or ch.state != Challenge.State.SENT or ch.expires_at <= timezone.now()
        or ch.attempts >= MAX_ATTEMPTS or not secrets.compare_digest(ch.session_ref, _session_ref(request))
        or not _permitted(ch.user, ch.purpose)
        or not secrets.compare_digest(ch.password_ref, ch.user.get_session_auth_hash())
        or not secrets.compare_digest(ch.email_ref, email_ref(ch.user))
    ):
        return None
    return ch


def consume(request, ch, code):
    """Atomically verify and consume; 5 failed tries lock the challenge."""
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=ch.user_id)
        item = Challenge.objects.select_for_update().get(pk=ch.pk, user=user)
        if (
            item.state != Challenge.State.SENT or item.expires_at <= timezone.now()
            or item.attempts >= MAX_ATTEMPTS or not _permitted(user, item.purpose)
            or not secrets.compare_digest(item.session_ref, _session_ref(request))
            or not secrets.compare_digest(item.email_ref, email_ref(user))
            or not secrets.compare_digest(item.password_ref, user.get_session_auth_hash())
        ):
            return None
        supplied = str(code or "").strip()
        valid_format = len(supplied) == 6 and supplied.isascii() and supplied.isdigit()
        matches = secrets.compare_digest(item.code_digest, _digest(item, supplied[:64])) and valid_format
        item.attempts += 1
        if matches:
            item.state = Challenge.State.USED
            if item.purpose == Challenge.Purpose.ENROLL:
                CustomerEmailFactor.objects.create(user=user, email_ref=email_ref(user))
            elif item.purpose == Challenge.Purpose.DISABLE:
                CustomerEmailFactor.objects.filter(user=user).delete()
        elif item.attempts >= MAX_ATTEMPTS:
            item.state = Challenge.State.LOCKED
        item.save(update_fields=["state", "attempts"])
        return user if matches else None
