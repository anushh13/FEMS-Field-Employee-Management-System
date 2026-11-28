import os
import smtplib
from email.message import EmailMessage
from pathlib import Path

from dotenv import load_dotenv

from .database import get_db_connection


# Load variables from .env
load_dotenv()


SMTP_SERVER = os.getenv("SMTP_SERVER")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_EMAIL = os.getenv("SMTP_EMAIL")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")


def log_email(
    email_type,
    recipient_email,
    subject,
    status,
    error_message=None
):
    """
    Store email sending result in the email_logs table.
    """

    connection = None
    cursor = None

    try:
        connection = get_db_connection()
        cursor = connection.cursor()

        query = """
            INSERT INTO email_logs (
                email_type,
                recipient_email,
                subject,
                status,
                error_message
            )
            VALUES (%s, %s, %s, %s, %s)
        """

        cursor.execute(
            query,
            (
                email_type,
                recipient_email,
                subject,
                status,
                error_message
            )
        )

        connection.commit()

    except Exception as error:
        print(f"Failed to log email: {error}")

    finally:
        if cursor:
            cursor.close()

        if connection:
            connection.close()


def send_email(
    recipient_email,
    subject,
    body,
    email_type="SYSTEM_NOTIFICATION",
    attachment_path=None
):
    """
    Send an email using Gmail SMTP.

    Returns:
        dict containing success status and message.
    """

    if not SMTP_SERVER:
        return {
            "success": False,
            "message": "SMTP_SERVER is not configured in .env"
        }

    if not SMTP_EMAIL:
        return {
            "success": False,
            "message": "SMTP_EMAIL is not configured in .env"
        }

    if not SMTP_PASSWORD:
        return {
            "success": False,
            "message": "SMTP_PASSWORD is not configured in .env"
        }

    if not recipient_email:
        return {
            "success": False,
            "message": "Recipient email is required"
        }

    message = EmailMessage()

    message["From"] = SMTP_EMAIL
    message["To"] = recipient_email
    message["Subject"] = subject

    message.set_content(body)

    # Add attachment if provided
    if attachment_path:

        file_path = Path(attachment_path)

        if not file_path.exists():
            return {
                "success": False,
                "message": f"Attachment not found: {file_path}"
            }

        try:
            with open(file_path, "rb") as file:
                file_data = file.read()

            message.add_attachment(
                file_data,
                maintype="application",
                subtype="octet-stream",
                filename=file_path.name
            )

        except Exception as error:
            return {
                "success": False,
                "message": f"Failed to read attachment: {error}"
            }

    try:
        # Connect to Gmail SMTP server
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT) as server:

            # Enable TLS encryption
            server.starttls()

            # Login using Gmail App Password
            server.login(
                SMTP_EMAIL,
                SMTP_PASSWORD
            )

            # Send email
            server.send_message(message)

        # Log successful email
        log_email(
            email_type=email_type,
            recipient_email=recipient_email,
            subject=subject,
            status="SENT",
            error_message=None
        )

        return {
            "success": True,
            "message": "Email sent successfully"
        }

    except Exception as error:

        error_message = str(error)

        # Log failed email
        log_email(
            email_type=email_type,
            recipient_email=recipient_email,
            subject=subject,
            status="FAILED",
            error_message=error_message
        )

        return {
            "success": False,
            "message": error_message
        }