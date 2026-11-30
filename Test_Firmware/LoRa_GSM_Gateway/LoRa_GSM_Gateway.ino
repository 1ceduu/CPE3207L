/*
 * ============================================================================
 *  CPE3207L Thesis — Outdoor LoRa-GSM Gateway Firmware
 *  Target Board: ESP32-WROOM-32 (ESP32 Dev Module)
 *  Radio Module: Ai-Thinker Ra-02 (SX1278 433 MHz via VSPI)
 *  Cellular:     Air780E / A7670 LTE Cat-1 Module via UART2 (RX2=16, TX2=17)
 * ============================================================================
 *
 *  Receives 11-byte binary alert packets (>IBBBI) from the Raspberry Pi 5
 *  Central Control Unit over 433 MHz LoRa, decodes all 11 manuscript alert
 *  classifications (Section7.tex), and forwards a formatted SMS to the
 *  caretaker's mobile phone via AT+CMGS.
 *
 *  Serial Monitor Interactive Commands (115200 baud):
 *    'A' -> Send "AT" to verify GSM UART connection
 *    'S' -> Check SIM card readiness (AT+CPIN?), signal (AT+CSQ), & network (AT+CREG?)
 *    'T' -> Send a test SMS immediately to CARETAKER_PHONE
 * ============================================================================
 */

#include <SPI.h>
#include <LoRa.h>
#include <Preferences.h>

// ── Ra-02 (SX1278) VSPI Pin Definitions ─────────────────────────────────────
#define LORA_SCK   18
#define LORA_MISO  19
#define LORA_MOSI  23
#define LORA_SS    5
#define LORA_RST   14
#define LORA_DIO0  4   // GPIO 4 avoids ESP32 GPIO 2 boot-strapping conflicts
#define LORA_FREQ  433E6

// ── GSM/LTE UART2 Pin Definitions ───────────────────────────────────────────
// Connect GSM 'T' (TXD) -> ESP32 GPIO 16 (RX2)
// Connect GSM 'R' (RXD) -> ESP32 GPIO 17 (TX2)
// Connect GSM 'G' (GND) -> ESP32 GND
// Connect GSM 'V' (VCC) -> 5V (plus Micro-USB wall power)
#define GSM_RX     16
#define GSM_TX     17
#define GSM_BAUD   115200

// Default caretaker mobile number (persists and updates dynamically via NVS)
#define DEFAULT_CARETAKER_PHONE "+639063948224"

Preferences prefs;
String caretakerPhone = DEFAULT_CARETAKER_PHONE;
HardwareSerial gsmSerial(2);
bool loraReady = false;
unsigned long lastHeartbeat = 0;
unsigned long lastSimCleanup = 0;
uint32_t lastHandledAlertId = 0xFFFFFFFF;
unsigned long lastHandledTime = 0;

// ── Per-(Pen, AlertType, Severity) Episode Deduplication Cache ──────────────
// Second line of defense against duplicate SMS storms if backend restarts or loops.
// Manual test SMS (alertId == 999) always bypasses this cache.
#define MAX_DEDUP_SLOTS 16
#define GATEWAY_DEDUP_WINDOW_MS 600000UL // 10 minutes per identical (pen, type, severity)
#define SIM_CLEANUP_INTERVAL_MS 3600000UL // Clean SIM SMS storage every 1 hour

struct DedupRecord {
  uint8_t penId;
  uint8_t alertType;
  uint8_t severity;
  unsigned long sentAtMs;
  bool valid;
};

DedupRecord dedupCache[MAX_DEDUP_SLOTS];

bool isDuplicateEpisode(uint8_t penId, uint8_t alertType, uint8_t severity) {
  unsigned long now = millis();
  for (int i = 0; i < MAX_DEDUP_SLOTS; i++) {
    if (dedupCache[i].valid &&
        dedupCache[i].penId == penId &&
        dedupCache[i].alertType == alertType &&
        dedupCache[i].severity == severity) {
      if (now - dedupCache[i].sentAtMs < GATEWAY_DEDUP_WINDOW_MS) {
        return true;
      }
    }
  }
  return false;
}

void recordSentEpisode(uint8_t penId, uint8_t alertType, uint8_t severity) {
  unsigned long now = millis();
  int freeSlot = -1;
  int oldestSlot = 0;
  unsigned long oldestTime = 0xFFFFFFFF;

  for (int i = 0; i < MAX_DEDUP_SLOTS; i++) {
    if (dedupCache[i].valid &&
        dedupCache[i].penId == penId &&
        dedupCache[i].alertType == alertType &&
        dedupCache[i].severity == severity) {
      dedupCache[i].sentAtMs = now;
      return;
    }
    if (!dedupCache[i].valid && freeSlot == -1) {
      freeSlot = i;
    }
    if (dedupCache[i].valid && dedupCache[i].sentAtMs < oldestTime) {
      oldestTime = dedupCache[i].sentAtMs;
      oldestSlot = i;
    }
  }

  int target = (freeSlot != -1) ? freeSlot : oldestSlot;
  dedupCache[target] = { penId, alertType, severity, now, true };
}

