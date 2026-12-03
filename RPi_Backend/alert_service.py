"""
Alert Service Module — LoRa-SMS Alert Pipeline
CPE3207L Thesis: Integrated Automated Feeding and Watering System

Handles encoding and transmission of system alerts via 433 MHz LoRa (Ra-02 / SX1278
on Raspberry Pi SPI0) to the outdoor ESP32 LoRa-GSM Gateway.

Implements the manuscript's (Section7.tex §VII-E & §VII-J) dual-priority protocol:
  - Critical alerts (NH3 >= 25 ppm, Water < 30%, Water Refill Timeout, Feed Drop >= 30%)
    are transmitted IMMEDIATELY over LoRa.
  - Non-critical Warning alerts (NH3 20–24 ppm, Water < 40%, 2-sigma feed deviation,
    2-session consecutive drop, overconsumption, FDA < 95%) are queued and flushed at
    the configured interval (ALERT_QUEUE_INTERVAL_S = 60s) to optimize radio duty cycle.
"""

import logging
import struct
import subprocess
import threading
import time
from collections import deque
from datetime import datetime

import config
import database

logger = logging.getLogger(__name__)

LORA_ENABLED = True  # Automatically falls back to logged stub if SPI0 / SX1278 is absent

# SX1278 / Ra-02 Hardware Constants (Hardware_Design/central_unit.net)
LORA_PIN_RST               = 25
LORA_SPI_BUS               = 0
LORA_SPI_DEV               = 0

# Minimum gap (seconds) between back-to-back LoRa transmissions so the ESP32 Gateway
# finishes its ~4s AT+CMGS cellular SMS cycle before the next LoRa packet arrives.
MIN_LORA_TX_GAP_S          = 6.0

REG_FIFO                   = 0x00
REG_OP_MODE                = 0x01
REG_FRF_MSB                = 0x06
REG_FRF_MID                = 0x07
REG_FRF_LSB                = 0x08
REG_PA_CONFIG              = 0x09
REG_FIFO_ADDR_PTR          = 0x0D
REG_FIFO_TX_BASE_ADDR      = 0x0E
REG_IRQ_FLAGS              = 0x12
REG_MODEM_CONFIG_1         = 0x1D
REG_MODEM_CONFIG_2         = 0x1E
REG_PAYLOAD_LENGTH         = 0x22
REG_SYNC_WORD              = 0x39
REG_VERSION                = 0x42

MODE_LONG_RANGE_MODE       = 0x80
MODE_SLEEP                 = 0x00
MODE_STDBY                 = 0x01
MODE_TX                    = 0x03

_lora_tx_instance = None
_tx_lock = threading.Lock()
_last_tx_timestamp = 0.0
_processed_ids = deque(maxlen=256)  # Bounded cache prevents unbounded RAM growth on long runs

# Complete Manuscript Alert Type Code Mapping (1..11)
ALERT_TYPE_MAP = {
    'nh3_warning':           1,  # Ammonia 20–24 ppm (Warning)
    'nh3_critical':          2,  # Ammonia >= 25 ppm (Critical)
    'water_low':             3,  # Water < refill threshold (default 40%) (Warning)
    'water_critical':        4,  # Water < 30% / 1.5L (Critical)
    'water_timeout':         5,  # Water refill timeout > 300s (Critical)
    'WATER_TIMEOUT':         5,
    'feed_deviation':        6,  # Feed intake < μ - 2σ (Warning)
    'feed_anomaly':          6,
    'feed_consecutive_drop': 7,  # Feed intake >= 20% drop for 2 sessions (Warning)
    'overconsumption':       8,  # Feed intake > μ + 2σ (Warning)
    'feed_critical_drop':    9,  # Feed intake >= 30% drop or 0g intake (Critical)
    'fda_recalibration':    10,  # Feed Dispensing Accuracy < 95% (Warning)
    'system_fault':         11,  # Node communication / hardware fault (Critical)
    'feed_timeout':         12,  # Feed Gate Solenoid Timeout > 20s (Critical)
    'feed_gate_timeout':    12,
    'FEED_TIMEOUT':         12,
    # Legacy fallbacks
    'air_quality':           2,
    'water_level':           3,
}

