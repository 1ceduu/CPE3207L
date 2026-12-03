/*
  ===================================================================================
  CPE3207L Thesis - Integrated Feeder Node Firmware (Dual-Core FreeRTOS)
  Project: Integrated Automated Swine Feeding and Watering System with Centralized Data Monitoring
  Platform: ESP32-WROOM-32 (38-Pin Development Board)
  ===================================================================================

  HARDWARE INTEGRATION INCLUDED IN THIS FIRMWARE:
  -----------------------------------------------------------------------------------
  1. ACTUATORS:
     - NEMA 17 Stepper Motor (Auger Dispenser via DRV8825 Driver with trapezoidal speed ramp)
     - 12V Push-Pull Feed Gate Cutoff Solenoid (via 2-Channel 5V Relay Module, Active-LOW)
     - 12V Water Refill Solenoid Valve (via 2-Channel 5V Relay Module, Active-LOW)
  
  2. SENSORS:
     - HX711 24-bit ADC + Strain-Gauge Load Cell (Feed remaining in trough in grams)
     - JSN-SR04T / AJ-SR04M Waterproof Ultrasonic Sensor (Water depth % and cm)
     - MQ-135 Gas Sensor (Ammonia / NH3 air quality monitoring)

  3. COMMUNICATION & CONTROL:
     - Built-in, Zero-Dependency RS-485 MODBUS RTU Slave Engine (FC 0x03 & FC 0x06)
     - Dual-Core FreeRTOS:
         * Core 0: Background Sensor Acquisition Task & USB JSON Telemetry Stream
                   (sensorTask, pinned via xTaskCreatePinnedToCore)
         * Core 1: RS-485 MODBUS RTU Slave Stack, Closed-Loop Actuation &
                   Serial Diagnostic Command Engine (Arduino loopTask)
         * MODBUS writes that start long actions (dispense / refill) are acknowledged
           immediately and executed afterwards, so master retries never double-dispense.
     - Interactive USB Serial Command Line (115200 baud) for standalone bench testing

  REQUIRED ARDUINO LIBRARY:
  -----------------------------------------------------------------------------------
  - "HX711" by Rob Tillaart (Install via Arduino Library Manager; provides 4-arg begin(dt, sck, fastProcessor, doReset))
  - NO external Modbus library needed (built directly into this sketch for 100% compatibility)
  ===================================================================================
*/

#include <Arduino.h>
#include "driver/gpio.h"
#include "HX711.h"
#include <Preferences.h>

// ===================================================================================
// PIN DEFINITIONS (Matches Hardware_Design/02_feeder_node_schematic.svg)
// ===================================================================================

// --- Actuator Pins ---
#define STEP_PIN           18   // DRV8825 STEP
#define DIR_PIN            19   // DRV8825 DIR
#define ENABLE_PIN         21   // DRV8825 ENABLE (Active LOW: LOW=Enabled, HIGH=Idle)
#define RELAY_FEED_PIN     22   // 2-Ch Relay IN1 -> Feed Gate Push-Pull Solenoid
#define RELAY_WATER_PIN    23   // 2-Ch Relay IN2 -> Water Solenoid Valve

// --- Sensor Pins ---
#define HX711_DT_PIN       32   // Load Cell Data Line
#define HX711_SCK_PIN      33   // Load Cell Clock Line
#define TRIG_PIN           25   // Ultrasonic Trigger
#define ECHO_PIN           26   // Ultrasonic Echo (via 1k/2k resistor divider)
#define MQ135_PIN          34   // Ammonia Gas Analog In (via 1k/2k resistor divider)

// --- RS-485 MODBUS Pins ---
#define RX2_PIN            16   // MAX485 RO (via 1k/2k resistor divider)
#define TX2_PIN            17   // MAX485 DI
#define DE_RE_PIN          4    // MAX485 DE & RE (tied together)

// ===================================================================================
// CALIBRATION AND OPERATIONAL CONSTANTS
// ===================================================================================

// Stepper & Actuator Settings
#define DEFAULT_MICROSTEP          32     // 32 (M0, M1, M2 tied to 3.3V for 1/32 microstepping)
#define DEFAULT_START_RPM          10L    // High-torque ease-in start speed (RPM)
#define DEFAULT_CRUISE_RPM         50L    // Fast, high-throughput cruise speed (RPM, 2.5x faster dispensing)
#define DEFAULT_STEPS_PER_GRAM     80.0f  // Calibration factor: steps per gram of swine feed
#define MAX_SOLENOID_ON_MS         20000U // 20s thermal safety limit for push-pull feed gate solenoid

// Relay Logic Configuration (Active-LOW: LOW = Relay ON / Valve OPEN, HIGH = Relay OFF / Valve CLOSED)
#define RELAY_VALVE_OPEN           LOW
#define RELAY_VALVE_CLOSED         HIGH

// Sensor Calibration Defaults
#define DEFAULT_HX711_CAL_FACTOR   226.0f // Calibrated: ~226 counts/g (e.g. 396g battery = ~89,500 ADC counts)
#define DEFAULT_WEIGHT_DEADBAND_G  3.0f   // Noise cutoff deadband: fluctuations < 3.0g are locked to 0.0g
#define EMPTY_DISTANCE_CM          66.0f  // Distance to empty trough bottom (0%)
#define FULL_DISTANCE_CM           44.2f  // Distance to full water line (100%)
#define SOUND_SPEED                0.0343f // cm/us at 20°C

// MODBUS Configuration
#define SLAVE_ID                   1      // MODBUS Slave Address
#define MODBUS_BAUD_RATE           115200

// Actuator Status Bitmask Flags (MODBUS Register 6)
#define ACTUATOR_FLAG_STEPPER_ACTIVE      (1 << 0)
#define ACTUATOR_FLAG_FEED_GATE_ACTIVE    (1 << 1)
#define ACTUATOR_FLAG_WATER_VALVE_ACTIVE  (1 << 2)
#define ACTUATOR_FLAG_THERMAL_TIMEOUT     (1 << 3)
#define ACTUATOR_FLAG_ESTOP_ACTIVE        (1 << 4)
#define ACTUATOR_FLAG_WATER_TIMEOUT       (1 << 5)

// ===================================================================================
// GLOBAL OBJECTS & SHARED STATE
// ===================================================================================

HX711 scale;
float hx711CalFactor       = DEFAULT_HX711_CAL_FACTOR;
float weightDeadbandG      = DEFAULT_WEIGHT_DEADBAND_G;
bool  hx711Tared           = false;
bool  scaleInitialized     = false;

// Real-time telemetry smoothing & outlier rejection buffers
float smoothedWeightGrams  = 0.0f;
float weightRingBuf[3]     = {0.0f, 0.0f, 0.0f};
uint8_t weightRingIdx      = 0;

// ===================================================================================
// MULTI-POINT PIECEWISE LINEAR CALIBRATION TABLE (0 - 5000g in 500g increments)
// Resolves load cell mechanical deflection & ADC non-linearity across 0-5kg.
// Employs continuous piecewise linear interpolation in between every 500g node.
// ===================================================================================

struct CalPoint {
  float  weight_g;    // Reference mass in grams (0, 500, 1000, 1500, ... 5000)
  double raw_counts;  // Measured raw ADC delta (ADC counts minus tare offset)
  bool   calibrated;  // True if measured by user; False if baseline estimate
};

#define NUM_CAL_POINTS 11

CalPoint calTable[NUM_CAL_POINTS] = {
  {    0.0f,       0.0, true  },  // Point 0: Empty Trough (0g)
  {  500.0f,  113000.0, true  },  // Point 1: 500g   (~226.0 counts/g, calibrated for low range: e.g. 225g can, 396g battery)
  { 1000.0f,  230000.0, false },  // Point 2: 1000g  (~230.0 counts/g)
  { 1500.0f,  352560.0, true  },  // Point 3: 1500g  (~235.0 counts/g, calibrated reference item)
  { 2000.0f,  475000.0, false },  // Point 4: 2000g  (~237.5 counts/g)
  { 2500.0f,  600000.0, false },  // Point 5: 2500g  (~240.0 counts/g)
  { 3000.0f,  724000.0, false },  // Point 6: 3000g  (~241.3 counts/g)
  { 3500.0f,  848000.0, false },  // Point 7: 3500g  (~242.3 counts/g)
  { 4000.0f,  972000.0, false },  // Point 8: 4000g  (~243.0 counts/g)
  { 4500.0f, 1096000.0, false },  // Point 9: 4500g  (~243.5 counts/g)
  { 5000.0f, 1220000.0, false }   // Point 10: 5000g (~244.0 counts/g)
};

void saveCalibrationToNVS() {
  Preferences prefs;
  if (prefs.begin("feeder_cal", false)) {
    prefs.putBytes("calTable", calTable, sizeof(calTable));
    prefs.putFloat("deadband", weightDeadbandG);
    prefs.end();
    Serial.println(F("[NVS] Calibration table saved to persistent flash memory."));
  } else {
    Serial.println(F("[ERROR] Failed to open NVS storage for writing!"));
  }
}

void loadCalibrationFromNVS() {
  Preferences prefs;
  if (prefs.begin("feeder_cal", true)) {
    if (prefs.isKey("calTable")) {
      prefs.getBytes("calTable", calTable, sizeof(calTable));
      Serial.println(F("[NVS] Multi-point calibration profile loaded from flash."));
    }
    if (prefs.isKey("deadband")) {
      weightDeadbandG = prefs.getFloat("deadband", DEFAULT_WEIGHT_DEADBAND_G);
    }
    prefs.end();
  }
}

void resetCalibrationDefaults() {
  calTable[0]  = {    0.0f,       0.0, true  };
  calTable[1]  = {  500.0f,  113000.0, true  };
  calTable[2]  = { 1000.0f,  230000.0, false };
  calTable[3]  = { 1500.0f,  352560.0, true  };
  calTable[4]  = { 2000.0f,  475000.0, false };
  calTable[5]  = { 2500.0f,  600000.0, false };
  calTable[6]  = { 3000.0f,  724000.0, false };
  calTable[7]  = { 3500.0f,  848000.0, false };
  calTable[8]  = { 4000.0f,  972000.0, false };
  calTable[9]  = { 4500.0f, 1096000.0, false };
  calTable[10] = { 5000.0f, 1220000.0, false };
  weightDeadbandG = DEFAULT_WEIGHT_DEADBAND_G;
  saveCalibrationToNVS();
  Serial.println(F("[CONFIG] Calibration table reset to factory baseline defaults."));
}

float interpolateWeight(double rawDelta) {
  if (rawDelta <= 0.0) return 0.0f;

  // Segment 0 to 500g: use Point 1 slope
  if (rawDelta <= calTable[1].raw_counts) {
    if (calTable[1].raw_counts <= 0.0) return 0.0f;
    return (float)(rawDelta * (calTable[1].weight_g / calTable[1].raw_counts));
  }

  // Linear interpolation within matching 500g interval
  for (int i = 1; i < NUM_CAL_POINTS - 1; i++) {
    if (rawDelta <= calTable[i + 1].raw_counts) {
      double dRaw = calTable[i + 1].raw_counts - calTable[i].raw_counts;
      if (dRaw <= 0.0) break;
      double dW   = calTable[i + 1].weight_g - calTable[i].weight_g;
      double frac = (rawDelta - calTable[i].raw_counts) / dRaw;
      return (float)(calTable[i].weight_g + frac * dW);
    }
  }

  // Segment 10 (above 5000g): extrapolate linearly using the final segment slope
  int last = NUM_CAL_POINTS - 1;
  double lastDRaw = calTable[last].raw_counts - calTable[last - 1].raw_counts;
  double lastDW   = calTable[last].weight_g - calTable[last - 1].weight_g;
  if (lastDRaw > 0.0) {
    double slope = lastDRaw / lastDW;
    return (float)(calTable[last].weight_g + (rawDelta - calTable[last].raw_counts) / slope);
  }

  return (float)(rawDelta / hx711CalFactor);
}

// ===================================================================================
// FREERTOS SYNCHRONIZATION (Dual-Core)
// telemetryMutex : guards the shared MODBUS telemetry registers (Core 0 writes, Core 1 reads)
// sensorMutex    : RECURSIVE mutex granting exclusive ownership of the HX711 and ultrasonic
//                  hardware. The Core 0 sensor task holds it for each acquisition cycle; Core 1
//                  holds it for the whole of a closed-loop dispense/refill or a USB diagnostic
//                  command, so the two cores never bit-bang the same sensor at the same time.
// ===================================================================================
SemaphoreHandle_t telemetryMutex   = NULL;
SemaphoreHandle_t sensorMutex      = NULL;
TaskHandle_t      sensorTaskHandle = NULL;

struct SensorLock {
  SensorLock()  { xSemaphoreTakeRecursive(sensorMutex, portMAX_DELAY); }
  ~SensorLock() { xSemaphoreGiveRecursive(sensorMutex); }
};

