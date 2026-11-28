import os
import math
import secrets
import csv
import io
import tempfile
import logging
import json
import time
import urllib.parse
import urllib.request
import cv2
import numpy as np

from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

# Load backend/.env before anything below reads os.getenv()
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from fastapi import (
    FastAPI,
    UploadFile,
    File,
    Form,
    HTTPException,
    Header,
    Depends,
    Request
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

from pydantic import BaseModel

from app.database import get_db_connection
from app.face_recognition import (
    generate_embedding,
    verify_face
)
from app.email_service import send_email
from app.auth import (
    hash_password,
    verify_password,
    create_session,
    get_user_from_token,
    revoke_session
)


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("fems")


# Create the FastAPI app

app = FastAPI(
    title="FEMS Backend",
    description="Field Employee Management System Backend",
    version="1.0.0"
)
# CORS: only local / private-network origins (Live Server, localhost, LAN testing)
# are allowed by default. For a deployed frontend add its address to
# CORS_ORIGINS in .env, e.g.  CORS_ORIGINS=https://feams.example.com
_CORS_EXTRA_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", "").split(",")
    if origin.strip()
]
_LOCAL_ORIGIN_REGEX = (
    r"^https?://(localhost|127\.0\.0\.1"
    r"|192\.168\.\d{1,3}\.\d{1,3}"
    r"|10\.\d{1,3}\.\d{1,3}\.\d{1,3}"
    r"|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(:\d+)?$"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_EXTRA_ORIGINS,
    allow_origin_regex=_LOCAL_ORIGIN_REGEX,
    allow_credentials=False,   # the app uses a Bearer token, not cookies
    allow_methods=["*"],
    allow_headers=["*"],
)


# Daily EOD email scheduler (Indian Standard Time). Configure with
# EOD_REPORT_HOUR and EOD_REPORT_MINUTE in backend/.env.
EOD_TIMEZONE = ZoneInfo(os.getenv("EOD_REPORT_TIMEZONE", "Asia/Kolkata"))
EOD_REPORT_HOUR = int(os.getenv("EOD_REPORT_HOUR", "18"))
EOD_REPORT_MINUTE = int(os.getenv("EOD_REPORT_MINUTE", "0"))
EOD_EMAIL_ENABLED = os.getenv("EOD_EMAIL_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"}
_eod_scheduler = None

def _send_scheduled_eod_report():
    """Send today's combined WEB + IoT report to the configured supervisor."""
    report_date = datetime.now(EOD_TIMEZONE).date().isoformat()
    try:
        result = email_daily_attendance_report(report_date=report_date)
        logger.info("Scheduled EOD report result: %s", result)
    except Exception:
        logger.exception("Scheduled EOD report failed for %s", report_date)

@app.on_event("startup")
def start_eod_report_scheduler():
    global _eod_scheduler
    if not EOD_EMAIL_ENABLED:
        logger.info("Automatic EOD email is disabled (EOD_EMAIL_ENABLED=false)")
        return
    if _eod_scheduler and _eod_scheduler.running:
        return
    _eod_scheduler = BackgroundScheduler(timezone=EOD_TIMEZONE)
    _eod_scheduler.add_job(
        _send_scheduled_eod_report,
        trigger=CronTrigger(hour=EOD_REPORT_HOUR, minute=EOD_REPORT_MINUTE, timezone=EOD_TIMEZONE),
        id="fems_daily_eod_report",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,  # still send if up to 1 hour late
    )
    _eod_scheduler.start()
    logger.info("Automatic EOD report scheduled daily at %02d:%02d %s", EOD_REPORT_HOUR, EOD_REPORT_MINUTE, EOD_TIMEZONE)

@app.on_event("shutdown")
def stop_eod_report_scheduler():
    global _eod_scheduler
    if _eod_scheduler and _eod_scheduler.running:
        _eod_scheduler.shutdown(wait=False)
        _eod_scheduler = None


# Basic settings used by the backend

# This is the initial face-match threshold. It should be calibrated with real test data.
FACE_MATCH_THRESHOLD = 0.60

# Ignore rapid duplicate scans from the camera.
DUPLICATE_WINDOW_SECONDS = 10

# Location settings
LOCATION_RADIUS_METERS = 100

# Two sessions per working day:
#   Session 1 (Morning):   check-in on arrival  -> check-out when leaving for lunch
#   Session 2 (Afternoon): check-in after lunch -> check-out when going home
MAX_SESSIONS_PER_DAY = 2
SESSION_NAMES = {1: "Morning", 2: "Afternoon"}


def is_field_employee(employee_type):
    return str(employee_type or "").strip().upper() == "FIELD"


def get_session_name(session_number, employee_type=None):
    """FIELD employees: 'Visit N'. OFFICE: Morning / Afternoon, then 'Extra N'."""
    if is_field_employee(employee_type):
        return f"Visit {session_number}"
    return SESSION_NAMES.get(session_number, f"Extra {session_number}")


def get_employee_type(cursor, employee_db_id):
    cursor.execute(
        "SELECT employee_type FROM employees WHERE id = %s",
        (employee_db_id,)
    )
    row = cursor.fetchone() or {}
    return row.get("employee_type")


def ensure_session_allowed(cursor, employee_db_id, attendance_date, employee_type=None):
    """
    OFFICE employees: block a new check-in once Morning and Afternoon exist.
    FIELD employees: unlimited visits per day (the day is closed by End Day).
    """
    if is_field_employee(employee_type):
        return

    cursor.execute(
        """
        SELECT COUNT(*) AS session_count
        FROM attendance
        WHERE employee_id = %s
          AND attendance_date = %s
        """,
        (employee_db_id, attendance_date)
    )
    row = cursor.fetchone()
    count = int((row or {}).get("session_count") or 0)

    if count >= MAX_SESSIONS_PER_DAY:
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    "Both sessions (Morning and Afternoon) are already "
                    "recorded for today"
                ),
                "attendance_recorded": False
            }
        )


# ---------------------------------------------------------------------------
# Field-visit helpers: day end, offline time rules, GPS / travel flags
# ---------------------------------------------------------------------------

LOW_ACCURACY_METERS = 100          # GPS accuracy worse than this is flagged
MAX_TRAVEL_SPEED_KMH = 120         # faster than this between visits is flagged
OFFLINE_MAX_AGE_HOURS = 24         # oldest offline event the server accepts
CLOCK_SKEW_SECONDS = 120           # phone/server clock difference tolerated
TRACKING_GAP_MINUTES = 15          # silence longer than this inside a visit is flagged
STATIC_GPS_MIN_POINTS = 5          # identical coordinates this many times = suspicious


def resolve_event_time(cursor, employee_db_id, client_time_ms, check_order=True):
    """
    Return (event_datetime, is_offline).

    Online requests (no client time, or a time within the clock-skew window)
    use the SERVER clock. A genuinely older time is accepted only for offline
    sync and only when it is not in the future, not older than
    OFFLINE_MAX_AGE_HOURS and not earlier than the employee's latest record.
    """
    now = datetime.now().replace(microsecond=0)

    if client_time_ms is None:
        return now, False

    try:
        event = datetime.fromtimestamp(int(client_time_ms) / 1000.0).replace(microsecond=0)
    except (ValueError, OverflowError, OSError):
        raise HTTPException(status_code=400, detail="Invalid offline time")

    age = (now - event).total_seconds()

    if age < -CLOCK_SKEW_SECONDS:
        raise HTTPException(
            status_code=400,
            detail="Offline time is in the future. Check your phone's date and time."
        )

    if age <= CLOCK_SKEW_SECONDS:
        return now, False

    if age > OFFLINE_MAX_AGE_HOURS * 3600:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Offline record is older than {OFFLINE_MAX_AGE_HOURS} hours "
                "and cannot be accepted. Please contact the admin."
            )
        )

    if check_order:
        cursor.execute(
            """
            SELECT MAX(GREATEST(check_in_time, COALESCE(check_out_time, check_in_time))) AS latest
            FROM attendance
            WHERE employee_id = %s
            """,
            (employee_db_id,)
        )
        latest = (cursor.fetchone() or {}).get("latest")
        if latest is not None and event < latest:
            raise HTTPException(
                status_code=409,
                detail="Offline time is earlier than an existing attendance record."
            )

    return event, True


def day_is_ended(cursor, employee_db_id, work_date):
    cursor.execute(
        "SELECT ended_at FROM work_days WHERE employee_id = %s AND work_date = %s",
        (employee_db_id, work_date)
    )
    return cursor.fetchone()


def add_flags(cursor, attendance_id, new_flags):
    """Merge flag codes into attendance.flags (comma separated, no duplicates)."""
    new_flags = [f for f in new_flags if f]
    if not new_flags:
        return
    cursor.execute("SELECT flags FROM attendance WHERE id = %s", (attendance_id,))
    current = (cursor.fetchone() or {}).get("flags") or ""
    merged = [f for f in current.split(",") if f]
    for flag in new_flags:
        if flag not in merged:
            merged.append(flag)
    cursor.execute(
        "UPDATE attendance SET flags = %s WHERE id = %s",
        (",".join(merged)[:255], attendance_id)
    )


def accuracy_flag(accuracy, suffix=""):
    if accuracy is not None and accuracy > LOW_ACCURACY_METERS:
        return "LOW_GPS_ACCURACY" + suffix
    return None


def travel_flags_for_new_visit(cursor, employee_db_id, work_date, latitude, longitude, event_time, current_id):
    """Compare a new check-in with the employee's previous visit of the same day."""
    cursor.execute(
        """
        SELECT a.id, a.check_in_time, a.check_out_time
        FROM attendance a
        WHERE a.employee_id = %s
          AND a.attendance_date = %s
          AND a.source = 'WEB'
          AND a.id <> %s
        ORDER BY a.id DESC
        LIMIT 1
        """,
        (employee_db_id, work_date, current_id)
    )
    previous = cursor.fetchone()
    if not previous:
        return []

    cursor.execute(
        """
        SELECT latitude, longitude, location_type
        FROM attendance_locations
        WHERE attendance_id = %s
          AND location_type IN ('CHECK_IN', 'CHECK_OUT')
        ORDER BY id ASC
        """,
        (previous["id"],)
    )
    points = cursor.fetchall()
    if not points:
        return []

    flags = []
    first = points[0]
    last = points[-1]

    # Two visits checked in at exactly the same spot
    if calculate_distance(float(first["latitude"]), float(first["longitude"]),
                          latitude, longitude) < 5:
        flags.append("SAME_PLACE_AS_PREVIOUS")

    left_at = previous["check_out_time"] or previous["check_in_time"]
    seconds = (event_time - left_at).total_seconds() if left_at else 0
    distance = calculate_distance(float(last["latitude"]), float(last["longitude"]),
                                  latitude, longitude)

    if distance > 500:
        hours = max(seconds, 1) / 3600.0
        if (distance / 1000.0) / hours > MAX_TRAVEL_SPEED_KMH:
            flags.append("IMPOSSIBLE_TRAVEL")

    return flags


def tracking_flags_for_visit(cursor, attendance_id, check_in_time, check_out_time, skip_gap):
    """TRACKING_GAP and STATIC_GPS flags, evaluated when the visit is checked out."""
    cursor.execute(
        """
        SELECT latitude, longitude, recorded_at
        FROM attendance_locations
        WHERE attendance_id = %s AND location_type = 'TRACKING'
        ORDER BY id ASC
        """,
        (attendance_id,)
    )
    points = cursor.fetchall()
    flags = []

    if not skip_gap:
        times = [check_in_time] + [p["recorded_at"] for p in points if p["recorded_at"]] + [check_out_time]
        max_gap = max(
            ((b - a).total_seconds() for a, b in zip(times, times[1:])),
            default=0
        )
        if max_gap > TRACKING_GAP_MINUTES * 60:
            flags.append("TRACKING_GAP")

    if len(points) >= STATIC_GPS_MIN_POINTS:
        distinct = {(round(float(p["latitude"]), 6), round(float(p["longitude"]), 6)) for p in points}
        if len(distinct) == 1:
            flags.append("STATIC_GPS")

    return flags

# Reverse-geocoding helper. Coordinates are always saved even when the
# external geocoding service is unavailable. Cache rounded coordinates to
# reduce repeat requests during location tracking.
_GEOCODE_CACHE = {}
_GEOCODE_LAST_REQUEST_AT = 0.0


def get_location_name(latitude, longitude):
    """Return a human-readable place name for GPS coordinates, if available.

    Uses OpenStreetMap Nominatim. For production deployments with frequent
    tracking, use a hosted geocoding provider or your own geocoder and comply
    with that provider's rate limits and terms. A geocoding failure never
    prevents attendance from being recorded.
    """
    global _GEOCODE_LAST_REQUEST_AT

    try:
        lat = float(latitude)
        lon = float(longitude)
        cache_key = (round(lat, 4), round(lon, 4))
        if cache_key in _GEOCODE_CACHE:
            return _GEOCODE_CACHE[cache_key]

        # Nominatim's public service asks clients to stay at or below
        # one request per second. Avoid calling it for every identical point.
        elapsed = time.time() - _GEOCODE_LAST_REQUEST_AT
        if elapsed < 1.0:
            time.sleep(1.0 - elapsed)

        query = urllib.parse.urlencode({
            "format": "jsonv2",
            "lat": lat,
            "lon": lon,
            "zoom": 16,
            "addressdetails": 1,
        })
        request = urllib.request.Request(
            f"https://nominatim.openstreetmap.org/reverse?{query}",
            headers={"User-Agent": "FEMS-Attendance/1.0 (reverse geocoding)"},
        )
        _GEOCODE_LAST_REQUEST_AT = time.time()
        with urllib.request.urlopen(request, timeout=3) as response:
            payload = json.loads(response.read().decode("utf-8"))

        address = payload.get("address", {})
        # Prefer a specific locality/area, with city/district/state as fallbacks.
        locality = (
            address.get("neighbourhood")
            or address.get("suburb")
            or address.get("quarter")
            or address.get("village")
            or address.get("town")
            or address.get("city_district")
            or address.get("city")
            or address.get("county")
            or address.get("state")
        )
        state = address.get("state")
        country = address.get("country")
        parts = []
        for part in (locality, state, country):
            if part and part not in parts:
                parts.append(part)
        name = ", ".join(parts) or payload.get("display_name")
        _GEOCODE_CACHE[cache_key] = name
        return name
    except Exception as exc:
        logger.warning("Reverse geocoding failed; saving GPS coordinates only: %s", exc)
        return None

# Location helper

def calculate_distance(
    latitude1,
    longitude1,
    latitude2,
    longitude2
):
    """
    Calculate the distance between two GPS coordinates
    using the Haversine formula.

    Returns:
        Distance in meters
    """

    earth_radius = 6371000

    lat1 = math.radians(latitude1)
    lat2 = math.radians(latitude2)

    delta_lat = math.radians(
        latitude2 - latitude1
    )

    delta_lon = math.radians(
        longitude2 - longitude1
    )

    a = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1)
        * math.cos(lat2)
        * math.sin(delta_lon / 2) ** 2
    )

    c = 2 * math.atan2(
        math.sqrt(a),
        math.sqrt(1 - a)
    )

    distance = earth_radius * c

    return round(distance, 2)

# Attendance session helper

def mark_previous_incomplete_sessions(
    cursor,
    employee_db_id,
    current_date
):
    """
    Mark any older open attendance sessions as INCOMPLETE.

    A session is considered incomplete when:
    - it belongs to an earlier attendance date
    - it is still IN_PROGRESS
    - it has no check-out time

    Incomplete sessions do not contribute to completed
    working-hours totals.
    """

    cursor.execute(
        """
        UPDATE attendance
        SET
            status = 'INCOMPLETE'
        WHERE employee_id = %s
          AND attendance_date < %s
          AND status = 'IN_PROGRESS'
          AND check_out_time IS NULL
        """,
        (
            employee_db_id,
            current_date
        )
    )

    return cursor.rowcount