void cleanupSimSmsStorage() {
  Serial.println("[GSM] Cleaning SIM SMS storage (AT+CMGD=1,4) to prevent modem memory saturation...");
  while (gsmSerial.available()) gsmSerial.read();
  gsmSerial.print("AT+CMGD=1,4\r");
  waitAndPrintGsmResponse(1000);
}

// ── Helper: Flush & Echo GSM Responses to Serial Monitor ────────────────────
void waitAndPrintGsmResponse(unsigned long timeoutMs) {
  unsigned long start = millis();
  while (millis() - start < timeoutMs) {
    while (gsmSerial.available()) {
      Serial.write(gsmSerial.read());
    }
    delay(10);
  }
}

// ── Manuscript Alert Type & Severity Mapping (Matches RPi alert_service.py) ─
const char* getAlertTypeName(uint8_t code) {
  switch (code) {
    case 1:  return "NH3 Elevated (20-24 ppm) - Check Ventilation";
    case 2:  return "NH3 CRITICAL (>=25 ppm) - Clean/Ventilate Pen Immediately";
    case 3:  return "Water Below Refill Threshold (<40%) - Auto-Refilling";
    case 4:  return "Water CRITICALLY LOW (<30% / 1.5L) - Check Water Supply";
    case 5:  return "Water Refill Timeout (>30s no rise) - Auto-Refill PAUSED, Check Tank";
    case 6:  return "Feed Intake Below Normal (<Mean - 2SD) - Observe Pig";
    case 7:  return "Feed Intake Dropped >=20% for 2 Consecutive Feedings";
    case 8:  return "Abnormal Feed Overconsumption (>Mean + 2SD)";
    case 9:  return "CRITICAL Feed Drop (>=30% Drop or No Intake) - Check Pig Health";
    case 10: return "Feed Dispensing Accuracy <95% - Recalibrate Auger Motor";
    case 11: return "System / Feeder Node Communication Fault";
    case 12: return "Feed Dispensing Timeout (>15s stall) - Auto-Feeding PAUSED, Check Hopper";
    default: return "Piggery Anomaly Alert";
  }
}

const char* getSeverityName(uint8_t code) {
  switch (code) {
    case 3:  return "CRITICAL";
    case 2:  return "WARNING";
    case 1:  return "INFO";
    default: return "INFO";
  }
}

// ── Dispatch SMS via Air780E / LTE GSM Module (AT+CMGF=1 / AT+CMGS) ─────────
void sendSmsAlert(const String& smsBody) {
  Serial.println("\n[GSM] Preparing to send SMS to " + caretakerPhone);
  Serial.println("[GSM] Message: " + smsBody);

  while (gsmSerial.available()) gsmSerial.read();

  gsmSerial.print("AT\r");
  waitAndPrintGsmResponse(400);

  gsmSerial.print("AT+CMGF=1\r");        // SMS Text Mode
  waitAndPrintGsmResponse(400);

  gsmSerial.print("AT+CSCS=\"GSM\"\r");  // Standard 7-bit GSM character encoding
  waitAndPrintGsmResponse(400);

  gsmSerial.print("AT+CMGS=\"");
  gsmSerial.print(caretakerPhone);
  gsmSerial.print("\"\r");               // CR only so '\n' doesn't enter SMS body
  waitAndPrintGsmResponse(1000);         // Wait for '>' prompt

  gsmSerial.print(smsBody);
  delay(300);
  gsmSerial.write(26);                   // Ctrl+Z (ASCII 26) dispatches SMS

  Serial.println("\n[GSM] Waiting for cellular network confirmation (+CMGS)...");
  waitAndPrintGsmResponse(8000);
  Serial.println("\n[GSM] SMS routine finished.");
}

// ── Diagnostic Check for SIM, Signal Quality, and Network Registration ──────
void checkGsmDiagnostics() {
  Serial.println("\n--- GSM Diagnostic Check ---");
  Serial.println("1) Checking SIM Status (AT+CPIN?):");
  gsmSerial.print("AT+CPIN?\r");
  waitAndPrintGsmResponse(800);

  Serial.println("2) Checking Signal Quality (AT+CSQ -> 10..31 is good, 99 is no signal):");
  gsmSerial.print("AT+CSQ\r");
  waitAndPrintGsmResponse(800);

  Serial.println("3) Checking Network Registration (AT+CREG? -> 0,1 or 0,5 means registered):");
  gsmSerial.print("AT+CREG?\r");
  waitAndPrintGsmResponse(800);
  Serial.println("----------------------------");
}