float getCalibratedWeightGrams(byte samples = 1, unsigned long timeoutMs = 150) {
  SensorLock lock;
  if (!scaleInitialized) {
    scale.begin(HX711_DT_PIN, HX711_SCK_PIN, true, false);
    scaleInitialized = true;
    scale.set_scale(hx711CalFactor);
  }

  bool ready = false;
  if (timeoutMs == 0) {
    ready = scale.is_ready();
  } else {
    ready = scale.wait_ready_timeout(timeoutMs);
  }

  if (!ready) {
    return -1.0f; // Sensor not ready or busy converting
  }

  double rawDelta = scale.get_value(samples);

  // Handle accidental inverted load cell mounting / polarity (compression vs tension)
  if (rawDelta < -500.0 && calTable[1].raw_counts > 0.0) {
    rawDelta = -rawDelta;
  }

  // Multi-point continuous piecewise linear interpolation
  float grams = interpolateWeight(rawDelta);

  // Symmetric deadband: Baseline noise within ±weightDeadbandG is locked to 0.0g
  if (abs(grams) < weightDeadbandG) {
    grams = 0.0f;
  } else if (grams < 0.0f) {
    grams = 0.0f;
  }

  return grams;
}

// Stepper Configuration
uint8_t  stepperMicrostep          = DEFAULT_MICROSTEP;
long     stepperCruiseRpm          = DEFAULT_CRUISE_RPM;
long     stepperStartRpm           = DEFAULT_START_RPM;

// Volatile Shared Telemetry (Protected by FreeRTOS Mutex)
volatile uint16_t shared_weight_g   = 0;
volatile uint16_t shared_nh3_x10    = 0;
volatile uint16_t shared_water_x10  = 0;

// Dynamic Water Level Calibration Variables
float emptyDistanceCm = EMPTY_DISTANCE_CM; // Distance to bottom of empty trough (0%)
float fullDistanceCm  = FULL_DISTANCE_CM;  // Distance to full water level (100%)

// Cached Sensor Telemetry (Accessible across sensors, actuators & refill routines)
float cachedDistCm   = -1.0f;
float cachedWaterPct = 0.0f;
float cachedNh3Ppm   = 0.0f;

// Auto Water Refill State & Configuration
bool     autoRefillEnabled          = true;
uint8_t  autoRefillThresholdPct     = 40;    // Trigger refill when water level < 40% (Section VII default)
uint32_t lastAutoRefillFinishedAt   = 0;
const uint32_t AUTO_REFILL_COOLDOWN_MS = 60000; // 60s normal settling cooldown after successful refill
int      consecutiveLowWaterCount   = 0;     // Debounce filter for low water trigger
int      consecutiveWaterRecoverCnt = 0;     // Hysteresis counter to auto-clear water fault on recovery

// Actuator Hardware State Variables
bool feedGateState             = false;
bool waterValveState            = false;
bool stepperActive              = false;
bool thermalTimeoutTriggered    = false;
bool estopActive                = false;
bool waterTimeoutLatched        = false;     // Latched on WATER_TIMEOUT -> pauses auto-refill until restored
bool feedTimeoutLatched         = false;     // Latched on FEED_TIMEOUT -> pauses scheduled feeding until restored

uint32_t feedGateTurnedOnAt     = 0;
uint32_t waterPulseEndsAt       = 0;
bool     waterPulseActive       = false;

// Actuation Ownership & Deferred MODBUS Commands
// Long-running actions (closed-loop dispense / refill) are never executed inside the MODBUS
// handler. The handler validates the request, queues it and replies immediately; the Core 1
// main loop then runs it. This keeps the master from timing out and retrying, and a retry that
// does arrive while an action is running is rejected as BUSY instead of starting a second one.
volatile bool     actuationInProgress  = false;
volatile uint16_t pendingDispenseGrams = 0;
volatile uint8_t  pendingRefillPct     = 0;

struct ActuationGuard {
  ActuationGuard()  { actuationInProgress = true; }
  ~ActuationGuard() { actuationInProgress = false; }
};

bool actuationBusy() {
  return actuationInProgress || pendingDispenseGrams > 0 || pendingRefillPct > 0;
}

// Forward Function Declarations (Required for strict C++ compilation in PlatformIO / main.cpp)
void     emitTelemetryJson(float weightG, float waterPct, float distCm, float nh3Ppm,
                           bool isRefilling = false, bool isDispensing = false,
                           float dispensedG = 0.0f, uint16_t targetG = 0);
float    readUltrasonicDistanceCm();
void     setFeedGate(bool open);
void     setWaterValve(bool open);
bool     refillWaterTrough(uint8_t targetPct = 100, bool isAuto = false);
void     checkAutoRefill();
void     triggerWaterPulse(uint32_t durationMs);
uint32_t calculateStepDelayUs(long rpm);
void     stepPulse(uint32_t halfPeriodUs);
void     stepMotor(long totalSteps, bool clockwise = true);
bool     dispenseFeedGrams(uint16_t targetGrams, bool isScheduled = false);
void     emergencyStop();
void     resetSafetyFlags();
void     restoreWaterFault();
void     restoreFeedFault();
uint16_t getActuatorStatusFlags();
void     updateActuatorTimers();
void     updateSensors();
void     updateGasSensor();
void     sensorTask(void *pvParameters);
uint16_t calculateCRC(const uint8_t *buffer, uint16_t length);
void     processModbusRTU();
void     printHelpMenu();
void     printStatus();
void     processSerialCommand(String cmd);

// ===================================================================================
// UNIFIED REAL-TIME JSON TELEMETRY EMITTER
// Keeps the Kiosk Dashboard & Raspberry Pi live during both idle and active actuation
// ===================================================================================

void emitTelemetryJson(float weightG, float waterPct, float distCm, float nh3Ppm,
                       bool isRefilling, bool isDispensing,
                       float dispensedG, uint16_t targetG) {
  // Built in one buffer and sent with a single write: both cores emit telemetry, and a
  // single UART write cannot be interleaved mid-line by the other core.
  char buf[256];
  int n = snprintf(buf, sizeof(buf),
    "{\"telemetry\":{\"weight_g\":%.1f,\"water_pct\":%.1f,\"dist_cm\":%.1f,\"nh3_ppm\":%.1f,"
    "\"refilling\":%s,\"dispensing\":%s,\"dispensed_g\":%.1f,\"target_g\":%u,"
    "\"water_fault\":%s,\"feed_fault\":%s}}\r\n",
    weightG, waterPct, distCm, nh3Ppm,
    isRefilling ? "true" : "false",
    isDispensing ? "true" : "false",
    dispensedG, (unsigned)targetG,
    waterTimeoutLatched ? "true" : "false",
    (feedTimeoutLatched || thermalTimeoutTriggered) ? "true" : "false");
  if (n > 0) {
    if (n >= (int)sizeof(buf)) n = sizeof(buf) - 1;
    Serial.write((const uint8_t *)buf, n);
  }
}

// ===================================================================================
// ACTUATOR DRIVER FUNCTIONS
// ===================================================================================

void setFeedGate(bool open) {
  if (estopActive && open) {
    Serial.println(F("[ERROR] Cannot open Feed Gate: E-Stop is ACTIVE!"));
    return;
  }

  if (open) {
    digitalWrite(RELAY_FEED_PIN, RELAY_VALVE_OPEN);
    if (!feedGateState) {
      feedGateTurnedOnAt = millis();
    }
    feedGateState = true;
    Serial.println(F("[ACTUATOR] Feed Gate Solenoid -> OPEN"));
  } else {
    digitalWrite(RELAY_FEED_PIN, RELAY_VALVE_CLOSED);
    feedGateState = false;
    Serial.println(F("[ACTUATOR] Feed Gate Solenoid -> CLOSED"));
  }
}

void setWaterValve(bool open) {
  if (estopActive && open) {
    Serial.println(F("[ERROR] Cannot open Water Valve: E-Stop is ACTIVE!"));
    return;
  }

  if (open) {
    digitalWrite(RELAY_WATER_PIN, RELAY_VALVE_OPEN);
    waterValveState = true;
    Serial.println(F("[ACTUATOR] Water Solenoid Valve -> OPEN"));
  } else {
    digitalWrite(RELAY_WATER_PIN, RELAY_VALVE_CLOSED);
    waterValveState = false;
    waterPulseActive = false;
    Serial.println(F("[ACTUATOR] Water Solenoid Valve -> CLOSED"));
  }
}

// Core 1 wait that keeps answering RS-485 MODBUS polls (the master gives up after ~350 ms),
// used instead of long blocking delay() calls inside the refill loop.
void delayWithModbus(uint32_t ms) {
  uint32_t t0 = millis();
  while (millis() - t0 < ms) {
    processModbusRTU();
    delay(5);
  }
}

