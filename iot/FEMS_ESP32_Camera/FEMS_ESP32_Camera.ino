#include <Arduino.h>
#include <WiFi.h>
#include <HTTPClient.h>
#include <LittleFS.h>
#include <FS.h>
#include <time.h>
#include "esp_camera.h"

// ==========================================
// CONFIGURATION & PINS
// ==========================================
const char* WIFI_SSID = "Airtel_Airtel aller 2026";
const char* WIFI_PASS = "AirtelATECH@2026";

// Backend API Endpoints (Laptop IPv4 Address)
const char* REGISTER_API   = "http://192.168.1.22:8000/register-face";
const char* ATTENDANCE_API = "http://192.168.1.22:8000/attendance";

// NTP Server Settings
const char* NTP_SERVER = "pool.ntp.org";
const long  GMT_OFFSET_SEC = 19800; // IST (+5:30)
const int   DAYLIGHT_OFFSET_SEC = 0;

// Camera Pins for AI Thinker ESP32-CAM (OV2640 / OV3660)
#define PWDN_GPIO_NUM     32
#define RESET_GPIO_NUM    -1
#define XCLK_GPIO_NUM      0
#define SIOD_GPIO_NUM     26
#define SIOC_GPIO_NUM     27
#define Y9_GPIO_NUM       35
#define Y8_GPIO_NUM       34
#define Y7_GPIO_NUM       39
#define Y6_GPIO_NUM       36
#define Y5_GPIO_NUM       21
#define Y4_GPIO_NUM       19
#define Y3_GPIO_NUM       18
#define Y2_GPIO_NUM        5
#define VSYNC_GPIO_NUM    25
#define HREF_GPIO_NUM     23
#define PCLK_GPIO_NUM     22

#define FLASH_LED_PIN      4

// State Variables
bool isAwaitingEmpID = false;

// ==========================================
// FUNCTION DECLARATIONS
// ==========================================
void initCamera();
void initWiFi();
void initNTP();
void checkAndReconnectWiFi();
void successAlert();
void failureAlert();
void processRegistration(String empID);
bool uploadRegistration(String employeeID);
void verifyFace();
void syncQueuedData();
void printMenu();

// ==========================================
// SETUP & LOOP
// ==========================================
void setup() {
  Serial.begin(115200);
  delay(1000);
  Serial.println("\n--- FEAMS ESP32-CAM Initializing ---");

  pinMode(FLASH_LED_PIN, OUTPUT);
  digitalWrite(FLASH_LED_PIN, LOW);

  // Initialize LittleFS Internal Storage
  if (!LittleFS.begin(true)) {
    Serial.println("LittleFS Mount Failed!");
  } else {
    Serial.println("LittleFS storage initialized.");
  }

  initCamera();
  initWiFi();
  initNTP();
  printMenu();
}

void loop() {
  if (Serial.available() > 0) {
    String input = Serial.readStringUntil('\n');
    input.trim();

    if (input.length() == 0) return;

    if (isAwaitingEmpID) {
      isAwaitingEmpID = false;
      processRegistration(input);
      printMenu();
      return;
    }

    input.toUpperCase();
    if (input == "R") {
      Serial.print("Enter Employee ID: ");
      isAwaitingEmpID = true;
    } else if (input == "V") {
      verifyFace();
      printMenu();
    } else if (input == "S") {
      syncQueuedData();
      printMenu();
    } else {
      Serial.println("Invalid command!");
      printMenu();
    }
  }
}

// ==========================================
// HELPER FUNCTIONS
// ==========================================
void printMenu() {
  Serial.println("\n------------------------------------");
  Serial.println("Serial Commands:");
  Serial.println("  R : Register/Enroll Face (Requires Employee ID)");
  Serial.println("  V : Verify Face Live");
  Serial.println("  S : Synchronize Queued Data");
  Serial.println("------------------------------------");
}