# Request models

class EmployeeCreate(BaseModel):
    employee_id: str
    full_name: str
    email: str
    employee_type: str
    department: str
    designation: str


class EmployeeUpdate(BaseModel):
    full_name: str
    email: str
    employee_type: str
    department: str
    designation: str
    status: str

class IoTDeviceCreate(BaseModel):
    device_id: str
    device_name: str

class IoTDeviceUpdate(BaseModel):
    status: str

class IoTEventCreate(BaseModel):
    event_id: str
    device_id: str
    employee_id: str
    event_type: str
    event_time: str

class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str


class EmployeeLoginCreate(BaseModel):
    # Leave empty to auto-generate a password.
    password: str | None = None


class EmployeePasswordReset(BaseModel):
    # Leave empty to auto-generate a password.
    password: str | None = None


class EmployeeLoginStatus(BaseModel):
    is_active: bool


# =========================================================
# Authentication helpers
# =========================================================

def _authenticate(authorization):
    """Return the user for a valid Bearer token (does not check password-change state)."""
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Authentication required")

    token = authorization.split(" ", 1)[1].strip()
    user = get_user_from_token(token)

    if not user:
        raise HTTPException(status_code=401, detail="Invalid or expired session")

    return user


def require_user_allow_pending(authorization: str | None = Header(default=None)):
    """Logged-in user, even if they still have to change their password."""
    return _authenticate(authorization)


def require_authenticated_user(authorization: str | None = Header(default=None)):
    user = _authenticate(authorization)

    # Accounts with a temporary password can only change it (and log out).
    if user.get("must_change_password"):
        raise HTTPException(status_code=403, detail="PASSWORD_CHANGE_REQUIRED")

    return user


def require_admin(authorization: str | None = Header(default=None)):
    user = require_authenticated_user(authorization)

    if user["role"] != "ADMIN":
        raise HTTPException(status_code=403, detail="Admin access required")

    return user


def require_employee(authorization: str | None = Header(default=None)):
    """Logged-in employee account (linked to an employee record)."""
    user = require_authenticated_user(authorization)

    if user["role"] != "EMPLOYEE" or not user.get("employee_id"):
        raise HTTPException(status_code=403, detail="Employee access required")

    return user


def _device_key_matches(provided):
    expected = os.getenv("IOT_API_KEY", "").strip()
    return bool(expected) and bool(provided) and secrets.compare_digest(
        provided.strip(), expected
    )


def require_device_key(x_device_key: str | None = Header(default=None)):
    """
    ESP32 / IoT devices send a shared key in the X-Device-Key header.
    If IOT_API_KEY is not configured yet, requests are allowed (and a warning
    is logged at start-up) so existing devices keep working until updated.
    """
    if not os.getenv("IOT_API_KEY", "").strip():
        return True

    if not _device_key_matches(x_device_key):
        raise HTTPException(status_code=401, detail="Invalid or missing device key")

    return True


def require_admin_or_device(
    authorization: str | None = Header(default=None),
    x_device_key: str | None = Header(default=None)
):
    """Admin login, or a valid device key (only when IOT_API_KEY is set)."""
    if x_device_key and _device_key_matches(x_device_key):
        return {"role": "DEVICE"}

    return require_admin(authorization)


@app.on_event("startup")
def warn_if_device_key_missing():
    if not os.getenv("IOT_API_KEY", "").strip():
        logger.warning(
            "IOT_API_KEY is not set: IoT endpoints (/attendance, /iot-events) "
            "accept requests without a device key. Set IOT_API_KEY in .env and "
            "send it from the ESP32 as the X-Device-Key header."
        )


@app.get("/scheduler/status", dependencies=[Depends(require_admin)])
def scheduler_status():
    """Show whether the daily EOD email scheduler is running and when it fires next."""
    if not _eod_scheduler or not _eod_scheduler.running:
        return {"running": False, "enabled": EOD_EMAIL_ENABLED}
    job = _eod_scheduler.get_job("fems_daily_eod_report")
    return {
        "running": True,
        "next_run": str(job.next_run_time) if job else None,
        "configured": f"{EOD_REPORT_HOUR:02d}:{EOD_REPORT_MINUTE:02d} {EOD_TIMEZONE}",
        "server_now": str(datetime.now(EOD_TIMEZONE)),
    }


# =========================================================
# Authentication endpoints
# =========================================================

# Simple in-memory brute-force protection for login (single backend process).
LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 15 * 60
_login_failures = {}


def _check_login_lock(key):
    now = time.time()
    recent = [t for t in _login_failures.get(key, []) if now - t < LOGIN_LOCK_SECONDS]
    _login_failures[key] = recent

    if len(recent) >= LOGIN_MAX_FAILURES:
        wait_minutes = int((LOGIN_LOCK_SECONDS - (now - recent[0])) // 60) + 1
        raise HTTPException(
            status_code=429,
            detail=f"Too many failed attempts. Try again in {wait_minutes} minute(s)."
        )


def _record_login_failure(key):
    _login_failures.setdefault(key, []).append(time.time())


def _clear_login_failures(key):
    _login_failures.pop(key, None)


BLOCKED_PASSWORDS = {"admin@123", "employee@123", "password", "password1", "12345678"}


def validate_new_password(new_password, username, current_password=None):
    if len(new_password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"New password must be at least {MIN_PASSWORD_LENGTH} characters"
        )

    missing = []
    if not any(c.isupper() for c in new_password):
        missing.append("an uppercase letter")
    if not any(c.islower() for c in new_password):
        missing.append("a lowercase letter")
    if not any(c.isdigit() for c in new_password):
        missing.append("a number")
    if not any((not c.isalnum()) and (not c.isspace()) for c in new_password):
        missing.append("a special character (such as ! @ # $ % &)")

    if missing:
        raise HTTPException(
            status_code=400,
            detail="New password must contain " + ", ".join(missing)
        )

    if new_password.lower() == (username or "").lower():
        raise HTTPException(
            status_code=400,
            detail="New password cannot be the same as your username"
        )

    if new_password.lower() in BLOCKED_PASSWORDS:
        raise HTTPException(
            status_code=400,
            detail="That password is too common. Choose a different one"
        )

    if current_password is not None and new_password == current_password:
        raise HTTPException(
            status_code=400,
            detail="New password must be different from the current password"
        )


@app.post("/auth/login")
def login(login_data: LoginRequest, request: Request):
    connection = None
    cursor = None

    try:
        username = login_data.username.strip()

        if not username or not login_data.password:
            raise HTTPException(status_code=400, detail="Username and password are required")

        client_ip = request.client.host if request.client else "unknown"
        login_key = f"{username.lower()}|{client_ip}"
        _check_login_lock(login_key)

        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT id, username, password_hash, role, employee_id, is_active
            FROM auth_users
            WHERE username = %s
            LIMIT 1
            """,
            (username,),
        )

        user = cursor.fetchone()

        if not user or not user["is_active"]:
            _record_login_failure(login_key)
            raise HTTPException(status_code=401, detail="Invalid username or password")

        if not verify_password(login_data.password, user["password_hash"]):
            _record_login_failure(login_key)
            raise HTTPException(status_code=401, detail="Invalid username or password")

        _clear_login_failures(login_key)

        # Housekeeping: remove expired sessions.
        cursor.execute("DELETE FROM auth_sessions WHERE expires_at < NOW()")
        connection.commit()

        token, expires_at = create_session(user["id"])

        cursor.execute(
            """
            SELECT
                u.username,
                u.role,
                u.employee_id,
                u.must_change_password,
                e.full_name,
                e.email,
                e.employee_type,
                e.department,
                e.designation
            FROM auth_users u
            LEFT JOIN employees e ON e.id = u.employee_id
            WHERE u.id = %s
            LIMIT 1
            """,
            (user["id"],),
        )
        profile = cursor.fetchone()
        profile["must_change_password"] = bool(profile.get("must_change_password"))

        return {
            "message": "Login successful",
            "access_token": token,
            "token_type": "bearer",
            "expires_at": expires_at.isoformat(),
            "user": profile,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Login failed", exc_info=e)
        raise HTTPException(status_code=500, detail="Login failed")
    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


@app.get("/auth/me")
def auth_me(authorization: str | None = Header(default=None)):
    return require_user_allow_pending(authorization)


@app.post("/auth/logout")
def logout(authorization: str | None = Header(default=None)):
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
        revoke_session(token)

    return {"message": "Logged out successfully"}

# ---------------------------------------------------------------------------
# Forgot password: a 6-digit code is emailed, then used to set a new password.
# Public endpoints (no login). They never reveal whether an account exists.
# ---------------------------------------------------------------------------

RESET_CODE_MINUTES = 10
RESET_MAX_ATTEMPTS = 5
RESET_MAX_REQUESTS = 3          # code requests per account per 15 minutes
RESET_GENERIC_MESSAGE = (
    "If this ID has an email address on file, a 6-digit code has been sent to it. "
    "The code is valid for 10 minutes."
)


class ForgotPasswordRequest(BaseModel):
    username: str


class ResetPasswordRequest(BaseModel):
    username: str
    code: str
    new_password: str


def _mask_email(email):
    name, _, domain = (email or "").partition("@")
    if not domain:
        return ""
    return (name[:2] + "***@" + domain) if len(name) > 2 else ("***@" + domain)


@app.post("/auth/forgot-password")
def forgot_password(payload: ForgotPasswordRequest, request: Request):
    username = (payload.username or "").strip()

    if not username:
        raise HTTPException(status_code=400, detail="Enter your Employee / Admin ID")

    client_ip = request.client.host if request.client else "unknown"
    _check_login_lock(f"forgot-ip|{client_ip}")
    _record_login_failure(f"forgot-ip|{client_ip}")   # cheap per-IP throttle (5 per 15 min)

    connection = None
    cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT u.id, u.username, u.role, u.is_active, e.email, e.full_name
            FROM auth_users u
            LEFT JOIN employees e ON e.id = u.employee_id
            WHERE u.username = %s
            LIMIT 1
            """,
            (username,)
        )
        account = cursor.fetchone()

        if not account or not account["is_active"]:
            return {"message": RESET_GENERIC_MESSAGE}

        # Admins can receive the code on a dedicated address from .env.
        recipient = None
        if account["role"] == "ADMIN":
            recipient = (os.getenv("ADMIN_RESET_EMAIL") or "").strip() or None
        recipient = recipient or (account["email"] or "").strip() or None

        if not recipient:
            logger.warning("Password reset requested for %s but no email is on file", username)
            return {"message": RESET_GENERIC_MESSAGE}

        cursor.execute(
            """
            SELECT COUNT(*) AS n FROM password_resets
            WHERE user_id = %s AND created_at > NOW() - INTERVAL 15 MINUTE
            """,
            (account["id"],)
        )
        if int((cursor.fetchone() or {}).get("n") or 0) >= RESET_MAX_REQUESTS:
            raise HTTPException(
                status_code=429,
                detail="Too many code requests. Please wait 15 minutes and try again."
            )

        code = f"{secrets.randbelow(1000000):06d}"

        # Only the newest code works.
        cursor.execute(
            "UPDATE password_resets SET used_at = NOW() WHERE user_id = %s AND used_at IS NULL",
            (account["id"],)
        )
        cursor.execute(
            """
            INSERT INTO password_resets (user_id, code_hash, expires_at)
            VALUES (%s, %s, NOW() + INTERVAL %s MINUTE)
            """,
            (account["id"], hash_password(code), RESET_CODE_MINUTES)
        )
        connection.commit()

        result = send_email(
            recipient_email=recipient,
            subject="FEMS password reset code",
            body=(
                f"Hello {account['full_name'] or account['username']},\n\n"
                f"Your FEMS password reset code is: {code}\n\n"
                f"It is valid for {RESET_CODE_MINUTES} minutes and can be used once.\n"
                "If you did not ask for this, ignore this email - your password has not changed.\n\n"
                "Regards,\nFEMS"
            ),
            email_type="SYSTEM_NOTIFICATION"
        )

        if not result.get("success"):
            logger.error("Password reset email failed for %s: %s", username, result.get("message"))

        return {"message": RESET_GENERIC_MESSAGE}

    except HTTPException:
        if connection:
            connection.rollback()
        raise
    except Exception as e:
        logger.exception("Forgot password failed", exc_info=e)
        if connection:
            connection.rollback()
        raise HTTPException(status_code=500, detail="Could not process the request")
    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


@app.post("/auth/reset-password")
def reset_password(payload: ResetPasswordRequest, request: Request):
    username = (payload.username or "").strip()
    code = (payload.code or "").strip()

    if not username or not code:
        raise HTTPException(status_code=400, detail="Enter your ID and the 6-digit code")

    client_ip = request.client.host if request.client else "unknown"
    lock_key = f"reset|{username.lower()}|{client_ip}"
    _check_login_lock(lock_key)

    invalid = HTTPException(status_code=400, detail="The code is wrong or has expired. Request a new code.")

    connection = None
    cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            "SELECT id, username, is_active FROM auth_users WHERE username = %s LIMIT 1",
            (username,)
        )
        account = cursor.fetchone()

        if not account or not account["is_active"]:
            _record_login_failure(lock_key)
            raise invalid

        cursor.execute(
            """
            SELECT id, code_hash, attempts
            FROM password_resets
            WHERE user_id = %s AND used_at IS NULL AND expires_at > NOW()
            ORDER BY id DESC
            LIMIT 1
            """,
            (account["id"],)
        )
        reset = cursor.fetchone()

        if not reset or reset["attempts"] >= RESET_MAX_ATTEMPTS:
            _record_login_failure(lock_key)
            raise invalid

        if not verify_password(code, reset["code_hash"]):
            cursor.execute(
                "UPDATE password_resets SET attempts = attempts + 1 WHERE id = %s",
                (reset["id"],)
            )
            connection.commit()
            _record_login_failure(lock_key)
            raise invalid

        # Code is right: check the new password before using up the code.
        validate_new_password(payload.new_password, account["username"])

        cursor.execute(
            """
            UPDATE auth_users
            SET password_hash = %s, must_change_password = 0
            WHERE id = %s
            """,
            (hash_password(payload.new_password), account["id"])
        )
        cursor.execute("UPDATE password_resets SET used_at = NOW() WHERE id = %s", (reset["id"],))
        cursor.execute("DELETE FROM auth_sessions WHERE user_id = %s", (account["id"],))
        connection.commit()

        _clear_login_failures(lock_key)
        _clear_login_failures(f"{username.lower()}|{client_ip}")   # also lifts a login lockout

        return {"message": "Password changed. You can now log in with your new password."}

    except HTTPException:
        if connection:
            connection.rollback()
        raise
    except Exception as e:
        logger.exception("Reset password failed", exc_info=e)
        if connection:
            connection.rollback()
        raise HTTPException(status_code=500, detail="Could not reset the password")
    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


