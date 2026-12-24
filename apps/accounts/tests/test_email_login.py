from datetime import timedelta
import re
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.accounts import email_login as svc
from apps.accounts.models import EmailLoginChallenge as Challenge, CustomerEmailFactor, EmailLoginPolicy
from apps.accounts.email_login_views import LOGIN_KEY
from apps.core.models import AuditLog

PW="Kesar-Lassi-2026!"

def factor(user):
    user.email_verified=True; user.save(update_fields=["email_verified"])
    return CustomerEmailFactor.objects.create(user=user,email_ref=svc.email_ref(user))

def policy(enabled=True):
    return EmailLoginPolicy.objects.update_or_create(pk=1,defaults={"enrollment_enabled":enabled})[0]

def code():
    assert mail.outbox
    return re.search(r"verification code is ([0-9]{6})",mail.outbox[-1].body)[1]

def start(client,customer,next="/cart/"):
    return client.post("/accounts/login/",{"username":customer.email,"password":PW,"next":next})

def submit(client,c):
    return client.post("/accounts/email-login/verify/",{"action":"verify","code":c})

@pytest.mark.django_db
def test_policy_default_off_and_customer_password_login_unchanged(client,customer):
    assert not EmailLoginPolicy.allows_enrollment()
    assert start(client,customer).status_code==302
    assert client.session["_auth_user_id"]==str(customer.pk)

@pytest.mark.django_db
def test_owner_toggle_requires_role_and_totp(client,owner,customer):
    url=reverse("dashboard:email_login_policy")
    client.force_login(customer)
    assert client.post(url,{"action":"enable"}).status_code==403
    client.force_login(owner)
    assert client.post(url,{"action":"enable"}).status_code==302
    assert not EmailLoginPolicy.allows_enrollment()
    dev=TOTPDevice.objects.create(user=owner,confirmed=True)
    s=client.session;s["otp_device_id"]=dev.persistent_id;s.save()
    assert client.post(url,{"action":"enable"}).status_code==302
    assert EmailLoginPolicy.allows_enrollment()

@pytest.mark.django_db
def test_explicit_enrollment_requires_verified_customer_password_and_email_code(client,customer):
    policy()
    client.force_login(customer)
    url=reverse("accounts:email_factor_settings")
    assert client.post(url,{"action":"enable","password":PW}).status_code==403
    assert not CustomerEmailFactor.objects.exists()
    customer.email_verified=True;customer.save(update_fields=["email_verified"])
    assert client.post(url,{"action":"enable","password":"wrong"}).status_code==302
    assert not Challenge.objects.exists()
    assert client.post(url,{"action":"enable","password":PW}).status_code==302
    c=code()
    ch=Challenge.objects.get(); assert ch.state==Challenge.State.SENT
    assert c not in ch.code_digest and len(ch.code_digest)==64
    assert not CustomerEmailFactor.objects.exists()
    assert client.post(url,{"action":"verify","code":c}).status_code==302
    assert CustomerEmailFactor.objects.filter(user=customer).exists()
    ch.refresh_from_db();assert ch.state==Challenge.State.USED

@pytest.mark.django_db
def test_password_login_is_not_full_auth_until_email_factor_and_preserves_cart_session(client,customer):
    factor(customer); policy()
    s=client.session;s["synthetic_cart_marker"]="keep";s.save()
    old_key=client.session.session_key
    r=start(client,customer)
    assert r.status_code==302 and r["Location"]=="/accounts/email-login/verify/"
    assert "_auth_user_id" not in client.session and client.session.session_key!=old_key
    assert client.get("/accounts/").status_code==302
    c=code(); ch=Challenge.objects.get()
    assert ch.purpose==Challenge.Purpose.LOGIN and ch.state==Challenge.State.SENT
    assert client.session[LOGIN_KEY]==str(ch.pk)
    assert c not in str(dict(client.session))
    assert submit(client,c)["Location"]=="/cart/"
    assert client.session["_auth_user_id"]==str(customer.pk)
    assert client.session["synthetic_cart_marker"]=="keep"
    ch.refresh_from_db(); assert ch.state==Challenge.State.USED
    # Consumed code and challenge are not replayable from the old session.
    assert submit(client,c).status_code==302