void initCamera() {
  camera_config_t config;
  config.ledc_channel = LEDC_CHANNEL_0;
  config.ledc_timer   = LEDC_TIMER_0;
  config.pin_d0       = Y2_GPIO_NUM;
  config.pin_d1       = Y3_GPIO_NUM;
  config.pin_d2       = Y4_GPIO_NUM;
  config.pin_d3       = Y5_GPIO_NUM;
  config.pin_d4       = Y6_GPIO_NUM;
  config.pin_d5       = Y7_GPIO_NUM;
  config.pin_d6       = Y8_GPIO_NUM;
  config.pin_d7       = Y9_GPIO_NUM;
  config.pin_xclk     = XCLK_GPIO_NUM;
  config.pin_pclk     = PCLK_GPIO_NUM;
  config.pin_vsync    = VSYNC_GPIO_NUM;
  config.pin_href     = HREF_GPIO_NUM;
  config.pin_sscb_sda = SIOD_GPIO_NUM;
  config.pin_sscb_scl = SIOC_GPIO_NUM;
  config.pin_pwdn     = PWDN_GPIO_NUM;
  config.pin_reset    = RESET_GPIO_NUM;
  config.xclk_freq_hz = 20000000;
  config.pixel_format = PIXFORMAT_JPEG;

  if (psramFound()) {
    config.frame_size = FRAMESIZE_VGA; // 640x480 resolution for InsightFace
    config.jpeg_quality = 10;          // Higher image clarity
    config.fb_count = 1;
  } else {
    config.frame_size = FRAMESIZE_CIF;
    config.jpeg_quality = 12;
    config.fb_count = 1;
  }

  esp_err_t err = esp_camera_init(&config);
  if (err != ESP_OK) {
    Serial.printf("Camera init failed with error 0x%x\n", err);
    return;
  }

  // --- SENSOR TUNING FOR INSIGHTFACE DETECTION ---
  sensor_t * s = esp_camera_sensor_get();
  if (s != NULL) {
    s->set_vflip(s, 1);        // Flip vertically (Change to 0 if frame is inverted)
    s->set_hmirror(s, 1);      // Mirror horizontally for front selfie view
    s->set_whitebal(s, 1);     // Auto White Balance
    s->set_gain_ctrl(s, 1);    // Auto Gain Control
    s->set_exposure_ctrl(s, 1);// Auto Exposure Control
    s->set_awb_gain(s, 1);     // Enable AWB Gain
    s->set_brightness(s, 1);   // Brightness boost (+1)
    s->set_contrast(s, 1);     // Contrast boost (+1)
  }

  Serial.println("Camera hardware initialized & tuned successfully.");
}

void initWiFi() {
  Serial.print("Connecting to Wi-Fi...");
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);

  int attempts = 0;
  while (WiFi.status() != WL_CONNECTED && attempts < 20) {
    delay(500);
    Serial.print(".");
    attempts++;
  }

  if (WiFi.status() == WL_CONNECTED) {
    Serial.println("\nWi-Fi connected. IP: " + WiFi.localIP().toString());
  } else {
    Serial.println("\nWi-Fi connection failed!");
  }
}

void initNTP() {
  configTime(GMT_OFFSET_SEC, DAYLIGHT_OFFSET_SEC, NTP_SERVER);
  struct tm timeinfo;
  if (getLocalTime(&timeinfo, 2000)) {
    Serial.println("NTP Time synchronized successfully.");
  } else {
    Serial.println("Failed to obtain time from NTP.");
  }
}

void checkAndReconnectWiFi() {
  if (WiFi.status() != WL_CONNECTED) {
    initWiFi();
  }
}

void successAlert() {
  digitalWrite(FLASH_LED_PIN, HIGH);
  delay(100);
  digitalWrite(FLASH_LED_PIN, LOW);
  delay(100);
  digitalWrite(FLASH_LED_PIN, HIGH);
  delay(100);
  digitalWrite(FLASH_LED_PIN, LOW);
}

void failureAlert() {
  for (int i = 0; i < 4; i++) {
    digitalWrite(FLASH_LED_PIN, HIGH);
    delay(50);
    digitalWrite(FLASH_LED_PIN, LOW);
    delay(50);
  }
}

// ==========================================
// WORKFLOW IMPLEMENTATIONS
// ==========================================
void processRegistration(String empID) {
  empID.trim();
  if (empID.length() == 0) {
    Serial.println("Error: Employee ID cannot be empty!");
    failureAlert();
    return;
  }

  Serial.printf("Capturing frame for registration (ID: %s)...\n", empID.c_str());

  digitalWrite(FLASH_LED_PIN, HIGH);
  delay(150);
  camera_fb_t* fb = esp_camera_fb_get();
  digitalWrite(FLASH_LED_PIN, LOW); // Turn off LED immediately to save power

  if (!fb) {
    Serial.println("Error: Failed to capture frame.");
    failureAlert();
    return;
  }

  String filename = "/face_" + empID + ".jpg";
  File file = LittleFS.open(filename, FILE_WRITE);
  if (!file) {
    Serial.println("Error: Failed to open LittleFS file for writing.");
    esp_camera_fb_return(fb);
    failureAlert();
    return;
  }

  file.write(fb->buf, fb->len);
  file.close();
  esp_camera_fb_return(fb);

  Serial.printf("Registration image saved locally: %s\n", filename.c_str());

  if (uploadRegistration(empID)) {
    Serial.println("SUCCESS: Registration completed and synced to server!");
    successAlert();
  } else {
    Serial.println("Queued registration for ID: " + empID);
    failureAlert();
  }
}