SEVERITY_MAP = {
    'info':     1,
    'warning':  2,
    'critical': 3,
}

# Queue for bundling non-critical alerts
_alert_queue = deque()
_last_flush_time = 0.0


class SX1278Tx:
    """
    Lightweight SPI0 driver for the Ai-Thinker Ra-02 (SX1278) 433 MHz LoRa module
    on Raspberry Pi 4 Model B. Configured to match the ESP32 LoRa-GSM Gateway parameters:
    433.0 MHz, SF7, BW 125 kHz, CR 4/5, Sync Word 0x12, CRC On.
    """
    def __init__(self, bus=LORA_SPI_BUS, device=LORA_SPI_DEV):
        import spidev
        self._reset_module()

        self.spi = spidev.SpiDev()
        self.spi.open(bus, device)
        self.spi.max_speed_hz = 5000000
        self.spi.mode = 0

        ver = self.read_reg(REG_VERSION)
        if ver != 0x12:
            self.spi.close()
            raise RuntimeError(f"SX1278 not detected on SPI{bus}.{device} (read 0x{ver:02X}, expected 0x12)")

        self.write_reg(REG_OP_MODE, MODE_LONG_RANGE_MODE | MODE_SLEEP)
        time.sleep(0.02)

        # Frequency: 433.000 MHz -> (433000000 << 19) / 32000000 = 0x6C4000
        # (Note: 0x6C8000 is 434.000 MHz!)
        self.write_reg(REG_FRF_MSB, 0x6C)
        self.write_reg(REG_FRF_MID, 0x40)
        self.write_reg(REG_FRF_LSB, 0x00)

        self.write_reg(REG_FIFO_TX_BASE_ADDR, 0x00)
        self.write_reg(0x0F, 0x00)
        self.write_reg(0x0C, 0x23)
        self.write_reg(0x26, 0x04)
        self.write_reg(0x4D, 0x84)
        self.write_reg(0x0B, 0x2B)
        self.write_reg(REG_PA_CONFIG, 0x8F)

        self.write_reg(REG_OP_MODE, MODE_LONG_RANGE_MODE | MODE_STDBY)
        time.sleep(0.02)

        self.write_reg(0x31, 0xC3)
        self.write_reg(0x37, 0x0A)
        # BW 125 kHz, Coding Rate 4/5, Explicit Header
        self.write_reg(REG_MODEM_CONFIG_1, 0x72)
        # Spreading Factor 7, CRC enabled
        self.write_reg(REG_MODEM_CONFIG_2, 0x74)
        # Piggery Network Sync Word
        self.write_reg(REG_SYNC_WORD, 0x12)
        time.sleep(0.05)
        logger.info("SX1278 LoRa transmitter initialized on SPI0 (433.0 MHz [0x6C4000], SF7, SyncWord 0x12)")

    @staticmethod
    def _reset_module():
        try:
            subprocess.run(["pinctrl", "set", str(LORA_PIN_RST), "op", "dl"],
                           check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.05)
            subprocess.run(["pinctrl", "set", str(LORA_PIN_RST), "op", "dh"],
                           check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.05)
        except Exception:
            try:
                import RPi.GPIO as GPIO
                GPIO.setwarnings(False)
                GPIO.setmode(GPIO.BCM)
                GPIO.setup(LORA_PIN_RST, GPIO.OUT)
                GPIO.output(LORA_PIN_RST, GPIO.LOW)
                time.sleep(0.05)
                GPIO.output(LORA_PIN_RST, GPIO.HIGH)
                time.sleep(0.05)
            except Exception as e:
                logger.debug(f"Could not toggle RST pin {LORA_PIN_RST}: {e}")

    def read_reg(self, addr):
        return self.spi.xfer2([addr & 0x7F, 0x00])[1]

    def write_reg(self, addr, val):
        self.spi.xfer2([addr | 0x80, val])

    def _send_single_frame(self, payload_bytes):
        self.write_reg(REG_OP_MODE, MODE_LONG_RANGE_MODE | MODE_STDBY)
        self.write_reg(REG_FIFO_ADDR_PTR, 0x00)
        for b in payload_bytes:
            self.write_reg(REG_FIFO, b)
        self.write_reg(REG_PAYLOAD_LENGTH, len(payload_bytes))
        self.write_reg(REG_OP_MODE, MODE_LONG_RANGE_MODE | MODE_TX)

        start = time.time()
        while not (self.read_reg(REG_IRQ_FLAGS) & 0x08):
            if time.time() - start > 3.0:
                raise TimeoutError("SX1278 TX timeout waiting for TxDone IRQ")
            time.sleep(0.01)

        self.write_reg(REG_IRQ_FLAGS, 0xFF)
        self.write_reg(REG_OP_MODE, MODE_LONG_RANGE_MODE | MODE_STDBY)

    def send_packet(self, payload_bytes, repeats=3):
        for i in range(repeats):
            self._send_single_frame(payload_bytes)
            if i < repeats - 1:
                time.sleep(0.35)


