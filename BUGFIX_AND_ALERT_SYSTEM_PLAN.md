# Bugfix & Anomaly Alert System Refactoring Plan

**Project:** Integrated Automated Feeding and Watering System with Centralized Data Monitoring for Commercial Piggeries (CPE3207L)  
**Date:** November 23, 2026  
**Status:** Implemented & Verified (November 24, 2026)

---

## Executive Summary

During hardware-in-the-loop and full-system testing, two critical operational issues were identified:
1. **Bug 1 — UI Freeze & Module Disconnection During Feeding/Actuation:** When the feeding sequence (`D <grams>`) or stepper motor actuation runs, the dashboard stops updating live telemetry and after ~12 seconds drops the Feeder Module completely (`"No Feeder Modules Connected"`).
2. **Bug 2 — Repetitive Anomaly Alerts, Valve Cycling, & SMS Flooding:**
   - **2.1 (Actuator Cycling & Repetitive Alerts):** When an anomaly occurs (low water level, water/feed valve stall timeout, elevated ammonia), the system repeatedly re-triggers alerts and re-opens the water valve only seconds/minutes after a timeout—before a human caretaker could realistically resolve the physical issue.
   - **2.2 (SMS Spam & Memory Bloat):** The LoRa-GSM pipeline repeatedly dispatches identical SMS alerts to the caretaker while the anomaly persists, causing alert fatigue, bulk SMS backlog bursts, SQLite table bloat, and GSM SIM/modem memory saturation.

This document details the **exact root causes** traced in the codebase and the **step-by-step engineering plan** to resolve them across the ESP32 Firmware, Raspberry Pi / Laptop Kiosk Backend, LoRa-GSM Gateway, and Kiosk Dashboard UI.

---

## Issue 1: UI Freeze & Module Disappearance During Feeding Sequence

### 1.1 Root-Cause Analysis

We compared the water dispensing routine (`refillWaterTrough()`, which already works smoothly) against the feed dispensing routine (`dispenseFeedGrams()` and `stepMotor()`) across all three layers of the system:

| System Layer | How Water Dispensing Works (Fixed) | Why Feed Dispensing Fails (Current Bug) |
| :--- | :--- | :--- |
| **1. ESP32 Firmware**<br>[FeederNode_Full_Integrated.ino](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/Test_Firmware/FeederNode_Full_Integrated/FeederNode_Full_Integrated.ino) | Inside `refillWaterTrough()` (lines 424–435 & 491), the blocking `while (!estopActive)` loop explicitly streams JSON telemetry (`{"telemetry":{...,"refilling":true}}`) every **150 ms** and calls `processModbusRTU(); yield();`. | Inside `dispenseFeedGrams()` (lines 735–822) and `stepMotor()` (lines 657–674), the blocking loop **only prints plain-text debug strings** (`[DISPENSING] Delivered: ...`) and **never outputs `{"telemetry":...}` JSON lines** nor calls `processModbusRTU()`. |
| **2. Backend Serial Reader**<br>[run_laptop_kiosk.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/run_laptop_kiosk.py)<br>[poller.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/poller.py) | Parses `"refilling": true` from JSON (line 586) **and** has a fallback regex parser for `[REFILLING] Current Level:` lines (lines 655–675) that updates `pen["last_seen"] = time.time()` and `pen["is_connected"] = True`. | Ignores `[DISPENSING]`, `[FEED PROGRESS]`, `[DISPENSE SUMMARY]`, and `[STEPPER]` text lines for connection heartbeat tracking. Because no JSON line arrives during feeding, `pen["last_seen"]` becomes stale. |
| **3. 12-Second Watchdog Disconnect**<br>[run_laptop_kiosk.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/run_laptop_kiosk.py)<br>[app.js](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/WebsitePrototype/app.js) | `last_seen` is refreshed every 150 ms, so the 12-second timeout never trips. | After **12 seconds** of feeding (or during the post-dispense settling delays / serial readline timeout at lines 565–574), `now - pen["last_seen"] > 12` triggers! The backend sets `pen["is_connected"] = False`, `/api/telemetry` omits the pen from `pens`, and `app.js` (line 135) executes `delete penData[id]`, causing the entire module card to vanish from the UI. |

