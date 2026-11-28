
/* ============================================================
   FEMS FRONTEND API
   Connects the frontend to the FastAPI backend
   ============================================================ */

/* 1. GENERIC API HELPER */

async function apiFetch(endpoint, options = {}) {
  const headers = {
    ...(typeof authHeaders === "function"
      ? authHeaders(options.headers || {})
      : (options.headers || {}))
  };

  const response = await fetch(`${API_BASE_URL}${endpoint}`, {
    ...options,
    headers
  });

  let data = {};

  try {
    data = await response.json();
  } catch (_) {
    data = {};
  }

  if (!response.ok) {
    // Session expired / not logged in: go back to the login page.
    if (response.status === 401 && getAuthToken()) {
      clearAuthSession();
      window.location.href = "index.html";
    }

    // Temporary password: the user must set a new one first.
    if (response.status === 403 && data.detail === "PASSWORD_CHANGE_REQUIRED") {
      window.location.href = "change-password.html";
    }

    let detail =
      data.detail ??
      data.message ??
      `Server returned status ${response.status}`;

    if (typeof detail !== "string") {
      detail = JSON.stringify(detail);
    }

    throw new Error(detail);
  }

  return data;
}


/* 2. BACKEND STATUS CHECK */

async function checkBackendStatus() {
  const statusElement = document.getElementById("backendStatus");
  if (!statusElement) return;

  try {
    // "/" is public, so this works even before login.
    const response = await fetch(`${API_BASE_URL}/`);

    if (response.ok) {
      statusElement.textContent = "Backend Connected";
      statusElement.className = "badge badge-success";
    } else {
      statusElement.textContent = "Backend Error";
      statusElement.className = "badge badge-danger";
    }
  } catch (error) {
    console.error("Backend connection error:", error);
    statusElement.textContent = "Backend Offline";
    statusElement.className = "badge badge-danger";
  }
}


/* 3. GET ALL EMPLOYEES */

async function getEmployees() {
  return apiFetch("/employees");
}


/* 4. CREATE EMPLOYEE */

async function createEmployee(employeeData) {
  return apiFetch("/employees", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(employeeData)
  });
}


/* 5. UPDATE EMPLOYEE */

async function updateEmployee(employeeId, employeeData) {
  return apiFetch(`/employees/${encodeURIComponent(employeeId)}`, {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(employeeData)
  });
}


/* 6. DELETE EMPLOYEE */

async function deleteEmployee(employeeId) {
  return apiFetch(`/employees/${encodeURIComponent(employeeId)}`, {
    method: "DELETE"
  });
}


/* 7. REGISTER FACE */

async function registerFace(employeeId, source, imageFile) {
  const formData = new FormData();

  formData.append("employee_id", employeeId);
  formData.append("source", source);
  formData.append("image", imageFile);

  return apiFetch("/register-face", {
    method: "POST",
    body: formData
  });
}


/* 8. WEB ATTENDANCE CHECK-IN */

async function webAttendance(
  imageFile,
  latitude,
  longitude,
  attendanceDate = "",
  attendanceTime = ""
) {
  const formData = new FormData();

  formData.append("image", imageFile);
  formData.append("latitude", latitude);
  formData.append("longitude", longitude);

  if (attendanceDate) {
    formData.append("attendance_date", attendanceDate);
  }

  if (attendanceTime) {
    formData.append("attendance_time", attendanceTime);
  }

  return apiFetch("/web-attendance", {
    method: "POST",
    body: formData
  });
}


/* 9. UPDATE ATTENDANCE LOCATION */

async function updateAttendanceLocation(
  attendanceId,
  latitude,
  longitude
) {
  const formData = new FormData();

  formData.append("latitude", latitude);
  formData.append("longitude", longitude);

  return apiFetch(
    `/web-attendance/${encodeURIComponent(attendanceId)}/location`,
    {
      method: "POST",
      body: formData
    }
  );
}


/* 10. WEB ATTENDANCE CHECK-OUT */

async function checkoutAttendance(
  attendanceId,
  latitude,
  longitude
) {
  if (!attendanceId) {
    throw new Error(
      "No active attendance ID is saved in this browser."
    );
  }

  if (latitude == null || longitude == null) {
    throw new Error(
      "Current location is required for Check-Out."
    );
  }

  const formData = new FormData();

  formData.append("latitude", latitude);
  formData.append("longitude", longitude);

  return apiFetch(
    `/web-attendance/${encodeURIComponent(attendanceId)}/checkout`,
    {
      method: "POST",
      body: formData
    }
  );
}


/* 11. GET ATTENDANCE REPORT */

