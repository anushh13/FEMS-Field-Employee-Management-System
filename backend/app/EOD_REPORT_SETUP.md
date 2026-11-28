# FEMS automatic EOD email + report history

## What changed
- `app/main.py`: schedules the existing combined Web + IoT EOD email every day, and adds `GET /attendance/report/history` backed by the existing `email_logs` table.
- `requirements.txt`: adds APScheduler.
- `../frontend/web-verification/attendance.html`: adds a Report History link to the existing report controls.
- `../frontend/web-verification/report-history.html`: displays the latest 100 EOD report email attempts and their SENT/FAILED status.

## Backend `.env` settings
Add these settings to `FEMS/backend/.env` (do not overwrite your existing database or SMTP credentials):

```env
SUPERVISOR_EMAIL=your-supervisor@example.com
EOD_EMAIL_ENABLED=true
EOD_REPORT_TIMEZONE=Asia/Kolkata
EOD_REPORT_HOUR=18
EOD_REPORT_MINUTE=30
```

The default scheduled time is 18:30 India time. Change `EOD_REPORT_HOUR` and `EOD_REPORT_MINUTE` to your desired local time. `SUPERVISOR_EMAIL` and the existing `SMTP_SERVER`, `SMTP_PORT`, `SMTP_EMAIL`, and `SMTP_PASSWORD` settings must be valid.

## Install and run
From the backend environment, run:

```bash
pip install -r requirements.txt
```

Restart the backend after installing and updating `.env`. Keep the API running for the scheduler to send reports. Run a single backend worker/process: each independent process would create its own in-process scheduler and could send duplicate emails.

## Report history
Open `frontend/web-verification/report-history.html` in the same way you open other admin pages, or click **Report History** on Attendance Logs. History is based on `email_logs` and therefore lists email attempts recorded by the email service, not Excel downloads. The report date is read from the report email subject.