---

### 1.2 Solution Plan for Issue 1 (Applying the Water Dispensing Pattern to Feeding)

```mermaid
sequenceDiagram
    participant UI as Kiosk Dashboard (app.js / ui.js)
    participant B as Backend (run_laptop_kiosk.py / poller.py)
    participant ESP as ESP32 Feeder Node (dispenseFeedGrams)

    UI->>B: POST /api/command {"command": "D 1000"}
    Note over UI: Immediately sets pen.dispensing = true<br/>Shows "🌾 Dispensing" pill
    B->>ESP: Serial / MODBUS Command: "D 1000"
    loop Every 200ms while stepping auger & sampling HX711
        ESP->>ESP: Step auger batch (16 steps) + Non-blocking HX711 read
        ESP->>ESP: processModbusRTU() (keeps RS-485 bus alive)
        ESP->>B: {"telemetry":{"weight_g":340.5,"water_pct":82.0,"dist_cm":48.1,"nh3_ppm":11.2,"dispensing":true,"dispensed_g":140.5,"target_g":1000}}
        B->>B: Update feedRemaining, dispensing=True, last_seen=now, is_connected=True
        UI->>B: GET /api/telemetry (1 Hz poll)
        B-->>UI: Live weight & dispensing progress (Module stays connected!)
    end
    ESP->>B: {"telemetry":{...,"dispensing":false}}
    B-->>UI: Final settled weight & dispensing=false
```

#### Step 1A — ESP32 Firmware (`FeederNode_Full_Integrated.ino`)
1. **Live JSON Telemetry Stream Inside `dispenseFeedGrams()`:**
   - Every **200 ms** inside the closed-loop dispensing `while (!estopActive)` loop (and whenever a new HX711 sample is read), emit the standard JSON telemetry packet including `"dispensing":true`, `"dispensed_g"`, and `"target_g"`:
     ```json
     {"telemetry":{"weight_g":450.0,"water_pct":85.0,"dist_cm":47.5,"nh3_ppm":12.3,"dispensing":true,"dispensed_g":250.0,"target_g":1000}}
     ```
   - Call `processModbusRTU();` and `updateActuatorTimers();` inside the `dispenseFeedGrams()` loop so RS-485 MODBUS RTU master polls from the Raspberry Pi are answered immediately without bus timeouts.
   - At the end of `dispenseFeedGrams()` (after the 400 ms load-cell settling measurement), emit a final confirmation JSON packet with `"dispensing":false` and the settled `finalWeight`.
2. **Keep-Alive Telemetry Inside `stepMotor()` & Manual Gate/Valve Toggles:**
   - During manual stepper commands (`S <steps>`), call `processModbusRTU()` and stream a keep-alive telemetry packet every **250 ms** with `"dispensing":true` so manual auger rotation never stalls the UI or drops the node.
   - When `setFeedGate()` or `setWaterValve()` is toggled manually (`1`/`0`, `W 1`/`W 0`), immediately emit a JSON telemetry update reflecting the new state.

#### Step 1B — Backend Serial Reader (`run_laptop_kiosk.py`, `poller.py`, `server.py`, `bridge_server.py`)
1. **Heartbeat Refresh on Any Valid ESP32 Serial Activity:**
   - In `run_laptop_kiosk.py` (`serial_reader_thread`), refresh `pen["last_seen"] = time.time()` and `pen["is_connected"] = True` whenever **any** non-empty serial line arrives from the ESP32 (including `[DISPENSING]`, `[FEED PROGRESS]`, `[STEPPER]`, `[ACTUATOR]`, etc.), preventing false 12-second disconnects during heavy serial logging.
