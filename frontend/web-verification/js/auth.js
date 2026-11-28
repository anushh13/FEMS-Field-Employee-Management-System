const FEMS_AUTH_TOKEN_KEY = "fems_access_token";
const FEMS_USER_KEY = "fems_user";

function getAuthToken() {
  return localStorage.getItem(FEMS_AUTH_TOKEN_KEY);
}

function getLoggedInUser() {
  const raw = localStorage.getItem(FEMS_USER_KEY);

  if (!raw) {
    return null;
  }

  try {
    return JSON.parse(raw);
  } catch (error) {
    console.error("Invalid saved user session:", error);
    clearAuthSession();
    return null;
  }
}

function saveAuthSession(loginResponse) {
  localStorage.setItem(FEMS_AUTH_TOKEN_KEY, loginResponse.access_token);
  localStorage.setItem(
    FEMS_USER_KEY,
    JSON.stringify(loginResponse.user)
  );
}

function clearAuthSession() {
  localStorage.removeItem(FEMS_AUTH_TOKEN_KEY);
  localStorage.removeItem(FEMS_USER_KEY);
  sessionStorage.removeItem("fems_attendance_id");
}


/*
 * Every request to the FEAMS backend goes through this wrapper so that
 * all pages react the same way:
 *   401 -> the session expired (or was ended), go back to the login page
 *   403 PASSWORD_CHANGE_REQUIRED -> the temporary password must be changed
 */
(function () {
  const nativeFetch = window.fetch.bind(window);

  window.fetch = async function (input, init) {
    const response = await nativeFetch(input, init);

    try {
      const url = typeof input === "string" ? input : (input && input.url) || "";

      if (url.startsWith(API_BASE_URL) && !url.includes("/auth/login")) {
        if (response.status === 401 && getAuthToken()) {
          clearAuthSession();
          window.location.href = "index.html";
        } else if (response.status === 403) {
          response.clone().json().then(data => {
            if (data && data.detail === "PASSWORD_CHANGE_REQUIRED") {
              window.location.href = "change-password.html";
            }
          }).catch(() => {});
        }
      }
    } catch (error) {
      // Never let the wrapper break a request.
    }

    return response;
  };
})();

function authHeaders(extraHeaders = {}) {
  const token = getAuthToken();

  if (!token) {
    return { ...extraHeaders };
  }

  return {
    ...extraHeaders,
    Authorization: `Bearer ${token}`
  };
}

async function loginUser(username, password) {
  const response = await fetch(`${API_BASE_URL}/auth/login`, {
    method: "POST",
    headers: {
      "Content-Type": "application/json"
    },
    body: JSON.stringify({
      username,
      password
    })
  });

  let data = {};

  try {
    data = await response.json();
  } catch (error) {
    // Keep generic message below.
  }

  if (!response.ok) {
    const detail =
      typeof data.detail === "string"
        ? data.detail
        : "Login failed";

    throw new Error(detail);
  }

  saveAuthSession(data);
  return data;
}

async function logoutUser() {
  const token = getAuthToken();

  try {
    if (token) {
      await fetch(`${API_BASE_URL}/auth/logout`, {
        method: "POST",
        headers: authHeaders()
      });
    }
  } catch (error) {
    console.warn("Logout request failed:", error);
  } finally {
    clearAuthSession();
    window.location.href = "index.html";
  }
}

function redirectAfterLogin(user) {
  if (!user) {
    window.location.href = "index.html";
    return;
  }

  // Temporary / reset passwords must be changed before anything else.
  if (user.must_change_password) {
    window.location.href = "change-password.html";
    return;
  }

  if (user.role === "ADMIN") {
    window.location.href = "admin-dashboard.html";
    return;
  }

  if (user.role === "EMPLOYEE") {
    window.location.href = "employee-dashboard.html";
    return;
  }

  clearAuthSession();
  window.location.href = "index.html";
}

function requireRole(requiredRole) {
  const user = getLoggedInUser();

  if (!user || !getAuthToken()) {
    window.location.href = "index.html";
    return null;
  }

  if (user.must_change_password) {
    window.location.href = "change-password.html";
    return null;
  }

  if (requiredRole && user.role !== requiredRole) {
    window.location.href =
      user.role === "ADMIN"
        ? "admin-dashboard.html"
        : "employee-dashboard.html";

    return null;
  }

  return user;
}

/*
 * Display the currently logged-in employee
 * on the Employee Attendance Terminal.
 */
function displayLoggedInEmployee() {
  const employeeElement =
    document.getElementById("logged-in-employee");

  if (!employeeElement) {
    return;
  }

  const user = getLoggedInUser();

  if (!user) {
    employeeElement.textContent = "Employee session not found";
    return;
  }

  const employeeCode =
    user.username ||
    user.employee_code ||
    user.employee_id ||
    "Employee";

  const employeeName =
    user.full_name ||
    "Employee";

  employeeElement.textContent =
    `${employeeCode} - ${employeeName}`;
}

/*
 * Run after the page loads.
 */
document.addEventListener("DOMContentLoaded", () => {
  displayLoggedInEmployee();
});

function attachLogoutHandler(elementId = "logout-btn") {
  const button = document.getElementById(elementId);

  if (!button) {
    return;
  }

  button.addEventListener("click", async (event) => {
    event.preventDefault();
    await logoutUser();
  });
}


/* Any logged-in user (used by the change-password page). */
function requireLogin() {
  const user = getLoggedInUser();

  if (!user || !getAuthToken()) {
    window.location.href = "index.html";
    return null;
  }

  return user;
}