void setup() {
  Serial.begin(115200);
  delay(1500);

  Serial.println("\n=======================================================");
  Serial.println("  CPE3207L Outdoor LoRa-GSM Gateway (433 MHz -> SMS)   ");
  Serial.println("=======================================================");

  gsmSerial.begin(GSM_BAUD, SERIAL_8N1, GSM_RX, GSM_TX);

  SPI.begin(LORA_SCK, LORA_MISO, LORA_MOSI, LORA_SS);
  LoRa.setPins(LORA_SS, LORA_RST, LORA_DIO0);

  if (!LoRa.begin(LORA_FREQ)) {
    Serial.println("[-] Ra-02 init FAILED! Check 3.3V, GND, SCK=18, MISO=19, MOSI=23, NSS=5, RST=14.");
    loraReady = false;
  } else {
    LoRa.setSpreadingFactor(7);
    LoRa.setSignalBandwidth(125E3);
    LoRa.setCodingRate4(5);
    LoRa.setSyncWord(0x12);
    LoRa.enableCrc();
    Serial.println("[+] Ra-02 LoRa Receiver Online (433.0 MHz, SF7, BW 125kHz, Sync 0x12)");
    loraReady = true;
  }

  // Load registered caretaker phone from NVS flash
  prefs.begin("piggery_gw", false);
  caretakerPhone = prefs.getString("phone", DEFAULT_CARETAKER_PHONE);
  Serial.println("[Gateway] Active Caretaker Phone: " + caretakerPhone);

  // Clear stale SIM SMS storage on boot to prevent memory saturation
  for (int i = 0; i < MAX_DEDUP_SLOTS; i++) dedupCache[i].valid = false;
  cleanupSimSmsStorage();
  lastSimCleanup = millis();

  Serial.println("[i] Commands: 'A' = AT Check | 'S' = SIM & Signal Check | 'T' = Send Test SMS | 'P' = View/Set Phone\n");
}