bool refillWaterTrough(uint8_t targetPct, bool isAuto) {
  if (actuationInProgress) {
    Serial.println(F("[BUSY] Water refill rejected: another closed-loop action is running."));
    return false;
  }
  if (estopActive) {
    Serial.println(F("[ERROR] Water refill blocked: E-Stop is ACTIVE!"));
    return false;
  }

  if (isAuto && waterTimeoutLatched) {
    return false; // Auto-refill is paused until water source is restored
  }

  if (!isAuto && waterTimeoutLatched) {
    waterTimeoutLatched = false;
    Serial.println(F("[WATER REFILL] Manual refill initiated -> water fault latch cleared."));
  }

  ActuationGuard busy;   // Marks the node BUSY for MODBUS until this function returns
  SensorLock     lock;   // Core 1 owns the ultrasonic sensor for the whole refill

  // 1. Measure Initial Water Level
  float distCm = readUltrasonicDistanceCm();
  float span = emptyDistanceCm - fullDistanceCm;
  if (distCm <= 0.0f || span <= 0.0f) {
    cachedDistCm = -1.0f;
    waterTimeoutLatched = true;
    Serial.println(F("\n[ERROR] Water refill aborted: invalid initial ultrasonic reading (sensor timeout, disconnected, or blind zone)."));
    Serial.println(F("        Valve kept CLOSED & AUTO-REFILL PAUSED."));
    emitTelemetryJson((float)shared_weight_g, cachedWaterPct, cachedDistCm, cachedNh3Ppm, false, false);
    lastAutoRefillFinishedAt = millis();
    return false;
  }

  float currentPct = ((emptyDistanceCm - distCm) / span) * 100.0f;
  if (currentPct < 0.0f) currentPct = 0.0f;
  if (currentPct > 100.0f) currentPct = 100.0f;
  cachedDistCm   = distCm;
  cachedWaterPct = currentPct;
  if (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(10)) == pdTRUE) {
    shared_water_x10 = (uint16_t)(currentPct * 10.0f);
    xSemaphoreGive(telemetryMutex);
  }

  Serial.println(F("\n======================================================="));
  Serial.print(F("[CLOSED-LOOP WATER REFILL] Initial Water Level : "));
  Serial.print(currentPct, 1); Serial.println(F(" %"));
  Serial.print(F("                           Target Stop Level   : "));
  Serial.print(targetPct); Serial.println(F(" % (100% Full)"));
  Serial.println(F("======================================================="));

  if (currentPct >= (float)targetPct) {
    Serial.println(F("[WATER REFILL] Trough is ALREADY FULL. No refill needed.\n"));
    waterTimeoutLatched = false;
    return true;
  }

  // 2. Open Water Refill Solenoid Valve (Relay LOW)
  setWaterValve(true);

  uint32_t startTime = millis();
  uint32_t lastProgressTime = millis();
  uint32_t waterStallTimeoutMs = 30000; // 30s stall timeout: only trips if no water level rise occurs for 30s
  uint32_t maxAbsoluteRunMs    = 300000; // 5 min absolute safety cutoff against continuous overflow
  const float SIGNIFICANT_WATER_DELTA_PCT = 1.5f; // Significant water level rise threshold (%)
  float lastProgressPct = currentPct;
  uint32_t lastCheckTime = millis();
  int consecutiveFullCount = 0; // Debounce filter against water splash waves
  int consecutiveInvalidReads = 0; // Sensor lost / water in the 25 cm blind zone while the valve is open
  bool timedOut = false;

  // Immediately notify dashboard that refilling has begun
  emitTelemetryJson((float)shared_weight_g, currentPct, distCm, cachedNh3Ppm, true, false);

  // 3. Closed-Loop Water Level Monitoring Loop
  while (!estopActive) {
    delay(30); // Keep system responsive

    if (millis() - lastCheckTime >= 150) {
      float d = readUltrasonicDistanceCm();
      lastCheckTime = millis();  // stamp AFTER the (~130-260 ms) read so MODBUS gets serviced between reads

      // Close the valve promptly if the level can no longer be measured (sensor unplugged, or water
      // risen into the blind zone): 5 invalid reads in a row (~1-1.5 s) instead of the 30 s stall timeout.
      if (d <= 0.0f) {
        if (++consecutiveInvalidReads >= 5) {
          timedOut = true;
          waterTimeoutLatched = true;
          Serial.println(F("\n[WATER_FAULT] Ultrasonic level lost during refill (timeout / blind zone). Valve closed & AUTO-REFILL PAUSED."));
          break;
        }
      } else {
        consecutiveInvalidReads = 0;
      }

      if (d > 0.0f && span > 0.0f) {
        currentPct = ((emptyDistanceCm - d) / span) * 100.0f;
        if (currentPct < 0.0f) currentPct = 0.0f;
        if (currentPct > 100.0f) currentPct = 100.0f;
      }

      cachedWaterPct = currentPct;
      cachedDistCm   = d;

      // Update thread-safe telemetry for MODBUS RTU reads
      if (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(5)) == pdTRUE) {
        shared_water_x10 = (uint16_t)(currentPct * 10.0f);
        xSemaphoreGive(telemetryMutex);
      }

      // Stream Real-Time JSON Telemetry so Dashboard & Kiosk Bridge update live
      emitTelemetryJson((float)shared_weight_g, currentPct, d, cachedNh3Ppm, true, false);

      // DYNAMIC TIMEOUT RESTART:
      // When significant water level rise occurs, restart the timeout timer!
      if ((currentPct - lastProgressPct) >= SIGNIFICANT_WATER_DELTA_PCT) {
        float gain = currentPct - lastProgressPct;
        lastProgressPct = currentPct;
        lastProgressTime = millis(); // RESTART TIMEOUT TIMER!
        Serial.print(F("[REFILL PROGRESS] Water level rose +"));
        Serial.print(gain, 1);
        Serial.println(F("% -> Timeout timer restarted."));
      }

      Serial.print(F("[REFILLING] Current Level: "));
      Serial.print(currentPct, 1);
      Serial.print(F(" % (Dist: "));
      Serial.print(d, 1);
      Serial.println(F(" cm)"));

      // STOP CONDITION: Water level reaches target (or d <= fullDistanceCm)
      if (d > 0.0f && (currentPct >= (float)targetPct || d <= fullDistanceCm)) {
        consecutiveFullCount++;
        if (consecutiveFullCount >= 3) {
          Serial.println(F("\n[REFILL] Potential 100% full detected. Pausing valve for 700ms to let surface ripples settle..."));
          setWaterValve(false); // Temporarily shut valve to kill splashes & surface waves
          delayWithModbus(700); // Allow surface ripples to dissipate (still answering MODBUS polls)

          float calmDist = readUltrasonicDistanceCm();
          float calmPct = -1.0f;
          if (calmDist > 0.0f && span > 0.0f) {
            calmPct = ((emptyDistanceCm - calmDist) / span) * 100.0f;
            if (calmPct < 0.0f) calmPct = 0.0f;
            if (calmPct > 100.0f) calmPct = 100.0f;
          }

          Serial.print(F("[REFILL VERIFICATION] Calm Surface Level: "));
          if (calmDist > 0.0f) {
            Serial.print(calmPct, 1);
            Serial.print(F(" % (Dist: "));
            Serial.print(calmDist, 1);
            Serial.println(F(" cm)"));
          } else {
            Serial.println(F("INVALID (sensor timeout / blind zone)"));
          }

          if (calmDist > 0.0f && (calmPct >= (float)targetPct || calmDist <= fullDistanceCm)) {
            Serial.println(F("[SUCCESS] Confirmed 100% FULL on calm water surface! Refill completed."));
            currentPct = calmPct;
            break;
          } else if (calmDist <= 0.0f) {
            Serial.println(F("[ERROR] Calm-surface verification failed: invalid ultrasonic reading. Valve kept CLOSED & AUTO-REFILL PAUSED."));
            timedOut = true;
            waterTimeoutLatched = true;
            break;
          } else {
            Serial.println(F("[REFILL] False splash / ripple detected! Resuming water refill..."));
            consecutiveFullCount = 0;
            setWaterValve(true); // Re-open valve and continue refilling
          }
        }
      } else {
        consecutiveFullCount = 0;
      }
    }

    // Process RS-485 MODBUS RTU requests so bus polling remains responsive while refilling
    processModbusRTU();
    yield();

    // Safety Timeout Checks:
    // 1. Inactivity / Stall Timeout: Only triggers if NO significant water level rise occurs for 30s
    if (millis() - lastProgressTime >= waterStallTimeoutMs) {
      timedOut = true;
      waterTimeoutLatched = true;
      Serial.println(F("\n[WATER_TIMEOUT] No significant water level rise detected for >30s!"));
      Serial.println(F("                Water supply dry, line shut, or pipe disconnected. Valve closed & AUTO-REFILL PAUSED."));
      break;
    }

    // 2. Absolute Hardware Fail-Safe (5 minutes)
    if (millis() - startTime >= maxAbsoluteRunMs) {
      timedOut = true;
      waterTimeoutLatched = true;
      Serial.println(F("\n[WATER_TIMEOUT] Max absolute refill duration reached (300s). Valve closed & AUTO-REFILL PAUSED."));
      break;
    }
  }

  // 4. Close Water Valve
  setWaterValve(false);

  // 5. Final Confirmation Reading
  delayWithModbus(300);
  float finalDist = readUltrasonicDistanceCm();
  float finalPct = currentPct;
  if (finalDist > 0.0f && span > 0.0f) {
    finalPct = ((emptyDistanceCm - finalDist) / span) * 100.0f;
    if (finalPct < 0.0f) finalPct = 0.0f;
    if (finalPct > 100.0f) finalPct = 100.0f;
  }

  cachedWaterPct = finalPct;
  cachedDistCm   = finalDist;

  // Update thread-safe shared telemetry so MODBUS RTU reads confirmed final level
  if (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(10)) == pdTRUE) {
    shared_water_x10 = (uint16_t)(finalPct * 10.0f);
    xSemaphoreGive(telemetryMutex);
  }

  if (!timedOut && !estopActive) {
    waterTimeoutLatched = false;
  }

  // Stream Final JSON Telemetry with refilling: false and current fault status
  emitTelemetryJson((float)shared_weight_g, finalPct, finalDist, cachedNh3Ppm, false, false);

  Serial.println(F("======================================================="));
  Serial.print(F("[REFILL SUMMARY] Final Water Level : ")); Serial.print(finalPct, 1); Serial.println(F(" %"));
  Serial.println(timedOut ? F("                 Status            : Solenoid CLOSED (FAULT PAUSED)") : F("                 Status            : Solenoid CLOSED (Full)"));
  Serial.println(F("=======================================================\n"));

  lastAutoRefillFinishedAt = millis();
  return !timedOut;
}

void checkAutoRefill() {
  if (!autoRefillEnabled || estopActive || actuationBusy() || stepperActive || feedGateState || waterValveState) {
    consecutiveLowWaterCount = 0;
    return;
  }

  // Check every 500ms
  static uint32_t lastThreshCheck = 0;
  if (millis() - lastThreshCheck < 500) return;
  lastThreshCheck = millis();

  float currentWaterPct = 0.0f;
  float currentDistCm = -1.0f;
  if (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(20)) == pdTRUE) {
    currentWaterPct = shared_water_x10 / 10.0f;
    currentDistCm   = cachedDistCm;
    xSemaphoreGive(telemetryMutex);
  } else {
    return;
  }

  // If water timeout fault is latched, block automatic valve cycling!
  // Only auto-recover if the caretaker manually refilled the trough/tank above threshold + 3% hysteresis.
  if (waterTimeoutLatched) {
    consecutiveLowWaterCount = 0;
    if (currentDistCm > 0.0f && currentWaterPct >= (float)autoRefillThresholdPct + 3.0f) {
      consecutiveWaterRecoverCnt++;
      if (consecutiveWaterRecoverCnt >= 3) {
        waterTimeoutLatched = false;
        consecutiveWaterRecoverCnt = 0;
        Serial.println(F("[FAULT_RESTORED] WATER - Water level recovered above threshold. Auto-refill resumed."));
        emitTelemetryJson((float)shared_weight_g, currentWaterPct, currentDistCm, cachedNh3Ppm, false, false);
      }
    } else {
      consecutiveWaterRecoverCnt = 0;
    }
    return;
  }

  // Cooldown check (minimum 60s after last successful refill completed)
  if (lastAutoRefillFinishedAt > 0 && (millis() - lastAutoRefillFinishedAt < AUTO_REFILL_COOLDOWN_MS)) {
    consecutiveLowWaterCount = 0;
    return;
  }

  // Check if water level is below threshold (require valid cached distance > 0 so a genuinely
  // empty 0.0% trough triggers auto-refill while a dead/disconnected sensor does not)
  if (currentDistCm > 0.0f && currentWaterPct < (float)autoRefillThresholdPct) {
    consecutiveLowWaterCount++;
    // Require 3 consecutive low readings (~1.5s) to filter out surface sloshing / momentary dips
    if (consecutiveLowWaterCount >= 3) {
      Serial.println(F("\n======================================================="));
      Serial.print(F("[AUTO-REFILL TRIGGER] Water level ("));
      Serial.print(currentWaterPct, 1);
      Serial.print(F("%) fell below threshold ("));
      Serial.print(autoRefillThresholdPct);
      Serial.println(F("%)."));
      Serial.println(F("[AUTO-REFILL TRIGGER] Opening water valve to refill trough to 100%..."));
      Serial.println(F("======================================================="));

      consecutiveLowWaterCount = 0;
      refillWaterTrough(100, true);
      lastAutoRefillFinishedAt = millis();
    }
  } else {
    consecutiveLowWaterCount = 0;
  }
}

void triggerWaterPulse(uint32_t durationMs) {
  if (estopActive) {
    Serial.println(F("[ERROR] Cannot pulse water: E-Stop is ACTIVE!"));
    return;
  }

  Serial.print(F("[ACTUATOR] Pulsing water valve for "));
  Serial.print(durationMs);
  Serial.println(F(" ms..."));

  setWaterValve(true);
  waterPulseActive = true;
  waterPulseEndsAt = millis() + durationMs;
}

uint32_t calculateStepDelayUs(long rpm) {
  if (rpm < 1) rpm = 1;
  long stepsPerRev = 200L * (long)stepperMicrostep;
  return (uint32_t)(60000000L / (rpm * stepsPerRev * 2));
}

void stepPulse(uint32_t halfPeriodUs) {
  digitalWrite(STEP_PIN, HIGH);
  delayMicroseconds(halfPeriodUs);
  digitalWrite(STEP_PIN, LOW);
  delayMicroseconds(halfPeriodUs);
}

void stepMotor(long totalSteps, bool clockwise) {
  if (estopActive) {
    Serial.println(F("[ERROR] Motor step blocked: E-Stop is ACTIVE!"));
    return;
  }
  if (totalSteps <= 0) return;

  Serial.print(F("[STEPPER] Stepping: "));
  Serial.print(totalSteps);
  Serial.print(F(" steps | Dir: "));
  Serial.print(clockwise ? F("CW") : F("CCW"));
  Serial.print(F(" | Microstep: 1/"));
  Serial.print(stepperMicrostep);
  Serial.print(F(" | Cruise: "));
  Serial.print(stepperCruiseRpm);
  Serial.println(F(" RPM"));

  stepperActive = true;

  // Enable DRV8825 Driver (Active LOW)
  digitalWrite(ENABLE_PIN, LOW);
  digitalWrite(DIR_PIN, clockwise ? HIGH : LOW);
  delay(5); // 5ms wake-up time for DRV8825 internal charge pump

  long accelSteps = 200L * (long)stepperMicrostep; // Ramp over 1 revolution
  if (accelSteps > totalSteps / 2) {
    accelSteps = totalSteps / 2;
  }

  uint32_t lastKeepAliveMs = millis();

  for (long i = 0; i < totalSteps; i++) {
    if (estopActive) break;

    long currentRpm;
    if (accelSteps > 0 && i < accelSteps) {
      // Ease-in speed ramp
      currentRpm = stepperStartRpm + (stepperCruiseRpm - stepperStartRpm) * i / accelSteps;
    } else if (accelSteps > 0 && i >= totalSteps - accelSteps) {
      // Ease-out speed ramp
      long remaining = totalSteps - 1 - i;
      currentRpm = stepperStartRpm + (stepperCruiseRpm - stepperStartRpm) * remaining / accelSteps;
    } else {
      currentRpm = stepperCruiseRpm;
    }

    uint32_t halfPeriodUs = calculateStepDelayUs(currentRpm);
    stepPulse(halfPeriodUs);

    // Keep MODBUS RTU and Dashboard telemetry alive during long manual stepping
    if ((i & 0x3F) == 0 && (millis() - lastKeepAliveMs >= 250)) {
      lastKeepAliveMs = millis();
      emitTelemetryJson((float)shared_weight_g, cachedWaterPct, cachedDistCm, cachedNh3Ppm, false, true);
      processModbusRTU();
      yield();
    }
  }

  stepperActive = false;
  digitalWrite(ENABLE_PIN, HIGH); // Put DRV8825 to sleep (cuts 30-50kHz chopper PWM noise & eliminates coil heating)
  emitTelemetryJson((float)shared_weight_g, cachedWaterPct, cachedDistCm, cachedNh3Ppm, false, false);
  Serial.println(F("[STEPPER] Motion completed."));
}