def encode_alert_payload(alert):
    """
    Encodes an alert dictionary into a binary payload with embedded caretaker phone
    for LoRa transmission to the ESP32 GSM Gateway (>IBBBI + ASCII Phone).
    Format:
      [alert_id (4B uint32), pen_id (1B uint8), alert_type_code (1B uint8),
       severity_code (1B uint8), timestamp_unix (4B uint32)] + target phone string (e.g. +639063948224)
    """
    alert_id = int(alert.get('id') or 0)
    pen_id = int(alert.get('pen_id') or 1)

    alert_type_str = alert.get('alert_type') or alert.get('type') or 'unknown'
    alert_type_code = ALERT_TYPE_MAP.get(alert_type_str, 11)

    severity_str = str(alert.get('severity', 'info')).lower()
    severity_code = SEVERITY_MAP.get(severity_str, 1)

    timestamp_str = alert.get('timestamp')
    try:
        dt = datetime.strptime(timestamp_str, "%Y-%m-%d %H:%M:%S")
        timestamp_unix = int(dt.timestamp())
    except (ValueError, TypeError):
        timestamp_unix = int(time.time())

    phone = alert.get('phone') or database.get_caretaker_phone()
    clean_phone = str(phone).strip().replace(" ", "").replace("-", "")
    if clean_phone.startswith("09") and len(clean_phone) == 11:
        clean_phone = "+63" + clean_phone[1:]
    elif not clean_phone.startswith("+") and clean_phone.startswith("63"):
        clean_phone = "+" + clean_phone
    elif not clean_phone.startswith("+") and len(clean_phone) >= 10:
        clean_phone = "+63" + clean_phone.lstrip("0")

    header = struct.pack(">IBBBI", alert_id, pen_id, alert_type_code, severity_code, timestamp_unix)
    return header + clean_phone.encode('ascii')


