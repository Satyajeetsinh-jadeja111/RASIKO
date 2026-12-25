import json
from datetime import time

from django.conf import settings
from django.core.cache import cache

from .integrations import is_enabled
from .models import Page, StoreSettings


def _menu():
    from apps.catalog.models import Category

    menu = cache.get("menu_categories")
    if menu is None:
        menu = list(Category.objects.active().filter(show_in_menu=True).only("name", "name_gu", "name_hi", "slug"))
        cache.set("menu_categories", menu, 300)
    return menu


def _org_jsonld(store, cfg):
    """LocalBusiness structured data for Google (store name, address, geo, phone, hours)."""
    from apps.delivery.models import StoreHours

    data = {
        "@context": "https://schema.org",
        "@type": "ConvenienceStore",
        "name": store.name,
        "url": settings.SITE_URL + "/",
        "logo": settings.SITE_URL + "/static/brand/rasiko-icon-512.png",
        "telephone": store.phone,
        "priceRange": "₹",
        "currenciesAccepted": "INR",
        "address": {
            "@type": "PostalAddress",
            "streetAddress": store.address,
            "addressLocality": "Rajkot",
            "addressRegion": "Gujarat",
            "addressCountry": "IN",
        },
        "geo": {"@type": "GeoCoordinates", "latitude": float(cfg.store_lat), "longitude": float(cfg.store_lng)},
        "areaServed": {
            "@type": "GeoCircle",
            "geoMidpoint": {
                "@type": "GeoCoordinates",
                "latitude": float(cfg.store_lat),
                "longitude": float(cfg.store_lng),
            },
            "geoRadius": f"{cfg.radius_km} km",
        },
    }
    days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    data["openingHoursSpecification"] = [
        {
            "@type": "OpeningHoursSpecification",
            "dayOfWeek": days[h.weekday],
            "opens": h.opens.strftime("%H:%M"),
            "closes": h.closes.strftime("%H:%M"),
        }
        for h in StoreHours.objects.filter(is_closed=False)
    ]
    # Escape "<" so no value can close the <script> tag.
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")


def _regular_daily_delivery_hours(org_jsonld):
    """Derive a regular daily label from the same cached hours used in JSON-LD."""
    try:
        rows = json.loads(org_jsonld).get("openingHoursSpecification", [])
        days = {row["dayOfWeek"] for row in rows}
        ranges = {(row["opens"], row["closes"]) for row in rows}
        if len(rows) != 7 or len(days) != 7 or len(ranges) != 1:
            return None
        opens, closes = (time.fromisoformat(value) for value in ranges.pop())
        if opens >= closes:
            return None
    except (TypeError, ValueError, KeyError, AttributeError):
        return None

    def label(value):
        pattern = "%I:%M %p" if value.minute else "%I %p"
        return value.strftime(pattern).lstrip("0")

    return {"opens": label(opens), "closes": label(closes)}


def store(request):
    if request.path.startswith(("/static/", "/media/")):
        return {}
    from apps.catalog.cache import public_fragment
    from apps.delivery.models import DeliverySettings
    from apps.promotions.models import Campaign, coin_balance

    user = getattr(request, "user", None)
    store_settings = StoreSettings.load()
    cfg = DeliverySettings.load()
    org = cache.get("org_jsonld")
    if org is None:
        org = _org_jsonld(store_settings, cfg)
        cache.set("org_jsonld", org, 600)
    return {
        "store": store_settings,
        "delivery_cfg": cfg,
        "org_jsonld": org,
        "regular_delivery_hours": _regular_daily_delivery_hours(org),
        "footer_pages": public_fragment(
            "footer_pages", lambda: list(Page.objects.filter(show_in_footer=True).only("slug", "title")), ttl=300
        ),
        "menu_categories": _menu(),
        "campaign": public_fragment("current_campaign", lambda: Campaign.current() or False),
        "coins": coin_balance(user) if user and user.is_authenticated else None,
        "whatsapp_api_on": is_enabled("whatsapp"),
        "ADMIN_URL": settings.ADMIN_URL,
        "SITE_URL": settings.SITE_URL,
    }