@app.post("/auth/change-password")
def change_password(
    payload: ChangePasswordRequest,
    authorization: str | None = Header(default=None)
):
    """Let any logged-in user change their own password (also clears the first-login flag)."""
    user = require_user_allow_pending(authorization)
    token = authorization.split(" ", 1)[1].strip()

    lock_key = f"change|{user['id']}"
    _check_login_lock(lock_key)

    connection = None
    cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            "SELECT password_hash FROM auth_users WHERE id = %s",
            (user["id"],)
        )
        row = cursor.fetchone()

        if not row or not verify_password(payload.current_password, row["password_hash"]):
            _record_login_failure(lock_key)
            raise HTTPException(status_code=400, detail="Current password is incorrect")

        validate_new_password(
            payload.new_password,
            user["username"],
            payload.current_password
        )

        cursor.execute(
            """
            UPDATE auth_users
            SET password_hash = %s,
                must_change_password = 0
            WHERE id = %s
            """,
            (hash_password(payload.new_password), user["id"])
        )

        # Sign out every other device / browser that used the old password.
        cursor.execute(
            "DELETE FROM auth_sessions WHERE user_id = %s AND token <> %s",
            (user["id"], token)
        )

        connection.commit()
        _clear_login_failures(lock_key)

        return {
            "message": "Password changed successfully",
            "must_change_password": False
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Exception as e:
        logger.exception("Failed to change password", exc_info=e)
        if connection:
            connection.rollback()
        raise HTTPException(status_code=500, detail="Failed to change password")

    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


@app.get("/my/attendance")
def my_attendance(days: int = 30, user: dict = Depends(require_employee)):
    """The logged-in employee's own attendance sessions for the last N days."""
    if days < 1 or days > 366:
        raise HTTPException(status_code=400, detail="days must be between 1 and 366")

    connection = None
    cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            "SELECT employee_id, full_name FROM employees WHERE id = %s",
            (user["employee_id"],)
        )
        employee = cursor.fetchone() or {}
        employee_type = get_employee_type(cursor, user["employee_id"])

        since = date.today() - timedelta(days=days - 1)

        cursor.execute(
            """
            SELECT id, attendance_date, source, check_in_time, check_out_time,
                   working_minutes, status, visit_name, flags
            FROM attendance
            WHERE employee_id = %s
              AND attendance_date >= %s
            ORDER BY attendance_date ASC, check_in_time ASC, id ASC
            """,
            (user["employee_id"], since)
        )

        records = []
        counter = {}

        for row in cursor.fetchall():
            day = str(row["attendance_date"])
            counter[day] = counter.get(day, 0) + 1
            minutes = int(row["working_minutes"] or 0)

            records.append({
                "attendance_id": row["id"],
                "attendance_date": day,
                "session_name": get_session_name(counter[day], employee_type),
                "visit_name": row["visit_name"],
                "flags": [f for f in (row["flags"] or "").split(",") if f],
                "source": row["source"],
                "check_in_time": (
                    row["check_in_time"].isoformat(sep=" ") if row["check_in_time"] else None
                ),
                "check_out_time": (
                    row["check_out_time"].isoformat(sep=" ") if row["check_out_time"] else None
                ),
                "working_minutes": minutes,
                "working_hours": f"{minutes // 60} hours {minutes % 60} minutes",
                "status": row["status"]
            })

        records.reverse()   # newest first

        return {
            "employee_id": employee.get("employee_id"),
            "employee_name": employee.get("full_name"),
            "days": days,
            "records": records
        }

    except HTTPException:
        raise

    except Exception as e:
        logger.exception("Failed to load my attendance", exc_info=e)
        raise HTTPException(status_code=500, detail="Failed to load attendance")

    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


@app.get("/")
def home():

    return {
        "message": "FEMS Backend is Running Successfully"
    }



@app.get("/test-db", dependencies=[Depends(require_admin)])
def test_database():

    connection = None

    try:

        connection = get_db_connection()

        if connection.is_connected():

            cursor = connection.cursor(dictionary=True)

            cursor.execute(
                """
                SELECT
                    DATABASE() AS database_name,
                    @@hostname AS hostname,
                    @@port AS port,
                    CONNECTION_ID() AS connection_id
                """
            )

            database_info = cursor.fetchone()

            cursor.close()

            return {
                "message": "Database connected successfully",
                "database": database_info["database_name"],
                "hostname": database_info["hostname"],
                "port": database_info["port"],
                "connection_id": database_info["connection_id"]
            }
    except Exception as e:

        logger.exception("Database connection failed", exc_info=e)
        raise HTTPException(
            status_code=500,
            detail="Database connection failed"
        )

    finally:

        if connection:
            connection.close()