bool dispenseFeedGrams(uint16_t targetGrams, bool isScheduled) {
  if (targetGrams == 0) return false;
  if (actuationInProgress) {
    Serial.println(F("[BUSY] Feed dispense rejected: another closed-loop action is running."));
    return false;
  }
  if (estopActive) {
    Serial.println(F("[ERROR] Feed dispensing blocked: E-Stop is ACTIVE!"));
    return false;
  }

  if (isScheduled && (feedTimeoutLatched || thermalTimeoutTriggered)) {
    Serial.println(F("[FEED_LOCKED] Scheduled feeding paused due to active feed fault. Clear hopper and restore on dashboard."));
    return false;
  }

  // Manual dispense clears previous feed stall latch
  if (!isScheduled && (feedTimeoutLatched || thermalTimeoutTriggered)) {
    feedTimeoutLatched = false;
    thermalTimeoutTriggered = false;
    Serial.println(F("[FEED DISPENSE] Manual dispense initiated -> feed fault latch cleared."));
  }

  ActuationGuard busy;   // Marks the node BUSY for MODBUS until this function returns
  SensorLock     lock;   // Core 1 owns the load cell for the whole closed-loop dispense

  // 1. Measure Initial Baseline Weight in the Trough
  float startWeight = 0.0f;
  float initialW = getCalibratedWeightGrams(3, 400);
  if (initialW >= 0.0f) {
    startWeight = initialW;
  } else {
    if (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
      startWeight = (float)shared_weight_g;
      xSemaphoreGive(telemetryMutex);
    }
  }

  float targetTotalWeight = startWeight + (float)targetGrams;

  Serial.println(F("\n======================================================="));
  Serial.print(F("[CLOSED-LOOP DISPENSE] Target Feed to Dispense : "));
  Serial.print(targetGrams); Serial.println(F(" g"));
  Serial.print(F("                       Initial Trough Weight    : "));
  Serial.print(startWeight, 1); Serial.println(F(" g"));
  Serial.print(F("                       Stop Threshold Target    : "));
  Serial.print(targetTotalWeight, 1); Serial.println(F(" g"));
  Serial.println(F("======================================================="));

  // 2. Open Feed Gate Cutoff Solenoid (Relay LOW)
  setFeedGate(true);
  delay(300); // Allow physical plunger to reach full open stroke

  // 3. Start Rotating Auger Stepper Motor
  stepperActive = true;
  digitalWrite(ENABLE_PIN, LOW); // Enable DRV8825 (Active LOW)
  digitalWrite(DIR_PIN, HIGH);   // Clockwise auger feed rotation
  delay(5); // 5ms wake-up time for DRV8825 internal charge pump

  uint32_t startTime = millis();
  uint32_t lastProgressTime = millis();
  uint32_t lastTelemetryEmitMs = millis();
  uint32_t feedStallTimeoutMs = 15000; // 15s stall timeout: only trips if no feed weight increase occurs for 15s
  uint32_t maxAbsoluteRunMs   = 180000; // 3 min absolute hardware fail-safe limit
  const float SIGNIFICANT_FEED_DELTA_G = 2.0f; // Significant weight increase threshold (grams)
  float lastProgressDispensed = 0.0f;
  uint32_t lastWeightCheckTime = millis();
  float currentWeight = startWeight;
  float dispensedSoFar = 0.0f;
  float lastLoggedDispensed = -999.0f;
  long totalStepsRun = 0;
  long rampSteps = 200L * (long)stepperMicrostep; // 1 full revolution ease-in
  bool timedOut = false;

  // Immediately stream JSON telemetry so Dashboard & RPi show live dispensing state
  emitTelemetryJson(currentWeight, cachedWaterPct, cachedDistCm, cachedNh3Ppm, false, true, 0.0f, targetGrams);

  // Closed-loop step loop: steps smoothly, actively samples load cell, and keeps UI/MODBUS live
  while (!estopActive) {
    // Step in small batches (16 steps = ~3ms at 50 RPM)
    int batchSteps = 16;

    for (int s = 0; s < batchSteps; s++) {
      totalStepsRun++;
      long currentRpm = stepperCruiseRpm;
      if (rampSteps > 0 && totalStepsRun < rampSteps) {
        currentRpm = stepperStartRpm + (stepperCruiseRpm - stepperStartRpm) * totalStepsRun / rampSteps;
      }
      uint32_t halfPeriodUs = calculateStepDelayUs(currentRpm);
      stepPulse(halfPeriodUs);
    }

    // Check if HX711 has new conversion data ready (non-blocking: digitalRead(DT) == LOW in <0.2us)
    if (scale.is_ready()) {
      float rawW = getCalibratedWeightGrams(1, 0);
      if (rawW >= 0.0f) {
        currentWeight = rawW;
        smoothedWeightGrams = rawW; // Keep sensor telemetry synchronized
        if (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(2)) == pdTRUE) {
          shared_weight_g = (uint16_t)currentWeight;
          xSemaphoreGive(telemetryMutex);
        }

        dispensedSoFar = currentWeight - startWeight;
        if (dispensedSoFar < 0.0f) dispensedSoFar = 0.0f;

        // DYNAMIC TIMEOUT RESTART:
        // When significant feed weight increase occurs, restart the timeout timer!
        if ((dispensedSoFar - lastProgressDispensed) >= SIGNIFICANT_FEED_DELTA_G) {
          float gain = dispensedSoFar - lastProgressDispensed;
          lastProgressDispensed = dispensedSoFar;
          lastProgressTime = millis(); // RESTART TIMEOUT TIMER!
          feedGateTurnedOnAt = millis(); // Refresh thermal watchdog timer during active dispensing
          Serial.print(F("[FEED PROGRESS] Weight rose +"));
          Serial.print(gain, 1);
          Serial.println(F(" g -> Timeout timer restarted."));
        }

        // Print progress when weight changes or at least every 400ms
        if (abs(dispensedSoFar - lastLoggedDispensed) >= 0.5f || millis() - lastWeightCheckTime >= 400) {
          lastWeightCheckTime = millis();
          lastLoggedDispensed = dispensedSoFar;

          Serial.print(F("[DISPENSING] Delivered: "));
          Serial.print(dispensedSoFar, 1);
          Serial.print(F(" g / "));
          Serial.print(targetGrams);
          Serial.print(F(" g (Trough: "));
          Serial.print(currentWeight, 1);
          Serial.println(F(" g)"));
        }

        // CHECK STOP CONDITION: Target weight reached!
        if (dispensedSoFar >= (float)targetGrams) {
          Serial.println(F("\n[SUCCESS] Target weight reached! Stopping auger and closing gate."));
          break;
        }
      }
    } else {
      // Diagnostic heartbeat if no reading arrives for 2.0 seconds (e.g. sensor disconnected)
      if (millis() - lastWeightCheckTime >= 2000) {
        lastWeightCheckTime = millis();
        Serial.print(F("[DISPENSING] Delivered: "));
        Serial.print(dispensedSoFar, 1);
        Serial.print(F(" g / "));
        Serial.print(targetGrams);
        Serial.println(F(" g (Waiting for load cell conversion...)"));
      }
    }

    // Stream Real-Time JSON Telemetry every 200ms so Dashboard & RPi stay connected and update live!
    if (millis() - lastTelemetryEmitMs >= 200) {
      lastTelemetryEmitMs = millis();
      emitTelemetryJson(currentWeight, cachedWaterPct, cachedDistCm, cachedNh3Ppm, false, true, dispensedSoFar, targetGrams);
    }

    // Service RS-485 MODBUS RTU requests so master polling stays responsive while dispensing
    processModbusRTU();
    yield();

    // Safety Timeout Checks:
    // 1. Inactivity / Stall Timeout: Only triggers if NO significant feed weight increase occurs for 15s
    if (millis() - lastProgressTime >= feedStallTimeoutMs) {
      timedOut = true;
      thermalTimeoutTriggered = true;
      feedTimeoutLatched = true;
      Serial.println(F("\n[FEED_TIMEOUT] No significant feed weight increase detected for >15s!"));
      Serial.println(F("               Hopper empty, auger jam, or load cell stall. Stopping auger, closing gate & PAUSING AUTO-FEEDING."));
      break;
    }

    // 2. Absolute Hardware Fail-Safe (3 minutes)
    if (millis() - startTime >= maxAbsoluteRunMs) {
      timedOut = true;
      thermalTimeoutTriggered = true;
      feedTimeoutLatched = true;
      Serial.println(F("\n[FEED_TIMEOUT] Max absolute dispensing duration reached (180s)! Stopping auger, closing gate & PAUSING AUTO-FEEDING."));
      break;
    }
  }

  // 4. Immediately Stop Motor and Close Gate
  stepperActive = false;
  digitalWrite(ENABLE_PIN, HIGH); // Put DRV8825 to sleep (cuts chopper PWM noise & eliminates coil heating)

  delay(100);
  setFeedGate(false); // Close Feed Gate Cutoff Solenoid

  // 5. Final Weight Measurement & Accuracy Verification
  delay(400); // Allow scale to settle after feed drop
  float finalWeight = currentWeight;
  float settledW = getCalibratedWeightGrams(3, 400);
  if (settledW >= 0.0f) {
    finalWeight = settledW;
    smoothedWeightGrams = settledW;
    if (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(10)) == pdTRUE) {
      shared_weight_g = (uint16_t)finalWeight;
      xSemaphoreGive(telemetryMutex);
    }
  }
  float finalDelivered = finalWeight - startWeight;
  if (finalDelivered < 0) finalDelivered = 0.0f;

  float errorGrams = abs(finalDelivered - (float)targetGrams);
  float fdaPct = 100.0f;
  if (targetGrams > 0) {
    fdaPct = (1.0f - (errorGrams / (float)targetGrams)) * 100.0f;
    if (fdaPct < 0.0f) fdaPct = 0.0f;
  }

  if (!timedOut && !estopActive) {
    feedTimeoutLatched = false;
    thermalTimeoutTriggered = false;
  }

  // Stream Final JSON Telemetry with dispensing: false and confirmed settled weight
  emitTelemetryJson(finalWeight, cachedWaterPct, cachedDistCm, cachedNh3Ppm, false, false, finalDelivered, targetGrams);

  Serial.println(F("======================================================="));
  Serial.print(F("[DISPENSE SUMMARY] Target Requested   : ")); Serial.print(targetGrams); Serial.println(F(" g"));
  Serial.print(F("                   Actual Delivered   : ")); Serial.print(finalDelivered, 1); Serial.println(F(" g"));
  Serial.print(F("                   Feed Dispense Acc. : ")); Serial.print(fdaPct, 1); Serial.println(F(" %"));
  Serial.println(F("=======================================================\n"));

  return !timedOut;
}

void emergencyStop() {
  estopActive = true;

  // Instantly force all actuator pins to safe idle
  digitalWrite(RELAY_FEED_PIN, RELAY_VALVE_CLOSED);
  digitalWrite(RELAY_WATER_PIN, RELAY_VALVE_CLOSED);
  digitalWrite(STEP_PIN, LOW);
  digitalWrite(ENABLE_PIN, HIGH); // Driver sleep

  feedGateState = false;
  waterValveState = false;
  stepperActive = false;
  waterPulseActive = false;
  pendingDispenseGrams = 0;   // Drop any queued MODBUS actuation commands
  pendingRefillPct = 0;

  Serial.println(F("\n======================================================="));
  Serial.println(F("  !!! EMERGENCY STOP (E-STOP) ACTIVATED !!!             "));
  Serial.println(F("  All valves closed. Stepper motor disabled.           "));
  Serial.println(F("=======================================================\n"));
}

void resetSafetyFlags() {
  thermalTimeoutTriggered = false;
  estopActive = false;
  waterTimeoutLatched = false;
  feedTimeoutLatched = false;
  lastAutoRefillFinishedAt = 0;
  Serial.println(F("[SAFETY] All safety flags, E-Stop, and fault latches reset. Auto-features restored."));
  emitTelemetryJson((float)shared_weight_g, cachedWaterPct, cachedDistCm, cachedNh3Ppm, false, false);
}

void restoreWaterFault() {
  waterTimeoutLatched = false;
  consecutiveWaterRecoverCnt = 0;
  lastAutoRefillFinishedAt = 0; // Allow immediate auto-refill if trough is still below threshold
  Serial.println(F("[FAULT_RESTORED] WATER - Water source refilled confirmed. Auto-refilling restored."));
  emitTelemetryJson((float)shared_weight_g, cachedWaterPct, cachedDistCm, cachedNh3Ppm, false, false);
}

void restoreFeedFault() {
  feedTimeoutLatched = false;
  thermalTimeoutTriggered = false;
  Serial.println(F("[FAULT_RESTORED] FEED - Feed hopper refilled/cleared confirmed. Auto-feeding restored."));
  emitTelemetryJson((float)shared_weight_g, cachedWaterPct, cachedDistCm, cachedNh3Ppm, false, false);
}

