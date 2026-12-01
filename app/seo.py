from urllib.parse import quote

from fastapi import Request

from app.config import settings

SITE_NAME = "Оптика Тімка"
BUSINESS_CITY = "Дрогобич"
BUSINESS_STREET = "вул. Шевченка, 36"
BUSINESS_ADDRESS = f"{BUSINESS_CITY}, {BUSINESS_STREET}"
BUSINESS_PHONES = ("+380676733002", "+380679250174")
BUSINESS_HOURS = (
    ("Пн–Пт", ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"), "09:00", "19:00"),
    ("Сб–Нд", ("Saturday", "Sunday"), "11:00", "18:00"),
)


def public_url(request: Request, path: str) -> str:
    origin = settings.public_base_url or str(request.base_url).rstrip("/")
    return f"{origin}{path}"


def catalog_path(category: str | None = None) -> str:
    return "/catalog" if category is None else f"/catalog/{quote(category, safe='')}"


def local_business_schema(home_url: str) -> dict:
    business_id = home_url + "#optika"
    return {
        "@context": "https://schema.org",
        "@graph": [
            {"@type": "WebSite", "url": home_url, "name": SITE_NAME},
            {
                "@type": "Store",
                "@id": business_id,
                "name": SITE_NAME,
                "url": home_url,
                "telephone": BUSINESS_PHONES[0],
                "address": {
                    "@type": "PostalAddress",
                    "streetAddress": BUSINESS_STREET,
                    "addressLocality": BUSINESS_CITY,
                    "addressCountry": "UA",
                },
                "openingHoursSpecification": [
                    {"@type": "OpeningHoursSpecification", "dayOfWeek": days, "opens": opens, "closes": closes}
                    for _, days, opens, closes in BUSINESS_HOURS
                ],
            },
        ],
    }
