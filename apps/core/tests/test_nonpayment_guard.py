from types import SimpleNamespace
from uuid import uuid4
import json
import os
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import Client, RequestFactory
from django.urls import resolve

from apps.core import nonpayment_guard as g

def req(scope, method="POST", ip="192.0.2.1", **extra):
    factory = RequestFactory()
    request = factory.generic(method, "/", **extra, REMOTE_ADDR=ip)
    request.user = AnonymousUser()
    request.resolver_match = SimpleNamespace(view_name=scope)
    return request


def check(request):
    return g.NonPaymentGuardMiddleware(lambda r: None).process_view(request, None, (), {})


def test_untrusted_forwarded_header_and_ipv6_rotation(settings):
    settings.NONPAYMENT_GUARD_TRUSTED_PROXIES=[]
    assert g.source_identity(req("accounts:login",ip="192.0.2.1",HTTP_X_REAL_IP="198.51.100.25"))=="192.0.2.1"
    settings.NONPAYMENT_GUARD_TRUSTED_PROXIES=["192.0.2.1/32"]
    assert g.source_identity(req("accounts:login",ip="192.0.2.1",HTTP_X_REAL_IP="198.51.100.25"))=="198.51.100.25"
    assert g.source_identity(req("accounts:login",ip="192.0.2.1",HTTP_X_REAL_IP="198.51.100.25, malicious"))=="192.0.2.1"
    assert g.source_identity(req("accounts:login",ip="2001:db8:1234:5678::1"))==g.source_identity(req("accounts:login",ip="2001:db8:1234:5678::ffff"))
    assert g.source_identity(req("accounts:login",ip="::ffff:192.0.2.1"))=="192.0.2.1"


def test_distributed_global_and_spoofed_source_limits(monkeypatch,settings):
    settings.NONPAYMENT_GUARD_ENABLED=True
    settings.NONPAYMENT_GUARD_TRUSTED_PROXIES=[]
    monkeypatch.setitem(g.RULES,"accounts:login",g.Rule(("POST",),(2,60),(4,60)))
    for i in (1,2):
        assert check(req("accounts:login", HTTP_X_REAL_IP=f"198.51.100.{i}")) is None
    denied=check(req("accounts:login",HTTP_X_REAL_IP="198.51.100.10"))
    assert denied.status_code==429 and denied["Retry-After"]=="60"
    for i in (2,3):
        assert check(req("accounts:login",ip=f"192.0.2.{i}")) is None
    assert check(req("accounts:login",ip="192.0.2.4")).status_code==429


def test_guard_excludes_payment_checkout_and_crawl(monkeypatch):
    def should_not_run(*a,**kw):
        raise AssertionError("guard reached frozen route")
    monkeypatch.setattr(g,"_over",should_not_run)
    order=uuid4()
    for method,path in [
        ("GET","/"),("GET","/brands/bailley/"),("GET","/c/water/"),("GET","/p/synthetic/"),
        ("GET","/sitemap.xml"),("GET","/robots.txt"),("GET","/search/"),
        ("POST","/orders/checkout/"),("POST","/orders/checkout/quote/"),("POST","/cart/update/"),
        ("POST",f"/payments/pay/{order}/create-order/"),("POST",f"/payments/pay/{order}/verify-payment/"),
        ("POST",f"/payments/pay/{order}/razorpay/"),("POST","/payments/webhooks/razorpay/"),
        ("POST","/accounts/phone/verify/"),
    ]:
        request=req(resolve(path).view_name,method=method)
        assert check(request) is None


def test_abuse_cache_failure_and_frozen_payment_not_touched(monkeypatch,settings):
    settings.NONPAYMENT_GUARD_ENABLED=True
    def unavailable(*a,**kw): raise RuntimeError("synthetic backend outage")
    monkeypatch.setattr(g.cache,"add",unavailable)
    out=check(req("accounts:login"))
    assert out.status_code==503 and out["Retry-After"]=="30" and out["Cache-Control"]=="no-store"
    assert check(req("payments:webhook")) is None


def test_invalid_and_oversized_nonpayment_requests(settings):
    settings.NONPAYMENT_GUARD_ENABLED=True
    assert check(req("accounts:login",CONTENT_LENGTH="20000")).status_code==413
    assert check(req("accounts:login",CONTENT_LENGTH="not-a-size")).status_code==400
    request=RequestFactory().post("/help/chat/send/",json.dumps(["bad"]),content_type="application/json")
    request.user=AnonymousUser(); request.resolver_match=SimpleNamespace(view_name="support:chat_send")
    assert check(request).status_code==400


@pytest.mark.django_db
def test_same_email_distributed_login_bound_and_other_customer_unaffected(client, customer, settings):
    settings.NONPAYMENT_GUARD_ENABLED=True
    for i in range(10):
        response=client.post("/accounts/login/",{"username":customer.email.upper() if i%2 else customer.email,"password":"invalid"},REMOTE_ADDR=f"198.51.100.{i+1}")
        assert response.status_code==200
    response=client.post("/accounts/login/",{"username":customer.email,"password":"invalid"},REMOTE_ADDR="198.51.100.60")
    assert response.status_code==429 and "Retry-After" in response
    assert not client.session.get("_auth_user_id")
    # Existing anti-enumeration response for ordinary incorrect credentials.
    assert client.post("/accounts/login/",{"username":"another@example.invalid","password":"invalid"},REMOTE_ADDR="198.51.100.60").status_code==200


@pytest.mark.django_db
def test_csrf_still_blocks_login_action(settings,monkeypatch):
    settings.NONPAYMENT_GUARD_ENABLED=True
    def bad(*a,**kw): raise AssertionError("unvalidated form")
    monkeypatch.setattr(g,"_over",bad)
    response=Client(enforce_csrf_checks=True).post("/accounts/login/",{"username":"absent@example.invalid","password":"bad"})
    assert response.status_code==403


@pytest.mark.django_db
def test_support_malformed_payload_never_reaches_provider(client,monkeypatch):
    def bad(*a,**kw): raise AssertionError("Provider should never see malformed input")
    monkeypatch.setattr("apps.support.ai.answer",bad)
    assert client.post("/help/chat/send/",json.dumps(["bad"]),content_type="application/json").status_code==400
    assert client.post("/help/chat/send/",json.dumps({"text":123}),content_type="application/json").status_code==400


def test_real_redis_atomic_counter_in_isolated_network(settings):
    # The runner supplies the isolated Redis URI. This is not the app's live cache.
    url=os.environ.get("NP_TEST_REDIS_URL")
    if not url:
        pytest.skip("isolated Redis server not supplied")
    settings.CACHES={"default":{"BACKEND":"django.core.cache.backends.redis.RedisCache","LOCATION":url}}
    key=str(uuid4())
    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes=list(pool.map(lambda _:g._over("synthetic", "target", key, (10,60)),range(32)))
    assert outcomes.count(False)==10 and outcomes.count(True)==22
