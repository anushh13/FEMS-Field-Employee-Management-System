Field Employee Management System (FEMS) – Backend

Overview

FEMS is a backend system for managing employee information, face-based attendance, IoT attendance, web attendance, location/geofencing checks, reports, and email notifications.

The backend is built with FastAPI and MySQL. Face registration and verification are handled on the backend using InsightFace.

Main Features

Employee management (Create, Read, Update, Delete)

Face registration and face verification

IoT-based attendance using ESP32-CAM

Web-based attendance

Check-In / Check-Out session management

Multiple attendance sessions in the same day

Offline IoT capture and later synchronization support

GPS location validation and 100-meter geofencing

Location tracking and location alerts

Daily attendance reports

CSV and Excel report export

Email delivery of daily reports

Email alerts for location/geofence violations

IoT device management

IoT event logging and duplicate-event protection

Automatic handling of older incomplete attendance sessions

Technology Stack

Component

Technology

Backend

FastAPI

Server

Uvicorn

Language

Python

Database

MySQL 8

Face Recognition

InsightFace

Image Processing

OpenCV

Numerical Processing

NumPy

Excel Export

OpenPyXL

Email

SMTP / Gmail

API Testing

FastAPI Swagger UI

IoT Device

ESP32-CAM

Project Structure

FEMS/
│
├── app/
│   ├── database.py
│   ├── email_service.py
│   ├── face_recognition.py
│   └── main.py
│
├── uploads/
│   └── faces/
│
├── venv/
│
├── .env
├── .env.example
├── .gitignore
├── fems_database.sql
└── requirements.txt

Important Files

app/main.py

Contains the FastAPI application and API endpoints.

Handles employees, attendance, reports, IoT devices/events, face registration, and location validation.

app/database.py

Creates MySQL database connections.

app/face_recognition.py

Generates face embeddings.

Compares registered and captured faces.

Performs face verification.

app/email_service.py

Sends email notifications and reports.

Stores email delivery status in the database.

.env

Stores private configuration such as database and email credentials.

This file must not be committed to Git or shared publicly.

.env.example

Example configuration file showing which environment variables are required.

fems_database.sql

Database schema and clean master data required for the project.

Setup

1. Prerequisites

Install the following before starting:

Python 3.14 or compatible Python version

MySQL Server 8.x

MySQL Workbench

Git (if using Git)

VS Code or another Python editor

2. Create the Virtual Environment

Open a terminal inside the FEMS project folder:

python -m venv venv

Activate it on Windows:

.\venv\Scripts\activate

3. Install Dependencies

With the virtual environment activated:

pip install -r requirements.txt

The main dependencies include:

FastAPI

Uvicorn

MySQL Connector

InsightFace

ONNX Runtime

OpenCV

NumPy

OpenPyXL

Python Dotenv

Database Setup

1. Create the Database

Open MySQL Workbench and create the database:

CREATE DATABASE fems;

2. Import the Database

Import:

fems_database.sql

into the fems database.

The database contains tables for:

Employees

Face records

Attendance

Attendance locations

Location alerts

IoT devices

IoT events

Email logs

Reports

Notifications

Environment Configuration

Create a .env file in the project root.

Use .env.example as the template.

Example:

SMTP_SERVER=smtp.gmail.com
SMTP_PORT=587
SMTP_EMAIL=your-email@gmail.com
SMTP_PASSWORD=your-app-password
SUPERVISOR_EMAIL=supervisor@example.com

Database connection settings are configured separately in the database connection module.

Security

Never commit the real .env file.

The .gitignore already excludes:

.env
venv/
__pycache__/
*.pyc
uploads/

Do not place passwords, API keys, SMTP credentials, or other secrets directly in source code.

Running the Backend

From the FEMS project folder:

.\venv\Scripts\activate

Then start FastAPI:

uvicorn app.main:app --host 0.0.0.0 --port 8000

For local testing, the backend can be accessed at:

http://127.0.0.1:8000

The Swagger API documentation is available at:

http://127.0.0.1:8000/docs

API Overview

Basic

Method

Endpoint

Purpose

GET

/

Check whether the backend is running

GET

/test-db

Check database connectivity

Employee Management

Method

Endpoint

Purpose

GET

/employees

Get all employees

GET

/employees/{employee_id}

Get one employee

POST

/employees

Create an employee

PUT

/employees/{employee_id}

Update an employee

DELETE

/employees/{employee_id}

Delete an employee

Face Registration

Endpoint

POST /register-face

The endpoint accepts:

employee_id

source

JPEG image

The backend:

Validates the uploaded image.

Checks that the employee exists.

