import json
import re
from datetime import date, datetime, timedelta
from xml.etree import ElementTree

from fastapi.testclient import TestClient
from pytest import MonkeyPatch, mark
from sqlalchemy.engine import Engine
from sqlmodel import Session

from app.config import settings
from app.main import ASSET_VERSION, KYIV_TZ, booking_window, current_date
from app.models import CatalogCategory, Product


def test_health(client: TestClient) -> None:
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_search_metadata_and_sitemap_use_the_public_origin(
    client: TestClient, app_db: Engine, monkeypatch: MonkeyPatch,
) -> None:
    origin = "https://optika.example"
    monkeypatch.setattr(settings, "public_base_url", origin)
    with Session(app_db) as session:
        for category, active in [("frames", True), ("contact_lenses", True), ("kids-frames", False)]:
            session.add(Product(category=category, name=f"Test {category}", price_cents=100, is_active=active))
        session.add(CatalogCategory(slug="contact-lenses", name="Контактні лінзи", is_removed=True))
        session.commit()

    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert sitemap.headers["Content-Type"].startswith("application/xml")
    document = ElementTree.fromstring(sitemap.content)
    assert [url.text for url in document.findall(".//{*}loc")] == [
        origin + path for path in ("/", "/booking", "/catalog", "/catalog/frames")
    ]
    assert f"Sitemap: {origin}/sitemap.xml" in client.get("/robots.txt").text
    for path in ("/", "/booking", "/catalog", "/catalog/frames"):
        page = client.get(path, params={"utm_source": "test"})
        assert f'<link rel="canonical" href="{origin}{path}"' in page.text
        assert "X-Robots-Tag" not in page.headers
    for path in ("/cabinet", "/admin", "/api/status", "/catalog/sunglasses", "/catalog/kids-frames"):
        assert client.get(path).headers["X-Robots-Tag"] == "noindex"
    home = client.get("/").text
    structured = re.search(r'<script type="application/ld\+json">(.*?)</script>', home)
    assert structured is not None
    website, business = json.loads(structured[1])["@graph"]
    assert website["url"] == business["url"] == origin + "/"
    assert business["address"]["addressLocality"] == "Дрогобич"
    assert f'tel:{business["telephone"]}' in home


def test_booking_page_renders_booking_form(client: TestClient) -> None:
    response = client.get("/booking")

    assert response.status_code == 200
    assert "Запис на прийом" in response.text
    assert "data-appointment-form" in response.text
    assert "/api/appointments" in response.text
    assert "Перевірка зору" in response.text
    assert "data-service-picker" in response.text
    assert "data-service-option" in response.text
    assert "500 грн" in response.text
    assert "30 хв" in response.text
    assert "Оберіть дату" in response.text
    assert "Коли відкриваються нові дати?" in response.text
    assert "Щодня об 11:00 за Києвом" in response.text
    assert "data-calendar-next" in response.text
    assert "calendar-board" in response.text
    assert "calendar-grid" in response.text
    assert "Оберіть послугу й дату, щоб побачити вільний час." in response.text
    assert "data-time-slots" in response.text
    assert 'name="preferred_date"' in response.text
    assert 'name="preferred_time"' in response.text
    assert 'name="service"' in response.text
    assert 'inputmode="tel"' in response.text
    assert 'href="/cabinet"' in response.text
    assert "booking.js" in response.text
    assert ASSET_VERSION in response.text
    assert "Наприклад" not in response.text


def test_booking_window_releases_new_date_at_11_kyiv() -> None:
    before_release = datetime(2026, 9, 16, 10, 59, tzinfo=KYIV_TZ)
    after_release = datetime(2026, 9, 16, 11, 0, tzinfo=KYIV_TZ)

    assert booking_window(before_release) == (
        date(2026, 9, 16),
        date(2026, 10, 15),
    )
    assert booking_window(after_release) == (
        date(2026, 9, 16),
        date(2026, 10, 16),
    )


def test_api_status_describes_backend_stack(client: TestClient) -> None:
    response = client.get("/api/status")

    assert response.status_code == 200
    assert response.json()["stack"] == ["FastAPI", "SQLModel", "Alembic", "PostgreSQL"]


def test_admin_dashboard_renders_controls(client: TestClient) -> None:
    response = client.get("/admin")

    assert response.status_code == 200
    assert "Адмінпанель" in response.text
    assert "Останні записи" not in response.text
    assert 'id="appointment-diary"' in response.text
    assert 'href="/admin/appointments">Усі записи' in response.text
    assert 'aria-label="Наступний день"' in response.text
    assert "Загальний графік" in response.text
    assert "Послуги" in response.text
    assert "Закриті дати" in response.text


