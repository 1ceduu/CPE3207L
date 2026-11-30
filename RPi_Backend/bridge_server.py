#!/usr/bin/env python3
"""
Raspberry Pi Telemetry Bridge Server (Persistent USB Serial JSON + MODBUS RTU + LoRa-SMS)
CPE3207L Thesis Hardware & Communication Stack

- Keeps the USB Serial port persistently open so DTR/RTS never resets the Feeder ESP32.
- Parses both nested {"telemetry":{"weight_g":...,"water_pct":...,"nh3_ppm":...}}
  (from FeederNode_Full_Integrated.ino) and flat JSON formats, plus RS-485 MODBUS RTU.
- Automatically evaluates readings through analytical_engine.py and dispatches
  LoRa-SMS alerts via alert_service.py.
- Serves the Kiosk Dashboard and HTTP REST API (/api/telemetry).
"""

import os
import sys
import glob
import json
import time
import threading
from flask import Flask, jsonify, send_from_directory
from flask_cors import CORS

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

import database
import analytical_engine
import alert_service
import poller

WEBSITE_DIR = os.path.abspath(os.path.join(BASE_DIR, "..", "WebsitePrototype"))

app = Flask(__name__, static_folder=WEBSITE_DIR)
CORS(app)

latest_telemetry = {
    "pen_id": 1,
    "feedRemaining": 0.0,
    "waterLevel": 0,
    "nh3": 0.0,
    "status": "Normal",
    "statusClass": "normal",
    "source": "Searching for ESP32...",
    "last_updated": time.strftime("%H:%M:%S")
}


def update_status_class(t, evaluate_alerts=True):
    water = float(t.get("waterLevel", 100))
    nh3 = float(t.get("nh3", 0.0))
    pen_id = int(t.get("pen_id", 1))
    weight_g = float(t.get("feedRemaining", 0.0)) * 1000.0

    status, status_class = analytical_engine.classify_status(water, nh3)
    t["status"] = status
    t["statusClass"] = status_class

    if evaluate_alerts:
        try:
            alerts = analytical_engine.process_reading(pen_id, weight_g, water, nh3)
            for alert in alerts:
                alert_service.process_alert(alert)
        except Exception as e:
            print(f"[ALERT ENGINE WARN] {e}")


def telemetry_poller_thread():
    """
    Maintain a persistent USB Serial connection to the Feeder ESP32 (so DTR/RTS
    doesn't reset the board during its 4s HX711 + Stepper startup test) and parse
    incoming telemetry continuously.
    """
    persistent_ser = None
    connected_port = None

    while True:
        # 1. Open port persistently if not currently open
        if persistent_ser is None or not persistent_ser.is_open:
            ports = poller.detect_serial_ports()
            usb_candidates = ports['usb'] + ports['win']
            if usb_candidates:
                for p in usb_candidates:
                    try:
                        persistent_ser = poller._open_persistent_port(p)
                        connected_port = p
                        print(f"[CONNECTED] Persistent USB Serial opened on {p} @ 115200 baud")
                        break
                    except Exception as e:
                        print(f"[SERIAL INFO] Could not open {p}: {e}")
                        persistent_ser = None

        # 2. Read from persistent USB Serial port
        if persistent_ser and persistent_ser.is_open:
            try:
                raw_line = persistent_ser.readline()
                if raw_line:
                    line = raw_line.decode('utf-8', errors='ignore').strip()
                    parsed = poller.parse_json_telemetry_line(line, connected_port)
                    if parsed:
                        latest_telemetry["pen_id"] = parsed["pen_id"]
                        latest_telemetry["feedRemaining"] = round(parsed["weight_g"] / 1000.0, 3)
                        latest_telemetry["waterLevel"] = round(parsed["water_pct"], 1)
                        latest_telemetry["nh3"] = round(parsed["nh3_ppm"], 1)
                        latest_telemetry["refilling"] = parsed.get("refilling", False)
                        latest_telemetry["dispensing"] = parsed.get("dispensing", False)
                        latest_telemetry["dispensed_g"] = parsed.get("dispensed_g", 0.0)
                        latest_telemetry["target_g"] = parsed.get("target_g", 0)
                        latest_telemetry["water_fault"] = parsed.get("water_fault", False)
                        latest_telemetry["feed_fault"] = parsed.get("feed_fault", False)
                        latest_telemetry["source"] = parsed["source"]
                        latest_telemetry["last_updated"] = time.strftime("%H:%M:%S")
                        update_status_class(latest_telemetry, evaluate_alerts=True)
            except Exception as e:
                print(f"[DISCONNECTED] Serial port {connected_port} lost ({e}). Reconnecting...")
                try:
                    persistent_ser.close()
                except Exception:
                    pass
                persistent_ser = None
                connected_port = None
                time.sleep(1.0)
        else:
            latest_telemetry["source"] = "No ESP32 USB connection detected"
            latest_telemetry["last_updated"] = time.strftime("%H:%M:%S")
            update_status_class(latest_telemetry, evaluate_alerts=False)
            time.sleep(1.5)


@app.route('/')
def serve_index():
    return send_from_directory(WEBSITE_DIR, 'index.html')


@app.route('/<path:path>')
def serve_static(path):
    return send_from_directory(WEBSITE_DIR, path)


@app.route('/api/telemetry', methods=['GET'])
def get_telemetry():
    import server as srv
    if "No ESP32" in str(latest_telemetry.get("source", "")) or "Searching" in str(latest_telemetry.get("source", "")):
        return jsonify({"pens": {}, **latest_telemetry})
    pen_id = int(latest_telemetry.get("pen_id", 1))
    pen_obj = srv.build_frontend_pen_object(pen_id, latest_telemetry)
    return jsonify({"pens": {str(pen_id): pen_obj}, **latest_telemetry})


if __name__ == '__main__':
    import main as main_mod
    database.init_db()
    stop_event = threading.Event()

    t_poller = threading.Thread(target=telemetry_poller_thread, daemon=True)
    t_poller.start()

    t_alerts = threading.Thread(target=alert_service.start, args=(stop_event,), daemon=True)
    t_alerts.start()

    t_input = threading.Thread(target=main_mod.terminal_input_thread, args=(stop_event,), daemon=True)
    t_input.start()

    print("==================================================")
    print("  Raspberry Pi MODBUS RTU + LoRa-SMS Bridge       ")
    print("==================================================")
    print(f" Serving UI from: {WEBSITE_DIR}")
    print(" Dashboard URL:  http://localhost:5000")
    print(" Telemetry API:  http://localhost:5000/api/telemetry")
    print(" Alert Pipeline: 433 MHz LoRa -> Outdoor GSM SMS")
    print(" Terminal Cmds:  Type 'SMS' or 'ALERT 2' to test!")
    print("==================================================")

    app.run(host='0.0.0.0', port=5000, debug=False)