uint16_t getActuatorStatusFlags() {
  uint16_t flags = 0;
  if (stepperActive)            flags |= ACTUATOR_FLAG_STEPPER_ACTIVE;
  if (feedGateState)            flags |= ACTUATOR_FLAG_FEED_GATE_ACTIVE;
  if (waterValveState)          flags |= ACTUATOR_FLAG_WATER_VALVE_ACTIVE;
  if (thermalTimeoutTriggered || feedTimeoutLatched) flags |= ACTUATOR_FLAG_THERMAL_TIMEOUT;
  if (estopActive)              flags |= ACTUATOR_FLAG_ESTOP_ACTIVE;
  if (waterTimeoutLatched)      flags |= ACTUATOR_FLAG_WATER_TIMEOUT;
  return flags;
}

void updateActuatorTimers() {
  uint32_t now = millis();

  // 1. Non-blocking thermal safety cutoff for push-pull solenoid
  if (feedGateState) {
    if (now - feedGateTurnedOnAt >= MAX_SOLENOID_ON_MS) {
      setFeedGate(false);
      thermalTimeoutTriggered = true;
      feedTimeoutLatched = true;
      Serial.println(F("[SAFETY TIMEOUT] Feed Gate Solenoid auto-closed (>20s thermal limit exceeded)."));
      emitTelemetryJson((float)shared_weight_g, cachedWaterPct, cachedDistCm, cachedNh3Ppm, false, false);
    }
  }

  // 2. Non-blocking water pulse timeout
  if (waterPulseActive && waterValveState) {
    if (now >= waterPulseEndsAt) {
      setWaterValve(false);
      waterPulseActive = false;
      Serial.println(F("[ACTUATOR] Water pulse complete. Solenoid closed."));
    }
  }
}

// ===================================================================================
// SENSOR ACQUISITION TASK (Runs on Core 0)
// ===================================================================================

float readUltrasonicDistanceCm() {
  SensorLock lock;
  static uint32_t lastTriggerMs = 0;
  static bool hasTriggered = false;
  float samples[3];
  int validCount = 0;

  for (int i = 0; i < 3; i++) {
    // Enforce >= 65 ms from one trigger to the next (JSN-SR04T requires >= 60 ms between triggers)
    if (hasTriggered) {
      uint32_t elapsed = millis() - lastTriggerMs;
      while (elapsed < 65) {
        delay(65 - elapsed);
        elapsed = millis() - lastTriggerMs;
      }
    }

    digitalWrite(TRIG_PIN, LOW);
    delayMicroseconds(2);
    lastTriggerMs = millis();
    hasTriggered = true;
    digitalWrite(TRIG_PIN, HIGH);
    delayMicroseconds(30);
    digitalWrite(TRIG_PIN, LOW);

    // 65,000 us timeout covers JSN-SR04T no-target Echo pulse (up to ~60 ms)
    long durationUs = pulseIn(ECHO_PIN, HIGH, 65000);
    if (durationUs > 0) {
      float d = (durationUs * SOUND_SPEED) / 2.0f;
      // Filter out-of-range sensor artifacts (JSN-SR04T blind zone is 25 cm)
      if (d >= 25.0f && d <= 450.0f) {
        samples[validCount++] = d;
      }
    }
  }

  if (validCount == 0) return -1.0f;
  if (validCount == 1) return samples[0];
  if (validCount == 2) return (samples[0] + samples[1]) / 2.0f;

  // 3-sample median sort
  if (samples[0] > samples[1]) { float t = samples[0]; samples[0] = samples[1]; samples[1] = t; }
  if (samples[1] > samples[2]) { float t = samples[1]; samples[1] = samples[2]; samples[2] = t; }
  if (samples[0] > samples[1]) { float t = samples[0]; samples[0] = samples[1]; samples[1] = t; }
  return samples[1];
}

void updateSensors() {
  static uint32_t lastWeightPoll       = 0;
  static uint32_t lastSlowSensorPoll   = 0;
  static uint32_t lastTelemetryStream  = 0;
  static float    lastValidWeightGrams = 0.0f;

  uint32_t now = millis();

  // 1. FAST SENSOR PATH: Read HX711 Load Cell every 100ms (HX711 native 10 SPS rate)
  if (now - lastWeightPoll >= 100) {
    lastWeightPoll = now;

    if (!scaleInitialized) {
      scale.begin(HX711_DT_PIN, HX711_SCK_PIN, true, false);
      scaleInitialized = true;
      scale.set_scale(hx711CalFactor);
    }

    if (scale.wait_ready_timeout(20)) {
      if (!hx711Tared) {
        scale.tare(5);
        hx711Tared = true;
        smoothedWeightGrams = 0.0f;
        weightRingBuf[0] = 0.0f;
        weightRingBuf[1] = 0.0f;
        weightRingBuf[2] = 0.0f;
        Serial.println(F("[HX711] Auto-tare complete. Tray zeroed at 0.0g."));
      }

      float rawW = getCalibratedWeightGrams(1, 10);
      if (rawW >= 0.0f) {
        float delta = abs(rawW - smoothedWeightGrams);

        if (delta >= 15.0f) {
          // STEP CHANGE DETECTED: Physical object placed or removed!
          // Instantly snap to the new weight (zero filter delay, ~100ms response)
          smoothedWeightGrams = rawW;
          weightRingBuf[0] = rawW;
          weightRingBuf[1] = rawW;
          weightRingBuf[2] = rawW;
        } else if (delta >= 5.0f) {
          // FAST TRANSITION: Rapidly approach target (75% new, 25% old)
          smoothedWeightGrams = (0.25f * smoothedWeightGrams) + (0.75f * rawW);
          weightRingBuf[weightRingIdx] = rawW;
          weightRingIdx = (weightRingIdx + 1) % 3;
        } else {
          // STEADY STATE: Apply 3-sample median + low-pass EMA for rock-solid zero-jitter stability
          weightRingBuf[weightRingIdx] = rawW;
          weightRingIdx = (weightRingIdx + 1) % 3;

          float s[3] = { weightRingBuf[0], weightRingBuf[1], weightRingBuf[2] };
          if (s[0] > s[1]) { float t = s[0]; s[0] = s[1]; s[1] = t; }
          if (s[1] > s[2]) { float t = s[1]; s[1] = s[2]; s[2] = t; }
          if (s[0] > s[1]) { float t = s[0]; s[0] = s[1]; s[1] = t; }
          float medianW = s[1];

          smoothedWeightGrams = (0.70f * smoothedWeightGrams) + (0.30f * medianW);
        }

        // Apply zero deadband to final filtered output
        if (smoothedWeightGrams < weightDeadbandG) {
          smoothedWeightGrams = 0.0f;
        }

        lastValidWeightGrams = smoothedWeightGrams;
        if (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(5)) == pdTRUE) {
          shared_weight_g = (uint16_t)lastValidWeightGrams;
          xSemaphoreGive(telemetryMutex);
        }
      }
    }
  }

  // 2. SLOW SENSOR PATH: Ultrasonic Distance & MQ-135 Gas every 500ms
  if (now - lastSlowSensorPoll >= 500) {
    lastSlowSensorPoll = now;

    // Read Waterproof Ultrasonic Sensor
    float distCm = readUltrasonicDistanceCm();
    static float lastValidDistCm = -1.0f;
    static uint8_t consecutiveTimeouts = 0;

    if (distCm > 0.0f) {
      consecutiveTimeouts = 0;
      lastValidDistCm = distCm;
    } else {
      consecutiveTimeouts++;
      // Tolerate up to 3 momentary glitches (1.5s) using last valid reading before reporting fault
      if (consecutiveTimeouts <= 3 && lastValidDistCm > 0.0f) {
        distCm = lastValidDistCm;
      } else {
        // Genuine sensor failure / timeout / blind zone (<25cm) - do NOT freeze at stale reading
        distCm = -1.0f;
      }
    }

    float waterPct = 0.0f;
    static float smoothedWaterPct = -1.0f;
    if (distCm > 0.0f) {
      float span = emptyDistanceCm - fullDistanceCm;
      if (span > 0.0f) {
        float rawPct = ((emptyDistanceCm - distCm) / span) * 100.0f;
        if (rawPct < 0.0f)   rawPct = 0.0f;
        if (rawPct > 100.0f) rawPct = 100.0f;

        if (smoothedWaterPct < 0.0f) {
          smoothedWaterPct = rawPct;
        } else {
          smoothedWaterPct = 0.75f * smoothedWaterPct + 0.25f * rawPct;
        }
        waterPct = smoothedWaterPct;
      }
    } else {
      smoothedWaterPct = -1.0f;
    }

    // Safely update shared water level & cached distance together for MODBUS RTU and checkAutoRefill()
    if (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(5)) == pdTRUE) {
      cachedDistCm     = distCm;
      cachedWaterPct   = waterPct;
      shared_water_x10 = (uint16_t)(waterPct * 10.0f);
      xSemaphoreGive(telemetryMutex);
    } else {
      cachedDistCm     = distCm;
      cachedWaterPct   = waterPct;
    }

    // Read MQ-135 Ammonia Gas Sensor
    updateGasSensor();
  }

  // 3. FAST TELEMETRY STREAM: Snappy Real-Time JSON Stream every 100ms
  if (now - lastTelemetryStream >= 100) {
    lastTelemetryStream = now;
    emitTelemetryJson(lastValidWeightGrams, cachedWaterPct, cachedDistCm, cachedNh3Ppm, waterValveState, stepperActive);
  }
}

void updateGasSensor() {
  float pinVolts = analogReadMilliVolts(MQ135_PIN) / 1000.0f;
  cachedNh3Ppm = pinVolts * 1.5f * 10.0f;

  if (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(5)) == pdTRUE) {
    shared_nh3_x10 = (uint16_t)(cachedNh3Ppm * 10.0f);
    xSemaphoreGive(telemetryMutex);
  }
}

