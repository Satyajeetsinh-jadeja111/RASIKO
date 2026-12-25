import json

import pytest


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    [
        "/",
        "/brands/",
        "/search/?q=mango",
        "/offers/",
        "/cart/",
        "/help/",
        "/accounts/login/",
        "/accounts/signup/",
        "/orders/track/",
        "/orders/party/",
        "/robots.txt",
        "/sitemap.xml",
        "/site.webmanifest",
        "/healthz",
    ],
)
def test_public_pages(client, variant, url):
    assert client.get(url).status_code == 200


@pytest.mark.django_db
def test_product_page_and_cart_flow(client, variant):
    r = client.get(variant.product.get_absolute_url())
    assert r.status_code == 200 and "Mango Lassi" in r.content.decode()
    r = client.post("/cart/update/", {"key": f"v:{variant.pk}", "qty": 2}, HTTP_ACCEPT="application/json")
    data = json.loads(r.content)
    assert data["qty"] == 2 and data["count"] == 2
    r = client.post("/cart/update/", {"key": f"v:{variant.pk}", "qty": 50}, HTTP_ACCEPT="application/json")
    assert json.loads(r.content)["qty"] <= variant.max_per_order


@pytest.mark.django_db
def test_robots_hides_private_paths(client):
    body = client.get("/robots.txt").content.decode()
    assert "Disallow: /manage/" not in body  # the dashboard address is not advertised
    assert "Disallow: /cart/" in body


@pytest.mark.django_db
def test_security_headers(client):
    r = client.get("/")
    assert "frame-ancestors 'none'" in r["Content-Security-Policy"]
    assert r["X-Content-Type-Options"] == "nosniff"


@pytest.mark.django_db
def test_launch_mode_hides_shop(client, variant, staff_user):
    from datetime import timedelta

    from django.utils import timezone

    from apps.core.models import StoreSettings

    s = StoreSettings.load()
    s.launch_at = timezone.now() + timedelta(days=2)
    s.save()
    assert client.get("/").status_code == 503
    client.force_login(staff_user)
    assert client.get("/").status_code == 200


@pytest.mark.django_db
def test_regular_delivery_hours_visible_and_match_schema(client, variant):
    from datetime import time

    from django.core.cache import cache

    from apps.delivery.models import StoreHours

    StoreHours.objects.update(opens=time(10), closes=time(18))
    cache.delete("org_jsonld")
    response = client.get("/")
    body = response.content.decode()
    assert response.status_code == 200
    assert body.count("Delivery hours: 10 AM–6 PM daily") == 2
    assert "Online orders can be placed anytime." in body
    assert body.count('"opens": "10:00", "closes": "18:00"') == 7
    assert "Delivery hours: 10 AM–6 PM daily" in client.get("/brands/").content.decode()
    StoreHours.objects.filter(weekday=0).update(is_closed=True)
    cache.delete("org_jsonld")
    body = client.get("/").content.decode()
    assert "Delivery hours: 10 AM–6 PM daily" not in body
    assert "Online orders can be placed anytime." in body


def test_nonuniform_delivery_hours_does_not_claim_daily():
    from apps.core.context_processors import _regular_daily_delivery_hours

    assert _regular_daily_delivery_hours("invalid") is None
    assert _regular_daily_delivery_hours("{}") is None
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    rows = [{"dayOfWeek": d, "opens": "10:00", "closes": "18:30"} for d in days]
    assert _regular_daily_delivery_hours(json.dumps({"openingHoursSpecification": rows})) == {
        "opens": "10 AM",
        "closes": "6:30 PM",
    }
    rows[0]["opens"] = "11:00"
    assert _regular_daily_delivery_hours(json.dumps({"openingHoursSpecification": rows})) is None