@pytest.mark.django_db
def test_cross_session_replay_and_expiry_fail_closed(client,customer):
    factor(customer)
    start(client,customer); c=code(); ch=Challenge.objects.get()
    other=Client()
    s=other.session; s[LOGIN_KEY]=str(ch.pk);s.save()
    assert submit(other,c).status_code==302 and "_auth_user_id" not in other.session
    Challenge.objects.filter(pk=ch.pk).update(expires_at=timezone.now()-timedelta(seconds=1))
    assert submit(client,c).status_code==302 and "_auth_user_id" not in client.session

@pytest.mark.django_db
def test_attempt_limit_and_no_password_fallback_when_email_fails(client,customer):
    factor(customer)
    start(client,customer); good=code(); wrong="000000" if good!="000000" else "111111"
    for _ in range(5):
        assert submit(client,wrong).status_code==302
        assert "_auth_user_id" not in client.session
    ch=Challenge.objects.get(); assert ch.attempts==5 and ch.state==Challenge.State.LOCKED
    submit(client,good); assert "_auth_user_id" not in client.session
    Challenge.objects.filter(pk=ch.pk).update(created_at=timezone.now()-timedelta(minutes=20))
    with patch("apps.accounts.email_login._deliver",return_value=False):
        assert start(client,customer).status_code==503
    assert "_auth_user_id" not in client.session
    assert Challenge.objects.filter(state=Challenge.State.FAILED).exists()

@pytest.mark.django_db
def test_enrolled_remains_required_when_owner_disables_new_enrollment(client,customer):
    factor(customer);policy(False)
    assert start(client,customer)["Location"]=="/accounts/email-login/verify/"
    assert "_auth_user_id" not in client.session
    customer.email_verified=False;customer.save(update_fields=["email_verified"])
    assert submit(client,code()).status_code==302 and "_auth_user_id" not in client.session

@pytest.mark.django_db
def test_resend_cooldown_account_quota_and_old_code_invalid(client,customer,monkeypatch):
    factor(customer)
    numbers=iter((123456,654321,789012))
    monkeypatch.setattr("apps.accounts.email_login.secrets.randbelow",lambda _: next(numbers))
    start(client,customer); first=code()
    assert first=="123456"
    client.post("/accounts/email-login/verify/",{"action":"resend"})
    assert Challenge.objects.count()==1
    Challenge.objects.update(created_at=timezone.now()-timedelta(seconds=70))
    client.post("/accounts/email-login/verify/",{"action":"resend"})
    assert code()=="654321" and Challenge.objects.count()==2
    assert Challenge.objects.filter(state=Challenge.State.USED).count()==1
    assert submit(client,first).status_code==302 and "_auth_user_id" not in client.session
    assert submit(client,"654321").status_code==302 and client.session.get("_auth_user_id")

@pytest.mark.django_db
def test_disable_requires_password_and_fresh_code_and_topt_enrollment_cannot_weaken_factor(client,customer):
    factor(customer)
    client.force_login(customer)
    url="/accounts/email-factor/"
    assert client.get("/accounts/2fa/setup/")["Location"]==url
    assert not TOTPDevice.objects.filter(user=customer).exists()
    client.post(url,{"action":"disable","password":"wrong"})
    assert CustomerEmailFactor.objects.filter(user=customer).exists()
    client.post(url,{"action":"disable","password":PW})
    assert CustomerEmailFactor.objects.filter(user=customer).exists()
    client.post(url,{"action":"verify","code":code()})
    assert not CustomerEmailFactor.objects.filter(user=customer).exists()