@app.get("/employees", dependencies=[Depends(require_admin)])
def get_employees():

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        cursor = connection.cursor(
            dictionary=True
        )

        cursor.execute(
            "SELECT * FROM employees"
        )

        employees = cursor.fetchall()

        return {
            "employees": employees
        }

    except Exception as e:

        logger.exception("Failed to fetch employees", exc_info=e)
        raise HTTPException(
            status_code=500,
            detail="Failed to fetch employees"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()



@app.get("/employees/{employee_id}", dependencies=[Depends(require_admin)])
def get_employee(employee_id: str):

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        cursor = connection.cursor(
            dictionary=True
        )

        query = """
            SELECT *
            FROM employees
            WHERE employee_id = %s
        """

        cursor.execute(
            query,
            (employee_id,)
        )

        employee = cursor.fetchone()

        if employee:
            return employee

        return {
            "message": "Employee not found"
        }

    except Exception as e:

        logger.exception("Failed to fetch employee", exc_info=e)
        raise HTTPException(
            status_code=500,
            detail="Failed to fetch employee"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()



@app.post("/employees", dependencies=[Depends(require_admin)])
def create_employee(
    employee: EmployeeCreate
):

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        cursor = connection.cursor()

        query = """
            INSERT INTO employees
            (
                employee_id,
                full_name,
                email,
                employee_type,
                department,
                designation
            )
            VALUES
            (
                %s,
                %s,
                %s,
                %s,
                %s,
                %s
            )
        """

        values = (
            employee.employee_id,
            employee.full_name,
            employee.email,
            employee.employee_type,
            employee.department,
            employee.designation
        )

        cursor.execute(
            query,
            values
        )

        connection.commit()

        return {
            "message": "Employee created successfully"
        }

    except Exception as e:

        logger.exception("Failed to create employee", exc_info=e)

        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail="Failed to create employee"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()



@app.put("/employees/{employee_id}", dependencies=[Depends(require_admin)])
def update_employee(
    employee_id: str,
    employee: EmployeeUpdate
):

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        cursor = connection.cursor()

        query = """
            UPDATE employees
            SET
                full_name = %s,
                email = %s,
                employee_type = %s,
                department = %s,
                designation = %s,
                status = %s
            WHERE employee_id = %s
        """

        values = (
            employee.full_name,
            employee.email,
            employee.employee_type,
            employee.department,
            employee.designation,
            employee.status,
            employee_id
        )

        cursor.execute(
            query,
            values
        )

        connection.commit()

        affected_rows = cursor.rowcount

        if affected_rows == 0:

            return {
                "message": "Employee not found"
            }

        return {
            "message": "Employee updated successfully"
        }

    except Exception as e:

        logger.exception("Failed to update employee", exc_info=e)

        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail="Failed to update employee"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()



@app.delete("/employees/{employee_id}", dependencies=[Depends(require_admin)])
def delete_employee(
    employee_id: str
):

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        cursor = connection.cursor()

        query = """
            DELETE FROM employees
            WHERE employee_id = %s
        """

        cursor.execute(
            query,
            (employee_id,)
        )

        connection.commit()

        affected_rows = cursor.rowcount

        if affected_rows == 0:

            return {
                "message": "Employee not found"
            }

        return {
            "message": "Employee deleted successfully"
        }

    except Exception as e:

        logger.exception("Failed to delete employee", exc_info=e)

        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail="Failed to delete employee"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()



# =========================================================
# Employee login accounts (admin only)
#
# Each employee can have ONE login in auth_users:
#   username = employee ID (e.g. EMP003), role = EMPLOYEE
# The password is stored hashed; the plain password is returned
# only once, in the response that creates / resets it.
# =========================================================

MIN_PASSWORD_LENGTH = 8


def generate_password(length=10):
    """Random password without look-alike characters (0/O, 1/l/I)."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"

    while True:
        password = "".join(secrets.choice(alphabet) for _ in range(length))
        if (
            any(c.isupper() for c in password)
            and any(c.islower() for c in password)
            and any(c.isdigit() for c in password)
        ):
            return password


def _resolve_password(requested):
    password = (requested or "").strip()

    if not password:
        return generate_password()

    if len(password) < MIN_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Password must be at least {MIN_PASSWORD_LENGTH} characters"
        )

    return password


@app.get("/employee-logins")
def list_employee_logins(admin: dict = Depends(require_admin)):
    """Which employees already have a login, and whether it is enabled."""
    connection = None
    cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT
                e.employee_id,
                u.username,
                u.is_active
            FROM auth_users u
            INNER JOIN employees e ON e.id = u.employee_id
            WHERE u.role = 'EMPLOYEE'
            """
        )

        return {
            "logins": [
                {
                    "employee_id": row["employee_id"],
                    "username": row["username"],
                    "is_active": bool(row["is_active"])
                }
                for row in cursor.fetchall()
            ]
        }

    except Exception as e:
        logger.exception("Failed to list employee logins", exc_info=e)
        raise HTTPException(
            status_code=500,
            detail="Failed to list employee logins"
        )

    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


@app.post("/employees/{employee_id}/login", status_code=201)
def create_employee_login(
    employee_id: str,
    payload: EmployeeLoginCreate,
    admin: dict = Depends(require_admin)
):
    """Create the login (username = employee ID) for an existing employee."""
    connection = None
    cursor = None

    try:
        employee_id = employee_id.strip()
        password = _resolve_password(payload.password)

        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT id, employee_id, full_name
            FROM employees
            WHERE employee_id = %s
            """,
            (employee_id,)
        )
        employee = cursor.fetchone()

        if not employee:
            raise HTTPException(status_code=404, detail="Employee not found")

        cursor.execute(
            """
            SELECT id
            FROM auth_users
            WHERE employee_id = %s
               OR username = %s
            LIMIT 1
            """,
            (employee["id"], employee["employee_id"])
        )

        if cursor.fetchone():
            raise HTTPException(
                status_code=409,
                detail="This employee already has a login. Use Reset Password instead."
            )

        cursor.execute(
            """
            INSERT INTO auth_users
            (username, password_hash, role, employee_id, is_active, must_change_password)
            VALUES (%s, %s, 'EMPLOYEE', %s, 1, 1)
            """,
            (
                employee["employee_id"],
                hash_password(password),
                employee["id"]
            )
        )

        connection.commit()

        return {
            "message": "Employee login created successfully",
            "employee_id": employee["employee_id"],
            "employee_name": employee["full_name"],
            "username": employee["employee_id"],
            "password": password,
            "role": "EMPLOYEE"
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Exception as e:
        logger.exception("Failed to create employee login", exc_info=e)
        if connection:
            connection.rollback()
        raise HTTPException(
            status_code=500,
            detail="Failed to create employee login"
        )

    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


@app.post("/employees/{employee_id}/reset-password")
def reset_employee_password(
    employee_id: str,
    payload: EmployeePasswordReset,
    admin: dict = Depends(require_admin)
):
    """Set a new password for an employee login and sign them out everywhere."""
    connection = None
    cursor = None

    try:
        employee_id = employee_id.strip()
        password = _resolve_password(payload.password)

        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT u.id, u.username, e.full_name
            FROM auth_users u
            INNER JOIN employees e ON e.id = u.employee_id
            WHERE e.employee_id = %s
              AND u.role = 'EMPLOYEE'
            LIMIT 1
            """,
            (employee_id,)
        )
        user = cursor.fetchone()

        if not user:
            raise HTTPException(
                status_code=404,
                detail="This employee does not have a login yet. Create one first."
            )

        cursor.execute(
            "UPDATE auth_users SET password_hash = %s, must_change_password = 1 WHERE id = %s",
            (hash_password(password), user["id"])
        )

        # Old sessions stop working; the employee must sign in again.
        cursor.execute(
            "DELETE FROM auth_sessions WHERE user_id = %s",
            (user["id"],)
        )

        connection.commit()

        return {
            "message": "Password reset successfully",
            "employee_id": employee_id,
            "employee_name": user["full_name"],
            "username": user["username"],
            "password": password
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Exception as e:
        logger.exception("Failed to reset employee password", exc_info=e)
        if connection:
            connection.rollback()
        raise HTTPException(
            status_code=500,
            detail="Failed to reset password"
        )

    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


@app.put("/employees/{employee_id}/login/status")
def set_employee_login_status(
    employee_id: str,
    payload: EmployeeLoginStatus,
    admin: dict = Depends(require_admin)
):
    """Enable or disable an employee's login. Disabling signs them out."""
    connection = None
    cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT u.id
            FROM auth_users u
            INNER JOIN employees e ON e.id = u.employee_id
            WHERE e.employee_id = %s
              AND u.role = 'EMPLOYEE'
            LIMIT 1
            """,
            (employee_id.strip(),)
        )
        user = cursor.fetchone()

        if not user:
            raise HTTPException(
                status_code=404,
                detail="This employee does not have a login yet."
            )

        cursor.execute(
            "UPDATE auth_users SET is_active = %s WHERE id = %s",
            (1 if payload.is_active else 0, user["id"])
        )

        if not payload.is_active:
            cursor.execute(
                "DELETE FROM auth_sessions WHERE user_id = %s",
                (user["id"],)
            )

        connection.commit()

        return {
            "message": (
                "Login enabled" if payload.is_active else "Login disabled"
            ),
            "employee_id": employee_id.strip(),
            "is_active": payload.is_active
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise

    except Exception as e:
        logger.exception("Failed to update employee login status", exc_info=e)
        if connection:
            connection.rollback()
        raise HTTPException(
            status_code=500,
            detail="Failed to update login status"
        )

    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()



@app.post(
    "/register-face",
    status_code=201,
    dependencies=[Depends(require_admin_or_device)]
)
async def register_face(

    employee_id: str = Form(...),

    source: str = Form(...),

    image: UploadFile = File(...)
):

    connection = None
    cursor = None

    try:


        if image.content_type not in [
            "image/jpeg",
            "image/jpg"
        ]:

            raise HTTPException(
                status_code=400,
                detail="Only JPEG images are allowed"
            )


        image_data = await image.read()

        if not image_data:

            raise HTTPException(
                status_code=400,
                detail="Uploaded image is empty"
            )


        image_array = np.frombuffer(
            image_data,
            dtype=np.uint8
        )

        frame = cv2.imdecode(
            image_array,
            cv2.IMREAD_COLOR
        )

        if frame is None:

            raise HTTPException(
                status_code=400,
                detail="Invalid JPEG image"
            )


        connection = get_db_connection()

        cursor = connection.cursor(
            dictionary=True
        )


        cursor.execute(
            """
            SELECT
                id,
                employee_id,
                full_name
            FROM employees
            WHERE employee_id = %s
            """,
            (employee_id,)
        )

        employee = cursor.fetchone()

        if not employee:

            raise HTTPException(
                status_code=404,
                detail="Employee not found"
            )

        employee_db_id = employee["id"]


        try:

            embedding = generate_embedding(
                image_data
            )

        except ValueError as e:

            raise HTTPException(
                status_code=400,
                detail=str(e)
            )


        embedding_bytes = embedding.astype(
            np.float32
        ).tobytes()


        os.makedirs(
            os.path.join(
                "uploads",
                "faces"
            ),
            exist_ok=True
        )


        filename = f"{employee_id}.jpg"

        image_path = os.path.join(
            "uploads",
            "faces",
            filename
        )

        with open(
            image_path,
            "wb"
        ) as file:

            file.write(image_data)


        cursor.execute(
            """
            SELECT id
            FROM face_records
            WHERE employee_id = %s
              AND status = 'ACTIVE'
            """,
            (employee_db_id,)
        )

        existing_face = cursor.fetchone()


        if existing_face:

            cursor.execute(
                """
                UPDATE face_records
                SET
                    image_path = %s,
                    embedding = %s,
                    registered_at = CURRENT_TIMESTAMP,
                    status = 'ACTIVE'
                WHERE id = %s
                """,
                (
                    image_path,
                    embedding_bytes,
                    existing_face["id"]
                )
            )

            message = (
                "Face registration updated successfully"
            )


        else:

            cursor.execute(
                """
                INSERT INTO face_records
                (
                    employee_id,
                    image_path,
                    embedding,
                    status
                )
                VALUES
                (
                    %s,
                    %s,
                    %s,
                    'ACTIVE'
                )
                """,
                (
                    employee_db_id,
                    image_path,
                    embedding_bytes
                )
            )

            message = (
                "Face registered successfully"
            )


        connection.commit()


        return {

            "message": message,

            "employee_id": employee_id,

            "employee_name": employee[
                "full_name"
            ],

            "source": source,

            "image_path": image_path,

            "embedding_generated": True,

            "embedding_dimension": int(
                len(embedding)
            )
        }

    except HTTPException:

        if connection:
            connection.rollback()

        raise

    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)

        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail=(
                f"Face registration failed"
            )
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()



@app.post("/attendance", dependencies=[Depends(require_device_key)])
async def mark_attendance(

    source: str = Form(...),

    image: UploadFile = File(...),

    attendance_date: str | None = Form(None),

    attendance_time: str | None = Form(None),

    # The ESP32 firmware / integration manual send "date" and "time".
    device_date: str | None = Form(None, alias="date"),

    device_time: str | None = Form(None, alias="time")

):

    connection = None
    cursor = None

    try:

        # Accept both spellings so offline timestamps are no longer ignored.
        attendance_date = attendance_date or device_date
        attendance_time = attendance_time or device_time

        source = source.strip().upper()

        if source != "IOT":

            raise HTTPException(
                status_code=400,
                detail=(
                    "This endpoint accepts IOT attendance only. "
                    "Web attendance must be marked from the employee portal."
                )
            )


        if image.content_type not in [
            "image/jpeg",
            "image/jpg"
        ]:

            raise HTTPException(
                status_code=400,
                detail="Only JPEG images are allowed"
            )


        image_data = await image.read()

        if not image_data:

            raise HTTPException(
                status_code=400,
                detail="Uploaded image is empty"
            )


        try:

            captured_embedding = generate_embedding(
                image_data
            )

        except ValueError as e:

            raise HTTPException(
                status_code=400,
                detail=str(e)
            )


        if (
            attendance_date
            and attendance_date.strip()
        ):

            try:

                parsed_date = datetime.strptime(
                    attendance_date.strip(),
                    "%Y-%m-%d"
                ).date()

            except ValueError:

                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Invalid date format. "
                        "Use YYYY-MM-DD"
                    )
                )

        else:

            parsed_date = date.today()


        if (
            attendance_time
            and attendance_time.strip()
        ):

            try:

                parsed_time = datetime.strptime(
                    attendance_time.strip(),
                    "%H:%M:%S"
                ).time()

            except ValueError:

                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Invalid time format. "
                        "Use HH:MM:SS"
                    )
                )

        else:

            parsed_time = (
                datetime.now()
                .time()
                .replace(microsecond=0)
            )

        attendance_datetime = datetime.combine(
            parsed_date,
            parsed_time
        )

        # A device clock that is ahead of the server cannot create future records.
        if attendance_datetime > datetime.now() + timedelta(minutes=5):
            raise HTTPException(
                status_code=400,
                detail="Attendance time is in the future. Check the device clock."
            )


        connection = get_db_connection()

        cursor = connection.cursor(
            dictionary=True
        )


        cursor.execute(
            """
            SELECT
                fr.id AS face_record_id,
                fr.employee_id AS employee_db_id,
                fr.embedding,
                e.employee_id,
                e.full_name
            FROM face_records fr
            INNER JOIN employees e
                ON fr.employee_id = e.id
            WHERE fr.status = 'ACTIVE'
              AND e.status = 'ACTIVE'
              AND fr.embedding IS NOT NULL
            """
        )

        registered_faces = cursor.fetchall()

        if not registered_faces:

            raise HTTPException(
                status_code=404,
                detail="No registered faces found"
            )


        best_match = None
        best_result = None

        for registered_face in registered_faces:

            registered_embedding = np.frombuffer(
                registered_face["embedding"],
                dtype=np.float32
            )

            if registered_embedding.size == 0:
                continue

            result = verify_face(
                captured_embedding,
                registered_embedding,
                threshold=FACE_MATCH_THRESHOLD
            )

            if (
                best_result is None
                or result["similarity"]
                > best_result["similarity"]
            ):

                best_result = result

                best_match = registered_face


        if (
            best_match is None
            or best_result is None
            or not best_result["match"]
        ):

            raise HTTPException(
                status_code=404,
                detail={
                    "message": "Face not recognized",

                    "attendance_recorded": False,

                    "similarity": (
                        round(
                            best_result["similarity"],
                            4
                        )
                        if best_result
                        else None
                    ),

                    "threshold": (
                        FACE_MATCH_THRESHOLD
                    )
                }
            )


        employee_db_id = best_match[
            "employee_db_id"
        ]

        employee_id = best_match[
            "employee_id"
        ]

        employee_name = best_match[
            "full_name"
        ]

        similarity = best_result[
            "similarity"
        ]

        # Close older open sessions as incomplete.
        incomplete_sessions = mark_previous_incomplete_sessions(
            cursor,
            employee_db_id,
            parsed_date
        )

        # Employees can have more than one completed session in a day.
        # Only the currently active session matters for the next scan.
        # If there is no active session, start a new one.

        cursor.execute(
            """
            SELECT
                id,
                check_in_time,
                check_out_time,
                working_minutes,
                status,
                source
            FROM attendance
            WHERE employee_id = %s
              AND attendance_date = %s
              AND status = 'IN_PROGRESS'
              AND check_out_time IS NULL
            ORDER BY id DESC
            LIMIT 1
            """,
            (
                employee_db_id,
                parsed_date
            )
        )

        existing_attendance = cursor.fetchone()

        # IoT attendance flow

        if source == "IOT":


            if not existing_attendance:

                ensure_session_allowed(
                    cursor,
                    employee_db_id,
                    parsed_date
                )

                device_id = None

                cursor.execute(
                    """
                    SELECT id
                    FROM iot_devices
                    WHERE device_id = 'ESP_CAM_001'
                      AND status = 'ACTIVE'
                    LIMIT 1
                    """
                )

                device = cursor.fetchone()

                if device:

                    device_id = device["id"]

                cursor.execute(
                    """
                    INSERT INTO attendance
                    (
                        employee_id,
                        attendance_date,
                        source,
                        device_id,
                        check_in_time,
                        working_minutes,
                        status
                    )
                    VALUES
                    (
                        %s,
                        %s,
                        %s,
                        %s,
                        %s,
                        0,
                        'IN_PROGRESS'
                    )
                    """,
                    (
                        employee_db_id,
                        parsed_date,
                        source,
                        device_id,
                        attendance_datetime
                    )
                )

                attendance_id = cursor.lastrowid

                connection.commit()

                return {

                    "message": (
                        "Attendance check-in successful"
                    ),

                    "attendance_id": attendance_id,

                    "employee_id": employee_id,

                    "employee_name": employee_name,

                    "attendance_date": str(
                        parsed_date
                    ),

                    "check_in_time": (
                        attendance_datetime.isoformat(
                            sep=" "
                        )
                    ),

                    "check_out_time": None,

                    "working_minutes": 0,

                    "status": "IN_PROGRESS",

                    "incomplete_sessions_marked": incomplete_sessions,

                    "source": source,

                    "face_verified": True,

                    "similarity": round(
                        similarity,
                        4
                    ),

                    "threshold": (
                        FACE_MATCH_THRESHOLD
                    )
                }


            if (
                existing_attendance[
                    "check_out_time"
                ] is None
            ):

                check_in_time = (
                    existing_attendance[
                        "check_in_time"
                    ]
                )

                time_difference = (
                    attendance_datetime
                    - check_in_time
                ).total_seconds()

                # Make sure the supplied time is valid.
                if time_difference < 0:

                    raise HTTPException(
                        status_code=400,
                        detail=(
                            "Attendance time cannot "
                            "be earlier than check-in time"
                        )
                    )

                # Ignore a second scan that arrives too quickly.
                if (
                    time_difference
                    < DUPLICATE_WINDOW_SECONDS
                ):

                    raise HTTPException(
                        status_code=409,
                        detail={
                            "message": (
                                "Duplicate attendance "
                                "scan detected"
                            ),

                            "attendance_recorded": False
                        }
                    )

                working_minutes = int(
                    time_difference // 60
                )

                cursor.execute(
                    """
                    UPDATE attendance
                    SET
                        check_out_time = %s,
                        working_minutes = %s,
                        status = 'COMPLETED'
                    WHERE id = %s
                    """,
                    (
                        attendance_datetime,
                        working_minutes,
                        existing_attendance["id"]
                    )
                )

                connection.commit()

                return {

                    "message": (
                        "Attendance check-out successful"
                    ),

                    "attendance_id": (
                        existing_attendance["id"]
                    ),

                    "employee_id": employee_id,

                    "employee_name": employee_name,

                    "attendance_date": str(
                        parsed_date
                    ),

                    "check_in_time": str(
                        check_in_time
                    ),

                    "check_out_time": (
                        attendance_datetime.isoformat(
                            sep=" "
                        )
                    ),

                    "working_minutes": (
                        working_minutes
                    ),

                    "status": "COMPLETED",

                    "source": source,

                    "face_verified": True,

                    "similarity": round(
                        similarity,
                        4
                    ),

                    "threshold": (
                        FACE_MATCH_THRESHOLD
                    )
                }

        # Web attendance flow

        if source == "WEB":


            if (
                existing_attendance
                and existing_attendance[
                    "check_out_time"
                ] is None
            ):

                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": (
                            "Employee already has "
                            "an active attendance session"
                        ),

                        "attendance_recorded": False
                    }
                )


            ensure_session_allowed(
                cursor,
                employee_db_id,
                parsed_date
            )

            cursor.execute(
                """
                INSERT INTO attendance
                (
                    employee_id,
                    attendance_date,
                    source,
                    device_id,
                    check_in_time,
                    working_minutes,
                    status
                )
                VALUES
                (
                    %s,
                    %s,
                    %s,
                    NULL,
                    %s,
                    0,
                    'IN_PROGRESS'
                )
                """,
                (
                    employee_db_id,
                    parsed_date,
                    source,
                    attendance_datetime
                )
            )

            attendance_id = cursor.lastrowid

            connection.commit()

            return {

                "message": (
                    "Web attendance check-in successful"
                ),

                "attendance_id": attendance_id,

                "employee_id": employee_id,

                "employee_name": employee_name,

                "attendance_date": str(
                    parsed_date
                ),

                "check_in_time": (
                    attendance_datetime.isoformat(
                        sep=" "
                    )
                ),

                "check_out_time": None,

                "working_minutes": 0,

                "status": "IN_PROGRESS",

                "incomplete_sessions_marked": incomplete_sessions,

                "source": source,

                "face_verified": True,

                "similarity": round(
                    similarity,
                    4
                ),

                "threshold": (
                    FACE_MATCH_THRESHOLD
                )
            }

    # Handle expected request errors

    except HTTPException:

        if connection:
            connection.rollback()

        raise

    # Handle unexpected server errors

    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)

        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail=(
                f"Attendance processing failed"
            )
        )

    # Close database resources

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()

# WEB Attendance - Check-In

@app.post("/web-attendance", status_code=200)
async def web_attendance(
    image: UploadFile = File(...),
    latitude: float = Form(...),
    longitude: float = Form(...),
    accuracy: float | None = Form(None),
    visit_name: str | None = Form(None),
    visit_note: str | None = Form(None),
    client_visit_id: str | None = Form(None),
    client_time_ms: int | None = Form(None),
    user: dict = Depends(require_employee)
):

    connection = None
    cursor = None

    try:
        if not (-90 <= latitude <= 90):
            raise HTTPException(status_code=400, detail="Invalid latitude")

        if not (-180 <= longitude <= 180):
            raise HTTPException(status_code=400, detail="Invalid longitude")

        if image.content_type not in ["image/jpeg", "image/jpg"]:
            raise HTTPException(
                status_code=400,
                detail="Only JPEG images are allowed"
            )

        image_data = await image.read()

        if not image_data:
            raise HTTPException(status_code=400, detail="Uploaded image is empty")

        try:
            captured_embedding = generate_embedding(image_data)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        # Attendance is always for the logged-in employee (auth_users.employee_id = employees.id).
        employee_db_id = user["employee_id"]

        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        visit_name = (visit_name or "").strip()[:150] or None
        visit_note = (visit_note or "").strip()[:255] or None
        client_visit_id = (client_visit_id or "").strip()[:64] or None

        # Offline sync retry: the same visit is never recorded twice.
        if client_visit_id:
            cursor.execute(
                """
                SELECT id, employee_id, attendance_date, check_in_time, status
                FROM attendance WHERE client_visit_id = %s LIMIT 1
                """,
                (client_visit_id,)
            )
            already = cursor.fetchone()
            if already:
                if already["employee_id"] != employee_db_id:
                    raise HTTPException(status_code=409, detail="Duplicate visit id")
                return {
                    "message": "Visit was already recorded",
                    "duplicate": True,
                    "attendance_id": already["id"],
                    "attendance_date": str(already["attendance_date"]),
                    "check_in_time": str(already["check_in_time"]),
                    "status": already["status"]
                }

        # Server time, unless this is an offline record that passes the
        # offline-time rules (not future, <= 24 h old, in order).
        attendance_datetime, is_offline = resolve_event_time(
            cursor, employee_db_id, client_time_ms
        )
        parsed_date = attendance_datetime.date()

        cursor.execute(
            """
            SELECT
                e.employee_id,
                e.full_name,
                e.status,
                e.employee_type,
                fr.embedding
            FROM employees e
            LEFT JOIN face_records fr
                ON fr.employee_id = e.id
               AND fr.status = 'ACTIVE'
               AND fr.embedding IS NOT NULL
            WHERE e.id = %s
            ORDER BY fr.id DESC
            LIMIT 1
            """,
            (employee_db_id,)
        )

        own_record = cursor.fetchone()

        if not own_record:
            raise HTTPException(status_code=404, detail="Employee record not found")

        if own_record["status"] != "ACTIVE":
            raise HTTPException(
                status_code=403,
                detail="Your employee profile is not active. Please contact the admin."
            )

        if own_record["embedding"] is None:
            raise HTTPException(
                status_code=404,
                detail="No face is registered for your account. Please contact the admin."
            )

        # Compare the photo with the logged-in employee's OWN face only.
        best_result = verify_face(
            captured_embedding,
            np.frombuffer(own_record["embedding"], dtype=np.float32),
            threshold=FACE_MATCH_THRESHOLD
        )

        if not best_result["match"]:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Face does not match the logged-in employee. "
                    "Attendance was not recorded."
                )
            )

        employee_id = own_record["employee_id"]
        employee_name = own_record["full_name"]
        similarity = best_result["similarity"]

        # Close older open sessions as incomplete.
        incomplete_sessions = mark_previous_incomplete_sessions(
            cursor,
            employee_db_id,
            parsed_date
        )

        cursor.execute(
            """
            SELECT
                id,
                check_in_time,
                check_out_time,
                working_minutes,
                status
            FROM attendance
            WHERE employee_id = %s
              AND attendance_date = %s
              AND status = 'IN_PROGRESS'
              AND check_out_time IS NULL
            ORDER BY id DESC
            LIMIT 1
            """,
            (employee_db_id, parsed_date)
        )

        active_attendance = cursor.fetchone()

        if active_attendance:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Employee already has an active attendance session",
                    "attendance_recorded": False,
                    "attendance_id": active_attendance["id"]
                }
            )

        employee_type = own_record["employee_type"]
        field_employee = is_field_employee(employee_type)

        # A FIELD employee who pressed End Day cannot start another visit that day.
        if field_employee and day_is_ended(cursor, employee_db_id, parsed_date):
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "You have already ended your day. No more visits can be started today.",
                    "attendance_recorded": False,
                    "day_ended": True
                }
            )

        ensure_session_allowed(cursor, employee_db_id, parsed_date, employee_type)

        cursor.execute(
            """
            INSERT INTO attendance
            (
                employee_id,
                attendance_date,
                source,
                device_id,
                check_in_time,
                working_minutes,
                status,
                client_visit_id,
                visit_name,
                visit_note,
                is_offline,
                synced_at
            )
            VALUES
            (%s, %s, 'WEB', NULL, %s, 0, 'IN_PROGRESS', %s, %s, %s, %s, %s)
            """,
            (
                employee_db_id, parsed_date, attendance_datetime,
                client_visit_id, visit_name, visit_note,
                1 if is_offline else 0,
                datetime.now().replace(microsecond=0) if is_offline else None
            )
        )

        attendance_id = cursor.lastrowid

        cursor.execute(
            """
            INSERT INTO attendance_locations
            (
                attendance_id,
                latitude,
                longitude,
                location_name,
                location_type,
                distance_from_reference,
                recorded_at,
                accuracy_meters
            )
            VALUES
            (%s, %s, %s, %s, 'CHECK_IN', 0, %s, %s)
            """,
            (attendance_id, latitude, longitude, get_location_name(latitude, longitude), attendance_datetime, accuracy)
        )

        flags = []
        if is_offline:
            flags.append("OFFLINE")
        flags.append(accuracy_flag(accuracy))
        if field_employee:
            flags.extend(travel_flags_for_new_visit(
                cursor, employee_db_id, parsed_date, latitude, longitude, attendance_datetime, attendance_id
            ))
        add_flags(cursor, attendance_id, flags)

        cursor.execute(
            "SELECT COUNT(*) AS n FROM attendance WHERE employee_id = %s AND attendance_date = %s",
            (employee_db_id, parsed_date)
        )
        visit_number = int((cursor.fetchone() or {}).get("n") or 1)

        connection.commit()

        return {
            "message": "Web attendance check-in successful",
            "attendance_id": attendance_id,
            "visit_number": visit_number,
            "visit_name": visit_name,
            "employee_type": employee_type,
            "offline": is_offline,
            "flags": [f for f in flags if f],
            "employee_id": employee_id,
            "employee_name": employee_name,
            "attendance_date": str(parsed_date),
            "check_in_time": attendance_datetime.isoformat(sep=" "),
            "check_out_time": None,
            "working_minutes": 0,
            "status": "IN_PROGRESS",
            "incomplete_sessions_marked": incomplete_sessions,
            "source": "WEB",
            "face_verified": True,
            "similarity": round(similarity, 4),
            "threshold": FACE_MATCH_THRESHOLD,
            "latitude": latitude,
            "longitude": longitude
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise
    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)
        if connection:
            connection.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Web attendance check-in failed"
        )
    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


# Send a location alert to the supervisor

def send_supervisor_location_alert(
    employee_name,
    employee_code,
    attendance_id,
    location_type,
    latitude,
    longitude,
    distance,
    alert_message,
    alert_time
):
    """Send a newly-created location alert to the configured supervisor."""

    supervisor_email = os.getenv("SUPERVISOR_EMAIL")

    if not supervisor_email:
        return {
            "success": False,
            "message": "SUPERVISOR_EMAIL is not configured in .env"
        }

    subject = (
        f"FEMS Location Alert - {employee_code} - "
        f"Attendance {attendance_id}"
    )

    body = (
        "Hello,\n\n"
        "A location/geofence alert has been generated by the FEMS backend.\n\n"
        f"Employee: {employee_name}\n"
        f"Employee ID: {employee_code}\n"
        f"Attendance ID: {attendance_id}\n"
        f"Location Event: {location_type}\n"
        f"Latitude: {latitude}\n"
        f"Longitude: {longitude}\n"
        f"Distance from check-in reference: {distance:.2f} meters\n"
        f"Allowed radius: {LOCATION_RADIUS_METERS} meters\n"
        f"Alert time: {alert_time}\n"
        f"Message: {alert_message}\n\n"
        "Please review the employee's attendance/location activity.\n\n"
        "Regards,\n"
        "FEMS Backend"
    )

    return send_email(
        recipient_email=supervisor_email,
        subject=subject,
        body=body,
        email_type="LOCATION_ALERT"
    )


# Web attendance location tracking

@app.post("/web-attendance/{attendance_id}/location")
def update_web_attendance_location(
    attendance_id: int,
    latitude: float = Form(...),
    longitude: float = Form(...),
    accuracy: float | None = Form(None),
    user: dict = Depends(require_employee)
):

    connection = None
    cursor = None

    try:


        if not (-90 <= latitude <= 90):

            raise HTTPException(
                status_code=400,
                detail="Invalid latitude"
            )

        if not (-180 <= longitude <= 180):

            raise HTTPException(
                status_code=400,
                detail="Invalid longitude"
            )


        connection = get_db_connection()

        cursor = connection.cursor(
            dictionary=True
        )


        cursor.execute(
            """
            SELECT
                a.id,
                a.employee_id,
                a.attendance_date,
                a.source,
                a.status,
                e.employee_id AS employee_code,
                e.full_name AS employee_name
            FROM attendance a
            JOIN employees e ON e.id = a.employee_id
            WHERE a.id = %s
            """,
            (attendance_id,)
        )

        attendance = cursor.fetchone()

        if not attendance:

            raise HTTPException(
                status_code=404,
                detail="Attendance record not found"
            )

        if attendance["employee_id"] != user["employee_id"]:
            raise HTTPException(
                status_code=403,
                detail="This attendance session belongs to another employee"
            )


        if attendance["source"] != "WEB":

            raise HTTPException(
                status_code=400,
                detail=(
                    "Location tracking is only available "
                    "for WEB attendance"
                )
            )


        if attendance["status"] != "IN_PROGRESS":

            raise HTTPException(
                status_code=409,
                detail={
                    "message": (
                        "Attendance session is no longer active"
                    ),
                    "status": attendance["status"]
                }
            )


        cursor.execute(
            """
            SELECT
                id,
                latitude,
                longitude
            FROM attendance_locations
            WHERE attendance_id = %s
              AND location_type = 'CHECK_IN'
            ORDER BY id ASC
            LIMIT 1
            """,
            (attendance_id,)
        )

        reference_location = cursor.fetchone()

        if not reference_location:

            raise HTTPException(
                status_code=404,
                detail=(
                    "Check-in reference location not found"
                )
            )


        distance = calculate_distance(
            float(reference_location["latitude"]),
            float(reference_location["longitude"]),
            latitude,
            longitude
        )


        within_radius = (
            distance <= LOCATION_RADIUS_METERS
        )


        recorded_at = datetime.now()

        cursor.execute(
            """
            INSERT INTO attendance_locations
            (
                attendance_id,
                latitude,
                longitude,
                location_name,
                location_type,
                distance_from_reference,
                recorded_at,
                accuracy_meters
            )
            VALUES
            (
                %s,
                %s,
                %s,
                %s,
                'TRACKING',
                %s,
                %s,
                %s
            )
            """,
            (
                attendance_id,
                latitude,
                longitude,
                get_location_name(latitude, longitude),
                distance,
                recorded_at,
                accuracy
            )
        )

        location_id = cursor.lastrowid


        alert_created = False
        alert_id = None

        if not within_radius:

            # Check whether this session already has an open alert.
            cursor.execute(
                """
                SELECT
                    id
                FROM location_alerts
                WHERE attendance_id = %s
                  AND alert_status = 'OPEN'
                ORDER BY id DESC
                LIMIT 1
                """,
                (attendance_id,)
            )

            existing_alert = cursor.fetchone()

            # Only create a new alert when there is no open one.
            if not existing_alert:

                alert_message = (
                    "Employee moved outside the allowed "
                    "100-meter radius"
                )

                cursor.execute(
                    """
                    INSERT INTO location_alerts
                    (
                        attendance_id,
                        location_id,
                        distance_from_reference,
                        alert_status,
                        alert_message,
                        alert_at
                    )
                    VALUES
                    (
                        %s,
                        %s,
                        %s,
                        'OPEN',
                        %s,
                        %s
                    )
                    """,
                    (
                        attendance_id,
                        location_id,
                        distance,
                        alert_message,
                        recorded_at
                    )
                )

                alert_id = cursor.lastrowid
                alert_created = True

            else:

                alert_id = existing_alert["id"]

        else:

            # The employee is back inside the allowed area, so close the open alert.
            cursor.execute(
                """
                UPDATE location_alerts
                SET alert_status = 'RESOLVED'
                WHERE attendance_id = %s
                  AND alert_status = 'OPEN'
                """,
                (attendance_id,)
            )

        if within_radius:

            status_message = (
                "Employee is within the permitted "
                "100-meter radius"
            )

        else:

            status_message = (
                "Employee is outside the permitted "
                "100-meter radius"
            )

        # Save the location and any alert changes.
        connection.commit()

        # Notify the supervisor only when a new alert is opened.
        alert_email_status = None
        alert_email_message = None

        if alert_created:
            email_result = send_supervisor_location_alert(
                employee_name=attendance["employee_name"],
                employee_code=attendance["employee_code"],
                attendance_id=attendance_id,
                location_type="TRACKING",
                latitude=latitude,
                longitude=longitude,
                distance=distance,
                alert_message=alert_message,
                alert_time=recorded_at
            )

            alert_email_status = (
                "SENT" if email_result["success"] else "FAILED"
            )
            alert_email_message = email_result["message"]

        return {

            "message": (
                "Location tracking update recorded"
            ),

            "attendance_id": attendance_id,

            "location_id": location_id,

            "alert_created": alert_created,

            "alert_id": alert_id,

            "location_type": "TRACKING",

            "reference_latitude": (
                float(reference_location["latitude"])
            ),

            "reference_longitude": (
                float(reference_location["longitude"])
            ),

            "distance_from_reference": distance,

            "allowed_radius_meters": (
                LOCATION_RADIUS_METERS
            ),

            "within_allowed_radius": within_radius,

            "alert_email_status": alert_email_status,
            "alert_email_message": alert_email_message,

            "status": attendance["status"],

            "location_message": status_message,

            "recorded_at": (
                recorded_at.isoformat(
                    sep=" "
                )
            )

        }

    except HTTPException:

        if connection:

            connection.rollback()

        raise

    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)

        if connection:

            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail="Location tracking failed"
        )

    finally:

        if cursor:

            cursor.close()

        if connection:

            connection.close()

# Web attendance check-out

@app.post("/web-attendance/{attendance_id}/checkout")
def web_attendance_checkout(
    attendance_id: int,
    latitude: float = Form(...),
    longitude: float = Form(...),
    accuracy: float | None = Form(None),
    client_time_ms: int | None = Form(None),
    user: dict = Depends(require_employee)
):

    connection = None
    cursor = None

    try:
        if not (-90 <= latitude <= 90):
            raise HTTPException(status_code=400, detail="Invalid latitude")

        if not (-180 <= longitude <= 180):
            raise HTTPException(status_code=400, detail="Invalid longitude")

        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT
                a.id, a.employee_id, a.attendance_date, a.source,
                a.check_in_time, a.check_out_time, a.working_minutes, a.status,
                a.is_offline,
                e.employee_id AS employee_code,
                e.full_name AS employee_name
            FROM attendance a
            JOIN employees e ON e.id = a.employee_id
            WHERE a.id = %s
            LIMIT 1
            """,
            (attendance_id,)
        )

        attendance = cursor.fetchone()

        if not attendance:
            raise HTTPException(status_code=404, detail="Attendance record not found")

        if attendance["employee_id"] != user["employee_id"]:
            raise HTTPException(
                status_code=403,
                detail="This attendance session belongs to another employee"
            )

        if attendance["source"] != "WEB":
            raise HTTPException(
                status_code=400,
                detail="This attendance record is not a WEB attendance session"
            )

        if (
            attendance["status"] != "IN_PROGRESS"
            or attendance["check_out_time"] is not None
        ):
            raise HTTPException(
                status_code=409,
                detail="Attendance session is already checked out"
            )

        # Server time, unless this is an offline record that passes the
        # offline-time rules. (Ordering is checked against this visit's
        # own check-in below, not the employee's latest record.)
        checkout_datetime, checkout_offline = resolve_event_time(
            cursor, user["employee_id"], client_time_ms, check_order=False
        )

        check_in_time = attendance["check_in_time"]
        time_difference = (checkout_datetime - check_in_time).total_seconds()

        if time_difference < 0:
            raise HTTPException(
                status_code=400,
                detail="Attendance time cannot be earlier than check-in time"
            )

        if time_difference < DUPLICATE_WINDOW_SECONDS:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Duplicate attendance scan detected",
                    "attendance_recorded": False
                }
            )

        working_minutes = int(time_difference // 60)

        cursor.execute(
            """
            SELECT latitude, longitude
            FROM attendance_locations
            WHERE attendance_id = %s
              AND location_type = 'CHECK_IN'
            ORDER BY id ASC
            LIMIT 1
            """,
            (attendance_id,)
        )

        reference_location = cursor.fetchone()

        if not reference_location:
            raise HTTPException(
                status_code=404,
                detail="Check-in reference location not found"
            )

        distance = calculate_distance(
            float(reference_location["latitude"]),
            float(reference_location["longitude"]),
            latitude,
            longitude
        )

        within_radius = distance <= LOCATION_RADIUS_METERS

        cursor.execute(
            """
            INSERT INTO attendance_locations
            (
                attendance_id, latitude, longitude, location_name, location_type,
                distance_from_reference, recorded_at, accuracy_meters
            )
            VALUES
            (%s, %s, %s, %s, 'CHECK_OUT', %s, %s, %s)
            """,
            (attendance_id, latitude, longitude, get_location_name(latitude, longitude), distance, checkout_datetime, accuracy)
        )

        checkout_location_id = cursor.lastrowid

        alert_created = False
        alert_id = None

        if not within_radius:
            cursor.execute(
                """
                SELECT id
                FROM location_alerts
                WHERE attendance_id = %s
                  AND alert_status = 'OPEN'
                ORDER BY id DESC
                LIMIT 1
                """,
                (attendance_id,)
            )
            existing_alert = cursor.fetchone()

            if not existing_alert:
                cursor.execute(
                    """
                    INSERT INTO location_alerts
                    (
                        attendance_id, location_id, distance_from_reference,
                        alert_status, alert_message, alert_at
                    )
                    VALUES
                    (%s, %s, %s, 'OPEN', %s, %s)
                    """,
                    (
                        attendance_id,
                        checkout_location_id,
                        distance,
                        "Employee checked out outside the permitted 100-meter radius",
                        checkout_datetime
                    )
                )
                alert_id = cursor.lastrowid
                alert_created = True
        else:
            cursor.execute(
                """
                UPDATE location_alerts
                SET alert_status = 'RESOLVED'
                WHERE attendance_id = %s
                  AND alert_status = 'OPEN'
                """,
                (attendance_id,)
            )

        cursor.execute(
            """
            UPDATE attendance
            SET
                check_out_time = %s,
                working_minutes = %s,
                status = 'COMPLETED'
            WHERE id = %s
            """,
            (checkout_datetime, working_minutes, attendance_id)
        )

        visit_flags = []
        if checkout_offline:
            visit_flags.append("OFFLINE")
            cursor.execute(
                "UPDATE attendance SET is_offline = 1, synced_at = %s WHERE id = %s",
                (datetime.now().replace(microsecond=0), attendance_id)
            )
        visit_flags.append(accuracy_flag(accuracy, "_OUT"))
        visit_flags.extend(tracking_flags_for_visit(
            cursor, attendance_id, check_in_time, checkout_datetime,
            skip_gap=bool(attendance.get("is_offline")) or checkout_offline
        ))
        add_flags(cursor, attendance_id, visit_flags)

        connection.commit()

        # Notify the supervisor only when a new alert is opened.
        alert_email_status = None
        alert_email_message = None

        if alert_created:
            email_result = send_supervisor_location_alert(
                employee_name=attendance["employee_name"],
                employee_code=attendance["employee_code"],
                attendance_id=attendance_id,
                location_type="CHECK_OUT",
                latitude=latitude,
                longitude=longitude,
                distance=distance,
                alert_message=(
                    "Employee checked out outside the permitted "
                    f"{LOCATION_RADIUS_METERS}-meter radius"
                ),
                alert_time=checkout_datetime
            )

            alert_email_status = (
                "SENT" if email_result["success"] else "FAILED"
            )
            alert_email_message = email_result["message"]

        # Add up the completed sessions for this employee and date.
        cursor.execute(
            """
            SELECT COALESCE(SUM(working_minutes), 0) AS total_working_minutes
            FROM attendance
            WHERE employee_id = %s
              AND attendance_date = %s
              AND status = 'COMPLETED'
              AND check_in_time IS NOT NULL
              AND check_out_time IS NOT NULL
            """,
            (attendance["employee_id"], attendance["attendance_date"])
        )
        total_row = cursor.fetchone()
        total_working_minutes = int(total_row["total_working_minutes"] or 0)

        return {
            "message": "Web attendance check-out successful",
            "attendance_id": attendance_id,
            "attendance_date": str(attendance["attendance_date"]),
            "check_in_time": str(check_in_time),
            "check_out_time": checkout_datetime.isoformat(sep=" "),
            "working_minutes": working_minutes,
            "working_hours": f"{working_minutes // 60} hours {working_minutes % 60} minutes",
            "total_daily_working_minutes": total_working_minutes,
            "total_daily_working_hours": f"{total_working_minutes // 60} hours {total_working_minutes % 60} minutes",
            "alert_email_status": alert_email_status,
            "alert_email_message": alert_email_message,
            "status": "COMPLETED",
            "source": "WEB",
            "checkout_location": {
                "latitude": latitude,
                "longitude": longitude,
                "distance_from_reference": distance,
                "allowed_radius_meters": LOCATION_RADIUS_METERS,
                "within_allowed_radius": within_radius
            },
            "alert_created": alert_created,
            "alert_id": alert_id,
            "flags": [f for f in visit_flags if f]
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise
    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)
        if connection:
            connection.rollback()
        raise HTTPException(
            status_code=500,
            detail=f"Web attendance check-out failed"
        )
    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()



# Offline sync: check-out addressed by the visit's client id

@app.post("/web-attendance/checkout-by-client")
def web_attendance_checkout_by_client(
    client_visit_id: str = Form(...),
    latitude: float = Form(...),
    longitude: float = Form(...),
    accuracy: float | None = Form(None),
    client_time_ms: int | None = Form(None),
    user: dict = Depends(require_employee)
):
    """
    Used when a visit was checked in offline: the phone does not know the
    server's attendance id yet, only the client id it generated.
    """
    client_visit_id = (client_visit_id or "").strip()[:64]

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)
    try:
        cursor.execute(
            """
            SELECT id, status, check_out_time
            FROM attendance
            WHERE client_visit_id = %s AND employee_id = %s
            LIMIT 1
            """,
            (client_visit_id, user["employee_id"])
        )
        visit = cursor.fetchone()
    finally:
        cursor.close()
        connection.close()

    if not visit:
        raise HTTPException(
            status_code=404,
            detail="Visit not found. Its check-in has not been synced yet."
        )

    if visit["status"] == "COMPLETED" and visit["check_out_time"] is not None:
        return {
            "message": "Visit was already checked out",
            "duplicate": True,
            "attendance_id": visit["id"],
            "status": "COMPLETED"
        }

    return web_attendance_checkout(
        attendance_id=visit["id"],
        latitude=latitude,
        longitude=longitude,
        accuracy=accuracy,
        client_time_ms=client_time_ms,
        user=user
    )