// Core 0 FreeRTOS task: periodic sensor acquisition + idle JSON telemetry stream.
// Runs concurrently with the Core 1 MODBUS slave, so a slow sensor read never delays a reply.
void sensorTask(void *pvParameters) {
  Serial.printf("[RTOS] SensorTask (sensor acquisition) running on Core %d\r\n", xPortGetCoreID());
  uint32_t lastGasOnlyPoll = 0;

  for (;;) {
    if (xSemaphoreTakeRecursive(sensorMutex, pdMS_TO_TICKS(20)) == pdTRUE) {
      updateSensors();
      xSemaphoreGiveRecursive(sensorMutex);
    } else if (millis() - lastGasOnlyPoll >= 500) {
      // Core 1 currently owns the load cell / ultrasonic (closed-loop dispense or refill).
      // The MQ-135 is on its own ADC pin, so ammonia monitoring stays live meanwhile.
      lastGasOnlyPoll = millis();
      updateGasSensor();
    }
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

// ===================================================================================
// NATIVE ZERO-DEPENDENCY MODBUS RTU SLAVE ENGINE (Runs on Core 1)
// ===================================================================================

#define MODBUS_NUM_REGS                 9     // Holding registers 0..8 (40001..40009)
#define MODBUS_EX_ILLEGAL_DATA_ADDRESS  0x02
#define MODBUS_EX_ILLEGAL_DATA_VALUE    0x03
#define MODBUS_EX_SLAVE_DEVICE_FAILURE  0x04  // Action refused by a safety state (E-Stop / fault latch)
#define MODBUS_EX_SLAVE_DEVICE_BUSY     0x06  // A closed-loop dispense/refill is already running

uint16_t calculateCRC(const uint8_t *buffer, uint16_t length);

void rs485Transmit(const uint8_t *buf, uint8_t len) {
  digitalWrite(DE_RE_PIN, HIGH);
  delayMicroseconds(50);
  Serial2.write(buf, len);
  Serial2.flush();
  delayMicroseconds(100);
  digitalWrite(DE_RE_PIN, LOW);
  delayMicroseconds(50);
  // Discard the break/garbage byte(s) latched while MAX485 RO was tri-stated into the 1k/2k divider.
  // flush(false) = uart_flush_input(): clears BOTH the hardware RX FIFO and the ring buffer, so a byte
  // still waiting for the RX-FIFO timeout cannot slip through. The master's next frame starts well after
  // this point (>= 3.5-char silence), so no real request is discarded.
  Serial2.flush(false);
}

void sendModbusException(uint8_t funcCode, uint8_t exCode) {
  uint8_t resp[5];
  resp[0] = SLAVE_ID;
  resp[1] = funcCode | 0x80;
  resp[2] = exCode;
  uint16_t crc = calculateCRC(resp, 3);
  resp[3] = crc & 0xFF;
  resp[4] = (crc >> 8) & 0xFF;
  rs485Transmit(resp, 5);
}

uint16_t calculateCRC(const uint8_t *buffer, uint16_t length) {
  uint16_t crc = 0xFFFF;
  for (uint16_t pos = 0; pos < length; pos++) {
    crc ^= (uint16_t)buffer[pos];
    for (int i = 8; i != 0; i--) {
      if ((crc & 0x0001) != 0) {
        crc >>= 1;
        crc ^= 0xA001;
      } else {
        crc >>= 1;
      }
    }
  }
  return crc;
}

void processModbusRTU() {
  if (Serial2.available() < 8) return;

  uint8_t raw[256];
  int rawLen = 0;
  while (Serial2.available() > 0 && rawLen < 256) {
    raw[rawLen++] = Serial2.read();
    delayMicroseconds(100);
  }

  if (rawLen < 8) return;

  // Scan for Frame Header addressed to SLAVE_ID
  int startIdx = -1;
  for (int i = 0; i <= rawLen - 8; i++) {
    if (raw[i] == SLAVE_ID && (raw[i + 1] == 0x03 || raw[i + 1] == 0x06)) {
      uint16_t rxCrc = raw[i + 6] | (raw[i + 7] << 8);
      uint16_t calcCrc = calculateCRC(&raw[i], 6);
      if (rxCrc == calcCrc) {
        startIdx = i;
        break;
      }
    }
  }

  if (startIdx == -1) return; // No valid frame found

  uint8_t *frame = &raw[startIdx];
  uint8_t funcCode = frame[1];
  uint16_t regAddress = (frame[2] << 8) | frame[3];
  uint16_t regValueOrQty = (frame[4] << 8) | frame[5];

  // --- FUNCTION CODE 0x03: READ HOLDING REGISTERS ---
  if (funcCode == 0x03) {
    uint16_t regCount = regValueOrQty;
    if (regCount == 0 || regCount > MODBUS_NUM_REGS || regAddress + regCount > MODBUS_NUM_REGS) {
      sendModbusException(0x03, MODBUS_EX_ILLEGAL_DATA_ADDRESS);
      return;
    }

    // Snapshot shared telemetry. 16-bit reads are atomic on the ESP32, so if Core 0 holds the
    // mutex at this instant we still serve the latest values rather than zeros.
    bool locked = (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(10)) == pdTRUE);
    uint16_t curWeight = shared_weight_g;
    uint16_t curNh3    = shared_nh3_x10;
    uint16_t curWater  = shared_water_x10;
    if (locked) xSemaphoreGive(telemetryMutex);

    // Register Mapping:
    // Reg 0 (40001): Feed Weight (g)
    // Reg 1 (40002): Ammonia (ppm x 10)
    // Reg 2 (40003): Water Level (% x 10)
    // Reg 3 (40004): Feed Gate State (0/1)
    // Reg 4 (40005): Water Valve State (0/1/100)
    // Reg 5 (40006): Dispense Trigger
    // Reg 6 (40007): Actuator Status Flags
    // Reg 7 (40008): E-Stop State
    // Reg 8 (40009): Auto-Refill Threshold (%)
    uint16_t regMap[9] = {
      curWeight,
      curNh3,
      curWater,
      (uint16_t)(feedGateState ? 1 : 0),
      (uint16_t)(waterValveState ? 1 : 0),
      0, // Dispense trigger reads 0
      getActuatorStatusFlags(),
      (uint16_t)(estopActive ? 1 : 0),
      (uint16_t)autoRefillThresholdPct
    };

    uint8_t response[64];
    uint8_t respLen = 0;

    response[respLen++] = SLAVE_ID;
    response[respLen++] = 0x03;
    response[respLen++] = regCount * 2; // Byte count

    for (uint16_t i = 0; i < regCount; i++) {
      uint16_t val = regMap[regAddress + i];
      response[respLen++] = (val >> 8) & 0xFF; // MSB
      response[respLen++] = val & 0xFF;        // LSB
    }

    uint16_t txCrc = calculateCRC(response, respLen);
    response[respLen++] = txCrc & 0xFF;
    response[respLen++] = (txCrc >> 8) & 0xFF;

    // Transmit Response over RS-485
    rs485Transmit(response, respLen);
  }
  // --- FUNCTION CODE 0x06: WRITE SINGLE HOLDING REGISTER ---
  // Instant commands execute here. Long closed-loop commands (dispense, refill) are only
  // validated and QUEUED here; the reply goes out immediately and loop() runs the action.
  else if (funcCode == 0x06) {
    uint16_t writeVal = regValueOrQty;
    uint8_t  exCode   = 0;

    switch (regAddress) {
      case 3: // Reg 40004: Feed Gate (instant)
        if (actuationBusy())                                         exCode = MODBUS_EX_SLAVE_DEVICE_BUSY;
        else if (writeVal > 0 && (estopActive || thermalTimeoutTriggered)) exCode = MODBUS_EX_SLAVE_DEVICE_FAILURE;
        else setFeedGate(writeVal > 0);
        break;

      case 4: // Reg 40005: Water Valve (instant) / Closed-loop refill (queued: value 100 or 2)
        if (actuationBusy())                     exCode = MODBUS_EX_SLAVE_DEVICE_BUSY;
        else if (writeVal > 0 && estopActive)    exCode = MODBUS_EX_SLAVE_DEVICE_FAILURE;
        else if (writeVal == 100 || writeVal == 2) pendingRefillPct = 100;
        else setWaterValve(writeVal > 0);
        break;

      case 5: // Reg 40006: Dispense Grams (queued)
        if (writeVal == 0)          exCode = MODBUS_EX_ILLEGAL_DATA_VALUE;
        else if (actuationBusy())   exCode = MODBUS_EX_SLAVE_DEVICE_BUSY;
        else if (estopActive)       exCode = MODBUS_EX_SLAVE_DEVICE_FAILURE;
        else pendingDispenseGrams = writeVal;
        break;

      case 7: // Reg 40008: E-Stop & Fault Restore Command (instant, never refused as busy)
        if (writeVal == 1)      emergencyStop();
        else if (writeVal == 2) resetSafetyFlags();
        else if (writeVal == 3) restoreWaterFault();
        else if (writeVal == 4) restoreFeedFault();
        else exCode = MODBUS_EX_ILLEGAL_DATA_VALUE;
        break;

      case 8: // Reg 40009: Auto-Refill Threshold (%)
        if (writeVal >= 10 && writeVal <= 90) {
          autoRefillThresholdPct = (uint8_t)writeVal;
          Serial.print(F("[MODBUS] Auto-refill threshold set to: "));
          Serial.print(autoRefillThresholdPct);
          Serial.println(F(" %"));
        } else {
          exCode = MODBUS_EX_ILLEGAL_DATA_VALUE;
        }
        break;

      default: // Regs 0,1,2,6 are read-only telemetry/status; >8 does not exist
        exCode = MODBUS_EX_ILLEGAL_DATA_ADDRESS;
        break;
    }

    if (exCode != 0) {
      sendModbusException(0x06, exCode);
    } else {
      // Standard FC 0x06 acknowledgement: echo of the valid request
      rs485Transmit(frame, 8);
    }
  }
}

// ===================================================================================
// SERIAL COMMAND PARSER (For Direct Interactive Bench Testing)
// ===================================================================================

void printHelpMenu() {
  Serial.println(F("\n======================================================="));
  Serial.println(F("       CPE3207L FEEDER NODE - COMMAND MENU             "));
  Serial.println(F("======================================================="));
  Serial.println(F("  1  or GATE 1    : Open Feed Gate Solenoid"));
  Serial.println(F("  0  or GATE 0    : Close Feed Gate Solenoid"));
  Serial.println(F("  W 1             : Open Water Solenoid Valve"));
  Serial.println(F("  W 0             : Close Water Solenoid Valve"));
  Serial.println(F("  REFILL          : Closed-Loop Refill to 100% (Closes when full)"));
  Serial.println(F("  THRESH <10-90>  : Set Auto-Refill Trigger % (e.g. 'THRESH 40')"));
  Serial.println(F("  AUTO ON / OFF   : Enable or Disable Automated Water Refilling"));
  Serial.println(F("  WATER_CAL <e> <f>: Set water air-gap calibration (e.g. 'WATER_CAL 66.0 44.2')"));
  Serial.println(F("  P <ms>          : Pulse Water Valve (e.g. 'P 2500')"));
  Serial.println(F("  D <grams>       : Automated Dispense Cycle (e.g. 'D 100')"));
  Serial.println(F("  RAW or HX711    : Probe raw ADC counts & pin diagnostic"));
  Serial.println(F("  TARE or ZERO    : Zero the scale with empty tray"));
  Serial.println(F("  DEADBAND <g>    : Set zero deadband noise cutoff (e.g. 'DEADBAND 3.0')"));
  Serial.println(F("  CAL <grams>     : Smart calibrate nearest 500g node (e.g. 'CAL 500', 'CAL 1500')"));
  Serial.println(F("  CALPNT <1-10> <g>: Calibrate specific grid point (e.g. 'CALPNT 2 1000')"));
  Serial.println(F("  CALTABLE        : Display 11-point piecewise calibration table"));
  Serial.println(F("  SAVECAL / LOADCAL: Save / Load calibration to/from persistent flash"));
  Serial.println(F("  RESET_CAL       : Reset calibration table to factory defaults"));
  Serial.println(F("  FACTOR <val>    : Set uniform calibration factor (e.g. 'FACTOR 226.0')"));
  Serial.println(F("  S <steps>       : Step motor manually (e.g. 'S 6400' = 1 rev at 1/32)"));
  Serial.println(F("  MSTEP <1-32>    : Set microstepping (1, 2, 4, 8, 16, 32)"));
  Serial.println(F("  RPM <speed>     : Set cruise speed RPM (e.g. 'RPM 60')"));
  Serial.println(F("  ESTOP           : Emergency Stop (Lockout all actuators)"));
  Serial.println(F("  RESET           : Reset E-Stop & all safety/fault latches"));
  Serial.println(F("  RESTORE_WATER   : Clear Water Stall Lockout & restore auto-refill"));
  Serial.println(F("  RESTORE_FEED    : Clear Feed Stall Lockout & restore auto-feeding"));
  Serial.println(F("  STATUS          : Display current hardware states"));
  Serial.println(F("  ? or HELP       : Show this menu"));
  Serial.println(F("=======================================================\n"));
}

void printStatus() {
  Serial.println(F("\n--- FEEDER NODE HARDWARE STATUS ---"));
  Serial.print(F("  Feed Gate Solenoid  : "));
  Serial.println(feedGateState ? F("OPEN (Relay LOW)") : F("CLOSED (Relay HIGH)"));
  Serial.print(F("  Water Solenoid Valve: "));
  Serial.println(waterValveState ? F("OPEN (Relay LOW)") : F("CLOSED (Relay HIGH)"));
  Serial.print(F("  Auger Stepper Motor : "));
  Serial.println(stepperActive ? F("RUNNING") : F("IDLE (Driver Sleep)"));
  Serial.print(F("  Microstepping Mode  : 1/"));
  Serial.print(stepperMicrostep);
  Serial.print(F(" ("));
  Serial.print(200L * stepperMicrostep);
  Serial.println(F(" steps/rev)"));
  Serial.print(F("  Cruise / Start Speed: "));
  Serial.print(stepperCruiseRpm);
  Serial.print(F(" RPM / "));
  Serial.print(stepperStartRpm);
  Serial.println(F(" RPM"));
  Serial.print(F("  HX711 Load Cell     : "));
  Serial.print(scale.is_ready() ? F("READY") : F("WAITING / BUSY"));
  Serial.println(hx711Tared ? F(" (Tared: YES)") : F(" (Tared: NO)"));
  Serial.print(F("  Weight Deadband     : "));
  Serial.print(weightDeadbandG, 1);
  Serial.println(F(" g (Baseline noise cutoff)"));
  Serial.println(F("  HX711 Calibration   : 11-Point Piecewise Profile (0 - 5 kg)"));
  int calCount = 0;
  for (int i = 1; i < NUM_CAL_POINTS; i++) if (calTable[i].calibrated) calCount++;
  Serial.print(F("    Calibrated Nodes  : ")); Serial.print(calCount); Serial.println(F(" / 10 active (type 'CALTABLE' to view)"));
  Serial.print(F("  Water Calibration   : Empty: "));
  Serial.print(emptyDistanceCm, 1);
  Serial.print(F(" cm | Full: "));
  Serial.print(fullDistanceCm, 1);
  Serial.print(F(" cm (Span: "));
  Serial.print(emptyDistanceCm - fullDistanceCm, 1);
  Serial.println(F(" cm)"));
  Serial.print(F("  Auto-Refill Mode    : "));
  Serial.print(autoRefillEnabled ? F("ENABLED (Threshold: ") : F("DISABLED (Threshold: "));
  Serial.print(autoRefillThresholdPct);
  Serial.println(F("%)"));
  Serial.print(F("  Water Fault Lockout : "));
  Serial.println(waterTimeoutLatched ? F("PAUSED (Send RESTORE_WATER)") : F("OK (Auto-Refill Active)"));
  Serial.print(F("  Feed Fault Lockout  : "));
  Serial.println((feedTimeoutLatched || thermalTimeoutTriggered) ? F("PAUSED (Send RESTORE_FEED)") : F("OK (Auto-Feeding Active)"));
  Serial.print(F("  Emergency Stop      : "));
  Serial.println(estopActive ? F("ACTIVE (Locked)") : F("INACTIVE (Ready)"));
  
  if (xSemaphoreTake(telemetryMutex, pdMS_TO_TICKS(50)) == pdTRUE) {
    Serial.print(F("  Feed Weight (g)     : ")); Serial.println(shared_weight_g);
    Serial.print(F("  Water Level (%)     : ")); Serial.println(shared_water_x10 / 10.0f);
    Serial.print(F("  Ammonia (ppm)       : ")); Serial.println(shared_nh3_x10 / 10.0f);
    xSemaphoreGive(telemetryMutex);
  }
  Serial.println(F("-----------------------------------\n"));
}

void processSerialCommand(String cmd) {
  SensorLock lock;   // Diagnostic commands touch the HX711/ultrasonic directly: pause Core 0 sampling
  cmd.trim();
  String upper = cmd;
  upper.toUpperCase();

  if (upper == "1" || upper == "GATE 1") {
    setFeedGate(true);
  } else if (upper == "0" || upper == "GATE 0") {
    setFeedGate(false);
  } else if (upper == "W 1" || upper == "WATER 1") {
    setWaterValve(true);
  } else if (upper == "W 0" || upper == "WATER 0") {
    setWaterValve(false);
  } else if (upper == "REFILL" || upper == "W FILL" || upper == "WATER REFILL" || upper == "FILL") {
    refillWaterTrough(100);
  } else if (upper.startsWith("THRESH ") || upper.startsWith("SET_THRESH ")) {
    int val = cmd.substring(cmd.indexOf(' ') + 1).toInt();
    if (val >= 10 && val <= 90) {
      autoRefillThresholdPct = (uint8_t)val;
      Serial.print(F("[CONFIG] Auto-refill threshold set to: "));
      Serial.print(autoRefillThresholdPct);
      Serial.println(F(" %"));
    } else {
      Serial.println(F("[ERROR] Threshold must be between 10% and 90%"));
    }
  } else if (upper == "AUTO ON" || upper == "AUTO_REFILL ON" || upper == "AUTOREFILL ON" || upper == "AUTO 1") {
    autoRefillEnabled = true;
    Serial.println(F("[CONFIG] Auto-refill -> ENABLED"));
  } else if (upper == "AUTO OFF" || upper == "AUTO_REFILL OFF" || upper == "AUTOREFILL OFF" || upper == "AUTO 0") {
    autoRefillEnabled = false;
    Serial.println(F("[CONFIG] Auto-refill -> DISABLED"));
  } else if (upper.startsWith("WATER_CAL ") || upper.startsWith("WCAL ")) {
    int firstSpace = cmd.indexOf(' ');
    int secondSpace = cmd.indexOf(' ', firstSpace + 1);
    if (secondSpace > firstSpace) {
      float eDist = cmd.substring(firstSpace + 1, secondSpace).toFloat();
      float fDist = cmd.substring(secondSpace + 1).toFloat();
      if (eDist > fDist && fDist >= 25.0f && eDist < 450.0f) {
        emptyDistanceCm = eDist;
        fullDistanceCm  = fDist;
        Serial.println(F("-------------------------------------------------------"));
        Serial.println(F("[CONFIG] Water level calibration updated successfully!"));
        Serial.print(F("  Empty Distance (0%)   : ")); Serial.print(emptyDistanceCm, 1); Serial.println(F(" cm"));
        Serial.print(F("  Full Distance (100%)  : ")); Serial.print(fullDistanceCm, 1); Serial.println(F(" cm"));
        Serial.print(F("  Total Working Span    : ")); Serial.print(emptyDistanceCm - fullDistanceCm, 1); Serial.println(F(" cm"));
        Serial.println(F("-------------------------------------------------------"));
      } else {
        Serial.println(F("[ERROR] Invalid distances. Ensure Empty > Full and Full >= 25 cm."));
      }
    } else {
      Serial.println(F("[ERROR] Usage: WATER_CAL <empty_cm> <full_cm> (e.g. 'WATER_CAL 66.0 44.2')"));
    }
  } else if (upper.startsWith("P ")) {
    long ms = cmd.substring(2).toInt();
    if (ms > 0 && ms <= 60000) triggerWaterPulse((uint32_t)ms);
  } else if (upper.startsWith("DS ")) {
    long grams = cmd.substring(3).toInt();
    if (grams > 0) dispenseFeedGrams((uint16_t)grams, true);
  } else if (upper.startsWith("D ")) {
    long grams = cmd.substring(2).toInt();
    if (grams > 0) dispenseFeedGrams((uint16_t)grams, false);
  } else if (upper == "RESTORE_WATER" || upper == "RESET_WATER") {
    restoreWaterFault();
  } else if (upper == "RESTORE_FEED" || upper == "RESET_FEED") {
    restoreFeedFault();
  } else if (upper == "RAW" || upper == "HX711") {
    if (!scaleInitialized) {
      scale.begin(HX711_DT_PIN, HX711_SCK_PIN, true, false);
      scaleInitialized = true;
    }
    Serial.println(F("\n--- HX711 DIAGNOSTIC & RAW ADC PROBE ---"));
    Serial.print(F("  DT Pin (GPIO ")); Serial.print(HX711_DT_PIN); Serial.print(F(") Logic Level: "));
    Serial.println(digitalRead(HX711_DT_PIN) == LOW ? F("LOW (Ready / Chip Active)") : F("HIGH (Idle / Busy / Disconnected)"));
    Serial.print(F("  SCK Pin (GPIO ")); Serial.print(HX711_SCK_PIN); Serial.print(F(") Logic Level: "));
    Serial.println(digitalRead(HX711_SCK_PIN) == LOW ? F("LOW (Active Mode)") : F("HIGH (Power Down)"));
    Serial.print(F("  Scale Library Initialized : ")); Serial.println(scaleInitialized ? F("YES") : F("NO"));
    Serial.print(F("  Scale Ready (is_ready)    : ")); Serial.println(scale.is_ready() ? F("YES") : F("NO"));
    Serial.print(F("  Tare Offset (Counts)      : ")); Serial.println(scale.get_offset());

    if (scale.wait_ready_timeout(500)) {
      long rawAdc = scale.read();
      double rawDelta = scale.get_value(1);
      float currentG = getCalibratedWeightGrams(1, 100);
      Serial.print(F("  Instant 24-bit Raw ADC    : ")); Serial.println(rawAdc);
      Serial.print(F("  Raw Delta (ADC - Offset)  : ")); Serial.println(rawDelta, 0);
      Serial.print(F("  Calculated Weight (g)     : ")); Serial.print(currentG, 1); Serial.println(F(" g"));
    } else {
      Serial.println(F("  [WARNING] scale.wait_ready_timeout(500) TIMED OUT!"));
      Serial.println(F("  DT pin never went LOW. Check HX711 VCC (5V/3.3V), GND, DT (GPIO 32), and SCK (GPIO 33)."));
    }
    Serial.println(F("-----------------------------------------\n"));
  } else if (upper == "TARE" || upper == "ZERO" || upper == "T") {
    if (!scaleInitialized) {
      scale.begin(HX711_DT_PIN, HX711_SCK_PIN, true, false);
      scaleInitialized = true;
    }
    Serial.println(F("[HX711] Taring scale... (ensure tray is empty and still)"));
    if (scale.wait_ready_timeout(600)) {
      scale.tare(10);
      hx711Tared = true;
      smoothedWeightGrams = 0.0f;
      weightRingBuf[0] = 0.0f;
      weightRingBuf[1] = 0.0f;
      weightRingBuf[2] = 0.0f;
      Serial.println(F("[HX711] Tare complete! Current reading is 0.0 g."));
    } else {
      Serial.println(F("[ERROR] Cannot tare: HX711 not responding (DT pin held HIGH). Check wiring!"));
    }
  } else if (upper.startsWith("DEADBAND ") || upper.startsWith("DB ")) {
    float db = cmd.substring(cmd.indexOf(' ') + 1).toFloat();
    if (db >= 0.0f && db <= 50.0f) {
      weightDeadbandG = db;
      Serial.print(F("[CONFIG] Weight zero deadband set to: "));
      Serial.print(weightDeadbandG, 1);
      Serial.println(F(" g"));
    } else {
      Serial.println(F("[ERROR] Deadband must be between 0.0 and 50.0 g (e.g. 'DEADBAND 3.0')"));
    }
  } else if (upper == "CALTABLE" || upper == "CAL_TABLE" || upper == "TABLE") {
    Serial.println(F("\n=========================================================================="));
    Serial.println(F("           PIECEWISE MULTI-POINT CALIBRATION TABLE (0 - 5 kg)             "));
    Serial.println(F("=========================================================================="));
    Serial.println(F(" Pnt | Reference (g) | Raw ADC Delta | Segment Slope | Calibrated Status   "));
    Serial.println(F("--------------------------------------------------------------------------"));
    for (int i = 0; i < NUM_CAL_POINTS; i++) {
      float slope = 0.0f;
      if (i > 0) {
        double dRaw = calTable[i].raw_counts - calTable[i - 1].raw_counts;
        double dW   = calTable[i].weight_g - calTable[i - 1].weight_g;
        if (dW > 0.0) slope = (float)(dRaw / dW);
      }
      Serial.printf("  %2d |   %7.1f g   |   %9.0f   |  %6.2f c/g   | %s\n",
                    i,
                    calTable[i].weight_g,
                    calTable[i].raw_counts,
                    slope,
                    calTable[i].calibrated ? "CALIBRATED (VERIFIED)" : "DEFAULT (ESTIMATED)");
    }
    Serial.println(F("--------------------------------------------------------------------------"));
    Serial.println(F(" Commands: 'CAL <grams>' to calibrate nearest 500g node | 'SAVECAL' to save"));
    Serial.println(F("           'CALPNT <1-10> <grams>' | 'RESET_CAL' to reset defaults        "));
    Serial.println(F("==========================================================================\n"));
  } else if (upper == "SAVECAL" || upper == "SAVE_CAL") {
    saveCalibrationToNVS();
  } else if (upper == "LOADCAL" || upper == "LOAD_CAL") {
    loadCalibrationFromNVS();
  } else if (upper == "RESET_CAL" || upper == "RESETCAL" || upper == "DEFAULT_CAL") {
    resetCalibrationDefaults();
  } else if (upper.startsWith("CALPNT ")) {
    int firstSpace = cmd.indexOf(' ');
    int secondSpace = cmd.indexOf(' ', firstSpace + 1);
    if (secondSpace > firstSpace) {
      int pntIdx = cmd.substring(firstSpace + 1, secondSpace).toInt();
      float knownG = cmd.substring(secondSpace + 1).toFloat();
      if (pntIdx >= 1 && pntIdx < NUM_CAL_POINTS && knownG > 0.0f) {
        if (!scaleInitialized) {
          scale.begin(HX711_DT_PIN, HX711_SCK_PIN, true, false);
          scaleInitialized = true;
        }
        Serial.print(F("[CALIBRATION] Sampling point ")); Serial.print(pntIdx);
        Serial.print(F(" with reference ")); Serial.print(knownG, 1); Serial.println(F(" g..."));
        if (!scale.wait_ready_timeout(1000)) {
          Serial.println(F("[ERROR] HX711 not ready or disconnected."));
        } else {
          double raw = scale.get_value(10);
          if (abs(raw) < 1000.0) {
            Serial.println(F("[ERROR] Reading too low. Ensure weight is on tray!"));
          } else {
            double absRaw = abs(raw);
            double targetG = calTable[pntIdx].weight_g;
            double scaledRaw = absRaw * (targetG / (double)knownG);
            calTable[pntIdx].raw_counts = scaledRaw;
            calTable[pntIdx].calibrated = true;
            saveCalibrationToNVS();
            float verified = getCalibratedWeightGrams(5, 500);
            Serial.println(F("--------------------------------------------------------------------------"));
            Serial.print(F("  Point ")); Serial.print(pntIdx); Serial.print(F(" (")); Serial.print(targetG, 0);
            Serial.println(F(" g) Calibrated Successfully!"));
            Serial.print(F("  Raw ADC Delta       : ")); Serial.println(absRaw, 0);
            Serial.print(F("  Verified Reading    : ")); Serial.print(verified, 1); Serial.println(F(" g"));
            Serial.println(F("--------------------------------------------------------------------------"));
          }
        }
      } else {
        Serial.println(F("[ERROR] Usage: CALPNT <index 1-10> <known_grams> (e.g. 'CALPNT 2 1000')"));
      }
    } else {
      Serial.println(F("[ERROR] Usage: CALPNT <index 1-10> <known_grams> (e.g. 'CALPNT 2 1000')"));
    }
  } else if (upper.startsWith("CAL1 ") || upper.startsWith("CAL2 ") || upper.startsWith("CAL ") || upper.startsWith("CALIBRATE ")) {
    float knownGrams = 0.0f;
    if (upper.startsWith("CAL1 ")) {
      knownGrams = cmd.substring(5).toFloat();
    } else if (upper.startsWith("CAL2 ")) {
      knownGrams = cmd.substring(5).toFloat();
    } else {
      knownGrams = cmd.substring(cmd.indexOf(' ') + 1).toFloat();
    }

    if (knownGrams <= 0.0f || knownGrams > 6000.0f) {
      Serial.println(F("[ERROR] Usage: CAL <known_weight_in_grams> (e.g. 'CAL 500', 'CAL 1000', 'CAL 1500')"));
    } else {
      if (!scaleInitialized) {
        scale.begin(HX711_DT_PIN, HX711_SCK_PIN, true, false);
        scaleInitialized = true;
      }
      Serial.print(F("[CALIBRATION] Sampling 10 readings for "));
      Serial.print(knownGrams, 1);
      Serial.println(F(" g reference weight..."));

      if (!scale.wait_ready_timeout(1000)) {
        Serial.println(F("[ERROR] Cannot calibrate: HX711 not ready or disconnected."));
      } else {
        double raw = scale.get_value(10);
        if (abs(raw) < 1000.0) {
          Serial.println(F("[ERROR] Reading too low. Place reference weight on tray, or TARE first!"));
        } else {
          double absRaw = abs(raw);
          // Find the best calibration point index (500g increments: 500->idx 1, 1000->idx 2, etc.)
          int targetIdx = (int)round(knownGrams / 500.0f);
          if (targetIdx < 1) targetIdx = 1;
          if (targetIdx >= NUM_CAL_POINTS) targetIdx = NUM_CAL_POINTS - 1;

          float targetGridGrams = calTable[targetIdx].weight_g;
          double scaledRaw = absRaw * ((double)targetGridGrams / (double)knownGrams);

          calTable[targetIdx].raw_counts = scaledRaw;
          calTable[targetIdx].calibrated = true;
          hx711CalFactor = (float)(scaledRaw / targetGridGrams);

          saveCalibrationToNVS();
          float verified = getCalibratedWeightGrams(5, 500);

          Serial.println(F("--------------------------------------------------------------------------"));
          Serial.print(F("  [CALIBRATION SUCCESS] Point ")); Serial.print(targetIdx);
          Serial.print(F(" (")); Serial.print(targetGridGrams, 0); Serial.println(F(" g) Updated!"));
          Serial.print(F("  Reference Applied   : ")); Serial.print(knownGrams, 1); Serial.println(F(" g"));
          Serial.print(F("  Raw ADC Delta       : ")); Serial.println(absRaw, 0);
          Serial.print(F("  Segment Slope       : ")); Serial.print(absRaw / knownGrams, 2); Serial.println(F(" counts/g"));
          Serial.print(F("  Verified Reading    : ")); Serial.print(verified, 1); Serial.println(F(" g"));
          Serial.println(F("  Permanently saved to flash memory (NVS)."));
          Serial.println(F("--------------------------------------------------------------------------"));
        }
      }
    }
  } else if (upper.startsWith("FACTOR ") || upper.startsWith("SCALE ")) {
    float newF = cmd.substring(cmd.indexOf(' ') + 1).toFloat();
    if (newF > 1.0f && newF < 10000.0f) {
      hx711CalFactor = newF;
      for (int i = 1; i < NUM_CAL_POINTS; i++) {
        calTable[i].raw_counts = calTable[i].weight_g * hx711CalFactor;
      }
      saveCalibrationToNVS();
      Serial.print(F("[CONFIG] Calibration factor set to: "));
      Serial.print(hx711CalFactor, 2);
      Serial.println(F(" counts/g (All grid points scaled)"));
    } else {
      Serial.println(F("[ERROR] Factor must be between 1.0 and 10000.0"));
    }
  } else if (upper.startsWith("S ")) {
    long steps = cmd.substring(2).toInt();
    if (steps > 0) stepMotor(steps, true);
  } else if (upper.startsWith("MSTEP ") || upper.startsWith("MICROSTEP ")) {
    int msVal = cmd.substring(cmd.indexOf(' ') + 1).toInt();
    if (msVal == 1 || msVal == 2 || msVal == 4 || msVal == 8 || msVal == 16 || msVal == 32) {
      stepperMicrostep = (uint8_t)msVal;
      Serial.print(F("[CONFIG] Microstepping set to 1/"));
      Serial.print(stepperMicrostep);
      Serial.print(F(" ("));
      Serial.print(200L * stepperMicrostep);
      Serial.println(F(" steps/rev)"));
    } else {
      Serial.println(F("[ERROR] Microstep must be 1, 2, 4, 8, 16, or 32"));
    }
  } else if (upper.startsWith("RPM ")) {
    long r = cmd.substring(4).toInt();
    if (r >= 1 && r <= 300) {
      stepperCruiseRpm = r;
      Serial.print(F("[CONFIG] Stepper cruise speed set to: "));
      Serial.print(stepperCruiseRpm);
      Serial.println(F(" RPM"));
    } else {
      Serial.println(F("[ERROR] RPM must be between 1 and 300"));
    }
  } else if (upper == "ESTOP") {
    emergencyStop();
  } else if (upper == "RESET") {
    resetSafetyFlags();
  } else if (upper == "STATUS") {
    printStatus();
  } else if (upper == "?" || upper == "HELP") {
    printHelpMenu();
  }
}

// ===================================================================================
// SETUP (Initializes All Hardware & Tasks)
// ===================================================================================

void setup() {
  // 1. Preload Safe Default Levels FIRST, then switch pins to OUTPUT
  //    (prevents active-LOW relay / DRV8825 enable glitches on boot).
  //    NOTE: on arduino-esp32 3.x, digitalWrite() is ignored until pinMode() has
  //    claimed the pin, so the output latch is preloaded with ESP-IDF
  //    gpio_set_level(), which works before the pin is configured.
  gpio_set_level((gpio_num_t)STEP_PIN, 0);
  gpio_set_level((gpio_num_t)DIR_PIN, 1);
  gpio_set_level((gpio_num_t)ENABLE_PIN, 1);                         // Active LOW: HIGH = Driver Idle/Disabled
  gpio_set_level((gpio_num_t)RELAY_FEED_PIN, RELAY_VALVE_CLOSED);    // Active LOW: HIGH = Valve Closed
  gpio_set_level((gpio_num_t)RELAY_WATER_PIN, RELAY_VALVE_CLOSED);   // Active LOW: HIGH = Valve Closed
  gpio_set_level((gpio_num_t)DE_RE_PIN, 0);                          // MAX485 Default to Receive mode
  gpio_set_level((gpio_num_t)TRIG_PIN, 0);                           // Ultrasonic Trigger idle LOW

  pinMode(STEP_PIN, OUTPUT);
  pinMode(DIR_PIN, OUTPUT);
  pinMode(ENABLE_PIN, OUTPUT);
  pinMode(RELAY_FEED_PIN, OUTPUT);
  pinMode(RELAY_WATER_PIN, OUTPUT);
  pinMode(DE_RE_PIN, OUTPUT);
  pinMode(TRIG_PIN, OUTPUT);

  // Re-assert through the Arduino API now that the pins are claimed as GPIO outputs
  digitalWrite(STEP_PIN, LOW);
  digitalWrite(DIR_PIN, HIGH);
  digitalWrite(ENABLE_PIN, HIGH);
  digitalWrite(RELAY_FEED_PIN, RELAY_VALVE_CLOSED);
  digitalWrite(RELAY_WATER_PIN, RELAY_VALVE_CLOSED);
  digitalWrite(DE_RE_PIN, LOW);
  digitalWrite(TRIG_PIN, LOW);

  Serial.begin(115200);
  Serial.setTimeout(50); // readString() returns 50ms after the last byte (default 1000ms would stall MODBUS)
  delay(300);

  // Create FreeRTOS mutexes before anything can use the sensors or shared registers
  telemetryMutex = xSemaphoreCreateMutex();
  sensorMutex    = xSemaphoreCreateRecursiveMutex();

  Serial.println(F("\n======================================================="));
  Serial.println(F("       CPE3207L FEEDER NODE - ONLINE                   "));
  Serial.println(F("======================================================="));

  // 2. Initialize Sensor Pins & ADC
  pinMode(ECHO_PIN, INPUT);                           // External 1k/2k divider already pulls down
  // GPIO34 (MQ-135) is left unclaimed: pinMode(INPUT) would register it as a digital GPIO and make
  // analogSetPinAttenuation() fail on arduino-esp32 3.x. Set the global ADC defaults instead; the first
  // analogReadMilliVolts() call configures the pin as an ADC channel with these settings.
  analogReadResolution(12);
  analogSetAttenuation(ADC_11db);                     // 0-3.1 V usable range (divider max ~3.33 V)
  pinMode(HX711_SCK_PIN, OUTPUT);
  pinMode(HX711_DT_PIN, INPUT_PULLUP);
  digitalWrite(HX711_SCK_PIN, LOW);

  // Hardware reset pulse to HX711 chip (SCK HIGH > 60us resets internal logic)
  digitalWrite(HX711_SCK_PIN, HIGH);
  delayMicroseconds(80);
  digitalWrite(HX711_SCK_PIN, LOW);
  delayMicroseconds(10);

  // Always initialize HX711 library pin mapping immediately
  scale.begin(HX711_DT_PIN, HX711_SCK_PIN, true, false);
  scaleInitialized = true;
  scale.set_scale(hx711CalFactor);

  // Load persistent multi-point calibration profile from flash (NVS)
  loadCalibrationFromNVS();

  // Give HX711 up to 1200ms to power on, settle, and complete its first 10 SPS conversion
  Serial.print(F("[HX711] Waiting for load cell stabilization... "));
  if (scale.wait_ready_timeout(1200)) {
    Serial.println(F("OK. Zeroing scale (Tare)..."));
    scale.tare(5);
    hx711Tared = true;
    smoothedWeightGrams = 0.0f;
    weightRingBuf[0] = 0.0f;
    weightRingBuf[1] = 0.0f;
    weightRingBuf[2] = 0.0f;
    Serial.println(F("[HX711] Scale zeroed (Tare complete, baseline = 0.0g)."));
  } else {
    Serial.println(F("PENDING."));
    Serial.println(F("[HX711] Notice: Load cell settling (will auto-tare on first reading)."));
  }

  // 3. Initialize RS-485 MAX485 UART2 (DE_RE_PIN already initialized LOW above)
  Serial2.begin(MODBUS_BAUD_RATE, SERIAL_8N1, RX2_PIN, TX2_PIN);

  printHelpMenu();
  Serial.println(F("[SYSTEM] Feeder Node Initialized. Actuators Ready."));

  // 5. Actuator Startup Self-Test (Smooth 1-turn rotation on boot)
  Serial.println(F("[SYSTEM] Running Stepper Motor Startup Self-Test (1 turn)..."));
  stepMotor(6400, true);
  Serial.println(F("[SYSTEM] Stepper Motor Startup Test Completed.\n"));

  // 6. Launch the Core 0 Sensor Acquisition Task (FreeRTOS dual-core split)
  xTaskCreatePinnedToCore(sensorTask, "SensorTask", 6144, NULL, 1, &sensorTaskHandle, 0);
  Serial.printf("[RTOS] MODBUS RTU slave + actuation loop running on Core %d\r\n", xPortGetCoreID());
}

// ===================================================================================
// MAIN LOOP — Core 1 (MODBUS RTU Slave, Actuation & USB Commands)
// Sensor acquisition runs concurrently on Core 0 in sensorTask().
// ===================================================================================

void loop() {
  // 1. Process Native RS-485 MODBUS RTU Slave Engine (replies immediately; long actions are queued)
  processModbusRTU();

  // 2. Execute queued MODBUS actuation commands. These closed-loop routines keep servicing
  //    MODBUS while they run, and any new dispense/refill request is answered BUSY.
  if (pendingDispenseGrams > 0) {
    uint16_t grams = pendingDispenseGrams;
    pendingDispenseGrams = 0;
    dispenseFeedGrams(grams);
  } else if (pendingRefillPct > 0) {
    uint8_t pct = pendingRefillPct;
    pendingRefillPct = 0;
    refillWaterTrough(pct);
  }

  // 3. Non-blocking Actuator Safety Timers
  updateActuatorTimers();

  // 4. Automated Water Refill Monitoring (Threshold Check)
  checkAutoRefill();

  // 5. Handle Incoming Serial Diagnostic Commands from USB
  if (Serial.available() > 0) {
    String cmd = Serial.readString();
    cmd.trim();
    if (cmd.length() > 0) {
      Serial.print(F("[USB CMD] > "));
      Serial.println(cmd);
      processSerialCommand(cmd);
    }
  }

  yield();
}