2. **Parse `"dispensing"` State & `[DISPENSING]` Fallback Lines:**
   - Extract `is_dispensing = bool(t.get("dispensing", False))`, `dispensed_g = float(t.get("dispensed_g", 0.0))`, and `target_g = float(t.get("target_g", 0.0))` from JSON telemetry and store them in `pen["dispensing"]`, `pen["dispensedGrams"]`, and `pen["targetGrams"]`.
   - Add a regex fallback parser for `[DISPENSING] Delivered: X g / Y g (Trough: Z g)` and `[DISPENSE SUMMARY]` (mirroring the `[REFILLING]` parser at lines 655–675) to update `pen["feedRemaining"] = round(trough_g / 1000.0, 2)` and `pen["dispensing"] = True/False`.
3. **Sync Modular RPi Backend (`poller.py` & `server.py`):**
   - Pass `'dispensing': bool(t.get('dispensing', False))` through `parse_json_telemetry_line()` in [poller.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/poller.py) and `build_frontend_pen_object()` in [server.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/server.py).

#### Step 1C — Kiosk Dashboard Frontend (`WebsitePrototype/app.js`, `ui.js`, `styles.css`)
1. **Immediate Optimistic UI Feedback in `sendHardwareCommand()` ([app.js](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/WebsitePrototype/app.js)):**
   - Just as `REFILL` sets `penData[state.currentPen].refilling = true`, sending `D <grams>`, `1`, or `GATE 1` will immediately set `penData[state.currentPen].dispensing = true` and trigger `updateLivePenControl()` + `renderDashboard()`.
   - Sending `0`, `GATE 0`, or `ESTOP` will immediately set `penData[state.currentPen].dispensing = false`.
2. **Live Dispensing Badge & Weight Bar on Screen 1 & Screen 2 ([ui.js](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/WebsitePrototype/ui.js)):**
   - On **Screen 1 (Main Dashboard Pen Card)**: Display `<span class="refill-mini-tag">🌾 Dispensing</span>` next to `Feed Remaining` while `pen.dispensing` is active, and animate the progress bar fill as the load cell weight increases in real time.
   - On **Screen 2 (Pen Control)**: Add a live **Feed Trough Weight / Dispensing Status** indicator (or live status pill in the Feeding Program panel) so the caretaker watching Screen 2 during a feeding cycle sees the live weight (in `kg` / `g`) climbing in real time alongside the Water Level gauge.

---

## Issue 2: Repetitive Anomaly Alerts, Valve Cycling, & SMS Flooding

### 2.1 Root-Cause Analysis