# End Day (FIELD employees)

@app.post("/work-day/end")
def end_work_day(
    client_event_id: str | None = Form(None),
    client_time_ms: int | None = Form(None),
    user: dict = Depends(require_employee)
):
    """
    The employee presses End Day after the last visit. Nothing closes a day
    automatically; a day that is never ended is flagged in the reports.
    """
    employee_db_id = user["employee_id"]
    client_event_id = (client_event_id or "").strip()[:64] or None

    connection = None
    cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        if client_event_id:
            cursor.execute(
                "SELECT employee_id, work_date, ended_at, total_visits FROM work_days WHERE client_event_id = %s",
                (client_event_id,)
            )
            already = cursor.fetchone()
            if already and already["employee_id"] == employee_db_id:
                return {
                    "message": "Day was already ended",
                    "duplicate": True,
                    "work_date": str(already["work_date"]),
                    "ended_at": str(already["ended_at"]),
                    "total_visits": already["total_visits"]
                }

        employee_type = get_employee_type(cursor, employee_db_id)
        if not is_field_employee(employee_type):
            raise HTTPException(
                status_code=403,
                detail="End Day is only used by field employees."
            )

        ended_at, is_offline = resolve_event_time(
            cursor, employee_db_id, client_time_ms, check_order=False
        )
        work_date = ended_at.date()

        existing = day_is_ended(cursor, employee_db_id, work_date)
        if existing:
            return {
                "message": "Day was already ended",
                "duplicate": True,
                "work_date": str(work_date),
                "ended_at": str(existing["ended_at"]),
                "total_visits": None
            }

        cursor.execute(
            """
            SELECT COUNT(*) AS n FROM attendance
            WHERE employee_id = %s AND status = 'IN_PROGRESS' AND check_out_time IS NULL
              AND attendance_date <= %s
            """,
            (employee_db_id, work_date)
        )
        if int((cursor.fetchone() or {}).get("n") or 0) > 0:
            raise HTTPException(
                status_code=409,
                detail="You still have a visit in progress. Check out of it before ending the day."
            )

        cursor.execute(
            """
            SELECT COUNT(*) AS n, MAX(check_out_time) AS last_out FROM attendance
            WHERE employee_id = %s AND attendance_date = %s AND source = 'WEB'
            """,
            (employee_db_id, work_date)
        )
        row = cursor.fetchone() or {}
        total_visits = int(row.get("n") or 0)

        if total_visits == 0:
            raise HTTPException(
                status_code=409,
                detail="No visits were recorded for this day, so there is nothing to end."
            )

        last_out = row.get("last_out")
        if is_offline and last_out is not None and ended_at < last_out:
            raise HTTPException(
                status_code=409,
                detail="End Day time is earlier than the last check-out."
            )

        cursor.execute(
            """
            INSERT INTO work_days
                (employee_id, work_date, ended_at, total_visits, is_offline, client_event_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (employee_db_id, work_date, ended_at, total_visits,
             1 if is_offline else 0, client_event_id)
        )
        connection.commit()

        return {
            "message": "Day ended successfully",
            "duplicate": False,
            "work_date": str(work_date),
            "ended_at": ended_at.isoformat(sep=" "),
            "total_visits": total_visits,
            "offline": is_offline
        }

    except HTTPException:
        if connection:
            connection.rollback()
        raise
    except Exception as e:
        logger.exception("End day failed", exc_info=e)
        if connection:
            connection.rollback()
        raise HTTPException(status_code=500, detail="Could not end the day")
    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


# Today's visits + day status for the logged-in employee

@app.get("/work-day/today")
def work_day_today(user: dict = Depends(require_employee)):
    employee_db_id = user["employee_id"]

    connection = None
    cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        employee_type = get_employee_type(cursor, employee_db_id)
        today = date.today()

        cursor.execute(
            """
            SELECT id, check_in_time, check_out_time, working_minutes, status,
                   visit_name, flags, is_offline
            FROM attendance
            WHERE employee_id = %s AND attendance_date = %s
            ORDER BY check_in_time ASC, id ASC
            """,
            (employee_db_id, today)
        )

        visits = []
        active_id = None
        for number, row in enumerate(cursor.fetchall(), start=1):
            if row["status"] == "IN_PROGRESS" and row["check_out_time"] is None:
                active_id = row["id"]
            visits.append({
                "attendance_id": row["id"],
                "number": number,
                "name": get_session_name(number, employee_type),
                "visit_name": row["visit_name"],
                "check_in_time": row["check_in_time"].isoformat(sep=" ") if row["check_in_time"] else None,
                "check_out_time": row["check_out_time"].isoformat(sep=" ") if row["check_out_time"] else None,
                "working_minutes": int(row["working_minutes"] or 0),
                "status": row["status"],
                "flags": [f for f in (row["flags"] or "").split(",") if f],
                "offline": bool(row["is_offline"])
            })

        ended = day_is_ended(cursor, employee_db_id, today)

        # Earlier days that have visits but were never ended
        not_ended = []
        if is_field_employee(employee_type):
            cursor.execute(
                """
                SELECT DISTINCT a.attendance_date
                FROM attendance a
                LEFT JOIN work_days w
                  ON w.employee_id = a.employee_id AND w.work_date = a.attendance_date
                WHERE a.employee_id = %s
                  AND a.attendance_date < %s
                  AND a.attendance_date >= %s
                  AND a.source = 'WEB'
                  AND w.id IS NULL
                ORDER BY a.attendance_date DESC
                """,
                (employee_db_id, today, today - timedelta(days=7))
            )
            not_ended = [str(r["attendance_date"]) for r in cursor.fetchall()]

        return {
            "employee_type": employee_type,
            "is_field": is_field_employee(employee_type),
            "date": str(today),
            "visits": visits,
            "active_attendance_id": active_id,
            "day_ended": bool(ended),
            "day_ended_at": str(ended["ended_at"]) if ended else None,
            "earlier_days_not_ended": not_ended,
            "radius_meters": LOCATION_RADIUS_METERS
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.exception("work-day/today failed", exc_info=e)
        raise HTTPException(status_code=500, detail="Failed to load today's visits")
    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


# Mark missed check-outs as incomplete

@app.post("/attendance/process-incomplete", dependencies=[Depends(require_admin)])
def process_incomplete_attendance():
    """
    Mark all previous-day open attendance sessions as INCOMPLETE.

    This endpoint is useful for daily processing/report generation.
    It does not modify today's active sessions.
    """

    connection = None
    cursor = None

    try:

        current_date = date.today()

        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            UPDATE attendance
            SET
                status = 'INCOMPLETE'
            WHERE attendance_date < %s
              AND status = 'IN_PROGRESS'
              AND check_out_time IS NULL
            """,
            (current_date,)
        )

        affected_rows = cursor.rowcount

        connection.commit()

        return {
            "message": "Previous-day incomplete sessions processed successfully",
            "processed_date": str(current_date),
            "sessions_marked_incomplete": affected_rows
        }

    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)

        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail=f"Failed to process incomplete attendance"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()


