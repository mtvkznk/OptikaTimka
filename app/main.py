import base64
import hashlib
import logging
import re
import secrets
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import and_, delete, func, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import diary_commands
from app.admin_audit import AUDIT_LABELS, add_admin_audit
from app.admin_changes import (
    AdminChanges,
    apply_admin_changes,
    schedule_for_admin,
    service_schedule_version,
)
from app.booking import (
    BookingCalendar,
    BookingTime,
    Interval,
    available_booking_calendar,
    available_start_minutes,
    available_starts,
    blocked_intervals,
    booking_start_fits,
    check_booking_overlap,
    first_future_minute,
    get_active_time_slots,
    lock_booking_writes,
    minute_of,
    occupied_interval,
    occupied_intervals,
    service_is_closed,
    weekday_schedules_by_service,
    weekly_working_intervals,
    working_intervals,
)
from app.catalog import (
    DEFAULT_CATEGORIES,
    active_products,
    category_names,
    category_records,
    product_category,
    public_products,
    visible_category,
)
from app.config import settings
from app.database import get_session
from app.diary_commands import (
    appointment_belongs_to_service,
    bookable_weekdays,
    diary_service,
    diary_slot_from_form,
    find_diary_day,
    form_date,
    form_int,
    form_time,
    format_date,
    format_minute,
    format_time,
    get_active_services,
    service_working_intervals,
)
from app.models import (
    ALL_WEEKDAYS,
    AdminAuditEvent,
    AnalyticsEvent,
    AnalyticsEventCreate,
    AnalyticsEventRead,
    Appointment,
    AppointmentCreate,
    AppointmentRead,
    AppointmentStatus,
    AvailableTimeSlot,
    AvailableTimeSlotCreate,
    AvailableTimeSlotRead,
    BookingService,
    BookingServiceCreate,
    BookingServiceRead,
    CatalogCategory,
    ClosedDate,
    ClosedDateCreate,
    ClosedDateRead,
    ContentBlock,
    ContentBlockRead,
    Customer,
    CustomerSession,
    Product,
    ProductCreate,
    ProductPhoto,
    ProductRead,
    ServiceClosedDate,
    ServiceSchedule,
    TelegramAccount,
    utc_now,
)
from app.product_photos import product_photo_url
from app.security import (
    GOOGLE_SESSION_PREFIX,
    SESSION_COOKIE_NAME,
    CanonicalHostMiddleware,
    PathOnlyAccessLog,
    SecurityMiddleware,
    cookie_name,
    get_customer_by_session,
    hash_session_token,
    is_google_admin,
    production,
    rate_limit,
    read_form_data,
    require_admin,
)
from app.seo import (
    BUSINESS_ADDRESS,
    BUSINESS_HOURS,
    BUSINESS_PHONES,
    SITE_NAME,
    catalog_path,
    local_business_schema,
    public_url,
)
from app.telegram_refresh import lifespan as telegram_lifespan
from app.validation import normalize_email

IS_PRODUCTION = settings.environment == "production"
if IS_PRODUCTION:
    logging.getLogger("uvicorn.access").addFilter(PathOnlyAccessLog())
app = FastAPI(
    title=settings.app_name,
    lifespan=telegram_lifespan,
    docs_url=None if IS_PRODUCTION else "/docs",
    redoc_url=None if IS_PRODUCTION else "/redoc",
    openapi_url=None if IS_PRODUCTION else "/openapi.json",
)
allowed_hosts = ["localhost", "127.0.0.1", "[::1]"]
if not IS_PRODUCTION:
    allowed_hosts.append("testserver")
if settings.public_base_url:
    allowed_hosts.append(urlsplit(settings.public_base_url).hostname)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=allowed_hosts)
app.add_middleware(CanonicalHostMiddleware)
app.add_middleware(SecurityMiddleware)
admin_router = APIRouter(prefix="/admin", dependencies=[Depends(require_admin)])
app.mount("/static", StaticFiles(directory="app/static"), name="static")
templates = Jinja2Templates(directory="app/templates")
templates.env.globals.update(
    site_name=SITE_NAME,
    business_address=BUSINESS_ADDRESS,
    business_hours=BUSINESS_HOURS,
    business_phones=BUSINESS_PHONES,
)
SessionDep = Annotated[Session, Depends(get_session)]
FormDataDep = Annotated[dict[str, str], Depends(read_form_data)]


@app.exception_handler(IntegrityError)
async def integrity_error(request: Request, exc: IntegrityError) -> JSONResponse:
    return JSONResponse(
        {"detail": "Цей час уже зайнятий або такі дані вже існують. Оновіть сторінку."},
        status_code=409,
    )