#### Why Bug 2.1 Happens (Repeated Valve Cycling & Alert Re-Triggering)
1. **15-Second Auto-Refill Cooldown Loop in ESP32 Firmware ([FeederNode_Full_Integrated.ino:278, 552-598](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/Test_Firmware/FeederNode_Full_Integrated/FeederNode_Full_Integrated.ino#L278)):**
   - `AUTO_REFILL_COOLDOWN_MS` is currently set to only **15,000 ms (15 seconds)**.
   - When the main water reservoir is empty or a pipe is shut off, `checkAutoRefill()` sees water `< 45%` and calls `refillWaterTrough(100)`.
   - `refillWaterTrough(100)` holds the 12V water solenoid valve open for **30 seconds** (`waterStallTimeoutMs = 30000`), detects no water rise, prints `[WATER_TIMEOUT]`, and closes the valve—**but does not latch a fault flag**!
   - Just **15 seconds later**, `checkAutoRefill()` sees the water level is still `< 45%` and **re-opens the water solenoid valve for another 30 seconds**, repeating `[WATER_TIMEOUT]` every **45 seconds indefinitely** (30s valve OPEN → timeout → 15s cooldown → 30s valve OPEN).
2. **5-Minute Periodic Re-Trigger in Backend ([analytical_engine.py:38, 352](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/analytical_engine.py#L38)):**
   - In `analytical_engine.py`, `ALERT_COOLDOWN_S = 300.0` (5 minutes). Every 5 minutes that water remains low, `_should_emit_alert()` returns `True` and line 355 calls `command_service.dispatch_water_refill(pen_id)` again, even if the previous refill timed out!
3. **`force_lora=True` Bypass on Timeouts ([run_laptop_kiosk.py:680, 683](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/run_laptop_kiosk.py#L680)):**
   - Whenever `[WATER_TIMEOUT]` or `[FEED_TIMEOUT]` appears on serial, `run_laptop_kiosk.py` calls `add_alert_to_pen(..., force_lora=True)`, which completely bypasses cooldowns and fires a new database alert + LoRa-SMS every 45 seconds.

#### Why Bug 2.2 Happens (Repetitive SMS Spam & System/Caretaker Memory Bloat)
1. **Time-Based Cooldown Instead of Episode/State Latching:**
   - Both [run_laptop_kiosk.py:458-473](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/run_laptop_kiosk.py#L458) and [analytical_engine.py:45-84](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/analytical_engine.py#L45) use a simple 5-minute timer (`ALERT_COOLDOWN_S = 300.0`).
   - If ammonia is elevated (`>= 20 ppm` or `>= 25 ppm`) or water is low (`< 45%` or `< 30%`), it takes a caretaker 15–60+ minutes to walk to the barn, clean the pen, or refill the header tank. Re-sending the exact same SMS every 5 minutes floods the caretaker's phone.
2. **Database, RAM, and GSM SIM Storage Accumulation:**
   - **SQLite & UI Memory:** Continuous re-emission inserts hundreds of duplicate rows into the `alerts` table in `piggery_monitor.db`.
   - **Startup Backlog Storm ([alert_service.py:363](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/alert_service.py#L363)):** `get_unsent_alerts()` fetches all historical `sms_sent = 0` rows without age filtering or category deduplication, meaning a service restart can dump dozens of stale alerts over LoRa in a bulk burst.
   - **GSM SIM Memory ([LoRa_GSM_Gateway.ino](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/Test_Firmware/LoRa_GSM_Gateway/LoRa_GSM_Gateway.ino)):** The Air780E / LTE GSM module has limited internal/SIM SMS storage slots and blocks for ~10s per SMS (`waitAndPrintGsmResponse(8000)`). It currently lacks a per-category episode filter and periodic `AT+CMGD=1,4` buffer cleanup.

---

### 2.2 Solution Plan for Issue 2: State-Latched Incident Architecture & Fault Lockout

Instead of a naive timer that re-fires every few minutes, we will implement an industrial **State-Latched Incident & Actuator Fault Lockout Machine** with **Hysteresis Recovery**.

```mermaid
stateDiagram-v2
    [*] --> NORMAL

    NORMAL --> ACTIVE_WARNING : Sensor crosses Warning threshold\n(e.g., Water < 45% or NH3 >= 20 ppm)\n[Action: Log 1 Alert + Send 1 Warning SMS]
    NORMAL --> ACTIVE_CRITICAL : Sensor crosses Critical threshold\n(e.g., Water < 30% or NH3 >= 25 ppm)\n[Action: Log 1 Alert + Send 1 Critical SMS]

    ACTIVE_WARNING --> ACTIVE_WARNING : Condition persists in Warning band\n[Action: SUPPRESS duplicate alerts & SMS]
    ACTIVE_WARNING --> ACTIVE_CRITICAL : Severity Escalates (Warning -> Critical)\n[Action: Log Escalation + Send 1 Critical SMS]
    ACTIVE_WARNING --> FAULT_LOCKOUT : Water/Feed Valve Stall Timeout occurs\n[Action: Lock Valve + Send 1 Fault SMS]

    ACTIVE_CRITICAL --> ACTIVE_CRITICAL : Condition persists in Critical band\n[Action: SUPPRESS duplicate alerts & SMS]
    ACTIVE_CRITICAL --> FAULT_LOCKOUT : Water/Feed Valve Stall Timeout occurs\n[Action: Lock Valve + Send 1 Fault SMS]

    FAULT_LOCKOUT --> FAULT_LOCKOUT : Auto-Refill / Auto-Dispense PAUSED\n(Prevents repeated valve opening/closing)
    FAULT_LOCKOUT --> NORMAL : Caretaker clicks "Reset Fault" on UI\nOR Manual Refill/Command succeeds\nOR Water rises above threshold + 5%

    ACTIVE_WARNING --> NORMAL : Sensor recovers past Hysteresis Deadband\n(e.g., Water >= Threshold + 3% or NH3 <= 18 ppm)\nfor 3 consecutive readings
    ACTIVE_CRITICAL --> NORMAL : Sensor recovers past Hysteresis Deadband\nfor 3 consecutive readings
```

#### Step 2A — Actuator Fault Lockout in ESP32 Firmware (`FeederNode_Full_Integrated.ino`)
1. **Latch Water Refill Timeout (`waterTimeoutLatched`):**
   - Add a boolean state flag `bool waterTimeoutLatched = false;`.
   - When `refillWaterTrough()` aborts due to `[WATER_TIMEOUT]` (no significant water level rise for 30s, or 300s max safety cutoff), set `waterTimeoutLatched = true;` and return `false`.
   - Include `"water_fault": true` (and `"feed_fault": true` when `thermalTimeoutTriggered` is true) in the JSON telemetry stream so the dashboard and backend immediately know an actuator lockout is active.
2. **Block Automatic Valve Cycling When Fault is Latched (`checkAutoRefill()`):**
   - In `checkAutoRefill()`, if `waterTimeoutLatched == true`, **do NOT trigger `refillWaterTrough()`**! This completely stops the valve from opening and closing every 45 seconds when the reservoir is dry.
   - **Auto-Recovery / Unlatch Conditions for `waterTimeoutLatched`:**
     - Automatically clear `waterTimeoutLatched = false` if the ultrasonic sensor detects that the water level has risen back to `>= autoRefillThresholdPct` (e.g., caretaker refilled the tank/trough), **OR**
     - Clear `waterTimeoutLatched = false` when the caretaker explicitly commands a manual `REFILL`, `RESET`, or clicks **"Reset Fault / Retry"** on the Kiosk Dashboard.
   - Increase `AUTO_REFILL_COOLDOWN_MS` from `15000` (15s) to `60000` (60s) for normal post-refill settling.
3. **Block Automatic Feed Dispensing When Feed Stall/Thermal Fault is Latched (`dispenseFeedGrams()`):**
   - At the start of `dispenseFeedGrams()`, check `if (thermalTimeoutTriggered)` and block automatic scheduled dispensing while the hopper is empty/jammed until cleared via `RESET` or a manual dashboard dispense retry (`RESET_FAULT`).

#### Step 2B — State-Latched Alert Engine (One Alert & One SMS Per Incident Episode)
We will upgrade both [run_laptop_kiosk.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/run_laptop_kiosk.py) and [paper-reviews/RPi_Backend/analytical_engine.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/analytical_engine.py) + [command_service.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/command_service.py):

1. **Incident Latch Per `(pen_id, category)` Instead of 5-Minute Retriggering:**
   - Categories: `'water'`, `'water_timeout'`, `'nh3'`, `'feed_timeout'`, `'feed_anomaly'`, `'fda'`.
   - Track `_incident_state[(pen_id, category)]`:
     ```python
     {
         "active": True,
         "max_severity": 2,          # 2 = warning, 3 = critical
         "alert_id": 42,             # SQLite row ID of the active incident
         "first_triggered_at": ts,
         "last_updated_at": ts,
         "sms_sent_for_severity": 2, # Highest severity for which an SMS was already sent
         "acknowledged": False,
         "normal_streak": 0          # Consecutive normal readings for hysteresis clearing
     }
     ```
   - **Rule 1 (Single Emission on Onset):** When an anomaly first occurs (e.g., `water_low` Warning), log **1** alert to SQLite/UI and send **1** LoRa-SMS. While the condition remains in `Warning`, **zero** additional database rows and **zero** additional SMS messages are sent.
   - **Rule 2 (Single Escalation Allowed):** If the ongoing incident worsens from `Warning (2)` → `Critical (3)` (e.g., Water drops from `< 45%` down to `< 30%`, or NH₃ rises from `21 ppm` to `26 ppm`), allow **1** immediate escalation alert + **1** Critical LoRa-SMS, and latch `max_severity = 3`.
   - **Rule 3 (No Downgrade Re-Alerting):** If a `Critical` anomaly temporarily dips to `Warning` (e.g., NH₃ fluctuates from `25.2 ppm` to `24.5 ppm`), keep `max_severity = 3` latched so it does not fire a redundant `Warning` alert or re-fire `Critical` when it ticks back to `25.1 ppm`.
   - **Rule 4 (Hysteresis Recovery to Clear Latch):** An incident latch only resets to `NORMAL` after the sensor reading recovers past a **hysteresis deadband** for **3 consecutive readings**:
     - **Water Level Hysteresis:** Must rise to `>= refillThreshold` (or `>= 35%` to clear critical if threshold is lower).
     - **Ammonia (NH₃) Hysteresis:** Must drop to `<= 18.0 ppm` (2.0 ppm below the 20.0 ppm warning threshold) to clear the NH₃ incident latch.
     - **Valve/Auger Timeout Latches (`water_timeout`, `feed_timeout`):** Only clear when a subsequent refill/dispense succeeds or when the caretaker triggers a fault reset.
   - **Rule 5 (Remove `force_lora=True` from Serial Timeout Handlers):**
     - In `run_laptop_kiosk.py` (lines 680 & 683), route `WATER_TIMEOUT` and `FEED_TIMEOUT` through the same incident latch (`force_lora=False`) so timeout messages can never bypass deduplication. Only the manual `"Send Live Test SMS Now"` button will use `force_lora=True`.

#### Step 2C — Memory Protection & Bulk SMS Prevention (`alert_service.py`, `database.py`, `LoRa_GSM_Gateway.ino`)
1. **Prevent Bulk Backlog SMS Storms in `alert_service.py` & `database.py`:**
   - In `database.get_unsent_alerts()`, only fetch unacknowledged alerts created within the **last 10 minutes** (`timestamp >= datetime('now', 'localtime', '-10 minutes')`) and group/deduplicate by `(pen_id, alert_type)`, automatically marking older stale rows as `sms_sent = 1` so a system boot never blasts the caretaker with old historical alerts.
   - Cap `_processed_ids` in `alert_service.py` using a bounded `collections.deque(maxlen=256)` instead of an unbounded `set()` so long-running RPi deployments never leak memory.
2. **Prevent SQLite & In-Memory Alert Log Bloat:**
   - When an incident is already latched in SQLite, do not `INSERT` new duplicate rows on every polling cycle.
   - Cap in-memory `pen["alerts"]` at 20 items and auto-prune telemetry history older than 30 days on startup to keep `piggery_monitor.db` compact.
3. **Gateway-Side Deduplication & SIM Memory Cleanup (`LoRa_GSM_Gateway.ino`):**
   - Track the last sent `(penId, alertType, severity)` and timestamp on the ESP32 LoRa-GSM Gateway (`LoRa_GSM_Gateway.ino`). If an identical `(penId, alertType, severity)` packet arrives within a **30-minute window** (unless it is a Manual Test SMS `alertId == 999`), ignore it at the gateway level as a second line of defense.
   - Run `AT+CMGD=1,4\r` (delete all read/sent messages from SIM storage) during `setup()` and once every hour in `loop()` so the GSM module's SIM card SMS storage never fills up.

#### Step 2D — Interactive Dashboard Resolution Indicators & "Restore Auto-Features" Buttons (`WebsitePrototype/`)
Whenever an anomaly or fault pauses an automated function, the Kiosk Dashboard (both on **Screen 1: Main Dashboard Pen Card** and **Screen 2: Pen Control**) will display a dedicated **Anomaly Status Banner + Caretaker Resolution Button** tailored to the specific anomaly:

1. **Water Refill Timeout / Dry Water Source (`pen.waterFault`):**
   - **System State:** Solenoid valve closed; automated water refilling is paused (`autoRefillPaused = true`); 1 SMS sent.
   - **Dashboard Indicator:** `⚠️ Auto-Refill Paused — No water rise detected (Check water tank / supply valve)`
   - **Caretaker Action Button:** `💧 Water Source Refilled — Restore Auto-Refilling`
   - **Effect When Tapped:**
     - Sends `RESTORE_WATER` (`POST /api/pens/<id>/restore` with `{"target": "water"}`) to the backend and ESP32.
     - Clears `waterTimeoutLatched` on the ESP32 and resets the water incident latch in the backend.
     - Logs a confirmation event in the Alert Log: `"Caretaker confirmed water source refilled — auto-refilling restored"`.
     - Immediately resumes automated water refilling (and initiates a refill to 100% if the trough is currently below threshold).

2. **Feed Dispensing Timeout / Empty Hopper or Auger Jam (`pen.feedFault`):**
   - **System State:** Auger stepper stopped & feed gate closed; scheduled feedings are paused (`autoFeedPaused = true`); 1 SMS sent.
   - **Dashboard Indicator:** `⚠️ Scheduled Feeding Paused — Feed dispensing stalled (Check hopper / auger)`
   - **Caretaker Action Button:** `🌾 Hopper Refilled / Cleared — Restore Auto-Feeding`
   - **Effect When Tapped:**
     - Sends `RESTORE_FEED` (`POST /api/pens/<id>/restore` with `{"target": "feed"}`) to the backend and ESP32.
     - Clears `thermalTimeoutTriggered` / `feedTimeoutLatched` on the ESP32 and re-enables the automated feeding scheduler for that pen.
     - Logs a confirmation event in the Alert Log: `"Caretaker confirmed feed hopper restored — scheduled feeding resumed"`.

3. **Elevated Ammonia / Air Quality Anomaly (`pen.nh3AlertActive`):**
   - **System State:** Pen flagged Warning/Critical; 1 SMS sent (plus 1 escalation SMS if Warning → Critical).
   - **Dashboard Indicator:** `⚠️ High Ammonia Alert Active — Ventilation / pen cleaning required`
   - **Caretaker Action Button:** `🌬️ Pen Cleaned / Ventilated — Acknowledge & Reset Alert`
   - **Effect When Tapped:**
     - Marks the active ammonia alert as acknowledged in SQLite and suppresses further alerts while residual NH₃ dissipates back below normal thresholds.

---

## Summary of Files to Modify

| File | Planned Changes |
| :--- | :--- |
| [FeederNode_Full_Integrated.ino](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/Test_Firmware/FeederNode_Full_Integrated/FeederNode_Full_Integrated.ino) | 1. Stream live JSON telemetry (`"dispensing":true`, `"dispensed_g"`, `"target_g"`) every 200 ms + call `processModbusRTU()` inside `dispenseFeedGrams()` and `stepMotor()`.<br>2. Add `waterTimeoutLatched` flag to pause `checkAutoRefill()` after a stall timeout until water recovers or `RESET`/`REFILL` is manually issued. Block scheduled feed dispense if `thermalTimeoutTriggered` is latched. |
| [run_laptop_kiosk.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/run_laptop_kiosk.py) | 1. Update `last_seen` & `is_connected` on all ESP32 serial lines; parse `"dispensing"` JSON flag and `[DISPENSING]` fallback lines.<br>2. Replace 5-minute `_alert_cooldowns` timer with the **State-Latched Incident Tracker** (1 alert + 1 SMS per episode, 1 escalation on Warning → Critical, hysteresis recovery, and `force_lora=False` for hardware timeouts). |
| [analytical_engine.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/analytical_engine.py) & [command_service.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/command_service.py) | 1. Upgrade `_should_emit_alert()` to state-latched incident tracking with hysteresis recovery (`<= 18 ppm` NH₃, `>= threshold` water).<br>2. Add `water_fault_latched` per pen in `command_service.py` so `dispatch_water_refill()` is not re-triggered after a `WATER_TIMEOUT` until reset or water level recovery. |
| [alert_service.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/alert_service.py) & [database.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/database.py) | 1. Replace unbounded `_processed_ids` set with `deque(maxlen=256)`.<br>2. Filter `get_unsent_alerts()` to recent 10-minute window and deduplicate by `(pen_id, alert_type)` to prevent bulk SMS bursts. |
| [poller.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/poller.py) & [server.py](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/paper-reviews/RPi_Backend/server.py) | Forward `dispensing`, `water_fault`, and `feed_fault` flags from ESP32 telemetry to `/api/telemetry`, and add a `/api/pens/<id>/reset-fault` endpoint (or handle `RESET` via `/api/command`). |
| [LoRa_GSM_Gateway.ino](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/Test_Firmware/LoRa_GSM_Gateway/LoRa_GSM_Gateway.ino) | Add gateway-level per-`(penId, alertType, severity)` duplicate suppression window and periodic `AT+CMGD=1,4` SIM SMS storage cleanup. |
| [app.js](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/WebsitePrototype/app.js) & [ui.js](file:///C:/Users/parra/OneDrive/Desktop/Folders/School/CPE3207L/WebsitePrototype/ui.js) | 1. Sync `pen.dispensing`, `pen.waterFault`, and `pen.feedFault` in `pollLiveTelemetry()` and `sendHardwareCommand()`.<br>2. Show live `🌾 Dispensing` indicator and real-time feed weight updates on Screen 1 and Screen 2, plus a `Reset Fault` button when an actuator safety timeout occurs. |

---

## Verification & Validation Checklist

- [ ] **Test 1 (Long Feeding Sequence > 20s):** Trigger `D 1000` (1.0 kg feed). Verify that:
  - The Feeder Module stays **Connected** on the dashboard for the entire duration (never drops after 12s).
  - The `🌾 Dispensing` badge appears and the `Feed Remaining` weight updates live every second as weight is added to the load cell.
- [ ] **Test 2 (Water Refill Timeout & Valve Lockout):** Trigger low water (`< 45%`) with the water supply dry. Verify that:
  - The valve opens for 30s, trips `[WATER_TIMEOUT]` once, closes the valve, logs **1** critical alert, and sends **1** SMS.
  - The valve **remains closed** (latched) after the 15s cooldown instead of reopening repeatedly.
  - Clicking **Reset Fault** (or pouring water above 45%) clears the latch and restores normal operation.
- [ ] **Test 3 (Ammonia & Low Water Single-Episode Alerting):** Expose MQ-135 to `22 ppm` (Warning), keep it there for 15 minutes, then raise to `27 ppm` (Critical), keep for 15 minutes, then ventilate below `18 ppm`. Verify that:
  - Exactly **1** Warning SMS is sent at `22 ppm` (no repeat every 5 minutes).
  - Exactly **1** Critical Escalation SMS is sent when crossing `25 ppm` (no repeat every 5 minutes).
  - The incident resets cleanly only after NH₃ drops below `18 ppm`.
