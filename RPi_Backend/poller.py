"""
MODBUS RTU & USB Serial JSON Multi-Node Poller Service
CPE3207L Thesis: Integrated Automated Feeding and Watering System

Handles communication with ESP32 feeder nodes and the actuation node via:
  1. Direct USB Serial JSON stream (from FeederNode_Full_Integrated.ino at 115200 baud)
     - Keeps the USB serial port persistently open so DTR/RTS never resets the ESP32.
     - Parses both {"telemetry":{"weight_g":...,"water_pct":...,"nh3_ppm":...}} and
       flat {"feedRemaining":...,"waterLevel":...,"nh3":...} JSON payloads.
     - Supports sending ASCII actuator commands ("D <grams>", "W ON", "W OFF", etc.)
       directly over USB when testing without RS-485 transceivers.
  2. RS-485 (MODBUS RTU FC 0x03 & FC 0x06) for multi-node bus operation.
"""

import os
import sys
import time
import json
import glob
import random
import logging
import threading

import serial
import serial.tools.list_ports

from config import (
    FEEDER_SLAVE_IDS, ACTUATOR_SLAVE_ID,
    FEEDER_REG_START, FEEDER_REG_COUNT,
    ACT_REG_FEED_GATE, ACT_REG_WATER_VALVE, ACT_REG_DISPENSE_G, ACT_REG_ESTOP,
    SERIAL_PORTS_USB, SERIAL_PORTS_UART, SERIAL_PORTS_WIN,
    FEEDER_BAUDRATE, ACTUATOR_BAUDRATE,
    POLL_INTERVAL_S, DB_COMMIT_INTERVAL_S,
    GPIO_DE_RE_PIN
)
import database

logger = logging.getLogger(__name__)

HAS_GPIO = False
try:
    import RPi.GPIO as GPIO
    GPIO.setmode(GPIO.BCM)
    GPIO.setwarnings(False)
    GPIO.setup(GPIO_DE_RE_PIN, GPIO.OUT)
    GPIO.output(GPIO_DE_RE_PIN, GPIO.LOW)
    HAS_GPIO = True
    logger.info(f"RPi.GPIO initialized. MAX485 DE/RE on GPIO {GPIO_DE_RE_PIN}")
except Exception:
    logger.debug("RPi.GPIO not loaded for MAX485 DE/RE (normal when using USB Serial).")

_latest_lock = threading.Lock()
_latest = {}
_on_new_reading_callback = None

_batch_lock = threading.Lock()
_telemetry_batch = []
_last_commit_time = time.time()

_serial_conn = None
_serial_lock = threading.Lock()
_usb_json_mode = False


def set_on_reading_callback(fn):
    """Register a callback function to be called after each successful poll."""
    global _on_new_reading_callback
    _on_new_reading_callback = fn


def get_latest(pen_id=None):
    """Return the latest telemetry for a specific pen, or all pens."""
    with _latest_lock:
        if pen_id is not None:
            return _latest.get(pen_id)
        return dict(_latest)


def detect_serial_ports():
    """
    Scan for all available USB and UART serial ports dynamically.
    """
    ports = {'usb': [], 'uart': [], 'win': []}
    available = [p.device for p in serial.tools.list_ports.comports()]

    # Discover all /dev/ttyUSB* and /dev/ttyACM* devices on Linux
    for p in sorted(set(SERIAL_PORTS_USB + glob.glob('/dev/ttyUSB*') + glob.glob('/dev/ttyACM*'))):
        if p in available or os.path.exists(p):
            if p not in ports['usb']:
                ports['usb'].append(p)

    for p in SERIAL_PORTS_UART:
        if p in available or os.path.exists(p):
            if p not in ports['uart']:
                ports['uart'].append(p)

    if sys.platform.startswith('win'):
        for p in sorted(set(SERIAL_PORTS_WIN + available)):
            if p.startswith('COM') and p not in ports['win']:
                ports['win'].append(p)

    return ports