bool uploadRegistration(String employeeID) {
  checkAndReconnectWiFi();
  if (WiFi.status() != WL_CONNECTED) return false;

  String filename = "/face_" + employeeID + ".jpg";
  if (!LittleFS.exists(filename)) return false;

  File file = LittleFS.open(filename, FILE_READ);
  if (!file) return false;

  size_t imageSize = file.size();
  uint8_t* imageBuffer = (uint8_t*)ps_malloc(imageSize);
  if (!imageBuffer) {
    imageBuffer = (uint8_t*)malloc(imageSize);
  }

  if (!imageBuffer) {
    file.close();
    Serial.println("Error: Out of RAM for registration image buffer.");
    return false;
  }

  file.read(imageBuffer, imageSize);
  file.close();

  HTTPClient http;
  WiFiClient client;
  if (!http.begin(client, REGISTER_API)) {
    free(imageBuffer);
    return false;
  }

  http.setTimeout(30000); // Extended 30-second timeout for InsightFace processing
  http.setReuse(false);   // Disable socket reuse to prevent stale handles

  String boundary = "----FEAMSRegistrationBoundary";
  http.addHeader("Content-Type", "multipart/form-data; boundary=" + boundary);

  String head = "--" + boundary + "\r\n";
  head += "Content-Disposition: form-data; name=\"employee_id\"\r\n\r\n" + employeeID + "\r\n";
  head += "--" + boundary + "\r\n";
  head += "Content-Disposition: form-data; name=\"source\"\r\n\r\nIOT\r\n";
  head += "--" + boundary + "\r\n";
  head += "Content-Disposition: form-data; name=\"image\"; filename=\"face.jpg\"\r\n";
  head += "Content-Type: image/jpeg\r\n\r\n";

  String tail = "\r\n--" + boundary + "--\r\n";
  size_t totalSize = head.length() + imageSize + tail.length();

  uint8_t* request = (uint8_t*)ps_malloc(totalSize);
  if (!request) {
    request = (uint8_t*)malloc(totalSize);
  }

  if (!request) {
    free(imageBuffer);
    http.end();
    Serial.println("Error: Out of RAM for registration payload.");
    return false;
  }

  memcpy(request, head.c_str(), head.length());
  memcpy(request + head.length(), imageBuffer, imageSize);
  memcpy(request + head.length() + imageSize, tail.c_str(), tail.length());

  free(imageBuffer);

  Serial.println("[HTTP] Uploading registration packet...");
  int response = http.POST(request, totalSize);
  free(request);

  Serial.printf("[HTTP] Register Code: %d\n", response);

  if (response > 0) {
    String respStr = http.getString();
    Serial.println("Server Response: " + respStr);
  } else {
    Serial.printf("[HTTP] Failed, error string: %s\n", http.errorToString(response).c_str());
  }

  delay(200);
  http.end();

  return (response >= 200 && response < 300);
}