async function getAttendanceReport(reportDate = "") {
  let endpoint = "/attendance/report";

  if (reportDate) {
    endpoint += `?report_date=${encodeURIComponent(reportDate)}`;
  }

  return apiFetch(endpoint);
}


/* 12. GET IoT DEVICES */

async function getDevices() {
  return apiFetch("/iot-devices");
}


/* 13. SEND IoT EVENT */

async function sendIotEvent(eventData) {
  return apiFetch("/iot-events", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(eventData)
  });
}


/* 14. CREATE EMPLOYEE FORM */

document.addEventListener("DOMContentLoaded", () => {
  const employeeForm = document.getElementById("createEmployeeForm");
  if (!employeeForm) return;

  employeeForm.addEventListener("submit", async event => {
    event.preventDefault();

    const getValue = id =>
      document.getElementById(id)?.value.trim() || "";

    const employeeData = {
      employee_id: getValue("empId"),
      full_name: getValue("fullName"),
      email: getValue("email"),
      employee_type:
        document.getElementById("empType")?.value || "",
      department: getValue("department"),
      designation: getValue("designation")
    };

    try {
      await createEmployee(employeeData);

      alert("Employee created successfully!");
      employeeForm.reset();
    } catch (error) {
      console.error("Create employee error:", error);
      alert(`Error creating employee: ${error.message}`);
    }
  });
});


/* 15. FACE REGISTRATION FORM */

document.addEventListener("DOMContentLoaded", () => {
  const form = document.getElementById("register-face-form");
  if (!form) return;

  form.addEventListener("submit", async event => {
    event.preventDefault();

    const employeeId =
      document.getElementById("reg_employee_id")?.value.trim();

    const source =
      document.getElementById("reg_source")?.value;

    const imageFile =
      document.getElementById("reg_image")?.files?.[0];

    if (!employeeId || !source || !imageFile) {
      alert(
        "Please provide the Employee ID, source, and face image."
      );
      return;
    }

    try {
      await registerFace(employeeId, source, imageFile);

      alert(`Face successfully registered for ${employeeId}!`);
      form.reset();
    } catch (error) {
      console.error("Face registration error:", error);
      alert(`Error registering face: ${error.message}`);
    }
  });
});


/* 16. SHOW LOGGED-IN EMPLOYEE */

document.addEventListener("DOMContentLoaded", () => {
  const employeeElement =
    document.getElementById("logged-in-employee");

  if (!employeeElement) return;

  if (typeof getLoggedInUser !== "function") {
    employeeElement.textContent =
      "Employee information unavailable.";
    return;
  }

  const user = getLoggedInUser();

  if (!user) {
    employeeElement.textContent = "Not logged in.";
    return;
  }

  const employeeCode =
    user.username || user.employee_code || "";

  const employeeName = user.full_name || "";

  employeeElement.textContent = employeeName
    ? `${employeeCode} - ${employeeName}`
    : employeeCode || "Logged-in employee";
});


/* ============================================================
   17. CAMERA + GPS + WEB ATTENDANCE
   Updated GPS handling and location-name lookup
   ============================================================ */