# Daily attendance report

@app.get("/attendance/report", dependencies=[Depends(require_admin)])
def get_daily_attendance_report(
    report_date: str | None = None
):
    """
    Generate a daily attendance report from IoT and WEB attendance data.

    The report includes:
    - employee details
    - all attendance sessions for the selected date
    - check-in / check-out times
    - session working minutes and hours
    - total completed working time for the employee
    - WEB check-in / tracking / check-out locations
    - location alerts generated during the session

    Only COMPLETED sessions are included in the working-hours total.
    IN_PROGRESS and INCOMPLETE sessions remain visible but contribute
    zero to the completed working-hours total.
    """

    connection = None
    cursor = None

    try:

        if report_date and report_date.strip():

            try:
                parsed_report_date = datetime.strptime(
                    report_date.strip(),
                    "%Y-%m-%d"
                ).date()

            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid report date format. Use YYYY-MM-DD"
                )

        else:
            parsed_report_date = date.today()

        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT
                e.id AS employee_db_id,
                e.employee_id,
                e.full_name,
                e.email,
                e.employee_type,
                e.department,
                e.designation,
                e.status AS employee_status,
                a.id AS attendance_id,
                a.attendance_date,
                a.source,
                a.device_id,
                a.check_in_time,
                a.check_out_time,
                a.working_minutes,
                a.status AS attendance_status,
                a.visit_name,
                a.flags AS visit_flags,
                a.is_offline
            FROM employees e
            LEFT JOIN attendance a
                ON a.employee_id = e.id
               AND a.attendance_date = %s
            ORDER BY
                e.id,
                a.check_in_time,
                a.id
            """,
            (parsed_report_date,)
        )

        rows = cursor.fetchall()

        cursor.execute(
            "SELECT employee_id, ended_at FROM work_days WHERE work_date = %s",
            (parsed_report_date,)
        )
        day_ended_by_employee = {
            r["employee_id"]: r["ended_at"] for r in cursor.fetchall()
        }

        attendance_ids = [
            row["attendance_id"]
            for row in rows
            if row["attendance_id"] is not None
        ]

        locations_by_attendance = {}
        alerts_by_attendance = {}

        if attendance_ids:

            placeholders = ",".join(
                ["%s"] * len(attendance_ids)
            )

            # Web and IoT location records

            cursor.execute(
                f"""
                SELECT
                    id,
                    attendance_id,
                    latitude,
                    longitude,
                    location_name,
                    location_type,
                    distance_from_reference,
                    recorded_at
                FROM attendance_locations
                WHERE attendance_id IN ({placeholders})
                ORDER BY attendance_id, id
                """,
                tuple(attendance_ids)
            )

            location_rows = cursor.fetchall()

            for location in location_rows:

                attendance_id = location["attendance_id"]

                locations_by_attendance.setdefault(
                    attendance_id,
                    []
                ).append(location)

            # Location alerts

            cursor.execute(
                f"""
                SELECT
                    id,
                    attendance_id,
                    location_id,
                    distance_from_reference,
                    alert_status,
                    alert_message,
                    alert_at,
                    created_at
                FROM location_alerts
                WHERE attendance_id IN ({placeholders})
                ORDER BY attendance_id, id
                """,
                tuple(attendance_ids)
            )

            alert_rows = cursor.fetchall()

            for alert in alert_rows:

                attendance_id = alert["attendance_id"]

                alerts_by_attendance.setdefault(
                    attendance_id,
                    []
                ).append(alert)

        employee_reports = []
        employee_map = {}

        for row in rows:

            employee_db_id = row["employee_db_id"]

            if employee_db_id not in employee_map:

                employee_report = {
                    "employee_id": row["employee_id"],
                    "employee_name": row["full_name"],
                    "email": row["email"],
                    "employee_type": row["employee_type"],
                    "department": row["department"],
                    "designation": row["designation"],
                    "employee_status": row["employee_status"],
                    "attendance_date": str(parsed_report_date),
                    "attendance_status": "ABSENT",
                    "sessions": [],
                    "completed_sessions": 0,
                    "incomplete_sessions": 0,
                    "active_sessions": 0,
                    "total_working_minutes": 0,
                    "total_working_hours": "0 hours 0 minutes",
                    "total_visits": 0,
                    "day_status": "",
                    "day_ended_at": (
                        day_ended_by_employee[employee_db_id].isoformat(sep=" ")
                        if employee_db_id in day_ended_by_employee else None
                    )
                }

                employee_map[employee_db_id] = employee_report
                employee_reports.append(employee_report)

            employee_report = employee_map[employee_db_id]

            attendance_id = row["attendance_id"]

            if attendance_id is None:
                continue

            attendance_status = row["attendance_status"]

            working_minutes = int(
                row["working_minutes"] or 0
            )

            if attendance_status == "COMPLETED":
                employee_report["completed_sessions"] += 1
                employee_report["total_working_minutes"] += working_minutes

            elif attendance_status == "INCOMPLETE":
                employee_report["incomplete_sessions"] += 1

            elif attendance_status == "IN_PROGRESS":
                employee_report["active_sessions"] += 1

            # Any attendance record means the employee is not absent.
            # Keep the current session status in the report.
            if employee_report["attendance_status"] == "ABSENT":
                employee_report["attendance_status"] = attendance_status
            elif attendance_status == "IN_PROGRESS":
                employee_report["attendance_status"] = "IN_PROGRESS"
            elif (
                attendance_status == "COMPLETED"
                and employee_report["attendance_status"] != "IN_PROGRESS"
            ):
                employee_report["attendance_status"] = "COMPLETED"
            elif attendance_status == "INCOMPLETE":
                if employee_report["attendance_status"] not in [
                    "IN_PROGRESS",
                    "COMPLETED"
                ]:
                    employee_report["attendance_status"] = "INCOMPLETE"

            session_locations = locations_by_attendance.get(
                attendance_id,
                []
            )

            check_in_location = None
            tracking_locations = []
            check_out_location = None

            for location in session_locations:

                location_data = {
                    "location_id": location["id"],
                    "latitude": float(location["latitude"]),
                    "longitude": float(location["longitude"]),
                    "location_name": location.get("location_name"),
                    "distance_from_reference": (
                        float(location["distance_from_reference"])
                        if location["distance_from_reference"] is not None
                        else None
                    ),
                    "recorded_at": (
                        location["recorded_at"].isoformat(sep=" ")
                        if location["recorded_at"] is not None
                        else None
                    )
                }

                if location["location_type"] == "CHECK_IN":
                    check_in_location = location_data

                elif location["location_type"] == "TRACKING":
                    tracking_locations.append(location_data)

                elif location["location_type"] == "CHECK_OUT":
                    check_out_location = location_data

            session_alerts = []

            # Look up where each alert happened (area name + coordinates).
            locations_by_id = {
                location["id"]: location
                for location in session_locations
            }

            for alert in alerts_by_attendance.get(
                attendance_id,
                []
            ):

                alert_location = locations_by_id.get(
                    alert["location_id"]
                ) or {}

                session_alerts.append({
                    "alert_id": alert["id"],
                    "location_id": alert["location_id"],
                    "location_name": alert_location.get("location_name"),
                    "latitude": (
                        float(alert_location["latitude"])
                        if alert_location.get("latitude") is not None
                        else None
                    ),
                    "longitude": (
                        float(alert_location["longitude"])
                        if alert_location.get("longitude") is not None
                        else None
                    ),
                    "distance_from_reference": (
                        float(alert["distance_from_reference"])
                        if alert["distance_from_reference"] is not None
                        else None
                    ),
                    "alert_status": alert["alert_status"],
                    "alert_message": alert["alert_message"],
                    "alert_at": (
                        alert["alert_at"].isoformat(sep=" ")
                        if alert["alert_at"] is not None
                        else None
                    )
                })

            session_number = len(employee_report["sessions"]) + 1

            session = {
                "attendance_id": attendance_id,
                "session_number": session_number,
                "session_name": get_session_name(session_number, row["employee_type"]),
                "visit_name": row["visit_name"],
                "flags": [f for f in (row["visit_flags"] or "").split(",") if f],
                "offline": bool(row["is_offline"]),
                "source": row["source"],
                "device_id": row["device_id"],
                "check_in_time": (
                    row["check_in_time"].isoformat(sep=" ")
                    if row["check_in_time"] is not None
                    else None
                ),
                "check_out_time": (
                    row["check_out_time"].isoformat(sep=" ")
                    if row["check_out_time"] is not None
                    else None
                ),
                "working_minutes": working_minutes,
                "working_hours": (
                    f"{working_minutes // 60} hours "
                    f"{working_minutes % 60} minutes"
                ),
                "status": attendance_status,
                "web_location": {
                    "check_in": check_in_location,
                    "tracking": tracking_locations,
                    "check_out": check_out_location
                } if row["source"] == "WEB" else None,
                "location_alerts": session_alerts
            }

            employee_report["sessions"].append(session)

        for employee_report in employee_reports:

            employee_report["total_visits"] = len(employee_report["sessions"])

            if is_field_employee(employee_report["employee_type"]) and employee_report["sessions"]:
                if employee_report["day_ended_at"]:
                    employee_report["day_status"] = (
                        "Ended at " + _time_only(employee_report["day_ended_at"])
                    )
                elif parsed_report_date >= date.today():
                    employee_report["day_status"] = "Day open"
                else:
                    employee_report["day_status"] = "DAY NOT ENDED"

            total_minutes = employee_report[
                "total_working_minutes"
            ]

            employee_report[
                "total_working_hours"
            ] = (
                f"{total_minutes // 60} hours "
                f"{total_minutes % 60} minutes"
            )

        return {
            "message": "Daily attendance report generated successfully",
            "report_date": str(parsed_report_date),
            "generated_at": datetime.now().isoformat(sep=" "),
            "employee_count": len(employee_reports),
            "employees": employee_reports
        }

    except HTTPException:

        if connection:
            connection.rollback()

        raise

    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)

        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail="Failed to generate daily attendance report"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()

# Report exports

def _format_report_datetime(value):
    if not value:
        return ""
    return str(value).replace("T", " ")


def _time_only(value):
    """'2026-10-21 09:05:00' -> '09:05:00' (empty if no value)."""
    if not value:
        return ""
    text = str(value).replace("T", " ")
    return text.split(" ", 1)[1] if " " in text else text


def _format_alert_area(alert):
    """Area name plus coordinates, e.g. 'Baner, Maharashtra (18.55910, 73.77990)'."""
    area = alert.get("location_name") or "Area name not available"
    latitude = alert.get("latitude")
    longitude = alert.get("longitude")

    if latitude is None or longitude is None:
        return area

    return f"{area} ({latitude:.5f}, {longitude:.5f})"


def _flatten_report_rows(report):
    """Convert the nested daily report into flat export rows."""
    rows = []

    for employee in report["employees"]:
        sessions = employee.get("sessions", [])

        if not sessions:
            rows.append({
                "Employee ID": employee["employee_id"],
                "Employee Name": employee["employee_name"],
                "Email": employee["email"],
                "Employee Type": employee["employee_type"],
                "Department": employee["department"],
                "Designation": employee["designation"],
                "Date": employee["attendance_date"],
                "Attendance Status": employee["attendance_status"],
                "Attendance ID": "",
                "Session": "",
                "Visit Name": "",
                "Source": "",
                "Device ID": "",
                "Check-In": "",
                "Check-Out": "",
                "Session Working Minutes": 0,
                "Session Working Hours": "0 hours 0 minutes",
                "Total Daily Working Minutes": employee["total_working_minutes"],
                "Total Daily Working Hours": employee["total_working_hours"],
                "Session Status": "",
                "Check-In Location": "",
                "Check-In Latitude": "",
                "Check-In Longitude": "",
                "Check-Out Location": "",
                "Check-Out Latitude": "",
                "Check-Out Longitude": "",
                "Tracking Points": 0,
                "Location Alerts": 0,
                "Alert Status": "",
                "Alert Details": "",
                "Flags": "",
                "Offline": "",
                "Total Visits": 0,
                "Day Status": ""
            })
            continue

        for session in sessions:
            web_location = session.get("web_location") or {}
            check_in = web_location.get("check_in") or {}
            check_out = web_location.get("check_out") or {}
            tracking = web_location.get("tracking") or []
            alerts = session.get("location_alerts") or []

            alert_statuses = ", ".join(
                str(alert.get("alert_status", "")) for alert in alerts
            )
            alert_details = " | ".join(
                (
                    f"{alert.get('alert_status', '')}: "
                    f"{alert.get('alert_message', '')} "
                    f"- {_format_alert_area(alert)}"
                )
                for alert in alerts
            )

            rows.append({
                "Employee ID": employee["employee_id"],
                "Employee Name": employee["employee_name"],
                "Email": employee["email"],
                "Employee Type": employee["employee_type"],
                "Department": employee["department"],
                "Designation": employee["designation"],
                "Date": employee["attendance_date"],
                "Attendance Status": employee["attendance_status"],
                "Attendance ID": session["attendance_id"],
                "Session": session.get("session_name", ""),
                "Visit Name": session.get("visit_name") or "",
                "Source": session["source"],
                "Device ID": session.get("device_id") or "",
                "Check-In": _format_report_datetime(session.get("check_in_time")),
                "Check-Out": _format_report_datetime(session.get("check_out_time")),
                "Session Working Minutes": session["working_minutes"],
                "Session Working Hours": session["working_hours"],
                "Total Daily Working Minutes": employee["total_working_minutes"],
                "Total Daily Working Hours": employee["total_working_hours"],
                "Session Status": session["status"],
                "Check-In Location": check_in.get("location_name", ""),
                "Check-In Latitude": check_in.get("latitude", ""),
                "Check-In Longitude": check_in.get("longitude", ""),
                "Check-Out Location": check_out.get("location_name", ""),
                "Check-Out Latitude": check_out.get("latitude", ""),
                "Check-Out Longitude": check_out.get("longitude", ""),
                "Tracking Points": len(tracking),
                "Location Alerts": len(alerts),
                "Alert Status": alert_statuses,
                "Alert Details": alert_details,
                "Flags": ", ".join(session.get("flags") or []),
                "Offline": "Yes" if session.get("offline") else "",
                "Total Visits": employee.get("total_visits", 0),
                "Day Status": employee.get("day_status", "")
            })

    return rows


def _build_alert_rows(report):
    """Build a separate location-alert export sheet."""
    rows = []
    for employee in report["employees"]:
        for session in employee.get("sessions", []):
            for alert in session.get("location_alerts", []):
                rows.append({
                    "Employee ID": employee["employee_id"],
                    "Employee Name": employee["employee_name"],
                    "Date": employee["attendance_date"],
                    "Attendance ID": session["attendance_id"],
                    "Source": session["source"],
                    "Alert ID": alert["alert_id"],
                    "Location ID": alert["location_id"],
                    "Area Name": alert.get("location_name") or "Area name not available",
                    "Latitude": alert.get("latitude", ""),
                    "Longitude": alert.get("longitude", ""),
                    "Alert Status": alert["alert_status"],
                    "Alert Message": alert["alert_message"],
                    "Alert Time": _format_report_datetime(alert["alert_at"])
                })
    return rows


@app.get("/attendance/report/csv", dependencies=[Depends(require_admin)])
def export_daily_attendance_csv(report_date: str | None = None):
    """Download the daily attendance report as CSV."""
    report = get_daily_attendance_report(report_date)
    rows = _flatten_report_rows(report)

    fieldnames = [
        "Employee ID", "Employee Name", "Email", "Employee Type",
        "Department", "Designation", "Date", "Attendance Status",
        "Attendance ID", "Session", "Visit Name", "Source", "Device ID", "Check-In", "Check-Out",
        "Session Working Minutes", "Session Working Hours",
        "Total Daily Working Minutes", "Total Daily Working Hours",
        "Session Status", "Check-In Location", "Check-In Latitude", "Check-In Longitude",
        "Check-Out Location", "Check-Out Latitude", "Check-Out Longitude", "Tracking Points",
        "Location Alerts", "Alert Status", "Alert Details",
        "Flags", "Offline", "Total Visits", "Day Status"
    ]

    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)

    content = output.getvalue().encode("utf-8-sig")
    filename = f"attendance_report_{report['report_date']}.csv"

    return StreamingResponse(
        io.BytesIO(content),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


def _generate_daily_attendance_excel(report_date=None):
    """Generate the daily attendance Excel workbook in memory."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, Alignment
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise HTTPException(
            status_code=500,
            detail="Excel export requires openpyxl. Install it with: pip install openpyxl"
        )

    report = get_daily_attendance_report(report_date)
    session_rows = _flatten_report_rows(report)
    alert_rows = _build_alert_rows(report)

    workbook = Workbook()

    summary = workbook.active
    summary.title = "Summary"
    summary_headers = [
        "Employee ID", "Employee Name", "Employee Type", "Department",
        "Designation", "Date", "Attendance Status",
        "Morning Check-In", "Morning Check-Out (Lunch)", "Morning Working Hours",
        "Afternoon Check-In", "Afternoon Check-Out", "Afternoon Working Hours",
        "Completed Sessions", "Incomplete Sessions",
        "Total Working Minutes", "Total Working Hours",
        "Total Visits", "Day Status", "Flagged Visits"
    ]
    summary.append(summary_headers)

    for employee in report["employees"]:
        by_number = {
            s_["session_number"]: s_
            for s_ in employee.get("sessions", [])
        }
        # Morning / Afternoon columns apply to OFFICE staff only; field
        # employees' visits are listed on the "Field Visits" sheet.
        if is_field_employee(employee["employee_type"]):
            by_number = {}
        morning = by_number.get(1) or {}
        afternoon = by_number.get(2) or {}

        summary.append([
            employee["employee_id"],
            employee["employee_name"],
            employee["employee_type"],
            employee["department"],
            employee["designation"],
            employee["attendance_date"],
            employee["attendance_status"],
            _time_only(morning.get("check_in_time")),
            _time_only(morning.get("check_out_time")),
            morning.get("working_hours", "") if morning.get("status") == "COMPLETED" else "",
            _time_only(afternoon.get("check_in_time")),
            _time_only(afternoon.get("check_out_time")),
            afternoon.get("working_hours", "") if afternoon.get("status") == "COMPLETED" else "",
            employee["completed_sessions"],
            employee["incomplete_sessions"],
            employee["total_working_minutes"],
            employee["total_working_hours"],
            employee.get("total_visits", 0) if is_field_employee(employee["employee_type"]) else "",
            employee.get("day_status", ""),
            sum(1 for s_ in employee.get("sessions", []) if s_.get("flags"))
        ])

    # One row per visit for FIELD employees
    visits_sheet = workbook.create_sheet("Field Visits")
    visits_sheet.append([
        "Employee ID", "Employee Name", "Date", "Visit", "Place / Visit Name",
        "Check-In", "Check-Out", "Duration", "Status",
        "Check-In Area", "Check-In Latitude", "Check-In Longitude",
        "Check-Out Area", "Check-Out Latitude", "Check-Out Longitude",
        "Location Alerts", "Flags", "Offline", "Day Status"
    ])
    for employee in report["employees"]:
        if not is_field_employee(employee["employee_type"]):
            continue
        for visit in employee.get("sessions", []):
            web = visit.get("web_location") or {}
            vin = web.get("check_in") or {}
            vout = web.get("check_out") or {}
            visits_sheet.append([
                employee["employee_id"],
                employee["employee_name"],
                employee["attendance_date"],
                visit.get("session_name", ""),
                visit.get("visit_name") or "",
                _time_only(visit.get("check_in_time")),
                _time_only(visit.get("check_out_time")),
                visit["working_hours"] if visit["status"] == "COMPLETED" else "",
                visit["status"],
                vin.get("location_name", ""),
                vin.get("latitude", ""),
                vin.get("longitude", ""),
                vout.get("location_name", ""),
                vout.get("latitude", ""),
                vout.get("longitude", ""),
                len(visit.get("location_alerts") or []),
                ", ".join(visit.get("flags") or []),
                "Yes" if visit.get("offline") else "",
                employee.get("day_status", "")
            ])

    sessions_sheet = workbook.create_sheet("Session Details")
    session_headers = (
        list(session_rows[0].keys())
        if session_rows
        else ["Employee ID", "Employee Name"]
    )
    sessions_sheet.append(session_headers)

    for row in session_rows:
        sessions_sheet.append([
            row.get(header, "")
            for header in session_headers
        ])

    alerts_sheet = workbook.create_sheet("Location Alerts")
    alert_headers = (
        list(alert_rows[0].keys())
        if alert_rows
        else [
            "Employee ID", "Employee Name", "Date", "Attendance ID", "Source",
            "Alert ID", "Location ID", "Area Name", "Latitude", "Longitude",
            "Alert Status", "Alert Message", "Alert Time"
        ]
    )
    alerts_sheet.append(alert_headers)

    for row in alert_rows:
        alerts_sheet.append([
            row.get(header, "")
            for header in alert_headers
        ])

    # Keep the exported workbook easy to read.
    for sheet in workbook.worksheets:
        sheet.freeze_panes = "A2"

        for cell in sheet[1]:
            cell.font = Font(bold=True)
            cell.alignment = Alignment(
                horizontal="center",
                vertical="center",
                wrap_text=True
            )

        for column_cells in sheet.columns:
            max_length = max(
                len("" if cell.value is None else str(cell.value))
                for cell in column_cells
            )
            width = min(max(max_length + 2, 12), 45)
            column_letter = get_column_letter(
                column_cells[0].column
            )
            sheet.column_dimensions[column_letter].width = width

    workbook_bytes = io.BytesIO()
    workbook.save(workbook_bytes)
    workbook_bytes.seek(0)

    return report, workbook_bytes, f"attendance_report_{report['report_date']}.xlsx"