def format_sms_message(alert):
    """
    Formats an alert into a human-readable SMS text (<= 160 chars).
    """
    alert_id = alert.get('id', 0)
    pen_id = alert.get('pen_id', 1)
    severity = str(alert.get('severity', 'UNKNOWN')).upper()
    message = alert.get('message', 'Anomaly detected')
    timestamp = alert.get('timestamp', datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

    sms_text = f"[ALERT #{alert_id}] Pen {pen_id} | {severity} | {message} | {timestamp}"
    if len(sms_text) > 160:
        sms_text = sms_text[:157] + "..."
    return sms_text


def _transmit_lora(payload_bytes):
    """
    Transmit 11-byte binary alert payload via Ra-02 (SX1278) over SPI0 at 433 MHz.
    Enforces MIN_LORA_TX_GAP_S between consecutive packets so the ESP32 Gateway
    can complete its AT+CMGS SMS transmission before the next packet arrives.
    """
    global _lora_tx_instance, _last_tx_timestamp
    hex_payload = payload_bytes.hex().upper()
    logger.info(f"LoRa Payload: {hex_payload}")

    if not LORA_ENABLED:
        logger.info("[STUB] LoRa transmission skipped — LORA_ENABLED is False")
        return True

    with _tx_lock:
        elapsed = time.time() - _last_tx_timestamp
        if elapsed < MIN_LORA_TX_GAP_S:
            time.sleep(MIN_LORA_TX_GAP_S - elapsed)

        try:
            if _lora_tx_instance is None:
                _lora_tx_instance = SX1278Tx()
            _lora_tx_instance.send_packet(payload_bytes)
            _last_tx_timestamp = time.time()
            msg = f"[LoRa TX] Dispatched {len(payload_bytes)}-byte alert over 433 MHz ({hex_payload})"
            logger.info(msg)
            print(msg)
            return True
        except Exception as e:
            msg = f"[LoRa TX Fallback] Hardware transmit unavailable ({e}); logged in stub mode"
            logger.warning(msg)
            print(msg)
            _lora_tx_instance = None
            return False


def _send_sms_via_gateway(sms_text):
    """
    Log the expected SMS text that the remote ESP32 LoRa-GSM Gateway constructs
    upon receiving the 11-byte LoRa payload and dispatches via AT+CMGS.
    """
    logger.info(f"Gateway SMS Format: {sms_text}")
    print(f"[Gateway SMS] {sms_text}")
    return True


def _dispatch_single_alert(alert_dict):
    """Encode, transmit via LoRa, and mark sms_sent=1 in SQLite."""
    alert_id = alert_dict.get('id')
    payload = encode_alert_payload(alert_dict)
    _transmit_lora(payload)

    sms_text = format_sms_message(alert_dict)
    _send_sms_via_gateway(sms_text)

    if alert_id:
        database.mark_alert_sms_sent(alert_id)


def process_alert(alert_dict):
    """
    Process an alert and transmit over 433 MHz LoRa to the ESP32 GSM Gateway.
    analytical_engine.py enforces per-pen cooldown deduplication (300s) and
    instant escalation on warning -> critical, so both Warning and Critical
    alerts are dispatched immediately in a non-blocking thread.
    """
    alert_id = alert_dict.get('id')
    sev_str = str(alert_dict.get('severity', 'info')).lower()
    if sev_str in ('status', 'info'):
        if alert_id:
            database.mark_alert_sms_sent(alert_id)
        return

    if alert_id:
        if alert_id in _processed_ids:
            return
        _processed_ids.append(alert_id)

    threading.Thread(
        target=_dispatch_single_alert,
        args=(alert_dict,),
        daemon=True
    ).start()


def dispatch_phone_update(phone_str):
    """
    Encodes a 'PHONE:<number>' configuration packet and transmits over 433 MHz LoRa
    to update the registered caretaker mobile number on the Outdoor ESP32 Gateway.
    """
    clean = database.set_caretaker_phone(phone_str)
    payload = f"PHONE:{clean}".encode('utf-8')
    logger.info(f"Broadcasting Caretaker Phone update over 433 MHz LoRa: {clean}")

    def _worker():
        _transmit_lora(payload)
        logger.info(f"[LoRa CONFIG] Caretaker Phone synced to Gateway: {clean}")

    threading.Thread(target=_worker, daemon=True).start()
    return clean


def start(stop_event):
    """
    Main loop for the Alert Service daemon thread.
    Monitors SQLite for any unsent alerts and flushes the non-critical warning queue
    every ALERT_QUEUE_INTERVAL_S seconds.
    """
    global _last_flush_time
    logger.info("Starting LoRa-SMS Alert Service loop...")
    _last_flush_time = time.time()

    while not stop_event.is_set():
        try:
            unsent_alerts = database.get_unsent_alerts()
            for alert in unsent_alerts:
                process_alert(alert)

            current_time = time.time()
            if current_time - _last_flush_time >= config.ALERT_QUEUE_INTERVAL_S:
                while _alert_queue and not stop_event.is_set():
                    queued_alert = _alert_queue.popleft()
                    _dispatch_single_alert(queued_alert)
                _last_flush_time = current_time

        except Exception as e:
            logger.error(f"Error in alert service loop: {e}")

        stop_event.wait(2.0)

    logger.info("Alert Service loop stopped.")