def test_create_and_list_product(client: TestClient) -> None:
    create_response = client.post(
        "/api/products",
        json={
            "category": "frames",
            "name": "Classic frame",
            "description": "Lightweight everyday frame.",
            "price_cents": 120000,
            "currency": "UAH",
            "sort_order": 1,
        },
    )

    assert create_response.status_code == 201
    assert create_response.json()["name"] == "Classic frame"

    list_response = client.get("/api/products")

    assert list_response.status_code == 200
    assert list_response.json()[0]["name"] == "Classic frame"
    category = client.get("/catalog/frames")
    assert category.status_code == 200
    assert "Classic frame" in category.text and "1 200 грн" in category.text
    assert "Classic frame" not in client.get("/catalog/sunglasses").text
    assert client.get("/catalog/unknown").status_code == 404


@mark.parametrize(("service", "expected_status"), [
    ("Консультація офтальмолога", "new"),
    ("Перевірка зору", "confirmed"),
])
def test_create_appointment(client: TestClient, service: str, expected_status: str) -> None:
    preferred_date = current_date() + timedelta(days=1)
    response = client.post(
        "/api/appointments",
        json={
            "name": "Ivan Petrenko",
            "phone": "(098) 000-00-00",
            "email": "ivan@example.com",
            "service": service,
            "preferred_date": preferred_date.isoformat(),
            "preferred_time": "10:00:00",
            "message": "Need a consultation.",
        },
    )

    assert response.status_code == 201
    assert response.json()["status"] == expected_status
    assert response.json()["phone"] == "+380980000000"