@app.get("/attendance/report/excel", dependencies=[Depends(require_admin)])
def export_daily_attendance_excel(report_date: str | None = None):
    """Download the daily attendance report as an Excel workbook."""
    _, workbook_bytes, filename = _generate_daily_attendance_excel(report_date)

    return StreamingResponse(
        workbook_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"'
        }
    )


# Email the daily report

@app.post("/attendance/report/email", dependencies=[Depends(require_admin)])
def email_daily_attendance_report(
    report_date: str | None = None
):
    """
    Generate the daily attendance Excel report and email it
    to the configured supervisor email address.

    The report combines WEB and IoT attendance sessions.
    Email success/failure is recorded in email_logs by
    email_service.py.
    """

    supervisor_email = os.getenv("SUPERVISOR_EMAIL")

    if not supervisor_email:
        raise HTTPException(
            status_code=500,
            detail="SUPERVISOR_EMAIL is not configured in .env"
        )

    report, workbook_bytes, filename = _generate_daily_attendance_excel(
        report_date
    )

    # The email service needs a file path for the attachment, so create a temporary file.
    temporary_path = None

    try:
        with tempfile.NamedTemporaryFile(
            suffix=".xlsx",
            prefix="fems_report_",
            delete=False
        ) as temporary_file:
            temporary_file.write(workbook_bytes.getvalue())
            temporary_path = temporary_file.name

        completed_employees = sum(
            1
            for employee in report["employees"]
            if employee["completed_sessions"] > 0
        )

        incomplete_employees = sum(
            1
            for employee in report["employees"]
            if employee["incomplete_sessions"] > 0
        )

        active_employees = sum(
            1
            for employee in report["employees"]
            if employee["active_sessions"] > 0
        )

        body = (
            "Hello,\n\n"
            f"Please find attached the FEMS daily attendance report "
            f"for {report['report_date']}.\n\n"
            f"Total employees: {report['employee_count']}\n"
            f"Employees with completed attendance: {completed_employees}\n"
            f"Employees with incomplete sessions: {incomplete_employees}\n"
            f"Employees with active sessions: {active_employees}\n\n"
            "The attached Excel workbook contains the Summary, "
            "Session Details, and Location Alerts sheets.\n\n"
            "Regards,\n"
            "FEMS Backend"
        )

        result = send_email(
            recipient_email=supervisor_email,
            subject=(
                f"FEMS Daily Attendance Report - "
                f"{report['report_date']}"
            ),
            body=body,
            email_type="DAILY_REPORT",
            attachment_path=temporary_path
        )

        if not result["success"]:
            raise HTTPException(
                status_code=500,
                detail={
                    "message": "Failed to send daily attendance report email",
                    "error": result["message"]
                }
            )

        return {
            "message": "Daily attendance report emailed successfully",
            "report_date": report["report_date"],
            "recipient_email": supervisor_email,
            "attachment": filename,
            "employee_count": report["employee_count"],
            "email_status": "SENT"
        }

    finally:
        if temporary_path:
            try:
                os.remove(temporary_path)
            except OSError:
                pass