void loop() {
  // Periodic heartbeat every 10 seconds
  if (millis() - lastHeartbeat > 10000) {
    lastHeartbeat = millis();
    if (loraReady) {
      Serial.println("[Gateway] Listening on 433 MHz... ('A'=AT, 'S'=SIM/Signal, 'T'=Test SMS, 'P'=Phone)");
    } else {
      Serial.println("[-] Ra-02 not initialized. Check SPI wiring and press EN.");
    }
  }

  // Periodic SIM SMS memory cleanup (every 1 hour)
  if (millis() - lastSimCleanup >= SIM_CLEANUP_INTERVAL_MS) {
    lastSimCleanup = millis();
    cleanupSimSmsStorage();
  }

  // Handle interactive Serial Monitor commands
  if (Serial.available()) {
    String inputLine = Serial.readStringUntil('\n');
    inputLine.trim();
    if (inputLine.length() > 0) {
      char cmd = inputLine.charAt(0);
      if (cmd == 'A' || cmd == 'a') {
        Serial.println("[GSM] Sending AT...");
        gsmSerial.print("AT\r");
      } else if (cmd == 'S' || cmd == 's') {
        checkGsmDiagnostics();
      } else if (cmd == 'T' || cmd == 't') {
        sendSmsAlert("[ALERT #999] Pen 1 | CRITICAL | Manual Test Alert from Gateway");
      } else if (inputLine.startsWith("P ") || inputLine.startsWith("p ")) {
        String newP = inputLine.substring(2);
        newP.trim();
        if (newP.startsWith("09") && newP.length() == 11) {
          newP = "+63" + newP.substring(1);
        }
        if (newP.length() >= 10) {
          caretakerPhone = newP;
          prefs.putString("phone", caretakerPhone);
          Serial.println("\n[CONFIG] Caretaker Phone set to: " + caretakerPhone + " (Saved to NVS Flash)\n");
        }
      } else if (cmd == 'P' || cmd == 'p') {
        Serial.println("\n[CONFIG] Current Caretaker Phone: " + caretakerPhone);
        Serial.println("[CONFIG] To change, send from dashboard or type 'P <phone_number>'\n");
      }
    }
  }

  // Echo any unsolicited GSM output
  while (gsmSerial.available()) {
    Serial.write(gsmSerial.read());
  }

  // Listen for incoming 11-byte LoRa alert packets or configuration frames from Raspberry Pi
  if (loraReady) {
    int packetSize = LoRa.parsePacket();
    if (packetSize > 0) {
      if (LoRa.peek() == 'P') {
        // Configuration packet (e.g. "PHONE:+639063948224")
        String msg = "";
        while (LoRa.available()) {
          msg += (char)LoRa.read();
        }
        msg.trim();
        if (msg.startsWith("PHONE:")) {
          String newPhone = msg.substring(6);
          newPhone.trim();
          if (newPhone.length() >= 10 && newPhone.length() <= 18) {
            if (newPhone.startsWith("09") && newPhone.length() == 11) {
              newPhone = "+63" + newPhone.substring(1);
            }
            if (newPhone != caretakerPhone) {
              caretakerPhone = newPhone;
              prefs.putString("phone", caretakerPhone);
              Serial.println("\n=======================================================");
              Serial.println("[LoRa CONFIG] Caretaker Phone Number Updated: " + caretakerPhone);
              Serial.println("[LoRa CONFIG] Saved to Non-Volatile Flash (NVS) successfully!");
              Serial.println("=======================================================\n");

              // Dispatch confirmation SMS to newly registered phone number
              String confirmMsg = "[TimTissis Piggery] Registered as Caretaker Contact. Automated alerts will be sent here.";
              sendSmsAlert(confirmMsg);
            } else {
              Serial.println("[LoRa CONFIG] Phone sync received (already up-to-date: " + caretakerPhone + ")");
            }
          }
        }
      } else if (packetSize >= 11) {
        // Binary alert packet: first 11 bytes are standard >IBBBI header
        uint8_t buf[11];
        for (int i = 0; i < 11; i++) {
          buf[i] = (uint8_t)LoRa.read();
        }

        // If extra bytes are attached, they contain the target caretaker phone number!
        if (packetSize >= 21) {
          String embeddedPhone = "";
          while (LoRa.available()) {
            char c = (char)LoRa.read();
            if ((c >= '0' && c <= '9') || c == '+') {
              embeddedPhone += c;
            }
          }
          embeddedPhone.trim();
          if (embeddedPhone.length() >= 10 && embeddedPhone.length() <= 18) {
            if (embeddedPhone.startsWith("09") && embeddedPhone.length() == 11) {
              embeddedPhone = "+63" + embeddedPhone.substring(1);
            }
            if (embeddedPhone != caretakerPhone) {
              caretakerPhone = embeddedPhone;
              prefs.putString("phone", caretakerPhone);
              Serial.println("\n[LoRa SYNC] Caretaker Phone dynamically updated from packet: " + caretakerPhone);
            }
          }
        }

        // Unpack >IBBBI (big-endian)
        uint32_t alertId   = ((uint32_t)buf[0] << 24) | ((uint32_t)buf[1] << 16) |
                             ((uint32_t)buf[2] << 8)  | ((uint32_t)buf[3]);
        uint8_t  penId     = buf[4];
        uint8_t  alertType = buf[5];
        uint8_t  severity  = buf[6];
        uint32_t timestamp = ((uint32_t)buf[7] << 24) | ((uint32_t)buf[8] << 16) |
                             ((uint32_t)buf[9] << 8)  | ((uint32_t)buf[10]);

        const char* sevStr  = getSeverityName(severity);
        const char* typeStr = getAlertTypeName(alertType);

        // Deduplicate 3-frame burst from Raspberry Pi (ignore repeat of same alertId within 15s)
        if (alertId == lastHandledAlertId && (millis() - lastHandledTime < 15000)) {
          Serial.printf("[LoRa RX] Duplicate burst frame for Alert #%u ignored.\n", alertId);
          return;
        }

        // Second-line episode deduplication: suppress identical (penId, alertType, severity) within 10 min
        // Manual test alerts (alertId == 999 or >= 999000) always pass through immediately.
        bool isManualTest = (alertId == 999 || alertId >= 999000);
        if (!isManualTest && isDuplicateEpisode(penId, alertType, severity)) {
          Serial.printf("[LoRa RX] Suppressed duplicate SMS for Pen %u | Code %u (%s) within 10-min dedup window.\n",
                        penId, alertType, sevStr);
          lastHandledAlertId = alertId;
          lastHandledTime = millis();
          return;
        }

        lastHandledAlertId = alertId;
        lastHandledTime = millis();
        if (!isManualTest) {
          recordSentEpisode(penId, alertType, severity);
        }

        Serial.println("\n================ LORA ALERT RECEIVED ================");
        Serial.printf("RF Link  : RSSI = %d dBm | SNR = %.2f dB\n", LoRa.packetRssi(), LoRa.packetSnr());
        Serial.printf("Decoded  : Alert #%u | Pen %u | %s | Code %u (%s) | Recipient: %s\n",
                      alertId, penId, sevStr, alertType, typeStr, caretakerPhone.c_str());

        String smsMessage = "[ALERT #" + String(alertId) + "] Pen " + String(penId) +
                            " | " + String(sevStr) + " | " + String(typeStr);

        sendSmsAlert(smsMessage);
        Serial.println("=====================================================\n");
      } else {
        Serial.printf("\n[LoRa RX] Ignored non-standard packet (%d bytes)\n", packetSize);
        while (LoRa.available()) LoRa.read();
      }
    }
  }
}