def test_create_appointment_rejects_date_outside_booking_window(client: TestClient) -> None:
    _, window_end = booking_window()
    response = client.post(
        "/api/appointments",
        json={
            "name": "Too Late Client",
            "phone": "+380990000000",
            "email": None,
            "service": "Перевірка зору",
            "preferred_date": (window_end + timedelta(days=1)).isoformat(),
            "preferred_time": "10:00:00",
            "message": "",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Запис доступний не більше ніж на 30 днів вперед."


def test_admin_can_add_service_that_booking_page_uses(client: TestClient) -> None:
    response = client.post(
        "/admin/services",
        data={
            "name": "Ремонт окулярів",
            "duration_minutes": "20",
            "price_uah": "300",
            "sort_order": "10",
            "is_active": "on",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303

    booking_page = client.get("/booking")
    assert booking_page.status_code == 200
    assert "Ремонт окулярів" in booking_page.text


def test_admin_can_add_time_slot_that_appears_in_availability(client: TestClient) -> None:
    response = client.post(
        "/admin/time-slots",
        data={
            "start_time": "17:00",
            "end_time": "18:00",
            "sort_order": "20",
            "is_active": "on",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303

    tomorrow = current_date() + timedelta(days=1)
    availability = client.get("/api/availability", params={"preferred_date": tomorrow.isoformat()})
    assert availability.status_code == 200
    assert any(
        slot["start_time"] == "17:00:00" and slot["end_time"] == "18:00:00"
        for slot in availability.json()
    )


def test_closed_date_is_not_available_on_booking_form(client: TestClient) -> None:
    closed_on = current_date() + timedelta(days=3)
    close_response = client.post(
        "/admin/closed-dates",
        data={
            "closed_on": closed_on.isoformat(),
            "reason": "Санітарний день",
        },
        follow_redirects=False,
    )

    assert close_response.status_code == 303

    booking_page = client.get("/booking")
    assert booking_page.status_code == 200
    date_input = booking_page.text.split(f'value="{closed_on.isoformat()}"', 1)[1].split("/>", 1)[0]
    assert "disabled" in date_input
    service = client.get("/api/booking-services").json()[0]["name"]
    calendar = client.get("/api/availability/calendar", params={"service": service}).json()
    assert closed_on.isoformat() not in calendar["dates"]


def test_closed_date_blocks_appointment_booking(client: TestClient) -> None:
    closed_on = current_date() + timedelta(days=5)
    close_response = client.post(
        "/admin/closed-dates",
        data={
            "closed_on": closed_on.isoformat(),
            "reason": "Санітарний день",
        },
        follow_redirects=False,
    )

    assert close_response.status_code == 303

    response = client.post(
        "/api/appointments",
        json={
            "name": "Olena Kovalenko",
            "phone": "+380970000000",
            "email": None,
            "service": "Перевірка зору",
            "preferred_date": closed_on.isoformat(),
            "preferred_time": "09:00:00",
            "message": "",
        },
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "На цю дату запис закритий."


def test_admin_appointments_page_renders_all_appointments(client: TestClient) -> None:
    preferred_date = current_date() + timedelta(days=6)
    create_response = client.post(
        "/api/appointments",
        json={
            "name": "All Records Client",
            "phone": "+380500000000",
            "email": None,
            "service": "Перевірка зору",
            "preferred_date": preferred_date.isoformat(),
            "preferred_time": "09:00:00",
            "message": "",
        },
    )

    assert create_response.status_code == 201

    response = client.get("/admin/appointments")
    assert response.status_code == 200
    assert "Усі записи" in response.text
    assert "All Records Client" in response.text


def test_admin_can_update_appointment_status(client: TestClient) -> None:
    preferred_date = current_date() + timedelta(days=7)
    appointment_response = client.post(
        "/api/appointments",
        json={
            "name": "Serhii Melnyk",
            "phone": "+380630000000",
            "email": None,
            "service": "Консультація офтальмолога",
            "preferred_date": preferred_date.isoformat(),
            "preferred_time": "09:00:00",
            "message": "",
        },
    )
    assert appointment_response.json()["status"] == "new"
    appointment_id = appointment_response.json()["id"]

    update_response = client.post(
        f"/admin/appointments/{appointment_id}/status",
        data={"status": "confirmed"},
        follow_redirects=False,
    )

    assert update_response.status_code == 303

    admin_page = client.get("/admin/appointments")
    assert admin_page.status_code == 200
    assert 'class="status-pill status-confirmed"' in admin_page.text


def test_admin_can_reorder_services(client: TestClient) -> None:
    services = client.get("/api/booking-services").json()
    reversed_ids = [item["id"] for item in reversed(services)]

    response = client.post("/admin/reorder/services", json={"ids": reversed_ids})

    assert response.status_code == 200

    reordered_services = client.get("/api/booking-services").json()
    assert [item["id"] for item in reordered_services] == reversed_ids
    stale = client.post("/admin/reorder/services", json={"ids": reversed_ids[1:]})
    assert stale.status_code == 409
    assert client.get("/api/booking-services").json() == reordered_services


def test_admin_can_reorder_time_slots(client: TestClient) -> None:
    slots = client.get("/api/time-slots").json()
    reversed_ids = [item["id"] for item in reversed(slots)]

    response = client.post("/admin/reorder/time-slots", json={"ids": reversed_ids})

    assert response.status_code == 200

    reordered_slots = client.get("/api/time-slots").json()
    assert [item["id"] for item in reordered_slots] == reversed_ids


def test_editing_seeded_service_and_time_keeps_only_the_edited_versions(client: TestClient) -> None:
    services = client.get("/api/booking-services").json()
    slots = client.get("/api/time-slots").json()
    service, slot = services[0], slots[0]
    assert client.post(
        f"/admin/services/{service['id']}",
        data={"name": "Первинна консультація", "is_active": "on"},
        follow_redirects=False,
    ).status_code == 303
    assert client.post(
        f"/admin/time-slots/{slot['id']}",
        data={"start_time": "09:10", "end_time": slot["end_time"], "is_active": "on"},
        follow_redirects=False,
    ).status_code == 303

    edited_services = client.get("/api/booking-services").json()
    edited_slots = client.get("/api/time-slots").json()
    assert [item["id"] for item in edited_services] == [item["id"] for item in services]
    assert [item["id"] for item in edited_slots] == [item["id"] for item in slots]
    assert edited_services[0]["name"] == "Первинна консультація"
    assert edited_slots[0]["start_time"] == "09:10:00"


def test_cabinet_without_google_offers_guest_booking(client: TestClient) -> None:
    response = client.get("/cabinet")

    assert response.status_code == 200
    assert "Особистий кабінет" in response.text
    assert "Вхід тимчасово недоступний" in response.text
    assert 'href="/booking"' in response.text
    assert 'href="/auth/google"' not in response.text
    assert "/auth/phone/" not in response.text
    for action in ("request", "verify"):
        assert client.post(f"/auth/phone/{action}", data={"phone": "+380501234567"}).status_code == 404


def test_google_login_redirects_to_cabinet_when_not_configured(client: TestClient) -> None:
    response = client.get("/auth/google", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/cabinet?auth_error=google_not_configured"