def calculate_crc16(data: bytes) -> int:
    """Calculate MODBUS RTU CRC16 checksum."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc


def parse_json_telemetry_line(line: str, port_name: str):
    """
    Parse a JSON line from the ESP32 Feeder Node.
    Supports both:
      1) FeederNode_Full_Integrated.ino nested format:
         {"telemetry":{"weight_g":120.5,"water_pct":85.0,"dist_cm":47.5,"nh3_ppm":12.3}}
      2) Legacy flat format:
         {"pen_id":1,"feedRemaining":0.12,"waterLevel":85,"nh3":12.3}
    """
    start_brace = line.find('{')
    end_brace = line.rfind('}')
    if start_brace == -1 or end_brace == -1 or end_brace <= start_brace:
        return None

    try:
        data = json.loads(line[start_brace:end_brace + 1])
    except Exception:
        return None

    if "telemetry" in data and isinstance(data["telemetry"], dict):
        t = data["telemetry"]
        pen_id = int(t.get("pen_id", data.get("pen_id", 1)))
        weight_g = float(t.get("weight_g", 0.0))
        water_pct = float(t.get("water_pct", 0.0))
        nh3_ppm = float(t.get("nh3_ppm", 0.0))
        refilling = bool(t.get("refilling", False))
        dispensing = bool(t.get("dispensing", False))
        dispensed_g = float(t.get("dispensed_g", 0.0))
        target_g = int(float(t.get("target_g", 0)))
        water_fault = bool(t.get("water_fault", False))
        feed_fault = bool(t.get("feed_fault", False))
        return {
            'pen_id': pen_id,
            'weight_g': round(weight_g, 1),
            'nh3_ppm': round(nh3_ppm, 1),
            'water_pct': round(water_pct, 1),
            'refilling': refilling,
            'dispensing': dispensing,
            'dispensed_g': round(dispensed_g, 1),
            'target_g': target_g,
            'water_fault': water_fault,
            'feed_fault': feed_fault,
            'source': f'USB Serial ({port_name})'
        }

    if any(k in data for k in ("feedRemaining", "weight_g", "waterLevel", "water_pct", "nh3", "nh3_ppm")):
        pen_id = int(data.get("pen_id", 1))
        if "weight_g" in data:
            weight_g = float(data.get("weight_g", 0.0))
        else:
            weight_g = float(data.get("feedRemaining", 0.0)) * 1000.0
        water_pct = float(data.get("water_pct", data.get("waterLevel", 0.0)))
        nh3_ppm = float(data.get("nh3_ppm", data.get("nh3", 0.0)))
        return {
            'pen_id': pen_id,
            'weight_g': round(weight_g, 1),
            'nh3_ppm': round(nh3_ppm, 1),
            'water_pct': round(water_pct, 1),
            'source': f'USB Serial ({port_name})'
        }

    return None


def read_usb_json_from_open_port(serial_conn):
    """
    Read available lines from an ALREADY OPEN serial connection without closing it
    (preventing DTR/RTS from resetting the ESP32).
    Returns the newest parsed telemetry dict, or None.
    """
    latest_reading = None
    try:
        with _serial_lock:
            # Read up to 15 lines or until buffer is caught up
            for _ in range(15):
                raw_line = serial_conn.readline()
                if not raw_line:
                    break
                line = raw_line.decode('utf-8', errors='ignore').strip()
                if not line:
                    continue
                parsed = parse_json_telemetry_line(line, serial_conn.port)
                if parsed:
                    latest_reading = parsed
                    # If no more bytes waiting in OS buffer, return immediately
                    if serial_conn.in_waiting < 20:
                        break
    except Exception as e:
        logger.debug(f"USB JSON read error on {serial_conn.port}: {e}")
    return latest_reading


def poll_feeder_node(serial_conn, slave_id):
    """
    Poll a feeder node via MODBUS RTU FC 0x03.
    Extracts 3 registers: weight_g, nh3_x10, water_x10.
    """
    try:
        with _serial_lock:
            serial_conn.reset_input_buffer()
            serial_conn.reset_output_buffer()

            query = bytes([
                slave_id, 0x03,
                (FEEDER_REG_START >> 8) & 0xFF, FEEDER_REG_START & 0xFF,
                (FEEDER_REG_COUNT >> 8) & 0xFF, FEEDER_REG_COUNT & 0xFF
            ])
            crc = calculate_crc16(query)
            query += bytes([crc & 0xFF, (crc >> 8) & 0xFF])

            if HAS_GPIO:
                GPIO.output(GPIO_DE_RE_PIN, GPIO.HIGH)
            time.sleep(0.002)

            serial_conn.write(query)
            serial_conn.flush()

            tx_delay = 0.010 if serial_conn.baudrate == 9600 else 0.002
            time.sleep(tx_delay)

            if HAS_GPIO:
                GPIO.output(GPIO_DE_RE_PIN, GPIO.LOW)

            time.sleep(0.1)
            raw_rx = serial_conn.read(64)

        if not raw_rx:
            return None

        header = bytes([slave_id, 0x03, FEEDER_REG_COUNT * 2])
        idx = raw_rx.find(header)
        if idx != -1 and (idx + 11) <= len(raw_rx):
            rx = raw_rx[idx:idx + 11]
            calc_crc = calculate_crc16(rx[:9])
            recv_crc = rx[9] | (rx[10] << 8)

            if calc_crc == recv_crc:
                weight_g  = (rx[3] << 8) | rx[4]
                nh3_x10   = (rx[5] << 8) | rx[6]
                water_x10 = (rx[7] << 8) | rx[8]
                return {
                    'pen_id': slave_id,
                    'weight_g': weight_g,
                    'nh3_ppm': nh3_x10 / 10.0,
                    'water_pct': water_x10 / 10.0,
                    'source': f'MODBUS RTU ({serial_conn.port})'
                }
    except Exception as e:
        logger.error(f"Error polling feeder node {slave_id}: {e}")

    return None


def send_usb_command(cmd_str: str) -> bool:
    """
    Send a raw ASCII command (e.g. 'D 1000', 'REFILL', 'THRESH 40', 'TARE')
    over the persistent serial connection to FeederNode_Full_Integrated.ino.
    """
    serial_conn = _serial_conn
    if serial_conn is None or not serial_conn.is_open:
        logger.warning(f"Cannot send command '{cmd_str}': no serial connection open")
        return False
    try:
        line = cmd_str.strip() + "\n"
        with _serial_lock:
            serial_conn.write(line.encode('utf-8'))
            serial_conn.flush()
        logger.info(f"[USB CMD] Dispatched to Feeder Node: {cmd_str.strip()}")
        return True
    except Exception as e:
        logger.error(f"Error sending USB command '{cmd_str}': {e}")
        return False


def write_actuator_register(register, value):
    """
    Send an actuation command to the Feeder Node:
      - If connected via USB Serial JSON mode, translates the register write into
        the native ASCII command supported by FeederNode_Full_Integrated.ino
        ("D <grams>", "G ON"/"G OFF", "W ON"/"W OFF", "ESTOP"/"RESET").
      - If connected via RS-485 MODBUS RTU, sends FC 0x06 register write.
    """
    serial_conn = _serial_conn
    if serial_conn is None or not serial_conn.is_open:
        logger.warning("Cannot write actuator command: no serial connection open")
        return False

    # USB Serial ASCII Command Translation (for FeederNode_Full_Integrated.ino)
    if _usb_json_mode:
        cmd_str = None
        if register == ACT_REG_DISPENSE_G and value > 0:
            cmd_str = f"D {int(value)}\n"
        elif register == ACT_REG_FEED_GATE:
            cmd_str = "G ON\n" if value else "G OFF\n"
        elif register == ACT_REG_WATER_VALVE:
            cmd_str = "W ON\n" if value else "W OFF\n"
        elif register == ACT_REG_ESTOP:
            cmd_str = "ESTOP\n" if value == 1 else "RESET\n"

        if cmd_str:
            try:
                with _serial_lock:
                    serial_conn.write(cmd_str.encode('utf-8'))
                    serial_conn.flush()
                logger.info(f"[USB Actuator CMD] Sent: {cmd_str.strip()}")
                return True
            except Exception as e:
                logger.error(f"Error sending USB actuator command '{cmd_str.strip()}': {e}")
                return False

    # Standard RS-485 MODBUS RTU FC 0x06 Write
    orig_baudrate = serial_conn.baudrate
    success = False
    try:
        with _serial_lock:
            serial_conn.baudrate = ACTUATOR_BAUDRATE
            serial_conn.reset_input_buffer()
            serial_conn.reset_output_buffer()

            query = bytes([
                ACTUATOR_SLAVE_ID, 0x06,
                (register >> 8) & 0xFF, register & 0xFF,
                (value >> 8) & 0xFF, value & 0xFF
            ])
            crc = calculate_crc16(query)
            query += bytes([crc & 0xFF, (crc >> 8) & 0xFF])

            if HAS_GPIO:
                GPIO.output(GPIO_DE_RE_PIN, GPIO.HIGH)
            time.sleep(0.002)

            serial_conn.write(query)
            serial_conn.flush()
            time.sleep(0.010)

            if HAS_GPIO:
                GPIO.output(GPIO_DE_RE_PIN, GPIO.LOW)

            time.sleep(0.1)
            raw_rx = serial_conn.read(8)

            if raw_rx and len(raw_rx) >= 8:
                idx = raw_rx.find(bytes([ACTUATOR_SLAVE_ID, 0x06]))
                if idx != -1 and (idx + 8) <= len(raw_rx):
                    if raw_rx[idx:idx + 8] == query:
                        success = True
    except Exception as e:
        logger.error(f"Error writing to actuator register {register}: {e}")
    finally:
        with _serial_lock:
            serial_conn.baudrate = orig_baudrate

    return success


def _process_reading(reading):
    """Process a successful reading, updating memory, Analytical Engine, and DB batches."""
    global _last_commit_time

    pen_id = reading['pen_id']
    reading['last_updated'] = time.strftime('%H:%M:%S')
    reading.setdefault('source', 'MODBUS RTU')

    with _latest_lock:
        _latest[pen_id] = reading

    # Synchronize hardware-reported actuator fault latches with Command Service
    try:
        import command_service
        if 'water_fault' in reading:
            command_service.set_water_fault_latched(pen_id, bool(reading['water_fault']))
        if 'feed_fault' in reading:
            command_service.set_feed_fault_latched(pen_id, bool(reading['feed_fault']))
    except Exception:
        pass

    if _on_new_reading_callback:
        try:
            _on_new_reading_callback(
                reading['pen_id'],
                reading['weight_g'],
                reading['water_pct'],
                reading['nh3_ppm']
            )
        except Exception as e:
            logger.error(f"Error in on_new_reading callback: {e}")

    with _batch_lock:
        _telemetry_batch.append((pen_id, reading['weight_g'], reading['water_pct'], reading['nh3_ppm']))
        now = time.time()
        if (now - _last_commit_time) >= DB_COMMIT_INTERVAL_S and _telemetry_batch:
            try:
                database.log_telemetry_batch(_telemetry_batch)
                _telemetry_batch.clear()
                _last_commit_time = now
            except Exception as e:
                logger.error(f"Error flushing telemetry batch to DB: {e}")


def _open_persistent_port(port_path):
    """Open a serial port without toggling DTR/RTS if possible."""
    ser = serial.Serial()
    ser.port = port_path
    ser.baudrate = FEEDER_BAUDRATE
    ser.bytesize = 8
    ser.parity = serial.PARITY_NONE
    ser.stopbits = 1
    ser.timeout = 0.25
    ser.dsrdtr = False
    ser.rtscts = False
    ser.open()
    return ser


def start(stop_event):
    """
    Main polling loop service.
    Automatically detects USB Serial JSON or RS-485 MODBUS RTU and maintains
    a persistent connection so the ESP32 is never reset between polling cycles.
    """
    global _serial_conn, _usb_json_mode
    logger.info("Starting Telemetry Poller Service (USB Serial JSON + MODBUS RTU)...")

    connected_port = None

    while not stop_event.is_set():
        cycle_start = time.time()

        # Re-scan ports if not currently connected
        if _serial_conn is None or not _serial_conn.is_open:
            ports = detect_serial_ports()
            candidate_ports = ports['usb'] + ports['win'] + ports['uart']

            for p in candidate_ports:
                try:
                    _serial_conn = _open_persistent_port(p)
                    connected_port = p
                    _usb_json_mode = (p in ports['usb'] or p in ports['win'])
                    logger.info(f"Connected to {p} at {FEEDER_BAUDRATE} baud (USB mode={_usb_json_mode})")
                    # If opening the USB port triggered an initial ESP32 boot, give it a moment
                    if _usb_json_mode:
                        time.sleep(0.5)
                    break
                except Exception as e:
                    logger.debug(f"Could not open {p}: {e}")
                    _serial_conn = None

        if _serial_conn and _serial_conn.is_open:
            try:
                got_data = False

                # 1. If on a USB port, try reading the native JSON stream first (without closing port!)
                if _usb_json_mode:
                    reading = read_usb_json_from_open_port(_serial_conn)
                    if reading:
                        _process_reading(reading)
                        got_data = True

                # 2. If not in USB JSON mode (or if using a USB-to-RS485 adapter), try MODBUS RTU
                if not got_data and not _usb_json_mode:
                    for slave_id in FEEDER_SLAVE_IDS:
                        reading = poll_feeder_node(_serial_conn, slave_id)
                        if reading:
                            _process_reading(reading)
                            got_data = True

            except (serial.SerialException, OSError) as e:
                logger.warning(f"Serial link {connected_port} disconnected ({e}). Will reconnect...")
                try:
                    _serial_conn.close()
                except Exception:
                    pass
                _serial_conn = None
                connected_port = None
        else:
            # Simulation fallback only if no hardware serial port is plugged in
            for slave_id in FEEDER_SLAVE_IDS:
                reading = {
                    'pen_id': slave_id,
                    'weight_g': round(random.uniform(800, 1800), 1),
                    'nh3_ppm': round(random.uniform(5, 18), 1),
                    'water_pct': round(random.uniform(55, 95), 1),
                    'source': 'Simulation (no USB/UART port found)'
                }
                _process_reading(reading)

        elapsed = time.time() - cycle_start
        sleep_time = max(0.05, POLL_INTERVAL_S - elapsed)
        stop_event.wait(sleep_time)

    if _serial_conn and _serial_conn.is_open:
        _serial_conn.close()
        logger.info("Serial port closed.")

    with _batch_lock:
        if _telemetry_batch:
            try:
                database.log_telemetry_batch(_telemetry_batch)
                _telemetry_batch.clear()
            except Exception as e:
                logger.error(f"Error flushing final telemetry batch to DB: {e}")

    logger.info("Poller Service stopped.")
