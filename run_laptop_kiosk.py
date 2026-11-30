#!/usr/bin/env python3
"""
===================================================================================
CPE3207L Laptop Kiosk Bridge & Dashboard Runner (With SQLite & Dynamic Multi-Pen)
===================================================================================
Connects your ESP32 directly to your Laptop via USB Serial (115200 baud),
maintains persistent SQLite storage (piggery_monitor.db), and serves
the dynamic Kiosk Dashboard UI locally at http://localhost:8000.

Features:
  - SQLite persistent database for telemetry, schedules, thresholds, alerts, overrides
  - Dynamic discovery & real-time tracking of connected Feeder Nodes (Pens)
  - Real-time Screen 1 and Screen 2 synchronization
  - Direct interactive terminal command prompt
===================================================================================
"""

import os
import re
import sys
import glob
import json
import time
import struct
import sqlite3
import subprocess
import threading
import webbrowser
from datetime import datetime
from http.server import HTTPServer, SimpleHTTPRequestHandler
import serial
import serial.tools.list_ports

PORT = 8000
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEBSITE_DIR = os.path.join(BASE_DIR, "WebsitePrototype")
DB_PATH = os.path.join(BASE_DIR, "piggery_monitor.db")

# ─────────────────────────────────────────────────────────────────────────────
# SQLite Database Layer
# ─────────────────────────────────────────────────────────────────────────────

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn

def init_db():
    """Initializes the database schema and seeds default data if empty."""
    with get_db() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS pen_config (
            pen_id                   INTEGER PRIMARY KEY,
            name                     TEXT NOT NULL,
            water_refill_threshold   INTEGER NOT NULL DEFAULT 45,
            is_connected             INTEGER NOT NULL DEFAULT 0,
            last_seen                TEXT
        );

        CREATE TABLE IF NOT EXISTS telemetry (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            pen_id        INTEGER NOT NULL,
            weight_g      REAL NOT NULL,
            water_pct     REAL NOT NULL,
            nh3_ppm       REAL NOT NULL,
            timestamp     TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );

        CREATE TABLE IF NOT EXISTS feeding_schedules (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            pen_id        INTEGER NOT NULL,
            label         TEXT NOT NULL,
            time_hour     INTEGER NOT NULL,
            time_minute   INTEGER NOT NULL,
            time_period   TEXT NOT NULL DEFAULT 'AM',
            amount_kg     REAL NOT NULL,
            enabled       INTEGER NOT NULL DEFAULT 1,
            UNIQUE(pen_id, label)
        );

        CREATE TABLE IF NOT EXISTS alerts (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            pen_id        INTEGER NOT NULL,
            alert_type    TEXT NOT NULL,
            severity      TEXT NOT NULL,
            message       TEXT NOT NULL,
            timestamp     TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );

        CREATE TABLE IF NOT EXISTS manual_overrides (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            pen_id        INTEGER NOT NULL,
            override_type TEXT NOT NULL,
            target_value  REAL NOT NULL,
            actual_value  REAL,
            timestamp     TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );

        CREATE TABLE IF NOT EXISTS feeding_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            pen_id        INTEGER NOT NULL,
            target_kg     REAL NOT NULL,
            actual_kg     REAL,
            trigger_type  TEXT NOT NULL DEFAULT 'scheduled',
            timestamp     TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
        );

        CREATE TABLE IF NOT EXISTS system_config (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """)

        # Ensure Pen 1 default configuration exists
        conn.execute("""
            INSERT OR IGNORE INTO pen_config (pen_id, name, water_refill_threshold, is_connected)
            VALUES (1, 'Pen 01', 45, 0)
        """)

        # Seed default caretaker phone number if empty
        conn.execute("""
            INSERT OR IGNORE INTO system_config (key, value)
            VALUES ('caretaker_phone', '+639063948224')
        """)

        # Seed default feeding schedules for Pen 1 if empty
        conn.execute("""
            INSERT OR IGNORE INTO feeding_schedules (pen_id, label, time_hour, time_minute, time_period, amount_kg)
            VALUES (1, 'Morning Cycle', 6, 0, 'AM', 2.0)
        """)
        conn.execute("""
            INSERT OR IGNORE INTO feeding_schedules (pen_id, label, time_hour, time_minute, time_period, amount_kg)
            VALUES (1, 'Midday Cycle', 12, 0, 'PM', 1.5)
        """)
        conn.commit()

init_db()

# ─────────────────────────────────────────────────────────────────────────────
# In-Memory Real-Time State & Multi-Pen Tracking
# ─────────────────────────────────────────────────────────────────────────────

state_lock = threading.Lock()
serial_conn = None
last_db_log_time = {}

# Active pens dictionary: pen_id -> dict
active_pens = {}

def get_or_create_pen_state(pen_id):
    """Retrieves or loads pen state from SQLite with initial values."""
    if pen_id in active_pens:
        return active_pens[pen_id]

    with get_db() as conn:
        row = conn.execute("SELECT * FROM pen_config WHERE pen_id = ?", (pen_id,)).fetchone()
        if not row:
            name = f"Pen {pen_id:02d}"
            conn.execute("INSERT INTO pen_config (pen_id, name, water_refill_threshold, is_connected) VALUES (?, ?, 45, 1)",
                         (pen_id, name))
            conn.execute("INSERT OR IGNORE INTO feeding_schedules (pen_id, label, time_hour, time_minute, time_period, amount_kg) VALUES (?, 'Morning Cycle', 6, 0, 'AM', 2.0)", (pen_id,))
            conn.execute("INSERT OR IGNORE INTO feeding_schedules (pen_id, label, time_hour, time_minute, time_period, amount_kg) VALUES (?, 'Midday Cycle', 12, 0, 'PM', 1.5)", (pen_id,))
            conn.commit()
            threshold = 45
        else:
            name = row["name"]
            threshold = row["water_refill_threshold"]

        # Fetch schedules
        sched_rows = conn.execute("SELECT * FROM feeding_schedules WHERE pen_id = ?", (pen_id,)).fetchall()
        schedules = []
        settings = {"mHour": 6, "mMin": 0, "mPer": "AM", "mAmount": 2.0, "aHour": 12, "aMin": 0, "aPer": "PM", "aAmount": 1.5}
        for s in sched_rows:
            schedules.append({
                "label": s["label"],
                "time": f"{s['time_hour']:02d}:{s['time_minute']:02d} {s['time_period']}",
                "amount": f"{s['amount_kg']:.1f} kg"
            })
            if "morning" in s["label"].lower():
                settings["mHour"] = s["time_hour"]
                settings["mMin"] = s["time_minute"]
                settings["mPer"] = s["time_period"]
                settings["mAmount"] = s["amount_kg"]
            elif "midday" in s["label"].lower() or "afternoon" in s["label"].lower():
                settings["aHour"] = s["time_hour"]
                settings["aMin"] = s["time_minute"]
                settings["aPer"] = s["time_period"]
                settings["aAmount"] = s["amount_kg"]

        # Fetch alerts
        alert_rows = conn.execute("SELECT * FROM alerts WHERE pen_id = ? ORDER BY id DESC LIMIT 10", (pen_id,)).fetchall()
        alerts = []
        for a in alert_rows:
            alerts.append({
                "time": a["timestamp"].split(" ")[-1] if " " in a["timestamp"] else a["timestamp"],
                "type": a["severity"],
                "text": a["message"]
            })
        if not alerts:
            alerts = [
                {"time": time.strftime("%I:%M %p"), "type": "status", "text": "Feeder Node online — all sensors active"}
            ]

    pen_state = {
        "pen_id": pen_id,
        "name": name,
        "feedRemaining": 0.0,
        "waterLevel": 0,
        "refilling": False,
        "dispensing": False,
        "dispensedGrams": 0.0,
        "targetGrams": 0,
        "waterFault": False,
        "feedFault": False,
        "nh3AlertActive": False,
        "waterAlertActive": False,
        "nh3": 0.0,
        "status": "Connecting...",
        "statusClass": "normal",
        "cardClass": "",
        "refillThreshold": threshold,
        "schedule": schedules if schedules else [
            {"label": "Morning Cycle", "time": "06:00 AM", "amount": "2.0 kg"},
            {"label": "Midday Cycle", "time": "12:00 PM", "amount": "1.5 kg"}
        ],
        "settings": settings,
        "alerts": alerts,
        "history": [28, 30, 32, 29, 31, 33, 30],
        "dangerZone": [20, 20, 20, 20, 20, 20, 20],
        "last_seen": time.time(),
        "is_connected": True
    }
    active_pens[pen_id] = pen_state
    return pen_state


# ─────────────────────────────────────────────────────────────────────────────
# 433 MHz LoRa-SMS Alert Transmitter (Ra-02 / SX1278 on Raspberry Pi SPI0)
# ─────────────────────────────────────────────────────────────────────────────

LORA_PIN_RST       = 25
MIN_LORA_TX_GAP_S  = 6.0
HYSTERESIS_STREAK  = 3      # Consecutive normal readings required to clear an incident latch

_lora_tx_instance  = None
_lora_tx_lock      = threading.Lock()
_last_lora_tx_time = 0.0
# State-Latched Incident Tracker:
# Key: (pen_id, category) -> {
#     "active": bool,
#     "max_severity": int (2=warning, 3=critical),
#     "first_ts": float,
#     "acknowledged": bool,
#     "normal_streak": int,
# }
_incident_state    = {}


class EmbeddedSX1278Tx:
    """SPI0 driver for Ra-02 (SX1278) @ 433.0 MHz, SF7, BW 125kHz, SyncWord 0x12."""
    def __init__(self, bus=0, device=0):
        import spidev
        try:
            subprocess.run(["pinctrl", "set", str(LORA_PIN_RST), "op", "dl"],
                           check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.05)
            subprocess.run(["pinctrl", "set", str(LORA_PIN_RST), "op", "dh"],
                           check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.05)
        except Exception:
            pass

        self.spi = spidev.SpiDev()
        self.spi.open(bus, device)
        self.spi.max_speed_hz = 5000000
        self.spi.mode = 0

        ver = self.read_reg(0x42)
        if ver != 0x12:
            self.spi.close()
            raise RuntimeError(f"SX1278 not detected on SPI{bus}.{device} (read 0x{ver:02X}, expected 0x12)")

        self.write_reg(0x01, 0x80 | 0x00)  # LoRa + Sleep
        time.sleep(0.02)
        self.write_reg(0x06, 0x6C)         # 433.0 MHz MSB (0x6C4000 = 433.000 MHz)
        self.write_reg(0x07, 0x40)         # 433.0 MHz MID (0x80 was 434.000 MHz!)
        self.write_reg(0x08, 0x00)         # 433.0 MHz LSB
        self.write_reg(0x0E, 0x00)         # FIFO TX base addr
        self.write_reg(0x0F, 0x00)         # FIFO RX base addr
        self.write_reg(0x0C, 0x23)         # LNA boost on
        self.write_reg(0x26, 0x04)         # LowDataRateOptimize Off, AgcAutoOn
        self.write_reg(0x4D, 0x84)         # PA_DAC default
        self.write_reg(0x0B, 0x2B)         # Over-current protection (100mA)
        self.write_reg(0x09, 0x8F)         # PA_BOOST +17 dBm
        self.write_reg(0x01, 0x80 | 0x01)  # LoRa + Standby
        time.sleep(0.02)
        self.write_reg(0x31, 0xC3)         # DetectionOptimize for SF7..12
        self.write_reg(0x37, 0x0A)         # DetectionThreshold for SF7..12
        self.write_reg(0x1D, 0x72)         # BW 125 kHz, CR 4/5, Explicit Header
        self.write_reg(0x1E, 0x74)         # SF7, CRC On
        self.write_reg(0x39, 0x12)         # Sync Word 0x12
        time.sleep(0.05)                   # Allow crystal & PLL to lock before first TX
        print("[LoRa INIT] SX1278 433.0 MHz (0x6C4000) Transmitter Ready on SPI0 (SyncWord 0x12)")

    def read_reg(self, addr):
        return self.spi.xfer2([addr & 0x7F, 0x00])[1]

    def write_reg(self, addr, val):
        self.spi.xfer2([addr | 0x80, val])

    def _send_single_frame(self, payload_bytes):
        self.write_reg(0x01, 0x80 | 0x01)
        self.write_reg(0x0D, 0x00)
        for b in payload_bytes:
            self.write_reg(0x00, b)
        self.write_reg(0x22, len(payload_bytes))
        self.write_reg(0x01, 0x80 | 0x03)

        start = time.time()
        while not (self.read_reg(0x12) & 0x08):
            if time.time() - start > 3.0:
                raise TimeoutError("SX1278 TX timeout waiting for TxDone IRQ")
            time.sleep(0.01)

        self.write_reg(0x12, 0xFF)
        self.write_reg(0x01, 0x80 | 0x01)

    def send_packet(self, payload_bytes, repeats=3):
        """
        Send a 3-frame burst (0.35s apart) so the ESP32 Gateway's LoRa.parsePacket()
        (which uses MODE_RX_SINGLE) never misses a single-shot alert packet.
        Once the Gateway catches Frame 1, it enters sendSmsAlert() for ~6s and
        naturally ignores the remaining burst frames.
        """
        for i in range(repeats):
            self._send_single_frame(payload_bytes)
            if i < repeats - 1:
                time.sleep(0.35)


def dispatch_lora_sms_alert(alert_id, pen_id, alert_code, severity_str, text, target_phone=None):
    """Encodes the alert packet with embedded target phone number and transmits over 433 MHz LoRa to ESP32 GSM Gateway."""
    global _lora_tx_instance, _last_lora_tx_time
    if not target_phone:
        target_phone = get_caretaker_phone()

    clean_phone = str(target_phone).strip().replace(" ", "").replace("-", "")
    if clean_phone.startswith("09") and len(clean_phone) == 11:
        clean_phone = "+63" + clean_phone[1:]
    elif not clean_phone.startswith("+") and clean_phone.startswith("63"):
        clean_phone = "+" + clean_phone
    elif not clean_phone.startswith("+") and len(clean_phone) >= 10:
        clean_phone = "+63" + clean_phone.lstrip("0")

    sev_code = 3 if str(severity_str).lower() == "critical" else (2 if str(severity_str).lower() == "warning" else 1)
    ts_unix = int(time.time())

    # Header: 11 bytes (>IBBBI)
    # Body: target phone number string in ASCII (e.g. 13 bytes: "+639063948224")
    # Total payload: 24 bytes
    phone_bytes = clean_phone.encode('ascii')
    header_bytes = struct.pack(">IBBBI", int(alert_id), int(pen_id), int(alert_code), int(sev_code), ts_unix)
    payload = header_bytes + phone_bytes
    hex_str = payload.hex().upper()

    def _tx_worker():
        global _lora_tx_instance, _last_lora_tx_time
        with _lora_tx_lock:
            elapsed = time.time() - _last_lora_tx_time
            if elapsed < MIN_LORA_TX_GAP_S:
                time.sleep(MIN_LORA_TX_GAP_S - elapsed)
            try:
                if _lora_tx_instance is None:
                    _lora_tx_instance = EmbeddedSX1278Tx()
                _lora_tx_instance.send_packet(payload, repeats=3)
                _last_lora_tx_time = time.time()
                print(f"\n>>> [LoRa-SMS DISPATCHED] Alert #{alert_id} | Pen {pen_id} | Code {alert_code} ({severity_str.upper()}) | Target: {clean_phone}")
                print(f"    Payload ({len(payload)}B): {hex_str}")
                print(f"    SMS Content: {text}\n")
            except Exception as e:
                print(f"\n[LoRa TX INFO] Could not transmit over SPI0 ({e}) — alert logged to dashboard/SQLite only.")
                _lora_tx_instance = None

    threading.Thread(target=_tx_worker, daemon=True).start()


def get_caretaker_phone():
    """Retrieves the caretaker phone number from SQLite."""
    try:
        with get_db() as conn:
            row = conn.execute("SELECT value FROM system_config WHERE key = 'caretaker_phone'").fetchone()
            if row:
                return row['value']
    except Exception:
        pass
    return "+639063948224"


def save_caretaker_phone(phone_str):
    """Saves and normalizes caretaker phone in SQLite (+63 format)."""
    clean = str(phone_str).strip().replace(" ", "").replace("-", "")
    if clean.startswith("09") and len(clean) == 11:
        clean = "+63" + clean[1:]
    elif not clean.startswith("+") and clean.startswith("63"):
        clean = "+" + clean
    elif not clean.startswith("+") and len(clean) >= 10:
        clean = "+63" + clean.lstrip("0")
    try:
        with get_db() as conn:
            conn.execute("INSERT OR REPLACE INTO system_config (key, value) VALUES ('caretaker_phone', ?)", (clean,))
            conn.commit()
    except Exception as e:
        print(f"[DB ERROR] Could not save caretaker phone: {e}")
    return clean


def dispatch_phone_update_lora(phone_str):
    """Encodes a 'PHONE:<number>' packet and transmits over 433 MHz LoRa to the ESP32 GSM Gateway."""
    global _lora_tx_instance, _last_lora_tx_time
    clean = save_caretaker_phone(phone_str)
    payload = f"PHONE:{clean}".encode('utf-8')

    def _tx_worker():
        global _lora_tx_instance, _last_lora_tx_time
        with _lora_tx_lock:
            elapsed = time.time() - _last_lora_tx_time
            if elapsed < MIN_LORA_TX_GAP_S:
                time.sleep(MIN_LORA_TX_GAP_S - elapsed)
            try:
                if _lora_tx_instance is None:
                    _lora_tx_instance = EmbeddedSX1278Tx()
                _lora_tx_instance.send_packet(payload, repeats=3)
                _last_lora_tx_time = time.time()
                print(f"\n>>> [LoRa PHONE CONFIG DISPATCHED] Caretaker Phone synced to Gateway: {clean}")
            except Exception as e:
                print(f"\n[LoRa TX INFO] Could not transmit phone update over SPI0 ({e})")
                _lora_tx_instance = None

    threading.Thread(target=_tx_worker, daemon=True).start()
    return clean


def log_status_event(pen_id, text):
    """Logs a quiet status/resolution event to SQLite & UI Alert Log without transmitting an anomaly SMS."""
    timestamp_str = time.strftime("%Y-%m-%d %H:%M:%S")
    time_display = time.strftime("%I:%M %p")
    try:
        with get_db() as conn:
            conn.execute(
                "INSERT INTO alerts (pen_id, alert_type, severity, message, timestamp) VALUES (?, 'status', 'status', ?, ?)",
                (pen_id, text, timestamp_str)
            )
            conn.commit()
    except Exception:
        pass

    if pen_id in active_pens:
        pen = active_pens[pen_id]
        if not pen["alerts"] or pen["alerts"][0]["text"] != text:
            pen["alerts"].insert(0, {
                "time": time_display,
                "type": "status",
                "text": text
            })
            if len(pen["alerts"]) > 20:
                pen["alerts"].pop()


def record_normal_reading(pen_id, category, recovery_msg=None):
    """
    Applies hysteresis clearing: requires HYSTERESIS_STREAK (3) consecutive normal readings
    before clearing an active incident latch so threshold jitter never causes SMS chatter.
    """
    key = (pen_id, category)
    inc = _incident_state.get(key)
    if not inc or not inc.get("active"):
        return

    inc["normal_streak"] = inc.get("normal_streak", 0) + 1
    if inc["normal_streak"] >= HYSTERESIS_STREAK:
        _incident_state.pop(key, None)
        if recovery_msg:
            log_status_event(pen_id, recovery_msg)
        if pen_id in active_pens:
            if category == "nh3":
                active_pens[pen_id]["nh3AlertActive"] = False
            elif category == "water":
                active_pens[pen_id]["waterAlertActive"] = False


def restore_pen_anomaly(pen_id, target):
    """
    Caretaker-confirmed resolution handler called from Dashboard 'Restore Auto-Features' buttons.
    Unlatches faults on both backend and ESP32 and logs confirmation.
    """
    target = str(target).lower().strip()
    actions = []

    with state_lock:
        pen = get_or_create_pen_state(pen_id)
        if target in ("water", "all"):
            pen["waterFault"] = False
            pen["waterAlertActive"] = False
            _incident_state.pop((pen_id, "water_timeout"), None)
            _incident_state.pop((pen_id, "water"), None)
            log_status_event(pen_id, "Caretaker confirmed water source refilled — auto-refilling restored")
            actions.append("water")

        if target in ("feed", "all"):
            pen["feedFault"] = False
            _incident_state.pop((pen_id, "feed_timeout"), None)
            log_status_event(pen_id, "Caretaker confirmed hopper refilled/cleared — scheduled feeding restored")
            actions.append("feed")

        if target in ("nh3", "air", "all"):
            inc = _incident_state.get((pen_id, "nh3"))
            if inc:
                inc["acknowledged"] = True
            pen["nh3AlertActive"] = False
            log_status_event(pen_id, "Caretaker confirmed pen cleaned/ventilated — ammonia alert acknowledged")
            actions.append("nh3")

    # Dispatch hardware unlatch command to ESP32 outside state_lock
    if target == "all":
        send_esp32_command("RESET")
    elif target == "water":
        send_esp32_command("RESTORE_WATER")
    elif target == "feed":
        send_esp32_command("RESTORE_FEED")

    return actions


def add_alert_to_pen(pen_id, alert_type, text, alert_code=None, category=None, force_lora=False, target_phone=None):
    """
    State-Latched Incident Engine:
      - Logs and dispatches EXACTLY 1 alert & 1 LoRa-SMS per anomaly episode.
      - Allows 1 immediate escalation alert/SMS if severity worsens (Warning -> Critical).
      - Suppresses all duplicate DB inserts and SMS messages while the anomaly persists.
      - Normal 'status' events log to UI/SQLite without transmitting LoRa-SMS.
    """
    if str(alert_type).lower() in ("status", "info") and not force_lora:
        log_status_event(pen_id, text)
        return

    # Infer manuscript alert code (1..12) if not explicitly provided
    if alert_code is None:
        lower_text = text.lower()
        if "ammonia" in lower_text or "nh3" in lower_text:
            alert_code = 2 if alert_type == "critical" else 1
            category = "nh3"
        elif "water" in lower_text and "timeout" in lower_text:
            alert_code = 5
            category = "water_timeout"
        elif "feed" in lower_text and ("timeout" in lower_text or "thermal" in lower_text):
            alert_code = 12
            category = "feed_timeout"
        elif "timeout" in lower_text:
            alert_code = 5
            category = "water_timeout"
        elif "water" in lower_text:
            alert_code = 4 if alert_type == "critical" else 3
            category = "water"
        elif "feed" in lower_text or "intake" in lower_text:
            alert_code = 9 if alert_type == "critical" else 6
            category = "feed"
        else:
            alert_code = 11
            category = category or f"code_{alert_code}"

    category = category or f"code_{alert_code}"
    sev_code = 3 if alert_type == "critical" else 2
    now = time.time()

    key = (pen_id, category)
    should_emit = force_lora
    if not force_lora:
        inc = _incident_state.get(key)
        if inc is None or not inc.get("active"):
            # New anomaly episode onset -> emit 1 alert + 1 SMS and latch!
            _incident_state[key] = {
                "active": True,
                "max_severity": sev_code,
                "first_ts": now,
                "acknowledged": False,
                "normal_streak": 0
            }
            should_emit = True
        elif sev_code > inc.get("max_severity", 0):
            # Severity escalated (Warning -> Critical) -> emit 1 escalation alert + 1 Critical SMS!
            inc["max_severity"] = sev_code
            inc["acknowledged"] = False
            inc["normal_streak"] = 0
            should_emit = True
        else:
            # Ongoing latched episode -> reset recovery streak and suppress duplicate DB/SMS!
            inc["normal_streak"] = 0
            should_emit = False

    if not should_emit:
        return

    timestamp_str = time.strftime("%Y-%m-%d %H:%M:%S")
    time_display = time.strftime("%I:%M %p")
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO alerts (pen_id, alert_type, severity, message, timestamp) VALUES (?, ?, ?, ?, ?)",
            (pen_id, alert_type, alert_type, text, timestamp_str)
        )
        alert_id = cur.lastrowid or int(now) % 10000
        conn.commit()

    # Use special alert_id == 999 for manual test SMS so Gateway dedup never blocks manual tests
    if force_lora:
        alert_id = 999

    if pen_id in active_pens:
        pen = active_pens[pen_id]
        if not pen["alerts"] or pen["alerts"][0]["text"] != text:
            pen["alerts"].insert(0, {
                "time": time_display,
                "type": alert_type,
                "text": text
            })
            if len(pen["alerts"]) > 20:
                pen["alerts"].pop()

    # Transmit 24-byte packet (header + phone) over 433 MHz LoRa to Outdoor ESP32 GSM Gateway
    dispatch_lora_sms_alert(alert_id, pen_id, alert_code, alert_type, text, target_phone=target_phone)


def auto_detect_esp32_port():
    """Find the most likely ESP32 USB Serial port on Linux (/dev/ttyUSB*, /dev/ttyACM*) or Windows (COM*)."""
    if sys.platform.startswith("linux"):
        linux_ports = sorted(glob.glob("/dev/ttyUSB*") + glob.glob("/dev/ttyACM*"))
        if linux_ports:
            return linux_ports[0]
    ports = list(serial.tools.list_ports.comports())
    for p in ports:
        desc = p.description.lower()
        if "cp210" in desc or "ch340" in desc or "ch910" in desc or "usb-serial" in desc or "uart" in desc or "ttyusb" in p.device.lower():
            return p.device
    if ports:
        return ports[-1].device
    return "/dev/ttyUSB0" if sys.platform.startswith("linux") else "COM7"


def send_esp32_command(cmd_str):
    """Send a command string to the ESP32 over USB Serial."""
    global serial_conn
    if serial_conn and serial_conn.is_open:
        try:
            payload = (cmd_str.strip() + "\n").encode('utf-8')
            serial_conn.write(payload)
            serial_conn.flush()
            print(f"\n>>> [SENT TO ESP32] {cmd_str.strip()}")

            # Log manual override in SQLite if applicable
            upper = cmd_str.strip().upper()
            if upper.startswith("D "):
                try:
                    grams = float(upper.split(" ")[1])
                    with get_db() as conn:
                        conn.execute("INSERT INTO manual_overrides (pen_id, override_type, target_value) VALUES (1, 'feed', ?)", (grams / 1000.0,))
                        conn.commit()
                except Exception:
                    pass
            elif upper in ["REFILL", "W FILL", "WATER REFILL", "FILL"]:
                with get_db() as conn:
                    conn.execute("INSERT INTO manual_overrides (pen_id, override_type, target_value) VALUES (1, 'water', 100.0)", ())
                    conn.commit()

            return True
        except Exception as e:
            print(f"\n[ERROR] Failed to send command: {e}")
            return False
    else:
        print("\n[ERROR] Serial port is not connected!")
        return False


def serial_reader_thread(com_port):
    """Background thread reading telemetry lines from ESP32 over USB and updating SQLite."""
    global serial_conn
    baud = 115200

    print(f"\n[SERIAL] Connecting to ESP32 on {com_port} at {baud} baud...")
    while True:
        try:
            ser = serial.Serial(com_port, baud, timeout=1.0, dsrdtr=False)
            serial_conn = ser
            print(f"[SERIAL] Connected successfully to {com_port}!")
            print("[INFO] You can type commands here at any time (e.g. 'D 100', 'REFILL', 'THRESH 45', 'SMS', 'STATUS'):\n")

            while True:
                line = ser.readline().decode('utf-8', errors='ignore').strip()
                if not line:
                    # Check for pen disconnection timeout (12 seconds)
                    now = time.time()
                    with state_lock:
                        for pid, pen in list(active_pens.items()):
                            if now - pen["last_seen"] > 12:
                                pen["is_connected"] = False
                                pen["status"] = "Disconnected"
                                pen["statusClass"] = "critical"
                    continue

                # Parse JSON telemetry from ESP32
                if line.startswith('{"telemetry":') or (line.startswith('{') and 'weight_g' in line):
                    try:
                        data = json.loads(line)
                        t = data.get("telemetry", data)
                        pen_id = int(t.get("pen_id", 1))

                        weight_g = float(t.get("weight_g", 0.0))
                        water_pct = int(float(t.get("water_pct", 0.0)))
                        nh3_ppm = float(t.get("nh3_ppm", 0.0))
                        is_refilling = bool(t.get("refilling", False))
                        is_dispensing = bool(t.get("dispensing", False))
                        dispensed_g = float(t.get("dispensed_g", 0.0))
                        target_g = int(float(t.get("target_g", 0)))
                        hw_water_fault = bool(t.get("water_fault", False))
                        hw_feed_fault = bool(t.get("feed_fault", False))

                        with state_lock:
                            pen = get_or_create_pen_state(pen_id)
                            pen["feedRemaining"] = round(weight_g / 1000.0, 2)
                            pen["waterLevel"] = water_pct
                            pen["refilling"] = is_refilling
                            pen["dispensing"] = is_dispensing
                            pen["dispensedGrams"] = round(dispensed_g, 1)
                            pen["targetGrams"] = target_g
                            if "water_fault" in t:
                                pen["waterFault"] = hw_water_fault
                            if "feed_fault" in t:
                                pen["feedFault"] = hw_feed_fault
                            pen["nh3"] = round(nh3_ppm, 1)
                            pen["last_seen"] = time.time()
                            pen["is_connected"] = True

                            # Determine status classification (incorporating active fault lockouts)
                            status_str = "Normal"
                            status_class = "normal"
                            card_class = ""

                            if pen.get("waterFault") or pen.get("feedFault"):
                                status_str = "Fault Paused"
                                status_class = "critical"
                                card_class = "critical"
                            elif water_pct < 30 or nh3_ppm >= 25.0:
                                status_str = "Critical"
                                status_class = "critical"
                                card_class = "critical"
                            elif water_pct < pen["refillThreshold"] or nh3_ppm >= 20.0:
                                status_str = "Warning"
                                status_class = "warning"
                                card_class = "warning"

                            pen["status"] = status_str
                            pen["statusClass"] = status_class
                            pen["cardClass"] = card_class

                            # State-Latched Alert Generation & Hysteresis Recovery (Section7.tex)
                            # 1. Water Level
                            if water_pct < 30:
                                add_alert_to_pen(pen_id, "critical", f"Critical low water level ({water_pct}%) detected!", alert_code=4, category="water")
                            elif water_pct < pen["refillThreshold"]:
                                add_alert_to_pen(pen_id, "warning", f"Water level ({water_pct}%) below refill threshold ({pen['refillThreshold']}%)", alert_code=3, category="water")
                            elif water_pct >= min(98, pen["refillThreshold"] + 3):
                                record_normal_reading(pen_id, "water", recovery_msg=f"Water level restored to {water_pct}% (normal)")

                            water_inc = _incident_state.get((pen_id, "water"))
                            pen["waterAlertActive"] = bool(water_inc and water_inc.get("active") and not water_inc.get("acknowledged"))

                            # 2. Ammonia / Air Quality (NH3) with 2.0 ppm hysteresis deadband (<= 18.0 ppm clears latch)
                            if nh3_ppm >= 25.0:
                                add_alert_to_pen(pen_id, "critical", f"High Ammonia ({nh3_ppm:.1f} ppm) exceeded safe threshold (25 ppm)!", alert_code=2, category="nh3")
                            elif nh3_ppm >= 20.0:
                                add_alert_to_pen(pen_id, "warning", f"Ammonia level ({nh3_ppm:.1f} ppm) approaching critical limit", alert_code=1, category="nh3")
                            elif nh3_ppm <= 18.0:
                                record_normal_reading(pen_id, "nh3", recovery_msg=f"Ammonia level returned to normal ({nh3_ppm:.1f} ppm)")

                            nh3_inc = _incident_state.get((pen_id, "nh3"))
                            pen["nh3AlertActive"] = bool(nh3_inc and nh3_inc.get("active") and not nh3_inc.get("acknowledged"))

                            # Periodic SQLite telemetry persistence (every 3 seconds per pen)
                            now_sec = time.time()
                            if now_sec - last_db_log_time.get(pen_id, 0) >= 3.0:
                                last_db_log_time[pen_id] = now_sec
                                try:
                                    with get_db() as conn:
                                        conn.execute(
                                            "INSERT INTO telemetry (pen_id, weight_g, water_pct, nh3_ppm) VALUES (?, ?, ?, ?)",
                                            (pen_id, weight_g, water_pct, nh3_ppm)
                                        )
                                        conn.execute(
                                            "UPDATE pen_config SET is_connected = 1, last_seen = datetime('now','localtime') WHERE pen_id = ?",
                                            (pen_id,)
                                        )
                                        conn.commit()
                                except Exception:
                                    pass

                    except Exception:
                        pass
                else:
                    # Print raw hardware messages (actuators, auto-refill triggers, logs)
                    print(f"[ESP32] {line}")
                    line_upper = line.upper()

                    # Keep Pen 1 alive on ANY valid serial line from ESP32 so actuation never triggers false disconnect!
                    with state_lock:
                        p = get_or_create_pen_state(1)
                        p["last_seen"] = time.time()
                        p["is_connected"] = True

                    # Real-time water refill progress parsing from hardware lines
                    if "[REFILLING]" in line_upper and "CURRENT LEVEL:" in line_upper:
                        try:
                            m = re.search(r"CURRENT LEVEL:\s*([\d\.]+)\s*%", line_upper)
                            if m:
                                live_pct = int(float(m.group(1)))
                                with state_lock:
                                    p = get_or_create_pen_state(1)
                                    p["waterLevel"] = live_pct
                                    p["refilling"] = True
                        except Exception:
                            pass
                    elif "[REFILL SUMMARY]" in line_upper or "CONFIRMED 100% FULL" in line_upper:
                        with state_lock:
                            p = get_or_create_pen_state(1)
                            p["refilling"] = False
                            if "CONFIRMED 100% FULL" in line_upper:
                                p["waterLevel"] = 100
                                p["waterFault"] = False
                                _incident_state.pop((1, "water_timeout"), None)

                    # Real-time feed dispensing progress parsing (fallback alongside JSON telemetry)
                    if "[DISPENSING]" in line_upper and "DELIVERED:" in line_upper:
                        try:
                            m = re.search(r"DELIVERED:\s*([\d\.]+)\s*G\s*/\s*([\d\.]+)\s*G.*TROUGH:\s*([\d\.]+)\s*G", line_upper)
                            if m:
                                deliv_g = float(m.group(1))
                                targ_g = int(float(m.group(2)))
                                trough_g = float(m.group(3))
                                with state_lock:
                                    p = get_or_create_pen_state(1)
                                    p["feedRemaining"] = round(trough_g / 1000.0, 2)
                                    p["dispensedGrams"] = round(deliv_g, 1)
                                    p["targetGrams"] = targ_g
                                    p["dispensing"] = True
                        except Exception:
                            pass
                    elif "[DISPENSE SUMMARY]" in line_upper or "[STEPPER] MOTION COMPLETED" in line_upper:
                        with state_lock:
                            p = get_or_create_pen_state(1)
                            p["dispensing"] = False
                    elif "[STEPPER] STEPPING:" in line_upper:
                        with state_lock:
                            p = get_or_create_pen_state(1)
                            p["dispensing"] = True

                    # Fault recovery notifications from ESP32
                    if "[FAULT_RESTORED]" in line_upper:
                        with state_lock:
                            p = get_or_create_pen_state(1)
                            if "WATER" in line_upper:
                                p["waterFault"] = False
                                _incident_state.pop((1, "water_timeout"), None)
                                _incident_state.pop((1, "water"), None)
                            if "FEED" in line_upper:
                                p["feedFault"] = False
                                _incident_state.pop((1, "feed_timeout"), None)

                    # Hardware Stall Timeouts -> Latch Fault & Emit EXACTLY 1 Alert + 1 SMS (force_lora=False!)
                    if "WATER_TIMEOUT" in line_upper or ("TIMEOUT" in line_upper and "WATER" in line_upper):
                        with state_lock:
                            p = get_or_create_pen_state(1)
                            p["refilling"] = False
                            p["waterFault"] = True
                            p["status"] = "Fault Paused"
                            p["statusClass"] = "critical"
                            p["cardClass"] = "critical"
                            add_alert_to_pen(1, "critical", "Water Refill Stall Timeout (No level rise). Auto-refilling PAUSED — check water source.", alert_code=5, category="water_timeout", force_lora=False)
                    elif "FEED" in line_upper and ("TIMEOUT" in line_upper or "THERMAL" in line_upper or "AUTO-CLOSED" in line_upper):
                        with state_lock:
                            p = get_or_create_pen_state(1)
                            p["dispensing"] = False
                            p["feedFault"] = True
                            p["status"] = "Fault Paused"
                            p["statusClass"] = "critical"
                            p["cardClass"] = "critical"
                            add_alert_to_pen(1, "critical", "Feed Dispensing Stall Timeout (No weight increase). Auto-feeding PAUSED — check hopper.", alert_code=12, category="feed_timeout", force_lora=False)

        except serial.SerialException as e:
            print(f"[SERIAL WARN] {com_port} disconnected or unavailable. Retrying in 2s...")
            with state_lock:
                for pid, pen in active_pens.items():
                    pen["is_connected"] = False
                    pen["status"] = "Disconnected"
                    pen["statusClass"] = "critical"
            time.sleep(2.0)
        except Exception as e:
            print(f"[SERIAL ERROR] {e}")
            time.sleep(2.0)


def terminal_input_thread():
    """Allows typing commands directly into the terminal window."""
    time.sleep(1.5)
    while True:
        try:
            cmd = input().strip()
            if not cmd:
                continue
            upper = cmd.upper()
            if upper == "SMS" or upper.startswith("ALERT"):
                parts = upper.split()
                code = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 2
                sev = "critical" if code in (2, 4, 5, 9, 11) else "warning"
                with state_lock:
                    add_alert_to_pen(1, sev, f"Manual Test Alert (Code {code}) triggered from Raspberry Pi terminal", alert_code=code, category=f"test_{code}", force_lora=True)
            elif upper.startswith("PHONE ") or upper.startswith("PHONE:"):
                raw_num = cmd.split(None, 1)[1] if " " in cmd else cmd.split(":", 1)[1]
                synced = dispatch_phone_update_lora(raw_num)
                print(f"[CONFIG] Caretaker phone number set to: {synced} (Syncing over LoRa...)")
            else:
                send_esp32_command(cmd)
        except (EOFError, KeyboardInterrupt):
            break
        except Exception:
            pass


# ─────────────────────────────────────────────────────────────────────────────
# Automated Feeding Program Scheduler Background Thread
# ─────────────────────────────────────────────────────────────────────────────

_fired_schedules = {}  # (pen_id, label, date_str) -> bool


def feeding_scheduler_thread():
    """Background daemon thread checking feeding schedules every 5s against system wall-clock time."""
    print("[SCHEDULER] Automated feeding scheduler active — monitoring feeding schedules...")
    while True:
        try:
            time.sleep(5.0)
            now = datetime.now()
            curr_h24 = now.hour
            curr_m = now.minute
            today_str = now.strftime("%Y-%m-%d")

            # Prune old days from fired tracking
            expired_keys = [k for k in list(_fired_schedules.keys()) if k[2] != today_str]
            for k in expired_keys:
                _fired_schedules.pop(k, None)

            # Query all feeding schedules from SQLite
            schedules_to_check = []
            try:
                with get_db() as conn:
                    rows = conn.execute(
                        "SELECT pen_id, label, time_hour, time_minute, time_period, amount_kg FROM feeding_schedules"
                    ).fetchall()
                    for r in rows:
                        schedules_to_check.append(dict(r))
            except Exception:
                continue

            for s in schedules_to_check:
                pen_id = int(s["pen_id"])
                label = str(s["label"])
                th = int(s["time_hour"])
                tm = int(s["time_minute"])
                per = str(s.get("time_period", "AM")).upper().strip()
                amt_kg = float(s["amount_kg"])

                # Standard 12h to 24h conversion
                if per == "PM":
                    h24 = 12 if th == 12 else th + 12
                else:
                    h24 = 0 if th == 12 else th

                if h24 == curr_h24 and tm == curr_m:
                    fire_key = (pen_id, label, today_str)
                    if fire_key not in _fired_schedules:
                        # Respect active Feed Fault Lockout — do not cycle auger while hopper is empty/jammed
                        with state_lock:
                            pen_faulted = bool(active_pens.get(pen_id, {}).get("feedFault", False))
                        if pen_faulted:
                            _fired_schedules[fire_key] = True
                            print(f"\n[SCHEDULER] Skipping scheduled feeding ({label}) for Pen {pen_id} — Feed Fault Lockout is active!\n")
                            with state_lock:
                                log_status_event(pen_id, f"Scheduled feeding ({label}) skipped — auto-feeding paused until hopper is restored")
                            continue

                        _fired_schedules[fire_key] = True
                        grams = int(round(amt_kg * 1000))
                        time_str = now.strftime("%I:%M %p")
                        print("\n==================================================================")
                        print(f"⏰ [SCHEDULED FEEDING] Due now for Pen {pen_id} ({label})")
                        print(f"   Target: {amt_kg:.1f} kg ({grams} g) at {time_str}")
                        print(f"   Dispatching hardware command 'DS {grams}' to ESP32...")
                        print("==================================================================\n")

                        # Send scheduled dispense command ('DS') to physical ESP32
                        send_esp32_command(f"DS {grams}")

                        # Log quiet status event to UI/SQLite (no anomaly SMS sent for routine feeding)
                        with state_lock:
                            log_status_event(
                                pen_id,
                                f"Scheduled feeding ({label}) executed: {amt_kg:.1f} kg ({grams}g) dispensed"
                            )

                        # Record in feeding_events SQLite table
                        try:
                            with get_db() as conn:
                                conn.execute(
                                    "INSERT INTO feeding_events (pen_id, target_kg, actual_kg, trigger_type, timestamp) VALUES (?, ?, ?, 'scheduled', datetime('now','localtime'))",
                                    (pen_id, amt_kg, amt_kg)
                                )
                                conn.commit()
                        except Exception:
                            pass
        except Exception as ex:
            print(f"[SCHEDULER ERROR] {ex}")
            time.sleep(2.0)


# ─────────────────────────────────────────────────────────────────────────────
# HTTP REST API & Static File Server
# ─────────────────────────────────────────────────────────────────────────────

class KioskRequestHandler(SimpleHTTPRequestHandler):
    """Serves the WebsitePrototype frontend and full REST API endpoints."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=WEBSITE_DIR, **kwargs)

    def end_headers(self):
        self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
        super().end_headers()

    def do_GET(self):
        # 1. Full Multi-Pen State & Discovery Endpoint
        if self.path == '/api/pens':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()

            with state_lock:
                # Filter only currently connected pens (or recently seen)
                connected = {str(k): v for k, v in active_pens.items() if v.get("is_connected", False)}
                payload = json.dumps({
                    "pens": connected,
                    "connected_count": len(connected)
                })
            self.wfile.write(payload.encode('utf-8'))

        # 2. Fast 1-second Telemetry Endpoint
        elif self.path == '/api/telemetry':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()

            with state_lock:
                connected = {str(k): v for k, v in active_pens.items() if v.get("is_connected", False)}
                primary = active_pens.get(1, {
                    "pen_id": 1,
                    "feedRemaining": 0.0,
                    "waterLevel": 0,
                    "nh3": 0.0,
                    "status": "Searching for Feeder Nodes...",
                    "statusClass": "normal",
                    "last_updated": time.strftime("%H:%M:%S")
                })
                telemetry_payload = {
                    "pen_id": primary.get("pen_id", 1),
                    "feedRemaining": primary.get("feedRemaining", 0.0),
                    "waterLevel": primary.get("waterLevel", 0),
                    "nh3": primary.get("nh3", 0.0),
                    "status": primary.get("status", "Normal"),
                    "statusClass": primary.get("statusClass", "normal"),
                    "last_updated": time.strftime("%H:%M:%S"),
                    "connected_pens": list(connected.keys()),
                    "pens": connected
                }
                payload = json.dumps(telemetry_payload)
            self.wfile.write(payload.encode('utf-8'))

        # 3. Caretaker Phone Settings Endpoint
        elif self.path == '/api/settings/caretaker':
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            phone = get_caretaker_phone()
            self.wfile.write(json.dumps({
                "phone": phone,
                "carrier": "Air780E LTE Cat-1 (Active)",
                "rf_band": "433.0 MHz LoRa (SX1278)"
            }).encode('utf-8'))

        # 4. Static Web Assets
        else:
            super().do_GET()

    def do_POST(self):
        content_len = int(self.headers.get('Content-Length', 0))
        post_body = self.rfile.read(content_len).decode('utf-8') if content_len > 0 else "{}"
        try:
            body = json.loads(post_body)
        except Exception:
            body = {}

        # 1. Update Feeding Program Schedule: POST /api/pens/<id>/schedule
        if '/schedule' in self.path:
            parts = self.path.strip('/').split('/')
            pen_id = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 1
            settings = body.get("settings", {})
            if settings:
                m_hour = settings.get("mHour", 6)
                m_min = settings.get("mMin", 0)
                m_per = settings.get("mPer", "AM")
                m_amt = float(settings.get("mAmount", 2.0))

                a_hour = settings.get("aHour", 12)
                a_min = settings.get("aMin", 0)
                a_per = settings.get("aPer", "PM")
                a_amt = float(settings.get("aAmount", 1.5))

                with get_db() as conn:
                    conn.execute("""
                        INSERT INTO feeding_schedules (pen_id, label, time_hour, time_minute, time_period, amount_kg)
                        VALUES (?, 'Morning Cycle', ?, ?, ?, ?)
                        ON CONFLICT(pen_id, label) DO UPDATE SET
                            time_hour = excluded.time_hour,
                            time_minute = excluded.time_minute,
                            time_period = excluded.time_period,
                            amount_kg = excluded.amount_kg
                    """, (pen_id, m_hour, m_min, m_per, m_amt))

                    conn.execute("""
                        INSERT INTO feeding_schedules (pen_id, label, time_hour, time_minute, time_period, amount_kg)
                        VALUES (?, 'Midday Cycle', ?, ?, ?, ?)
                        ON CONFLICT(pen_id, label) DO UPDATE SET
                            time_hour = excluded.time_hour,
                            time_minute = excluded.time_minute,
                            time_period = excluded.time_period,
                            amount_kg = excluded.amount_kg
                    """, (pen_id, a_hour, a_min, a_per, a_amt))
                    conn.commit()

                with state_lock:
                    if pen_id in active_pens:
                        active_pens[pen_id]["settings"] = settings
                        active_pens[pen_id]["schedule"] = [
                            {"label": "Morning Cycle", "time": f"{m_hour:02d}:{m_min:02d} {m_per}", "amount": f"{m_amt:.1f} kg"},
                            {"label": "Midday Cycle", "time": f"{a_hour:02d}:{a_min:02d} {a_per}", "amount": f"{a_amt:.1f} kg"}
                        ]
                # Reset fired status for this pen so newly updated schedule time can fire immediately
                keys_to_clear = [k for k in list(_fired_schedules.keys()) if k[0] == pen_id]
                for k in keys_to_clear:
                    _fired_schedules.pop(k, None)

                print(f"[DB] Feeding schedule for Pen {pen_id:02d} saved to SQLite: Morning={m_amt}kg, Midday={a_amt}kg")

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(b'{"status":"saved"}')

        # 2. Update Water Refill Threshold: POST /api/pens/<id>/threshold
        elif '/threshold' in self.path:
            parts = self.path.strip('/').split('/')
            pen_id = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 1
            threshold = int(body.get("threshold", 45))

            with get_db() as conn:
                conn.execute("UPDATE pen_config SET water_refill_threshold = ? WHERE pen_id = ?", (threshold, pen_id))
                conn.commit()

            with state_lock:
                if pen_id in active_pens:
                    active_pens[pen_id]["refillThreshold"] = threshold

            # Dispatch threshold configuration to ESP32 over serial
            send_esp32_command(f"THRESH {threshold}")
            print(f"[DB] Water refill threshold for Pen {pen_id:02d} saved to SQLite: {threshold}%")

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(b'{"status":"saved"}')

        # 2.5. Caretaker Fault / Anomaly Restoration: POST /api/pens/<id>/restore
        elif '/restore' in self.path:
            parts = self.path.strip('/').split('/')
            pen_id = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 1
            target = str(body.get("target", "all")).lower().strip()
            restored = restore_pen_anomaly(pen_id, target)
            print(f"\n[DASHBOARD RESTORE] Pen {pen_id:02d} anomaly restored by caretaker: target={target} -> {restored}")

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(json.dumps({"status": "restored", "pen_id": pen_id, "restored": restored}).encode('utf-8'))

        # 3. Direct Actuator Hardware Command: POST /api/command
        elif self.path.startswith('/api/command'):
            command_str = body.get("command", "")
            if command_str:
                print(f"\n[DASHBOARD BUTTON CLICK] Sending command: {command_str}")
                send_esp32_command(command_str)

            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(b'{"status":"ok"}')

        # 4. Caretaker Settings Update: POST /api/settings/caretaker
        elif '/settings/caretaker' in self.path:
            phone_val = str(body.get("phone", "")).strip()
            if phone_val:
                saved_num = dispatch_phone_update_lora(phone_val)
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(json.dumps({"status": "saved", "phone": saved_num}).encode('utf-8'))
            else:
                self.send_response(400)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Access-Control-Allow-Origin', '*')
                self.end_headers()
                self.wfile.write(b'{"error":"Missing phone number"}')

        # 5. Manual Test SMS Alert: POST /api/alerts/test
        elif '/alerts/test' in self.path:
            raw_phone = str(body.get("phone", "")).strip()
            if raw_phone:
                target_phone = save_caretaker_phone(raw_phone)
            else:
                target_phone = get_caretaker_phone()

            with state_lock:
                add_alert_to_pen(1, "critical", f"Manual Test Alert triggered from Dashboard to {target_phone}", alert_code=2, category="test_sms", force_lora=True, target_phone=target_phone)
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.end_headers()
            self.wfile.write(json.dumps({"status": "dispatched", "phone": target_phone}).encode('utf-8'))
        else:
            self.send_error(404)

    def log_message(self, format, *args):
        # Suppress repetitive GET polling logs from cluttering terminal
        msg = args[0] if args else ""
        if "GET /api/telemetry" in msg or "GET /api/pens" in msg:
            return
        super().log_message(format, *args)


def main():
    if len(sys.argv) > 1:
        target_port = sys.argv[1]
    else:
        target_port = auto_detect_esp32_port()

    print("==================================================================")
    print("   CPE3207L Swine Feeder Kiosk Dashboard (Laptop Runner)         ")
    print("==================================================================")
    print(f" Web Dashboard URL : http://localhost:{PORT}")
    print(f" Target Serial Port: {target_port}")
    print(f" SQLite Database   : {DB_PATH}")
    print("==================================================================")
    print(" QUICK TERMINAL COMMANDS (Type anytime):")
    print("   D 100     -> Dispense 100g Feed (Gate -> Stepper -> Gate Close)")
    print("   REFILL    -> Closed-Loop Refill to 100% (Closes when full)")
    print("   THRESH 45 -> Set auto-refill threshold % (e.g. 45%)")
    print("   AUTO ON   -> Enable automated background refilling")
    print("   AUTO OFF  -> Disable automated background refilling")
    print("   1 / 0     -> Open / Close Feed Gate Solenoid")
    print("   W 1/0     -> Open / Close Water Solenoid Valve")
    print("   S 800     -> Step Auger Stepper 800 steps")
    print("   STATUS    -> Print Hardware States")
    print("==================================================================\n")

    # Start Serial Background Thread
    ser_thread = threading.Thread(target=serial_reader_thread, args=(target_port,), daemon=True)
    ser_thread.start()

    # Start Automated Feeding Scheduler Background Thread
    sched_thread = threading.Thread(target=feeding_scheduler_thread, daemon=True)
    sched_thread.start()

    # Start Terminal Input Thread
    input_thread = threading.Thread(target=terminal_input_thread, daemon=True)
    input_thread.start()

    # Automatically open browser after 1 second
    threading.Timer(1.2, lambda: webbrowser.open(f"http://localhost:{PORT}")).start()

    # Start HTTP Server
    server = HTTPServer(('0.0.0.0', PORT), KioskRequestHandler)
    print(f"[SERVER] Kiosk Web Server running at http://localhost:{PORT}/")
    print("[SERVER] Press Ctrl+C to stop.\n")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[SERVER] Stopping Kiosk Bridge Server. Goodbye!")
        server.server_close()


if __name__ == '__main__':
    main()