Detects the face.

Rejects images containing no face.

Rejects images containing multiple faces.

Generates a face embedding.

Stores the image.

Stores the embedding in face_records.

Updates the existing active face record if the employee already has one.

The current design uses one active master face per employee.

Attendance

IoT / General Face Attendance

Endpoint

POST /attendance

The request contains:

source

image

optional attendance_date

optional attendance_time

Supported sources:

IOT
WEB

The backend uses the registered face to identify the employee and then handles the attendance session.

Check-In

If the employee does not have an active IN_PROGRESS session for that date, a new attendance session is created.

Check-Out

If the employee already has an active IN_PROGRESS session, the next valid scan is treated as Check-Out.

The backend calculates the working time for that session.

Multiple Sessions

An employee can have more than one completed attendance session on the same day.

For example:

09:30 → 13:00
14:00 → 18:00

The completed session durations are added together for the daily total.

Web Attendance

Check-In

POST /web-attendance

The request contains:

employee face image

latitude

longitude

optional date

optional time

The backend:

Detects and verifies the face.

Identifies the employee.

Validates the employee's status.

Checks the current GPS location.

Creates a new attendance session.

Stores the Check-In location.

Location Tracking

POST /web-attendance/{attendance_id}/location

The backend compares the employee's current location with the original Check-In location.

If the employee moves outside the allowed radius, a location alert is created.

When the employee returns within the allowed radius, an open location alert is resolved.

Check-Out

POST /web-attendance/{attendance_id}/checkout

The backend:

verifies the attendance session

validates the current GPS location

records the Check-Out

calculates working minutes

updates the session status

updates the daily working-hours total

creates a location alert if the employee is outside the allowed radius

Face Verification

Face recognition is performed by the backend.

The ESP32-CAM does not perform face recognition or generate face embeddings.

The general flow is:

Camera
   ↓
Capture Image
   ↓
FastAPI Backend
   ↓
Face Detection
   ↓
Face Embedding
   ↓
Compare With Registered Face
   ↓
Attendance Decision

The current development face similarity threshold is:

0.60

This value is an initial development setting and should be calibrated with real project images before production use.

IoT Integration

The ESP32-CAM communicates with the FastAPI backend over HTTP.

Face Registration

POST /register-face

The ESP32 sends a JPEG image together with the employee ID and source.

Attendance

POST /attendance

The ESP32 sends the captured face image.

The backend performs face verification and handles Check-In / Check-Out.

Response Handling

The ESP32 can use the HTTP response to control its LED and buzzer.

Typical handling:

200 / 201
    → Successful operation
    → Green LED
    → Short beep

400 / 404
    → Invalid request / employee not found
    → Red LED
    → Warning beeps

The exact device-side behavior is handled by the ESP32 firmware.

Offline IoT Workflow

Offline face verification is not performed on the ESP32-CAM.

When the device has no Wi-Fi:

ESP32-CAM
   ↓
Capture attendance image
   ↓
Store image + original date/time locally
   ↓
Wait for Wi-Fi

When connectivity returns:

Stored attendance data
   ↓
ESP32 sends data/image to backend
   ↓
FastAPI performs face verification
   ↓
Attendance is recorded

The ESP32 firmware is responsible for local storage and later synchronization.

The final synchronization payload should match the agreed firmware/backend integration contract.

IoT Device Management

Get Devices

GET /iot-devices

Create Device

POST /iot-devices

Get Device

GET /iot-devices/{device_id}

Update Device

PUT /iot-devices/{device_id}

Devices can be marked as:

ACTIVE
INACTIVE

Only active devices should be used for attendance/event processing.

IoT Events

Endpoint

POST /iot-events

IoT events contain:

event ID

device ID

employee ID

event type

event time

Supported event types:

CHECK_IN
CHECK_OUT

The backend also protects against duplicate event IDs.

Location and Geofencing

The current allowed radius is:

100 meters

The backend uses the Haversine formula to calculate the distance between GPS coordinates.

Location information can be stored as:

CHECK_IN
TRACKING
CHECK_OUT

When an employee moves outside the allowed radius:

The location is stored.

A location alert is created.

An email alert can be sent to the configured supervisor.

The attendance session remains active.

When the employee returns inside the radius, an open alert can be resolved.

Attendance Reports

Daily Report

GET /attendance/report

The report combines both:

WEB Attendance
+
IoT Attendance

The report includes:

Employee details

Attendance sessions

Check-In time

Check-Out time

Session working minutes

Total completed working minutes

Total working hours

Attendance status

Location information

Location alerts

Completed session count

Incomplete session count

Active session count

