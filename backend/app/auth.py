import hashlib
import secrets
from datetime import datetime, timedelta
from typing import Optional

from app.database import get_db_connection


TOKEN_EXPIRY_HOURS = 12
PBKDF2_ITERATIONS = 120000


def hash_password(password: str, salt: Optional[str] = None) -> str:
    if not password:
        raise ValueError("Password cannot be empty")

    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        PBKDF2_ITERATIONS,
    ).hex()
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algorithm, iterations, salt, expected_digest = stored_hash.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False

        actual_digest = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            int(iterations),
        ).hex()

        return secrets.compare_digest(actual_digest, expected_digest)
    except (ValueError, TypeError):
        return False


def create_session(user_id: int) -> tuple[str, datetime]:
    token = secrets.token_urlsafe(48)
    expires_at = datetime.now() + timedelta(hours=TOKEN_EXPIRY_HOURS)

    connection = get_db_connection()
    cursor = connection.cursor()

    try:
        cursor.execute(
            """
            INSERT INTO auth_sessions (token, user_id, expires_at)
            VALUES (%s, %s, %s)
            """,
            (token, user_id, expires_at),
        )
        connection.commit()
        return token, expires_at
    finally:
        cursor.close()
        connection.close()


def get_user_from_token(token: str) -> Optional[dict]:
    if not token:
        return None

    connection = get_db_connection()
    cursor = connection.cursor(dictionary=True)

    try:
        cursor.execute(
            """
            SELECT
                u.id,
                u.username,
                u.role,
                u.employee_id,
                u.is_active,
                u.must_change_password,
                e.full_name,
                e.email,
                e.employee_type,
                e.department,
                e.designation
            FROM auth_sessions s
            INNER JOIN auth_users u ON u.id = s.user_id
            LEFT JOIN employees e ON e.id = u.employee_id
            WHERE s.token = %s
              AND s.expires_at > NOW()
              AND u.is_active = 1
            LIMIT 1
            """,
            (token,),
        )
        return cursor.fetchone()
    finally:
        cursor.close()
        connection.close()


def revoke_session(token: str) -> None:
    if not token:
        return

    connection = get_db_connection()
    cursor = connection.cursor()

    try:
        cursor.execute("DELETE FROM auth_sessions WHERE token = %s", (token,))
        connection.commit()
    finally:
        cursor.close()
        connection.close()