@pytest.mark.django_db
def test_existing_confirmed_totp_cannot_be_replaced_by_password_only_session(client,owner):
    dev=TOTPDevice.objects.create(user=owner,confirmed=True)
    r=client.post("/accounts/login/",{"username":owner.email,"password":"Staff-Pass-2026!!"})
    assert r["Location"]=="/accounts/2fa/verify/"
    assert client.get("/accounts/2fa/setup/")["Location"]=="/accounts/2fa/verify/"
    assert client.post("/accounts/2fa/setup/",{"code":"123456"})["Location"]=="/accounts/2fa/verify/"
    assert TOTPDevice.objects.filter(pk=dev.pk,confirmed=True).exists()
    assert TOTPDevice.objects.filter(user=owner).count()==1
    assert not svc.eligible(owner)
    assert not Challenge.objects.filter(user=owner).exists()

@pytest.mark.django_db
def test_existing_customer_totp_excluded_from_email_enrollment(client,customer):
    policy();customer.email_verified=True;customer.save(update_fields=["email_verified"])
    TOTPDevice.objects.create(user=customer,confirmed=True)
    client.force_login(customer)
    assert client.get("/accounts/email-factor/").status_code==403
    assert not Challenge.objects.exists()


@pytest.mark.django_db
def test_verified_totp_rotation_requires_existing_code_and_password(client,owner):
    from django_otp.oath import totp
    old=TOTPDevice.objects.create(user=owner,confirmed=True,name="Existing")
    client.force_login(owner)
    s=client.session;s["otp_device_id"]=old.persistent_id;s.save()
    assert client.get("/accounts/2fa/setup/").status_code==200
    new=TOTPDevice.objects.get(user=owner,confirmed=False)
    new_code=str(totp(bytes.fromhex(new.key),step=new.step,t0=new.t0,digits=new.digits,drift=new.drift)).zfill(new.digits)
    assert client.post("/accounts/2fa/setup/",{"code":new_code}).status_code==200
    assert TOTPDevice.objects.filter(pk=old.pk,confirmed=True).exists()
    old_code=str(totp(bytes.fromhex(old.key),step=old.step,t0=old.t0,digits=old.digits,drift=old.drift)).zfill(old.digits)
    response=client.post("/accounts/2fa/setup/",{"code":new_code,"current_password":"Staff-Pass-2026!!","existing_code":old_code})
    assert response.status_code==302
    new.refresh_from_db();assert new.confirmed and not TOTPDevice.objects.filter(pk=old.pk).exists()


@pytest.mark.django_db
def test_password_change_and_send_budget_failure_do_not_bypass_email_factor(client,customer,monkeypatch):
    from apps.core import nonpayment_guard
    factor(customer)
    start(client,customer); c=code()
    customer.set_password("Updated-Pass-2026!!");customer.save(update_fields=["password"])
    assert submit(client,c).status_code==302 and "_auth_user_id" not in client.session
    Challenge.objects.update(created_at=timezone.now()-timedelta(minutes=20))
    original=nonpayment_guard._over
    def quota(scope,*args,**kwargs):
        return True if scope=="email_otp_send" else original(scope,*args,**kwargs)
    monkeypatch.setattr(nonpayment_guard,"_over",quota)
    assert client.post("/accounts/login/",{"username":customer.email,"password":"Updated-Pass-2026!!"}).status_code==503
    assert "_auth_user_id" not in client.session


@pytest.mark.django_db
def test_challenge_retention_purge_is_dry_run_default_and_preserves_account(client,customer):
    from django.core.management import call_command
    factor(customer);start(client,customer)
    Challenge.objects.update(created_at=timezone.now()-timedelta(days=2))
    call_command("purge_email_login_challenges")
    assert Challenge.objects.count()==1
    call_command("purge_email_login_challenges",apply=True)
    assert Challenge.objects.count()==0 and CustomerEmailFactor.objects.filter(user=customer).exists()