Employees without attendance records

Report Export

CSV

GET /attendance/report/csv

Excel

GET /attendance/report/excel

The Excel report contains:

Summary

Session Details

Location Alerts

Email Reports

Endpoint

POST /attendance/report/email

The backend:

Generates the daily attendance report.

Creates the Excel file.

Sends it to the configured supervisor email.

Attaches the Excel report.

Stores the email status in email_logs.

Email statuses include:

SENT
FAILED

Location Alert Emails

When a new location/geofence alert is created, the backend can send an email to the configured supervisor.

The alert includes information such as:

Employee

Employee ID

Attendance ID

Location type

Latitude

Longitude

Distance from reference location

Allowed radius

Alert message

The backend avoids repeatedly sending the same open alert every time a tracking request is received.

Incomplete Attendance Sessions

Older open sessions can be marked as:

INCOMPLETE

An incomplete session does not contribute to the completed working-hours total.

This prevents an old Check-In without a Check-Out from incorrectly increasing the employee's working hours.

Database Tables

The main database tables are:

employees
face_records
attendance
attendance_locations
location_alerts
iot_devices
iot_events
email_logs
reports
notifications

The database is designed to support multiple attendance sessions per employee per day.

Testing

The FastAPI Swagger interface is the easiest way to test the backend:

http://127.0.0.1:8000/docs

Recommended testing order:

Check the backend root endpoint.

Check database connectivity.

Verify employee records.

Register a face.

Test face attendance.

Test Check-In.

Test Check-Out.

Test multiple sessions.

Test web attendance with GPS.

Test location tracking.

Test location alerts.

Test daily reports.

Test CSV and Excel exports.

Test email report delivery.

Test IoT device/event APIs.

Current Configuration

Setting

Current Value

Face similarity threshold

0.60

Duplicate scan window

10 seconds

Location radius

100 meters

FastAPI port

8000

Database

fems

Database port

3306

The face threshold and location radius should be reviewed and calibrated before production deployment.

SMS Integration Status

The FEMS requirement is for one-way location/geofence alert SMS to the supervisor.

SMS integration is currently pending configuration details from the SMS gateway/provider.

The backend should not implement OTP functionality unless that requirement is explicitly added later.

Required provider details include the approved FEMS alert template, Template ID, and required IP whitelisting/configuration.

Until those details are confirmed, SMS should be treated as pending rather than as a completed backend feature.

Important Security Notes

Never commit .env.

Never hardcode passwords or API keys.

Keep SMTP credentials private.

Keep SMS/API credentials private.

Do not share database passwords in project documentation.

Use HTTPS when the backend is deployed publicly.

Add proper authentication and authorization before exposing administrative APIs publicly.

Restrict access to employee face images and biometric embeddings.

Review the face-recognition model licensing requirements before commercial deployment.

Validate and limit uploaded image sizes in a production deployment.

Troubleshooting

Backend does not start

Check that the virtual environment is active:

.\venv\Scripts\activate

Then verify the installation:

pip check

You can also check the Python file for syntax errors:

python -m py_compile app\main.py

Database connection fails

Check:

MySQL Server is running.

Database fems exists.

Database credentials are correct.

MySQL is listening on port 3306.

The configuration matches the local MySQL setup.

Face recognition does not work

Check:

The uploaded image is JPEG.

The image contains exactly one face.

The face is clearly visible.

The employee has an active registered face.

InsightFace dependencies and models are installed.

Email is not being sent

Check:

SMTP email is correct.

Gmail App Password is configured correctly.

No hidden spaces were copied into the App Password.

Supervisor email is correct.

Internet connectivity is available.

Current Project Status

Completed

Employee CRUD

Face registration

Face verification

IoT attendance

Web attendance

Multiple attendance sessions

GPS/geofencing

Location tracking

Location alerts

Daily reports

CSV export

Excel export

Email reports

Email location alerts

IoT device management

IoT event management

Incomplete-session handling

IoT integration documentation

Pending

SMS location-alert integration

Final SMS gateway configuration

Final ESP32 offline synchronization payload confirmation

Production security hardening/authentication

Production face-threshold calibration

Development Notes

The current backend is intended as the completed development implementation for the FEMS project.

Before production deployment, review:

Authentication and authorization

HTTPS

Secret management

File upload limits

Biometric data protection

Face-recognition model licensing

Logging and monitoring

SMS provider configuration

ESP32 synchronization behavior

Production database credentials

License / Third-Party Components

This project uses third-party Python packages and the InsightFace ecosystem.

Before commercial production deployment, verify the licensing terms of the specific pretrained face-recognition models being used.