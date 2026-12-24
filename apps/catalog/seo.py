from django.utils.translation import gettext_lazy as _

DEMO_CATALOG_COPY = frozenset({
    "starter catalog · demo price. confirm stock and price before launch.",
})


def public_product_copy(value):
    """Suppress only known seed filler; real catalog copy is left untouched."""
    cleaned = " ".join((value or "").split()).casefold()
    return value if cleaned and cleaned not in DEMO_CATALOG_COPY else ""


LANDINGS = {
    "cold-drinks-delivery-rajkot": {
        "title": _("Cold drinks delivery in Rajkot"),
        "intro": _(
            "Browse soft drinks, soda and energy drinks for delivery in Rajkot. Check your address for delivery options, fees and timing."
        ),
        "category": "soft-drinks",
    },
    "juice-home-delivery-rajkot": {
        "title": _("Juice home delivery in Rajkot"),
        "intro": _("Browse juice and fruit drinks for delivery in Rajkot. The product page shows available pack sizes."),
        "category": "juices",
    },
    "lassi-chaas-delivery-rajkot": {
        "title": _("Lassi & chaas delivery in Rajkot"),
        "intro": _("Browse lassi, chaas and flavoured milk for delivery in Rajkot. Check current stock on each product page."),
        "category": "milk-lassi",
    },
    "party-drinks-rajkot": {
        "title": _("Party & wedding drinks supply in Rajkot"),
        "intro": _("Crates and cases for weddings, functions, offices and shops with bulk prices."),
        "category": None,
    },
}