@app.exception_handler(RequestValidationError)
async def request_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    # Keep field locations for the forms, without echoing the submitted values.
    return JSONResponse(
        {"detail": [
            {key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()
        ]},
        status_code=422,
    )


DEFAULT_SERVICES = [
    {
        "name": "Консультація офтальмолога",
        "duration_minutes": 30,
        "price_uah": 500,
        "sort_order": 1,
    },
    {
        "name": "Перевірка зору",
        "duration_minutes": 30,
        "price_uah": 400,
        "sort_order": 2,
    },
    {
        "name": "Підбір окулярів",
        "duration_minutes": 45,
        "price_uah": 600,
        "sort_order": 3,
    },
    {
        "name": "Підбір контактних лінз",
        "duration_minutes": 30,
        "price_uah": 500,
        "sort_order": 4,
    },
]

DEFAULT_TIME_SLOTS = [
    {"start_time": time(9, 0), "end_time": time(10, 0), "sort_order": 1},
    {"start_time": time(10, 0), "end_time": time(11, 0), "sort_order": 2},
    {"start_time": time(11, 0), "end_time": time(12, 0), "sort_order": 3},
    {"start_time": time(12, 0), "end_time": time(13, 0), "sort_order": 4},
    {"start_time": time(14, 0), "end_time": time(15, 0), "sort_order": 5},
    {"start_time": time(15, 0), "end_time": time(16, 0), "sort_order": 6},
    {"start_time": time(16, 0), "end_time": time(17, 0), "sort_order": 7},
]

STATUS_OPTIONS = [
    {"value": AppointmentStatus.new.value, "label": "Новий"},
    {"value": AppointmentStatus.confirmed.value, "label": "Підтверджено"},
    {"value": AppointmentStatus.canceled.value, "label": "Скасовано"},
]

STATUS_LABELS = {option["value"]: option["label"] for option in STATUS_OPTIONS}
KYIV_TZ = ZoneInfo("Europe/Kyiv")
BOOKING_MAX_DAYS_AHEAD = 30
BOOKING_DAILY_RELEASE_TIME = time(11, 0)
ASSET_VERSION = "20261127-booking-available-dates"
ADMIN_ASSET_VERSION = "20261127-notebook-inline-contact"
LANDING_ASSET_VERSION = "20261127-brand-three-lines"
OAUTH_STATE_COOKIE_NAME = "optika_oauth_state"
OAUTH_VERIFIER_COOKIE_NAME = "optika_oauth_verifier"
SESSION_TTL_DAYS = 30
MONTH_TITLE_LABELS = {
    1: "Січень",
    2: "Лютий",
    3: "Березень",
    4: "Квітень",
    5: "Травень",
    6: "Червень",
    7: "Липень",
    8: "Серпень",
    9: "Вересень",
    10: "Жовтень",
    11: "Листопад",
    12: "Грудень",
}
WEEKDAY_LABELS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Нд"]
WEEKDAY_NAMES = ["Понеділок", "Вівторок", "Середа", "Четвер", "П’ятниця", "Субота", "Неділя"]


class ReorderPayload(BaseModel):
    ids: list[Annotated[int, Field(gt=0)]] = Field(min_length=1, max_length=1000)


def google_auth_enabled() -> bool:
    return bool(settings.google_client_id and settings.google_client_secret)


def ensure_seed_data(session: Session) -> None:
    # Defaults initialize empty tables. Administrators own their contents after that.
    has_services, has_slots = session.exec(select(
        select(BookingService.id).exists(),
        select(AvailableTimeSlot.id).exists(),
    )).one()
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    if not has_services:
        session.execute(
            insert(BookingService)
            .values(DEFAULT_SERVICES)
            .on_conflict_do_nothing(
                index_elements=[BookingService.name],
            )
        )
    if not has_slots:
        session.execute(
            insert(AvailableTimeSlot)
            .values(DEFAULT_TIME_SLOTS)
            .on_conflict_do_nothing(
                index_elements=[AvailableTimeSlot.start_time],
            )
        )
    if not (has_services and has_slots):
        session.commit()


def get_booking_service(session: Session, name: str) -> BookingService:
    service = session.exec(
        select(BookingService).where(BookingService.name == name, BookingService.is_active)
    ).first()
    if service is None:
        raise HTTPException(400, "Ця послуга недоступна для запису.")
    return service


def count_rows(session: Session, model: type[Any], *conditions: Any) -> int:
    statement = select(func.count()).select_from(model)
    for condition in conditions:
        statement = statement.where(condition)
    return int(session.exec(statement).one())


def kyiv_now() -> datetime:
    return datetime.now(KYIV_TZ)


def current_date() -> date:
    return kyiv_now().date()


def booking_window(now: datetime | None = None) -> tuple[date, date]:
    now_kyiv = kyiv_now() if now is None else now.astimezone(KYIV_TZ)
    today = now_kyiv.date()
    release_anchor = (
        today if now_kyiv.time() >= BOOKING_DAILY_RELEASE_TIME else today - timedelta(days=1)
    )
    return today, release_anchor + timedelta(days=BOOKING_MAX_DAYS_AHEAD)


def build_appointment_rows(appointments: list[Appointment]) -> list[dict[str, Any]]:
    rows = []
    for appointment in appointments:
        value = appointment.status
        key = value.value if isinstance(value, AppointmentStatus) else str(value)
        rows.append({
            "appointment": appointment,
            "status_value": key,
            "status_label": STATUS_LABELS.get(key, key),
        })
    return rows


def next_month(value: date) -> date:
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def build_booking_calendar(
    today: date, window_end: date,
) -> list[dict[str, Any]]:
    months: list[dict[str, Any]] = []
    month_start = date(today.year, today.month, 1)

    while month_start <= window_end:
        following_month = next_month(month_start)
        days = []
        cursor = month_start

        while cursor < following_month:
            days.append(
                {
                    "value": cursor.isoformat(),
                    "label": format_date(cursor),
                    "day": str(cursor.day),
                    "is_in_window": today <= cursor <= window_end,
                    "is_today": cursor == today,
                }
            )

            cursor += timedelta(days=1)

        months.append(
            {
                "title": f"{MONTH_TITLE_LABELS[month_start.month]} {month_start.year}",
                "offset": month_start.weekday(),
                "days": days,
            }
        )
        month_start = following_month

    return months


def admin_return_url(form_data: dict[str, str], fallback: str = "/admin#appointments") -> str:
    return_to = form_data.get("return_to", fallback)
    try:
        parsed = urlsplit(return_to)
    except ValueError:
        return fallback
    if parsed.scheme or parsed.netloc or parsed.path not in {"/admin", "/admin/appointments"}:
        return fallback
    return return_to


def apply_sort_order(session: Session, model: type[Any], ids: list[int]) -> None:
    items = {item.id: item for item in session.exec(select(model)).all()}
    if len(ids) != len(items) or set(ids) != items.keys():
        raise HTTPException(409, "Список змінився. Оновіть сторінку й повторіть дію.")
    for order, item_id in enumerate(ids, start=1):
        item = items[item_id]
        item.sort_order = order
        item.updated_at = utc_now()
        session.add(item)

    session.commit()


def appointment_diary(
    session: Session, requested_day: date, service: BookingService | None,
    week: list[list[Interval]], closed_days: set[date], *, now: datetime, window_end: date,
    moving: Appointment | None = None,
) -> dict[str, Any]:
    context = {"service": service, "date": None, "moving": moving}
    if service is None:
        return context
    duration = moving.duration_minutes if moving is not None else service.duration_minutes
    weekdays = bookable_weekdays(service, week, duration=duration)
    if not weekdays:
        return context

    today = now.date()
    home_day = find_diary_day(weekdays, closed_days, today)
    day = home_day if requested_day == today else find_diary_day(weekdays, closed_days, requested_day)
    if day is None:
        day = find_diary_day(weekdays, closed_days, requested_day, step=-1, include_day=False)
    if day is None:
        return context

    context.update({
        "date": day,
        "weekday": WEEKDAY_NAMES[day.weekday()],
        "previous": find_diary_day(weekdays, closed_days, day, step=-1, include_day=False),
        "next": find_diary_day(weekdays, closed_days, day, include_day=False),
        "home_day": home_day,
        "online_not_yet_open": day > window_end,
        "return_url": f"/admin?day={day.isoformat()}#appointment-diary",
        "move_query": "&" + urlencode({
            "move": moving.id, "move_version": moving.updated_at.isoformat(),
        }) if moving is not None else "",
    })

    appointments = list(session.exec(
        select(Appointment)
        .where(Appointment.status != AppointmentStatus.canceled, Appointment.preferred_date == day)
        .order_by(Appointment.preferred_time, Appointment.id)
    ))
    intervals = week[day.weekday()]
    starts = {minute for start, end in intervals for minute in range(start, end, duration)}
    blocks = blocked_intervals(session, service.id, day)
    block_starts = {start for start, _ in blocks}
    starts.update(block_starts)
    timed = []
    untimed = []
    for appointment in appointments:
        starts_at = appointment.preferred_time
        doctor = appointment_belongs_to_service(appointment, service)
        if starts_at is None:
            if doctor:
                untimed.append(appointment)
            continue
        start, end = occupied_interval(starts_at, appointment.duration_minutes)
        starts.add(start)
        timed.append((start, end, doctor, appointment))

    earliest = first_future_minute(day, now)
    available = set(available_start_minutes(
        intervals,
        blocks + [(s, e) for s, e, _, visit in timed if moving is None or visit.id != moving.id],
        duration, earliest,
    ))
    if moving is not None and moving.preferred_date == day and moving.preferred_time is not None:
        available.discard(minute_of(moving.preferred_time))
    rows = []
    for start in sorted(starts):
        appointments_here = [appointment for s, _, doctor, appointment in timed if doctor and s == start]
        doctor_occupied = any(s <= start < e and doctor for s, e, doctor, _ in timed)
        other_occupied = any(s <= start < e and not doctor for s, e, doctor, _ in timed)
        rows.append({
            "start": format_minute(start),
            "visits": build_appointment_rows(appointments_here),
            "doctor_occupied": doctor_occupied,
            "other_occupied": other_occupied,
            "can_reopen": start in block_starts,
            "is_blocked": any(lo <= start < hi for lo, hi in blocks),
            "is_past": start < earliest,
            "can_book": moving is None and start in available,
            "can_move": moving is not None and start in available,
        })
    return {**context, "rows": rows, "untimed": build_appointment_rows(untimed), "has_available": bool(available)}


def admin_context(
    session: Session, request: Request, diary_day: date | None = None,
    *, move_id: int | None = None, move_version: str | None = None,
) -> dict[str, Any]:
    ensure_seed_data(session)
    now = kyiv_now()
    today, window_end = booking_window(now)

    services = get_active_services(session)
    records = category_records(session)
    closed_dates = list(
        session.exec(select(ClosedDate).order_by(ClosedDate.closed_on, ClosedDate.id)).all()
    )
    default_intervals = working_intervals(get_active_time_slots(session))
    service_ids = [service.id for service in services]
    schedules = {
        row.service_id: row for row in session.exec(
            select(ServiceSchedule).where(ServiceSchedule.service_id.in_(service_ids))
        )
    }
    weekday_schedules = weekday_schedules_by_service(session, service_ids)
    service_closed_days: dict[int, dict[str, Any]] = {}
    for item in session.exec(
        select(ServiceClosedDate).where(ServiceClosedDate.service_id.in_(service_ids))
    ):
        service_closed_days.setdefault(item.service_id, {})[item.closed_on.isoformat()] = {
            "id": item.id, "version": item.updated_at.isoformat(), "reason": item.reason,
        }
    service = diary_service(services)
    moving = session.get(Appointment, move_id) if move_id is not None else None
    move_error = None
    if move_id is not None:
        if (
            moving is None or service is None or not appointment_belongs_to_service(moving, service)
            or moving.status == AppointmentStatus.canceled
        ):
            moving = None
            move_error = "Цей запис більше недоступний для перенесення."
        elif move_version is not None and move_version != moving.updated_at.isoformat():
            moving = None
            move_error = "Запис змінився. Перевірте його й натисніть «Перенести» ще раз."
    day = diary_day or today
    diary_week = []
    diary_closed_days = {item.closed_on for item in closed_dates}
    if service is not None:
        diary_week = weekly_working_intervals(
            default_intervals, schedules.get(service.id), weekday_schedules.get(service.id, {}),
        )
        diary_closed_days.update(map(date.fromisoformat, service_closed_days.get(service.id, {})))

    return {
        "request": request,
        "app_name": settings.app_name,
        "admin_asset_version": ADMIN_ASSET_VERSION,
        "today": today,
        "diary": appointment_diary(
            session, day, service, diary_week, diary_closed_days, now=now, window_end=window_end,
            moving=moving,
        ),
        "move_error": move_error,
        "services": services,
        "weekdays": [(1 << index, label) for index, label in enumerate(WEEKDAY_LABELS)],
        "weekday_names": WEEKDAY_NAMES,
        "inherited_schedule_version": service_schedule_version(None),
        "all_weekdays": ALL_WEEKDAYS,
        "categories": {
            slug: {
                "name": row.name if row is not None else DEFAULT_CATEGORIES[slug],
                "version": row.updated_at.isoformat() if row is not None else "",
            }
            for slug, row in records.items()
            if row is None or not row.is_removed
        },
        "removed_categories": {
            slug: row for slug, row in records.items()
            if row is not None and row.is_removed and not row.is_purged
        },
        "products": session.exec(active_products()).all(),
        "product_price": lambda product: Decimal(product.price_cents).scaleb(-2),
        "catalog_image": catalog_image,
        "work_schedule": schedule_for_admin(default_intervals),
        "service_availability": {
            service.id: {
                "schedule": schedule_for_admin(
                    schedules[service.id].intervals if service.id in schedules else [],
                ),
                "custom": service.id in schedules,
                "version": service_schedule_version(schedules.get(service.id)),
                "weekday_schedules": {
                    day: {
                        "schedule": schedule_for_admin(row.intervals),
                        "version": service_schedule_version(row),
                    }
                    for day, row in weekday_schedules.get(service.id, {}).items()
                },
                "closed_days": service_closed_days.get(service.id, {}),
            }
            for service in services
        },
        "closed_days": {
            item.closed_on.isoformat(): {
                "id": item.id, "version": item.updated_at.isoformat(), "reason": item.reason,
            }
            for item in closed_dates
        },
        "status_options": STATUS_OPTIONS,
        "format_date": format_date,
        "format_time": format_time,
    }


def appointments_context(
    session: Session,
    request: Request,
    page: int,
    q: str,
    visit_date: date | None,
    status_filter: AppointmentStatus | Literal[""],
) -> dict[str, Any]:
    filters = {}
    conditions = []
    if q:
        filters["q"] = q
        conditions.append(
            or_(
                Appointment.name.icontains(q, autoescape=True),
                Appointment.phone.icontains(q, autoescape=True),
                Appointment.phone_normalized.icontains(q, autoescape=True),
            )
        )
    if visit_date:
        filters["day"] = visit_date.isoformat()
        conditions.append(Appointment.preferred_date == visit_date)
    if status_filter:
        filters["status"] = status_filter.value
        conditions.append(Appointment.status == status_filter)

    total = count_rows(session, Appointment, *conditions)
    pages = max(1, (total + 49) // 50)
    page = min(page, pages)
    appointments = list(
        session.exec(
            select(Appointment)
            .where(*conditions)
            .order_by(Appointment.created_at.desc(), Appointment.id.desc())
            .offset((page - 1) * 50)
            .limit(50)
        ).all()
    )

    query = urlencode(filters)
    path = "/admin/appointments"
    current_query = urlencode({**filters, **({"page": page} if page > 1 else {})})
    return {
        "request": request,
        "app_name": settings.app_name,
        "admin_asset_version": ADMIN_ASSET_VERSION,
        "status_options": STATUS_OPTIONS,
        "appointment_rows": build_appointment_rows(appointments),
        "total_appointments": total,
        "appointment_return_url": f"{path}?{current_query}" if current_query else path,
        "filter_values": filters,
        "pagination_query": f"&{query}" if query else "",
        "page": page,
        "pages": pages,
        "format_date": format_date,
        "format_time": format_time,
    }


def validated_form(model: type[Any], values: dict[str, Any]) -> Any:
    try:
        return model.model_validate(values)
    except ValidationError as exc:
        raise HTTPException(422, "Перевірте значення та довжину полів форми.") from exc


def issue_customer_session(
    customer: Customer,
    session: Session,
    response: RedirectResponse,
    request: Request,
) -> None:
    revoke_customer_session(request, session)
    session.execute(delete(CustomerSession).where(CustomerSession.expires_at < utc_now()))
    token = GOOGLE_SESSION_PREFIX + secrets.token_urlsafe(32)
    session.add(
        CustomerSession(
            customer_id=customer.id or 0,
            token_hash=hash_session_token(token),
            expires_at=utc_now() + timedelta(days=SESSION_TTL_DAYS),
        )
    )
    session.commit()
    response.set_cookie(
        cookie_name(SESSION_COOKIE_NAME),
        token,
        max_age=SESSION_TTL_DAYS * 24 * 60 * 60,
        httponly=True,
        secure=production(),
        samesite="lax",
    )


def revoke_customer_session(request: Request, session: Session) -> None:
    token = request.cookies.get(cookie_name(SESSION_COOKIE_NAME), "")
    if 0 < len(token) <= 128:
        session.execute(
            delete(CustomerSession).where(CustomerSession.token_hash == hash_session_token(token))
        )


def upsert_google_customer(session: Session, profile: dict[str, Any]) -> Customer:
    google_sub = str(profile.get("sub") or "")
    email = normalize_email(str(profile.get("email") or ""))
    name = str(profile.get("name") or "").strip()[:160]
    if (
        not google_sub
        or len(google_sub) > 255
        or not email
        or len(email) > 255
        or profile.get("email_verified") is not True
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Google не повернув профіль."
        )

    customer = session.exec(select(Customer).where(Customer.google_sub == google_sub)).first()
    email_customer = session.exec(select(Customer).where(Customer.email == email)).first()
    if customer is None and email_customer is not None and email_customer.email_verified:
        if email_customer.google_sub and email_customer.google_sub != google_sub:
            raise HTTPException(409, "Не вдалося підтвердити обліковий запис.")
        customer = email_customer
    if email_customer is not None and email_customer is not customer:
        if email_customer.email_verified:
            raise HTTPException(409, "Не вдалося підтвердити обліковий запис.")
        email_customer.email = None
        session.add(email_customer)
        session.flush()

    if customer is None:
        customer = Customer(google_sub=google_sub, email=email, name=name)
    else:
        customer.google_sub = customer.google_sub or google_sub
        customer.email = email
        if name:
            customer.name = name

    customer.email_verified = True
    customer.last_login_at = utc_now()
    customer.updated_at = utc_now()
    session.add(customer)
    session.commit()
    session.refresh(customer)
    return customer


def customer_appointment_filter(customer: Customer) -> Any:
    verified_contacts = []
    if customer.phone_verified and customer.phone:
        verified_contacts.append(Appointment.phone_normalized == customer.phone)
    if customer.email_verified and customer.email:
        verified_contacts.append(Appointment.email_normalized == customer.email)
    owned = Appointment.customer_id == customer.id
    if verified_contacts:
        return or_(owned, and_(Appointment.customer_id.is_(None), or_(*verified_contacts)))
    return owned


def customer_appointments(customer: Customer, session: Session, page: int = 1) -> list[Appointment]:
    return list(
        session.exec(
            select(Appointment)
            .where(customer_appointment_filter(customer))
            .order_by(Appointment.created_at.desc(), Appointment.id.desc())
            .offset((page - 1) * 50)
            .limit(50)
        ).all()
    )


def cabinet_context(
    request: Request,
    session: Session,
    customer: Customer | None,
    *,
    auth_error: str = "",
    page: int = 1,
) -> dict[str, Any]:
    appointment_rows = []
    total = (
        count_rows(session, Appointment, customer_appointment_filter(customer)) if customer else 0
    )
    pages = max(1, (total + 49) // 50)
    page = min(page, pages)
    if customer is not None:
        appointment_rows = build_appointment_rows(customer_appointments(customer, session, page))

    return {
        "request": request,
        "app_name": settings.app_name,
        "asset_version": ASSET_VERSION,
        "customer": customer,
        "is_admin": is_google_admin(customer),
        "appointment_rows": appointment_rows,
        "format_date": format_date,
        "format_time": format_time,
        "google_enabled": google_auth_enabled(),
        "telegram_enabled": settings.telegram_enabled and is_google_admin(customer),
        "telegram_account": session.get(TelegramAccount, customer.id) if is_google_admin(customer) else None,
        "telegram_bot_username": settings.telegram_bot_username,
        "auth_error": auth_error,
        "pagination_path": "/cabinet",
        "page": page,
        "pages": pages,
    }


def google_redirect_uri(request: Request) -> str:
    if settings.google_redirect_uri:
        return settings.google_redirect_uri
    if settings.public_base_url:
        return f"{settings.public_base_url}/auth/google/callback"
    return str(request.url_for("google_callback"))


def exchange_google_code(request: Request, code: str) -> dict[str, Any]:
    token_payload = {
        "code": code,
        "client_id": settings.google_client_id or "",
        "client_secret": (
            settings.google_client_secret.get_secret_value()
            if settings.google_client_secret
            else ""
        ),
        "redirect_uri": google_redirect_uri(request),
        "grant_type": "authorization_code",
        "code_verifier": request.cookies.get(cookie_name(OAUTH_VERIFIER_COOKIE_NAME), ""),
    }
    try:
        with httpx.Client(timeout=10, follow_redirects=False) as client:
            response = client.post("https://oauth2.googleapis.com/token", data=token_payload)
            response.raise_for_status()
            token_data = response.json()
            access_token = token_data.get("access_token")
            if not isinstance(access_token, str) or not access_token:
                raise ValueError("Missing access token")
            response = client.get(
                "https://openidconnect.googleapis.com/v1/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            response.raise_for_status()
            profile = response.json()
            if not isinstance(profile, dict):
                raise TypeError("Invalid profile")
            return profile
    except (httpx.HTTPError, ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Не вдалося увійти через Google. Спробуйте ще раз.",
        ) from exc


@app.get("/", response_class=HTMLResponse)
def root(request: Request, session: SessionDep) -> HTMLResponse:
    canonical_url = public_url(request, "/")
    return templates.TemplateResponse(
        request, "index.html",
        {
            "landing_version": LANDING_ASSET_VERSION,
            "categories": category_names(session),
            "canonical_url": canonical_url,
            "business_schema": local_business_schema(canonical_url),
        },
    )


@app.api_route("/robots.txt", methods=["GET", "HEAD"], include_in_schema=False)
def robots(request: Request) -> PlainTextResponse:
    sitemap_url = public_url(request, "/sitemap.xml")
    return PlainTextResponse(f"User-agent: *\nDisallow:\n\nSitemap: {sitemap_url}\n")


@app.api_route("/sitemap.xml", methods=["GET", "HEAD"], include_in_schema=False)
def sitemap(request: Request, session: SessionDep) -> Response:
    paths = ["/", "/booking"]
    stocked_categories = set(session.exec(
        select(product_category()).where(Product.is_active, visible_category()).distinct()
    ))
    if stocked_categories:
        paths.append(catalog_path())
        paths.extend(catalog_path(category) for category in category_names(session) if category in stocked_categories)
    return templates.TemplateResponse(
        request, "sitemap.xml", {"urls": [public_url(request, path) for path in paths]},
        media_type="application/xml",
    )


@app.get("/booking", response_class=HTMLResponse)
def booking_page(request: Request, session: SessionDep) -> HTMLResponse:
    ensure_seed_data(session)
    today, window_end = booking_window()
    services = get_active_services(session)
    doctor = diary_service(services)

    return templates.TemplateResponse(
        request,
        "booking.html",
        {
            "app_name": settings.app_name,
            "asset_version": ASSET_VERSION,
            "canonical_url": public_url(request, "/booking"),
            "services": services,
            "confirmation_service_id": doctor.id if doctor is not None else None,
            "booking_months": build_booking_calendar(today, window_end),
            "weekday_labels": WEEKDAY_LABELS,
            "offer_google_sign_in": (
                google_auth_enabled() and get_customer_by_session(request, session) is None
            ),
        },
    )


@app.get("/catalog", response_class=HTMLResponse)
@app.get("/catalog/{category}", response_class=HTMLResponse)
def catalog_page(request: Request, session: SessionDep, category: str | None = None) -> HTMLResponse:
    categories = category_names(session)
    statement = public_products()
    if category is not None:
        if category not in categories:
            raise HTTPException(404, "Категорію каталогу не знайдено.")
        statement = statement.where(product_category() == category)
    products = session.exec(statement).all()
    return templates.TemplateResponse(
        request, "catalog.html",
        {
            "landing_version": LANDING_ASSET_VERSION,
            "categories": categories,
            "category": category,
            "heading": categories.get(category, "Каталог"),
            "products": products,
            "canonical_url": public_url(request, catalog_path(category)),
            "catalog_image": catalog_image,
            "catalog_price": catalog_price,
        },
        headers=None if products else {"X-Robots-Tag": "noindex"},
    )


def catalog_image(product: Product, *, admin: bool = False) -> str | None:
    url = product.image_url
    if url == product_photo_url(product.id):
        return "/admin" + url if admin else url
    if url and re.fullmatch(
        r"/static/[A-Za-z0-9_/-]+\.(?:png|jpe?g|webp|avif|gif)", url, re.IGNORECASE,
    ):
        return url
    return None


def photo_response(jpeg: bytes | None) -> Response:
    if jpeg is None:
        raise HTTPException(404, "Фото не знайдено.")
    return Response(content=jpeg, media_type="image/jpeg")


@app.get("/catalog/photos/{product_id}.jpg", response_class=Response)
def public_catalog_photo(request: Request, product_id: int, session: SessionDep) -> Response:
    jpeg = session.exec(
        select(ProductPhoto.jpeg).join(Product)
        .where(ProductPhoto.product_id == product_id, Product.is_active, visible_category())
    ).first()
    response = photo_response(jpeg)
    etag = f'"{hashlib.sha256(response.body).hexdigest()}"'
    headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
    candidates = request.headers.get("if-none-match", "").split(",")
    if any(tag.strip().removeprefix("W/") in {etag, "*"} for tag in candidates):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return response


@admin_router.get("/catalog/photos/{product_id}.jpg", response_class=Response)
def admin_catalog_photo(product_id: int, session: SessionDep) -> Response:
    photo = session.get(ProductPhoto, product_id)
    return photo_response(photo.jpeg if photo else None)


def catalog_price(product: Product) -> str:
    if not product.price_cents:
        return "Ціну уточнюйте"
    whole, fraction = divmod(product.price_cents, 100)
    amount = f"{whole:,}".replace(",", " ")
    if fraction:
        amount += f",{fraction:02d}"
    currency = "грн" if product.currency == "UAH" else product.currency
    return f"{amount} {currency}"


@app.get("/cabinet", response_class=HTMLResponse)
def cabinet(
    request: Request,
    session: SessionDep,
    page: Annotated[int, Query(ge=1, le=100_000)] = 1,
) -> HTMLResponse:
    auth_error = ""
    if request.query_params.get("auth_error") == "google_not_configured":
        auth_error = "Google-вхід тимчасово недоступний. Спробуйте пізніше."
    elif request.query_params.get("auth_error") == "google_failed":
        auth_error = "Не вдалося увійти через Google. Спробуйте ще раз."

    customer = get_customer_by_session(request, session)
    return templates.TemplateResponse(
        request,
        "cabinet.html",
        cabinet_context(request, session, customer, auth_error=auth_error, page=page),
    )


@app.get("/auth/google")
def google_login(request: Request) -> RedirectResponse:
    if not google_auth_enabled():
        return RedirectResponse(
            url="/cabinet?auth_error=google_not_configured",
            status_code=status.HTTP_303_SEE_OTHER,
        )

    state = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    params = urlencode(
        {
            "client_id": settings.google_client_id,
            "redirect_uri": google_redirect_uri(request),
            "response_type": "code",
            "scope": "openid email profile",
            "state": state,
            "code_challenge": challenge.decode(),
            "code_challenge_method": "S256",
            "access_type": "online",
            "prompt": "select_account",
        }
    )
    response = RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}")
    response.set_cookie(
        cookie_name(OAUTH_STATE_COOKIE_NAME),
        state,
        max_age=10 * 60,
        httponly=True,
        secure=production(),
        samesite="lax",
    )
    response.set_cookie(
        cookie_name(OAUTH_VERIFIER_COOKIE_NAME),
        verifier,
        max_age=10 * 60,
        httponly=True,
        secure=production(),
        samesite="lax",
    )
    return response


@app.get("/auth/google/callback", name="google_callback")
def google_callback(request: Request, session: SessionDep) -> RedirectResponse:
    state = request.query_params.get("state", "")
    expected_state = request.cookies.get(cookie_name(OAUTH_STATE_COOKIE_NAME), "")
    verifier = request.cookies.get(cookie_name(OAUTH_VERIFIER_COOKIE_NAME), "")
    code = request.query_params.get("code", "")
    response = RedirectResponse("/cabinet?auth_error=google_failed", status_code=303)
    if (
        google_auth_enabled()
        and state
        and code
        and 43 <= len(verifier) <= 128
        and secrets.compare_digest(state.encode(), expected_state.encode())
    ):
        try:
            profile = exchange_google_code(request, code)
            customer = upsert_google_customer(session, profile)
            response = RedirectResponse(url="/cabinet", status_code=status.HTTP_303_SEE_OTHER)
            issue_customer_session(customer, session, response, request)
        except (HTTPException, IntegrityError):
            session.rollback()
            response = RedirectResponse("/cabinet?auth_error=google_failed", status_code=303)
    for name in (OAUTH_STATE_COOKIE_NAME, OAUTH_VERIFIER_COOKIE_NAME):
        response.delete_cookie(
            cookie_name(name),
            secure=production(),
            httponly=True,
            samesite="lax",
        )
    return response


@app.post("/auth/logout")
def logout(request: Request, session: SessionDep) -> RedirectResponse:
    revoke_customer_session(request, session)
    session.commit()
    response = RedirectResponse(url="/cabinet", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(
        cookie_name(SESSION_COOKIE_NAME), secure=production(), httponly=True, samesite="lax",
    )
    return response


@admin_router.get("", response_class=HTMLResponse)
def admin(
    request: Request,
    session: SessionDep,
    day: date | None = None,
    move: Annotated[int | None, Query(ge=1, le=2_147_483_647)] = None,
    move_version: Annotated[str | None, Query(max_length=48)] = None,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "admin.html", admin_context(session, request, day, move_id=move, move_version=move_version),
    )


@admin_router.get("/appointments", response_class=HTMLResponse)
def admin_appointments(
    request: Request,
    session: SessionDep,
    page: Annotated[int, Query(ge=1, le=100_000)] = 1,
    q: Annotated[str, Query(max_length=120)] = "",
    day: Annotated[str, Query(max_length=10)] = "",
    status_filter: Annotated[AppointmentStatus | Literal[""], Query(alias="status")] = "",
) -> HTMLResponse:
    visit_date = form_date({"day": day}, "day") if day else None
    return templates.TemplateResponse(
        request,
        "admin_appointments.html",
        appointments_context(session, request, page, q.strip(), visit_date, status_filter),
    )


@admin_router.get("/audit", response_class=HTMLResponse)
def admin_audit(
    request: Request, session: SessionDep, page: Annotated[int, Query(ge=1, le=100_000)] = 1,
) -> HTMLResponse:
    page_size = 50
    pages = max(1, (count_rows(session, AdminAuditEvent) + page_size - 1) // page_size)
    page = min(page, pages)
    events = session.exec(
        select(AdminAuditEvent).order_by(AdminAuditEvent.created_at.desc(), AdminAuditEvent.id.desc())
        .offset((page - 1) * page_size).limit(page_size)
    ).all()
    return templates.TemplateResponse(request, "admin_audit.html", {
        "app_name": settings.app_name, "admin_asset_version": ADMIN_ASSET_VERSION,
        "audit_page": True, "page": page, "pages": pages, "audit_labels": AUDIT_LABELS,
        "events": [
            (event, event.created_at.replace(tzinfo=event.created_at.tzinfo or UTC).astimezone(KYIV_TZ))
            for event in events
        ],
    })


def diary_action_response(
    request: Request, day: date, status_code: int = 200, *, anchor: str = "appointment-diary",
    version: str | None = None,
) -> Response:
    return_to = f"/admin?day={day.isoformat()}#{anchor}"
    if request.headers.get("accept") == "application/json":
        data = {"redirect": return_to}
        if version is not None:
            data["version"] = version
        return JSONResponse(data, status_code=status_code)
    return RedirectResponse(return_to, status_code=303)


@admin_router.post("/appointments/manual", response_model=None)
def create_manual_appointment(
    request: Request, session: SessionDep, form_data: FormDataDep,
) -> Response:
    diary_commands.create_manual(session, form_data, now=kyiv_now(), actor=request.state.admin_actor)
    session.commit()
    return diary_action_response(request, form_date(form_data, "preferred_date"), status_code=201)

@admin_router.post("/appointments/{appointment_id}/contact", response_model=None)
def update_diary_contact(
    appointment_id: int, request: Request, session: SessionDep, form_data: FormDataDep,
) -> Response:
    visit = diary_commands.update_contact(session, appointment_id, form_data, actor=request.state.admin_actor)
    day = visit.preferred_date or current_date()
    starts_at = visit.preferred_time
    anchor = f"notebook-slot-{starts_at:%H%M}" if starts_at is not None else "appointment-diary"
    version = visit.updated_at.isoformat()
    session.commit()
    return diary_action_response(request, day, anchor=anchor, version=version)

@admin_router.post("/appointments/slot-block", response_model=None)
def change_booking_block(
    request: Request, session: SessionDep, form_data: FormDataDep,
) -> Response:
    diary_commands.change_block(session, form_data, now=kyiv_now(), actor=request.state.admin_actor)
    session.commit()
    day, starts_at = diary_slot_from_form(form_data)
    return diary_action_response(request, day, anchor=f"notebook-slot-{starts_at:%H%M}")

@admin_router.post("/appointments/{appointment_id}/move", response_model=None)
def move_diary_appointment(
    appointment_id: int, request: Request, session: SessionDep, form_data: FormDataDep,
) -> Response:
    visit = diary_commands.move_appointment(session, appointment_id, form_data, now=kyiv_now(), actor=request.state.admin_actor)
    version = visit.updated_at.isoformat()
    session.commit()
    day, starts_at = diary_slot_from_form(form_data)
    return diary_action_response(request, day, anchor=f"notebook-slot-{starts_at:%H%M}", version=version)

@admin_router.post("/changes")
def save_admin_changes(changes: AdminChanges, request: Request, session: SessionDep) -> dict[str, str]:
    try:
        apply_admin_changes(session, changes, actor=request.state.admin_actor, now=kyiv_now())
        session.commit()
    except HTTPException:
        session.rollback()
        raise
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(
            409, "Конфлікт записів, назв або годин. Перевірте зміни й спробуйте ще раз."
        ) from exc
    return {"status": "ok"}


@app.get("/api/status")
def api_status() -> dict[str, object]:
    return {
        "app": settings.app_name,
        "status": "backend-ready",
        "stack": ["FastAPI", "SQLModel", "Alembic", "PostgreSQL"],
    }


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "app": settings.app_name}


@app.get("/api/content-blocks", response_model=list[ContentBlockRead])
def list_content_blocks(session: SessionDep) -> list[ContentBlock]:
    return list(
        session.exec(
            select(ContentBlock)
            .where(ContentBlock.is_visible)
            .order_by(ContentBlock.sort_order, ContentBlock.id)
        ).all()
    )


@app.get("/api/booking-services", response_model=list[BookingServiceRead])
def list_booking_services(session: SessionDep) -> list[BookingService]:
    ensure_seed_data(session)
    return get_active_services(session)


@app.get("/api/time-slots", response_model=list[AvailableTimeSlotRead])
def list_time_slots(session: SessionDep) -> list[AvailableTimeSlot]:
    ensure_seed_data(session)
    return get_active_time_slots(session)


@app.get("/api/availability", response_model=list[AvailableTimeSlotRead | BookingTime])
def available_time_slots(
    preferred_date: date,
    session: SessionDep,
    service: Annotated[str | None, Query(max_length=160)] = None,
) -> list[AvailableTimeSlot] | list[BookingTime]:
    now = kyiv_now()
    today, window_end = booking_window(now)
    if not today <= preferred_date <= window_end:
        raise HTTPException(400, "Оберіть дату в межах доступного періоду.")
    if session.exec(select(ClosedDate).where(ClosedDate.closed_on == preferred_date)).first():
        return []
    ensure_seed_data(session)
    booking_service = get_booking_service(session, service) if service is not None else None
    if booking_service is not None and (
        not booking_service.is_available_on(preferred_date)
        or service_is_closed(session, booking_service.id, preferred_date)
    ):
        return []
    earliest = first_future_minute(preferred_date, now)
    booked = occupied_intervals(session, preferred_date)
    if booking_service is not None:
        blocks = blocked_intervals(session, booking_service.id, preferred_date)
        return available_starts(
            service_working_intervals(session, booking_service.id, preferred_date),
            booked + blocks, booking_service.duration_minutes, earliest,
        )
    # Keep returning configured slots to clients that do not supply a service.
    return [
        slot for slot in get_active_time_slots(session)
        if (start := minute_of(slot.start_time)) >= earliest
        and not any(booked_start <= start < booked_end for booked_start, booked_end in booked)
    ]


@app.get("/api/availability/calendar")
def booking_calendar_availability(
    session: SessionDep,
    response: Response,
    service: Annotated[str, Query(min_length=1, max_length=160)],
    preferred_date: date | None = None,
) -> BookingCalendar:
    now = kyiv_now()
    _, window_end = booking_window(now)
    ensure_seed_data(session)
    response.headers["Cache-Control"] = "no-store"
    return available_booking_calendar(
        session, get_booking_service(session, service), now, window_end, preferred_date,
    )


@app.get("/api/closed-dates", response_model=list[ClosedDateRead])
def list_closed_dates(session: SessionDep) -> list[ClosedDate]:
    return list(
        session.exec(select(ClosedDate).order_by(ClosedDate.closed_on, ClosedDate.id)).all()
    )


@app.get("/api/products", response_model=list[ProductRead])
def list_products(session: SessionDep) -> list[Product]:
    return list(session.exec(public_products()))


@app.post(
    "/api/products",
    response_model=ProductRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_admin)],
)
def create_product(payload: ProductCreate, session: SessionDep) -> Product:
    lock_booking_writes(session)
    category = session.get(CatalogCategory, payload.category.lower().replace("_", "-"))
    if category is not None and category.is_removed:
        raise HTTPException(409, "Категорію вже видалено. Оберіть іншу категорію.")
    product = Product.model_validate(payload)
    session.add(product)
    session.commit()
    session.refresh(product)
    return product


@app.post("/api/appointments", response_model=AppointmentRead, status_code=status.HTTP_201_CREATED)
def create_appointment(
    request: Request, payload: AppointmentCreate, session: SessionDep
) -> Appointment:
    ensure_seed_data(session)
    rate_limit(session, request, "appointment-create", 10, 3600)
    lock_booking_writes(session)

    service = get_booking_service(session, payload.service)
    duration = service.duration_minutes
    if payload.expected_duration_minutes is not None and payload.expected_duration_minutes != duration:
        raise HTTPException(409, "Тривалість послуги змінилася. Виберіть час ще раз.")
    now = kyiv_now()
    today, window_end = booking_window(now)
    day = payload.preferred_date
    if day < today:
        raise HTTPException(400, "Оберіть майбутню дату.")
    if day > window_end:
        raise HTTPException(400, "Запис доступний не більше ніж на 30 днів вперед.")
    start = minute_of(payload.preferred_time)
    if start < first_future_minute(day, now):
        raise HTTPException(409, "Цей час уже минув. Оберіть інший час.")
    if session.exec(select(ClosedDate).where(ClosedDate.closed_on == day)).first():
        raise HTTPException(400, "На цю дату запис закритий.")
    if not service.is_available_on(day):
        raise HTTPException(400, "Ця послуга недоступна в обраний день тижня.")
    if service_is_closed(session, service.id, day):
        raise HTTPException(400, "Запис на цю послугу закритий на обрану дату.")
    from_calendar = payload.expected_duration_minutes is not None
    working = service_working_intervals(session, service.id, day)
    if not booking_start_fits(working, start, duration, on_grid=from_calendar):
        if from_calendar:
            raise HTTPException(409, "Робочі години змінилися. Виберіть час ще раз.")
        raise HTTPException(400, "Для цієї послуги оберіть час у межах робочого графіка.")
    check_booking_overlap(session, day, start, duration, service_id=service.id)

    appointment = Appointment.model_validate(payload)
    confirmation_service_id = settings.doctor_diary_service_id
    if confirmation_service_id is None:
        doctor = diary_service(get_active_services(session))
        confirmation_service_id = doctor.id if doctor is not None else None
    if service.id != confirmation_service_id:
        appointment.status = AppointmentStatus.confirmed
    appointment.service_id = service.id
    appointment.duration_minutes = duration
    appointment.phone_normalized = payload.phone
    appointment.email_normalized = normalize_email(payload.email)
    customer = get_customer_by_session(request, session)
    if customer is not None:
        appointment.customer_id = customer.id
        if payload.name and not customer.name:
            customer.name = payload.name
        customer.updated_at = utc_now()
        session.add(customer)

    session.add(appointment)
    session.commit()
    session.refresh(appointment)
    return appointment


@app.post(
    "/api/analytics/events",
    response_model=AnalyticsEventRead,
    status_code=status.HTTP_201_CREATED,
)
def record_analytics_event(
    request: Request,
    payload: AnalyticsEventCreate,
    session: SessionDep,
) -> AnalyticsEvent:
    rate_limit(session, request, "analytics", 60, 60)
    event = AnalyticsEvent.model_validate(payload)
    session.add(event)
    session.commit()
    session.refresh(event)
    return event


@admin_router.post("/appointments/{appointment_id}/status")
def update_appointment_status(
    appointment_id: int, request: Request,
    session: SessionDep,
    form_data: FormDataDep,
) -> RedirectResponse:
    diary_commands.set_status(session, appointment_id, form_data, now=kyiv_now(), actor=request.state.admin_actor)
    session.commit()
    return RedirectResponse(url=admin_return_url(form_data), status_code=303)

@admin_router.post("/appointments/{appointment_id}/delete", response_model=None)
def delete_appointment(
    appointment_id: int, request: Request, session: SessionDep, form_data: FormDataDep,
) -> Response:
    diary_commands.remove_appointment(session, appointment_id, form_data, now=kyiv_now(), actor=request.state.admin_actor)
    session.commit()
    if request.headers.get("accept") == "application/json":
        return Response(status_code=204)
    return RedirectResponse(url=admin_return_url(form_data, fallback="/admin/appointments"), status_code=303)

@admin_router.post("/services")
def create_service(session: SessionDep, form_data: FormDataDep) -> RedirectResponse:
    lock_booking_writes(session)
    sort_order = session.exec(select(func.max(BookingService.sort_order))).one() or 0
    payload = validated_form(
        BookingServiceCreate,
        {
            "name": form_data.get("name", ""),
            "duration_minutes": form_int(form_data, "duration_minutes", 30),
            "price_uah": form_data.get("price_uah"),
            "weekdays_mask": form_int(form_data, "weekdays_mask", ALL_WEEKDAYS),
            "sort_order": form_int(form_data, "sort_order", sort_order + 1),
            "is_active": form_data.get("is_active") == "on",
        },
    )
    service = BookingService.model_validate(payload)

    session.add(service)
    session.commit()
    return RedirectResponse(url="/admin#services", status_code=status.HTTP_303_SEE_OTHER)


@admin_router.post("/reorder/services")
def reorder_services(payload: ReorderPayload, session: SessionDep) -> dict[str, str]:
    apply_sort_order(session, BookingService, payload.ids)
    return {"status": "ok"}


@admin_router.post("/services/{service_id}")
def update_service(
    service_id: int,
    request: Request,
    session: SessionDep,
    form_data: FormDataDep,
) -> RedirectResponse:
    lock_booking_writes(session)
    service = session.get(BookingService, service_id)
    if service is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Послугу не знайдено.")

    payload = validated_form(
        BookingServiceCreate,
        {
            "name": form_data.get("name", service.name),
            "duration_minutes": form_int(form_data, "duration_minutes", service.duration_minutes),
            "price_uah": form_data.get("price_uah", service.price_uah),
            "weekdays_mask": form_int(form_data, "weekdays_mask", service.weekdays_mask),
            "sort_order": form_int(form_data, "sort_order", service.sort_order),
            "is_active": form_data.get("is_active") == "on",
        },
    )
    if (service.weekdays_mask, service.is_active) != (payload.weekdays_mask, payload.is_active):
        add_admin_audit(
            session, request.state.admin_actor, "schedule_changed", f"{service.name} · доступні дні або стан послуги",
        )
    service.sqlmodel_update(payload.model_dump())
    service.updated_at = utc_now()
    session.add(service)
    session.commit()
    return RedirectResponse(url="/admin#services", status_code=status.HTTP_303_SEE_OTHER)


@admin_router.post("/time-slots")
def create_time_slot(request: Request, session: SessionDep, form_data: FormDataDep) -> RedirectResponse:
    lock_booking_writes(session)
    sort_order = session.exec(select(func.max(AvailableTimeSlot.sort_order))).one() or 0
    payload = validated_form(
        AvailableTimeSlotCreate,
        {
            "start_time": form_time(form_data, "start_time"),
            "end_time": form_time(form_data, "end_time"),
            "sort_order": form_int(form_data, "sort_order", sort_order + 1),
            "is_active": form_data.get("is_active") == "on",
        },
    )
    slot = AvailableTimeSlot.model_validate(payload)
    session.add(slot)
    add_admin_audit(
        session, request.state.admin_actor, "schedule_changed",
        f"Загальний графік · додано {format_time(slot.start_time)}–{format_time(slot.end_time)}",
    )
    session.commit()
    return RedirectResponse(url="/admin#time-slots", status_code=status.HTTP_303_SEE_OTHER)


@admin_router.post("/reorder/time-slots")
def reorder_time_slots(payload: ReorderPayload, session: SessionDep) -> dict[str, str]:
    apply_sort_order(session, AvailableTimeSlot, payload.ids)
    return {"status": "ok"}


@admin_router.post("/time-slots/{slot_id}")
def update_time_slot(
    slot_id: int,
    request: Request,
    session: SessionDep,
    form_data: FormDataDep,
) -> RedirectResponse:
    lock_booking_writes(session)
    slot = session.get(AvailableTimeSlot, slot_id)
    if slot is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Годину не знайдено.")

    payload = validated_form(
        AvailableTimeSlotCreate,
        {
            "start_time": form_time(form_data, "start_time"),
            "end_time": form_time(form_data, "end_time"),
            "sort_order": form_int(form_data, "sort_order", slot.sort_order),
            "is_active": form_data.get("is_active") == "on",
        },
    )
    add_admin_audit(
        session, request.state.admin_actor, "schedule_changed",
        f"Загальний графік · змінено {format_time(slot.start_time)}–{format_time(slot.end_time)}",
    )
    slot.sqlmodel_update(payload.model_dump())
    slot.updated_at = utc_now()
    session.add(slot)
    session.commit()
    return RedirectResponse(url="/admin#time-slots", status_code=status.HTTP_303_SEE_OTHER)


@admin_router.post("/closed-dates")
def create_closed_date(request: Request, session: SessionDep, form_data: FormDataDep) -> RedirectResponse:
    lock_booking_writes(session)
    payload = validated_form(
        ClosedDateCreate,
        {
            "closed_on": form_date(form_data, "closed_on"),
            "reason": form_data.get("reason", "").strip(),
        },
    )
    closed_date = ClosedDate.model_validate(payload)
    session.add(closed_date)
    add_admin_audit(
        session, request.state.admin_actor, "schedule_changed",
        f"Загальний графік · закрито {format_date(closed_date.closed_on)}",
    )
    session.commit()
    return RedirectResponse(url="/admin#closed-dates", status_code=status.HTTP_303_SEE_OTHER)


@admin_router.post("/closed-dates/{closed_date_id}")
def update_closed_date(
    closed_date_id: int,
    request: Request,
    session: SessionDep,
    form_data: FormDataDep,
) -> RedirectResponse:
    lock_booking_writes(session)
    closed_date = session.get(ClosedDate, closed_date_id)
    if closed_date is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Закриту дату не знайдено."
        )

    payload = validated_form(
        ClosedDateCreate,
        {
            "closed_on": form_date(form_data, "closed_on"),
            "reason": form_data.get("reason", "").strip(),
        },
    )
    add_admin_audit(
        session, request.state.admin_actor, "schedule_changed",
        f"Загальний графік · закриту дату {format_date(closed_date.closed_on)} змінено на {format_date(payload.closed_on)}",
    )
    closed_date.sqlmodel_update(payload.model_dump())
    closed_date.updated_at = utc_now()
    session.add(closed_date)
    session.commit()
    return RedirectResponse(url="/admin#closed-dates", status_code=status.HTTP_303_SEE_OTHER)


@admin_router.post("/closed-dates/{closed_date_id}/delete")
def delete_closed_date(closed_date_id: int, request: Request, session: SessionDep) -> RedirectResponse:
    lock_booking_writes(session)
    closed_date = session.get(ClosedDate, closed_date_id)
    if closed_date is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Закриту дату не знайдено."
        )

    session.delete(closed_date)
    add_admin_audit(
        session, request.state.admin_actor, "schedule_changed",
        f"Загальний графік · відкрито {format_date(closed_date.closed_on)}",
    )
    session.commit()
    return RedirectResponse(url="/admin#closed-dates", status_code=status.HTTP_303_SEE_OTHER)


app.include_router(admin_router)

from app.telegram_bot import router as telegram_bot_router
from app.telegram_link import router as telegram_link_router

app.include_router(telegram_link_router)
app.include_router(telegram_bot_router)