@app.get("/attendance/report/history", dependencies=[Depends(require_admin)])
def get_attendance_report_history(limit: int = 100):
    """Return recent daily EOD email attempts from email_logs."""
    if limit < 1 or limit > 500:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 500")
    connection = None
    cursor = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, email_type, recipient_email, subject, status,
                   error_message, sent_at
            FROM email_logs
            WHERE email_type = 'DAILY_REPORT'
            ORDER BY sent_at DESC, id DESC
            LIMIT %s
            """,
            (limit,)
        )
        rows = cursor.fetchall()
        for row in rows:
            if row.get("sent_at") is not None:
                row["sent_at"] = row["sent_at"].isoformat(sep=" ")
        return {"reports": rows, "count": len(rows)}
    except Exception as e:
        logger.exception("Failed to load EOD report history", exc_info=e)
        raise HTTPException(status_code=500, detail="Failed to load EOD report history")
    finally:
        if cursor:
            cursor.close()
        if connection:
            connection.close()


# IoT device management

@app.get("/iot-devices", dependencies=[Depends(require_admin_or_device)])
def get_iot_devices():

    connection = None
    cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT
                id,
                device_id,
                device_name,
                status,
                last_sync_at,
                created_at,
                updated_at
            FROM iot_devices
            ORDER BY id
            """
        )

        devices = cursor.fetchall()

        return {
            "devices": devices
        }

    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)

        raise HTTPException(
            status_code=500,
            detail=f"Failed to fetch IoT devices"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()

# IoT device management - Register Device
@app.post("/iot-devices", status_code=201, dependencies=[Depends(require_admin_or_device)])
def create_iot_device(
    device: IoTDeviceCreate
):

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        cursor = connection.cursor(
            dictionary=True
        )

        # Make sure the device is not already registered.
        cursor.execute(
            """
            SELECT
                id,
                device_id,
                device_name,
                status
            FROM iot_devices
            WHERE device_id = %s
            """,
            (device.device_id,)
        )

        existing_device = cursor.fetchone()

        if existing_device:

            raise HTTPException(
                status_code=409,
                detail={
                    "message": "IoT device already exists",
                    "device_id": device.device_id
                }
            )

        # Save the new device.

        cursor.execute(
            """
            INSERT INTO iot_devices
            (
                device_id,
                device_name,
                status
            )
            VALUES
            (
                %s,
                %s,
                'ACTIVE'
            )
            """,
            (
                device.device_id,
                device.device_name
            )
        )

        device_db_id = cursor.lastrowid

        connection.commit()

        return {
            "message": "IoT device registered successfully",
            "id": device_db_id,
            "device_id": device.device_id,
            "device_name": device.device_name,
            "status": "ACTIVE"
        }

    except HTTPException:

        if connection:
            connection.rollback()

        raise

    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)

        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail=f"Failed to register IoT device"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()
# IoT device management - Get Device By ID

@app.get("/iot-devices/{device_id}", dependencies=[Depends(require_admin_or_device)])
def get_iot_device(device_id: str):

    connection = None
    cursor = None

    try:

        connection = get_db_connection()

        cursor = connection.cursor(
            dictionary=True
        )

        cursor.execute(
            """
            SELECT
                id,
                device_id,
                device_name,
                status,
                last_sync_at,
                created_at,
                updated_at
            FROM iot_devices
            WHERE device_id = %s
            """,
            (device_id,)
        )

        device = cursor.fetchone()

        if not device:

            raise HTTPException(
                status_code=404,
                detail={
                    "message": "IoT device not found",
                    "device_id": device_id
                }
            )

        return device

    except HTTPException:
        raise

    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)

        raise HTTPException(
            status_code=500,
            detail=f"Failed to fetch IoT device"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()
# IoT device management - Update Device Status

@app.put("/iot-devices/{device_id}", dependencies=[Depends(require_admin_or_device)])
def update_iot_device(
    device_id: str,
    device: IoTDeviceUpdate
):

    connection = None
    cursor = None

    try:

        # Check that the status value is supported.

        status = device.status.strip().upper()

        if status not in ["ACTIVE", "INACTIVE"]:

            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Invalid device status",
                    "allowed_statuses": [
                        "ACTIVE",
                        "INACTIVE"
                    ]
                }
            )

        connection = get_db_connection()

        cursor = connection.cursor(
            dictionary=True
        )

        # Find the device first.

        cursor.execute(
            """
            SELECT
                id,
                device_id,
                device_name,
                status
            FROM iot_devices
            WHERE device_id = %s
            """,
            (device_id,)
        )

        existing_device = cursor.fetchone()

        if not existing_device:

            raise HTTPException(
                status_code=404,
                detail={
                    "message": "IoT device not found",
                    "device_id": device_id
                }
            )

        # Save the new status.

        cursor.execute(
            """
            UPDATE iot_devices
            SET
                status = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE device_id = %s
            """,
            (
                status,
                device_id
            )
        )

        connection.commit()

        return {
            "message": "IoT device status updated successfully",
            "id": existing_device["id"],
            "device_id": device_id,
            "device_name": existing_device["device_name"],
            "old_status": existing_device["status"],
            "new_status": status
        }

    except HTTPException:

        if connection:
            connection.rollback()

        raise

    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)

        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail=f"Failed to update IoT device"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()

# Receive an event from an IoT device

@app.post("/iot-events", status_code=201, dependencies=[Depends(require_device_key)])
def create_iot_event(event: IoTEventCreate):

    connection = None
    cursor = None

    try:

        # Check the event type.

        event_type = event.event_type.strip().upper()

        if event_type not in ["CHECK_IN", "CHECK_OUT"]:

            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Invalid event type",
                    "allowed_event_types": [
                        "CHECK_IN",
                        "CHECK_OUT"
                    ]
                }
            )

        # Check the event timestamp.

        try:

            from datetime import datetime

            event_datetime = datetime.strptime(
                event.event_time,
                "%Y-%m-%d %H:%M:%S"
            )

        except ValueError:

            raise HTTPException(
                status_code=400,
                detail={
                    "message": "Invalid event_time format",
                    "expected_format": "YYYY-MM-DD HH:MM:SS"
                }
            )

        connection = get_db_connection()

        cursor = connection.cursor(
            dictionary=True
        )

        # Do not process the same event twice.

        cursor.execute(
            """
            SELECT
                id,
                event_id,
                sync_status
            FROM iot_events
            WHERE event_id = %s
            """,
            (event.event_id,)
        )

        existing_event = cursor.fetchone()

        if existing_event:

            raise HTTPException(
                status_code=409,
                detail={
                    "message": "IoT event already exists",
                    "event_id": event.event_id,
                    "event_database_id": existing_event["id"],
                    "sync_status": existing_event["sync_status"]
                }
            )

        # Find the device that sent the event.

        cursor.execute(
            """
            SELECT
                id,
                device_id,
                device_name,
                status
            FROM iot_devices
            WHERE device_id = %s
            """,
            (event.device_id,)
        )

        device = cursor.fetchone()

        if not device:

            raise HTTPException(
                status_code=404,
                detail={
                    "message": "IoT device not found",
                    "device_id": event.device_id
                }
            )

        # Find the device first. status

        if device["status"] != "ACTIVE":

            raise HTTPException(
                status_code=409,
                detail={
                    "message": "IoT device is inactive",
                    "device_id": event.device_id,
                    "status": device["status"]
                }
            )

        # Find the employee linked to the event.

        cursor.execute(
            """
            SELECT
                id,
                employee_id,
                full_name,
                status
            FROM employees
            WHERE employee_id = %s
            """,
            (event.employee_id,)
        )

        employee = cursor.fetchone()

        if not employee:

            raise HTTPException(
                status_code=404,
                detail={
                    "message": "Employee not found",
                    "employee_id": event.employee_id
                }
            )

        # The employee must be active.

        if employee["status"] != "ACTIVE":

            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Employee is inactive",
                    "employee_id": event.employee_id,
                    "status": employee["status"]
                }
            )

        # Find the attendance session for this date.

        event_date = event_datetime.date()

        cursor.execute(
            """
            SELECT
                id,
                employee_id,
                attendance_date,
                check_in_time,
                check_out_time,
                working_minutes,
                status
            FROM attendance
            WHERE employee_id = %s
              AND attendance_date = %s
            ORDER BY id DESC
            LIMIT 1
            """,
            (
                employee["id"],
                event_date
            )
        )

        attendance = cursor.fetchone()

        if not attendance:

            raise HTTPException(
                status_code=404,
                detail={
                    "message": "Attendance record not found for event",
                    "employee_id": event.employee_id,
                    "attendance_date": str(event_date)
                }
            )

        # Make sure the event matches the attendance session.

        if event_type == "CHECK_IN":

            if attendance["check_in_time"] is None:

                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "Attendance does not contain check-in time",
                        "attendance_id": attendance["id"]
                    }
                )

        if event_type == "CHECK_OUT":

            if attendance["check_out_time"] is None:

                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "Attendance does not contain check-out time",
                        "attendance_id": attendance["id"]
                    }
                )

        # Save the IoT event.

        cursor.execute(
            """
            INSERT INTO iot_events
            (
                event_id,
                device_id,
                employee_id,
                attendance_id,
                event_type,
                event_time,
                sync_status,
                received_at,
                processed_at
            )
            VALUES
            (
                %s,
                %s,
                %s,
                %s,
                %s,
                %s,
                'PROCESSED',
                CURRENT_TIMESTAMP,
                CURRENT_TIMESTAMP
            )
            """,
            (
                event.event_id,
                device["id"],
                employee["id"],
                attendance["id"],
                event_type,
                event_datetime
            )
        )

        iot_event_db_id = cursor.lastrowid

        # Record the latest sync time for the device.

        cursor.execute(
            """
            UPDATE iot_devices
            SET
                last_sync_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            (device["id"],)
        )

        connection.commit()

        return {
            "message": "IoT event processed successfully",
            "iot_event_id": iot_event_db_id,
            "event_id": event.event_id,
            "device_id": event.device_id,
            "employee_id": event.employee_id,
            "employee_name": employee["full_name"],
            "attendance_id": attendance["id"],
            "event_type": event_type,
            "event_time": event_datetime.strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            "sync_status": "PROCESSED"
        }

    except HTTPException:

        if connection:
            connection.rollback()

        raise

    except Exception as e:

        logger.exception("Unexpected error while handling request", exc_info=e)

        if connection:
            connection.rollback()

        raise HTTPException(
            status_code=500,
            detail=f"Failed to process IoT event"
        )

    finally:

        if cursor:
            cursor.close()

        if connection:
            connection.close()