void verifyFace() {
  Serial.println("Capturing frame for face verification...");

  digitalWrite(FLASH_LED_PIN, HIGH);
  delay(150);
  camera_fb_t* fb = esp_camera_fb_get();
  digitalWrite(FLASH_LED_PIN, LOW); // Turn off LED immediately

  if (!fb) {
    Serial.println("Error: Failed to capture frame.");
    failureAlert();
    return;
  }

  checkAndReconnectWiFi();
  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("Error: Wi-Fi disconnected. Cannot verify face.");
    esp_camera_fb_return(fb);
    failureAlert();
    return;
  }

  HTTPClient http;
  WiFiClient client;
  if (!http.begin(client, ATTENDANCE_API)) {
    Serial.println("Error: Could not connect to Attendance API.");
    esp_camera_fb_return(fb);
    failureAlert();
    return;
  }

  http.setTimeout(30000);
  http.setReuse(false);

  String boundary = "----FEAMSVerifyBoundary";
  http.addHeader("Content-Type", "multipart/form-data; boundary=" + boundary);

  struct tm timeinfo;
  char dateStr[11] = "";
  char timeStr[9] = "";
  if (getLocalTime(&timeinfo, 500)) {
    strftime(dateStr, sizeof(dateStr), "%Y-%m-%d", &timeinfo);
    strftime(timeStr, sizeof(timeStr), "%H:%M:%S", &timeinfo);
  }

  String head = "";
  head += "--" + boundary + "\r\n";
  head += "Content-Disposition: form-data; name=\"source\"\r\n\r\nIOT\r\n";

  if (strlen(dateStr) > 0) {
    head += "--" + boundary + "\r\n";
    head += "Content-Disposition: form-data; name=\"date\"\r\n\r\n" + String(dateStr) + "\r\n";
  }

  if (strlen(timeStr) > 0) {
    head += "--" + boundary + "\r\n";
    head += "Content-Disposition: form-data; name=\"time\"\r\n\r\n" + String(timeStr) + "\r\n";
  }

  head += "--" + boundary + "\r\n";
  head += "Content-Disposition: form-data; name=\"image\"; filename=\"verify.jpg\"\r\n";
  head += "Content-Type: image/jpeg\r\n\r\n";

  String tail = "\r\n--" + boundary + "--\r\n";
  size_t totalSize = head.length() + fb->len + tail.length();

  uint8_t* request = (uint8_t*)ps_malloc(totalSize);
  if (!request) {
    request = (uint8_t*)malloc(totalSize);
  }

  // NULL Pointer Protection Guard (Prevents Guru Meditation Crash)
  if (!request) {
    Serial.println("Error: Out of RAM memory buffer.");
    esp_camera_fb_return(fb);
    http.end();
    failureAlert();
    return;
  }

  memcpy(request, head.c_str(), head.length());
  memcpy(request + head.length(), fb->buf, fb->len);
  memcpy(request + head.length() + fb->len, tail.c_str(), tail.length());

  esp_camera_fb_return(fb);

  Serial.println("[HTTP] Uploading image for verification...");
  int httpCode = http.POST(request, totalSize);
  String response = http.getString();

  free(request);
  delay(100);
  http.end();

  Serial.printf("[HTTP] Response Code: %d\n", httpCode);
  Serial.println("Server Response: " + response);

  if (httpCode >= 200 && httpCode < 300) {
    Serial.println("SUCCESS: Face Verified!");
    successAlert();
  } else {
    Serial.println("FAILED: Face Not Recognized.");
    failureAlert();
  }
}

// ==========================================
// OFFLINE SYNCHRONIZATION IMPLEMENTATION
// ==========================================
void syncQueuedData() {
  Serial.println("\n--- Starting Sync of Queued Offline Data ---");
  checkAndReconnectWiFi();

  if (WiFi.status() != WL_CONNECTED) {
    Serial.println("Error: Cannot sync without Wi-Fi connection!");
    return;
  }

  File root = LittleFS.open("/");
  if (!root || !root.isDirectory()) {
    Serial.println("Error: Failed to open LittleFS directory!");
    return;
  }

  File file = root.openNextFile();
  int syncedCount = 0;

  while (file) {
    String fileName = String(file.name());
    if (!fileName.startsWith("/")) fileName = "/" + fileName;

    if (!file.isDirectory() && fileName.startsWith("/face_") && fileName.endsWith(".jpg")) {
      // Extract Employee ID: /face_EMP1002.jpg -> EMP1002
      String empID = fileName.substring(6, fileName.length() - 4);
      empID.trim();

      // Automatically delete corrupted/empty ID files
      if (empID.length() == 0) {
        Serial.printf("Cleaning up corrupted file without ID: %s\n", fileName.c_str());
        file.close();
        LittleFS.remove(fileName);
        root = LittleFS.open("/");
        file = root.openNextFile();
        continue;
      }

      Serial.printf("Attempting sync for file: %s (Emp ID: %s)\n", fileName.c_str(), empID.c_str());
      file.close(); // Free handle before memory allocation in HTTP request

      if (uploadRegistration(empID)) {
        Serial.printf("Successfully synced %s to server. Deleting local file...\n", fileName.c_str());
        LittleFS.remove(fileName);
        syncedCount++;
      } else {
        Serial.printf("Failed to sync %s. Will keep in queue.\n", fileName.c_str());
      }

      root = LittleFS.open("/"); // Re-open directory handle after removal
    }
    file = root.openNextFile();
  }

  Serial.printf("Sync completed. Total records uploaded: %d\n", syncedCount);
  Serial.println("-------------------------------------------\n");
}