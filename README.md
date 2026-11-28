# FEMS - Field Employee Management System

An IoT-enabled Field Employee Management and Attendance Tracking System that combines facial recognition, GPS/location tracking, and centralized employee management to automate field workforce monitoring.

## Overview

FEMS is designed to simplify field employee attendance and workforce management through an integrated web-based platform. It uses facial recognition for identity verification and IoT-based devices for attendance tracking, with a centralized backend for managing employee records and attendance data.

## Key Features

- **Facial Recognition:** AI-based face recognition for employee identity verification.
- **Attendance Management:** Digital employee attendance tracking and record management.
- **IoT Integration:** ESP32-CAM-based hardware integration for attendance capture.
- **Employee Management:** Centralized employee information and management.
- **Authentication:** Role-based login and session management.
- **Email Notifications:** Automated End-of-Day (EOD) attendance reports through Gmail SMTP.
- **Web Interface:** Browser-based interface for employee verification and system interaction.

## Technology Stack

| Component | Technologies |
|---|---|
| Frontend | HTML, CSS, JavaScript |
| Backend | Python, FastAPI |
| Database | MySQL |
| Face Recognition | InsightFace, OpenCV |
| IoT Hardware | ESP32-CAM |
| Communication | REST APIs |
| Email Service | Gmail SMTP |

## Project Structure

```text
FEMS/
├── backend/          # FastAPI backend and application logic
├── database/         # MySQL schema and migrations
├── documentation/    # Project documentation
├── frontend/         # Web interface
├── iot/              # ESP32-CAM firmware
├── .gitignore
└── README.md
```

## Getting Started

### Prerequisites

- Python 3.12+
- MySQL Server
- MySQL Workbench (optional)
- Git
- ESP32-CAM hardware (for IoT functionality)

### Installation

**1. Clone the repository**

```bash
git clone https://github.com/anushh13/FEMS-Field-Employee-Management-System.git
```

**2. Navigate to the project directory**

```bash
cd FEMS-Field-Employee-Management-System
```

**3. Create a Python virtual environment**

```bash
python -m venv venv
```

Activate it on Windows PowerShell:

```powershell
.\venv\Scripts\Activate.ps1
```

**4. Install backend dependencies**

```bash
pip install -r backend/requirements.txt
```

**5. Configure environment variables**

```powershell
Copy-Item backend/.env.example backend/.env
```

Update the database and email configuration in `backend/.env` with your own values.

**6. Configure the database**

Create the MySQL database and apply the SQL schema and required migrations from the `database/` directory.

**7. Run the backend**

Start the FastAPI application using the backend entry point and configuration documented in the backend README.

## Security

- Environment variables and credentials are excluded from version control.
- Employee face images and private uploads are not included in the repository.
- Database schema is shared without private employee records.

## Project Status

Under Development.

## Repository

[GitHub - FEMS Field Employee Management System](https://github.com/anushh13/FEMS-Field-Employee-Management-System)