document.addEventListener("DOMContentLoaded", () => {
  const startCameraButton =
    document.getElementById("start-camera-btn");

  const videoElement =
    document.getElementById("webcam-feed");

  const geoStatus =
    document.getElementById("geo-status");

  const submitButton =
    document.getElementById("submit-att-btn");

  const attendanceForm =
    document.getElementById("attendance-form");

  const captureCanvas =
    document.getElementById("capture-canvas");

  const actionElement =
    document.getElementById("att_action");

  // Other pages may not contain attendance controls.
  if (
    !startCameraButton ||
    !videoElement ||
    !attendanceForm ||
    !captureCanvas
  ) {
    return;
  }

  let currentLatitude = null;
  let currentLongitude = null;
  let currentLocationName = null;

  /* UPDATE GPS STATUS */

  function updateLocationStatus(
    message,
    color = "#94a3b8"
  ) {
    if (!geoStatus) return;

    geoStatus.textContent = message;
    geoStatus.style.color = color;
  }


  /* GET A READABLE LOCATION NAME */

  async function getLocationName(latitude, longitude) {
    const url =
      "https://nominatim.openstreetmap.org/reverse" +
      `?format=jsonv2&lat=${encodeURIComponent(latitude)}` +
      `&lon=${encodeURIComponent(longitude)}`;

    const response = await fetch(url);

    if (!response.ok) {
      throw new Error(
        `Location lookup failed (${response.status}).`
      );
    }

    const data = await response.json();
    const address = data.address || {};

    const parts = [
      address.suburb || address.neighbourhood,
      address.city || address.town || address.village,
      address.state,
      address.country
    ].filter(Boolean);

    return parts.length
      ? [...new Set(parts)].join(", ")
      : data.display_name || data.name || "Location acquired";
  }


  /* GET CURRENT GPS LOCATION */

  function getCurrentLocation() {
    return new Promise((resolve, reject) => {
      if (!("geolocation" in navigator)) {
        const error = new Error(
          "Geolocation is not supported by this browser."
        );

        updateLocationStatus(error.message, "#ef4444");
        reject(error);
        return;
      }

      if (!window.isSecureContext) {
        const error = new Error(
          "Location access requires HTTPS or localhost."
        );

        updateLocationStatus(error.message, "#ef4444");
        reject(error);
        return;
      }

      updateLocationStatus("Requesting GPS permission...");

      navigator.geolocation.getCurrentPosition(

        async position => {
          currentLatitude = position.coords.latitude;
          currentLongitude = position.coords.longitude;
          currentLocationName = null;

          console.log("FEMS latitude:", currentLatitude);
          console.log("FEMS longitude:", currentLongitude);

          console.log(
            "GPS accuracy in metres:",
            position.coords.accuracy
          );

          updateLocationStatus(
            "GPS acquired. Finding your location name...",
            "#22c55e"
          );

          try {
            currentLocationName = await getLocationName(
              currentLatitude,
              currentLongitude
            );

            updateLocationStatus(
              `Location detected: ${currentLocationName}`,
              "#22c55e"
            );

            console.log(
              "FEMS location name:",
              currentLocationName
            );
          } catch (error) {
            console.warn(
              "Place-name lookup failed:",
              error
            );

            // GPS coordinates are still valid even if
            // the separate place-name service is unavailable.
            updateLocationStatus(
              `GPS acquired (${currentLatitude.toFixed(5)}, ${currentLongitude.toFixed(5)}). Place name unavailable.`,
              "#f59e0b"
            );
          }

          resolve(position);
        },

        error => {
          console.error(
            "FEMS GPS error:",
            error.code,
            error.message
          );

          let message;

          switch (error.code) {
            case error.PERMISSION_DENIED:
              message =
                "Location permission denied. Allow location access in your browser settings, then try again.";
              break;

            case error.POSITION_UNAVAILABLE:
              message =
                "Your location is unavailable. Check device location settings and try again.";
              break;

            case error.TIMEOUT:
              message =
                "GPS request timed out. Please try again.";
              break;

            default:
              message =
                "Unable to get your location. Check location permissions and try again.";
          }

          updateLocationStatus(message, "#ef4444");
          reject(new Error(message));
        },

        {
          enableHighAccuracy: false,
          timeout: 30000,
          maximumAge: 60000
        }
      );
    });
  }


  /* ENABLE CAMERA */

  async function enableCamera() {
    if (!navigator.mediaDevices?.getUserMedia) {
      throw new Error(
        "Camera access is not supported. Use localhost or HTTPS."
      );
    }

    const stream = await navigator.mediaDevices.getUserMedia({
      video: { facingMode: "user" },
      audio: false
    });

    videoElement.srcObject = stream;
    videoElement.style.display = "block";

    const placeholder =
      document.getElementById("camera-placeholder");

    if (placeholder) {
      placeholder.style.display = "none";
    }

    await videoElement.play();

    startCameraButton.style.display = "none";

    if (submitButton) {
      submitButton.disabled = false;
    }
  }


  /* CAMERA AND GPS BUTTON */

  startCameraButton.addEventListener("click", async () => {
    startCameraButton.disabled = true;

    updateLocationStatus(
      "Requesting camera and GPS access..."
    );

    // Start GPS immediately from the user's click.
    const locationPromise = getCurrentLocation();

    // Handle GPS rejection immediately to avoid an
    // unhandled promise if camera setup fails first.
    locationPromise.catch(() => {});

    try {
      await enableCamera();
      await locationPromise;
    } catch (error) {
      console.error("Camera/GPS setup error:", error);

      alert(
        error.message ||
        "Unable to enable camera and GPS."
      );

      if (
        currentLatitude != null &&
        currentLongitude != null
      ) {
        updateLocationStatus(
          "Camera setup failed. Allow camera access and try again.",
          "#ef4444"
        );
      }
    } finally {
      startCameraButton.disabled = false;
    }
  });


  /* CAPTURE CAMERA IMAGE */

  function captureCameraFrame() {
    if (
      !videoElement.srcObject ||
      !videoElement.videoWidth ||
      !videoElement.videoHeight
    ) {
      throw new Error(
        "Please enable the camera and wait for the video to appear."
      );
    }

    const context = captureCanvas.getContext("2d");

    if (!context) {
      throw new Error(
        "Unable to access the camera capture canvas."
      );
    }

    captureCanvas.width = videoElement.videoWidth;
    captureCanvas.height = videoElement.videoHeight;

    context.drawImage(
      videoElement,
      0,
      0,
      captureCanvas.width,
      captureCanvas.height
    );

    return new Promise((resolve, reject) => {
      captureCanvas.toBlob(
        blob => {
          if (blob) {
            resolve(blob);
          } else {
            reject(
              new Error("Unable to capture the camera image.")
            );
          }
        },
        "image/jpeg",
        0.9
      );
    });
  }


  /* GET LOCAL DATE AND TIME */

  function getLocalDateTime() {
    const now = new Date();

    const date = [
      now.getFullYear(),
      String(now.getMonth() + 1).padStart(2, "0"),
      String(now.getDate()).padStart(2, "0")
    ].join("-");

    const time = [
      String(now.getHours()).padStart(2, "0"),
      String(now.getMinutes()).padStart(2, "0"),
      String(now.getSeconds()).padStart(2, "0")
    ].join(":");

    return { date, time };
  }


  /* PARSE ATTENDANCE API ERRORS */

  function parseAttendanceError(error) {
    try {
      let parsed = JSON.parse(error.message);

      if (typeof parsed.detail === "string") {
        try {
          parsed = JSON.parse(parsed.detail);
        } catch (_) {
          // Keep the original parsed object.
        }
      }

      return parsed;
    } catch (_) {
      return null;
    }
  }


  /* CHECK-IN AND CHECK-OUT FORM */

  attendanceForm.addEventListener("submit", async event => {
    event.preventDefault();

    if (
      currentLatitude == null ||
      currentLongitude == null
    ) {
      alert(
        "Please click Enable Camera & GPS Access and wait for location acquisition."
      );
      return;
    }

    const action = actionElement?.value || "CHECK_IN";

    if (submitButton) {
      submitButton.disabled = true;
    }

    try {

      /* CHECK-OUT */

      if (action === "CHECK_OUT") {
        const attendanceId =
          sessionStorage.getItem("fems_attendance_id");

        if (!attendanceId) {
          alert(
            "No attendance ID is saved in this browser session.\n\n" +
            "If you already checked in, do not create another check-in. " +
            "Ask the administrator to confirm the active attendance ID."
          );
          return;
        }

        const result = await checkoutAttendance(
          attendanceId,
          currentLatitude,
          currentLongitude
        );

        sessionStorage.removeItem("fems_attendance_id");

        const minutes = Number(
          result.working_minutes || 0
        );

        const duration = result.working_hours ||
          `${Math.floor(minutes / 60)} hours ${minutes % 60} minutes`;

        alert(
          `Check-Out successful!\n\nWorking time: ${duration}`
        );

        if (actionElement) {
          actionElement.value = "CHECK_IN";
        }

        return;
      }


      /* CHECK-IN */

      const imageBlob = await captureCameraFrame();
      const { date, time } = getLocalDateTime();

      const result = await webAttendance(
        imageBlob,
        currentLatitude,
        currentLongitude,
        date,
        time
      );

      if (!result?.attendance_id) {
        throw new Error(
          "The backend did not return an attendance ID. " +
          "Please contact the administrator before trying again."
        );
      }

      sessionStorage.setItem(
        "fems_attendance_id",
        String(result.attendance_id)
      );

      if (actionElement) {
        actionElement.value = "CHECK_OUT";
      }

      alert(
        `Check-In successful!\n\n` +
        `Attendance ID: ${result.attendance_id}\n\n` +
        "Check-Out is selected. Use it when you finish work."
      );

    } catch (error) {
      console.error("Attendance error:", error);

      const details = parseAttendanceError(error);
      const existingId = details?.attendance_id;

      /*
       * The backend may reject a duplicate check-in but return
       * the ID of the already-active session.
       */

      if (
        action === "CHECK_IN" &&
        existingId &&
        details?.attendance_recorded === false
      ) {
        sessionStorage.setItem(
          "fems_attendance_id",
          String(existingId)
        );

        if (actionElement) {
          actionElement.value = "CHECK_OUT";
        }

        alert(
          `You already have an active attendance session.\n\n` +
          `Attendance ID: ${existingId}\n\n` +
          "Check-Out is now selected. Click Verify & Submit again to check out."
        );
      } else {
        alert(
          `${action === "CHECK_OUT" ? "Check-Out" : "Check-In"} failed: ${error.message}`
        );
      }

    } finally {
      if (submitButton) {
        submitButton.disabled = false;
      }
    }
  });
});


/* 18. START BACKEND STATUS CHECK */

document.addEventListener(
  "DOMContentLoaded",
  checkBackendStatus
);
