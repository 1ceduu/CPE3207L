#!/usr/bin/env python3
"""
Standalone & DB-Integrated LoRa-SMS Alert Tester for Raspberry Pi 4 Model B
CPE3207L Thesis: Integrated Automated Feeding and Watering System

Usage on Raspberry Pi:
  python3 test_lora_pi.py              # Sends an immediate Critical NH3 Alert (Code 2)
  python3 test_lora_pi.py --code 4     # Sends Critical Low Water Alert (Code 4)
  python3 test_lora_pi.py --code 9     # Sends Critical Feed Drop Alert (Code 9)
  python3 test_lora_pi.py --all-critical # Cycles through all 4 Critical Alerts (6s apart)
"""

import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import database
import alert_service

CODE_TO_TYPE = {
    1:  ('nh3_warning',           'warning',  'Ammonia elevated (22.0 ppm >= 20 ppm).'),
    2:  ('nh3_critical',          'critical', 'Ammonia CRITICAL (27.5 ppm >= 25 ppm). Inspect pen.'),
    3:  ('water_low',             'warning',  'Water below refill threshold (36.0% < 40%). Refilling.'),
    4:  ('water_critical',        'critical', 'Water level critically low (24.0% < 30% / 1.5L).'),
    5:  ('water_timeout',         'critical', 'Water refill timed out after 1 min. Closing valve.'),
    6:  ('feed_deviation',        'warning',  'Feed intake below 2-sigma band (1100g < 1250g).'),
    7:  ('feed_consecutive_drop', 'warning',  'Feed intake dropped >= 20% for 2 consecutive sessions.'),
    8:  ('overconsumption',       'warning',  'Abnormal feed overconsumption (1850g > 1650g).'),
    9:  ('feed_critical_drop',    'critical', 'Feed intake dropped >= 30% below baseline (800g vs 1500g).'),
    10: ('fda_recalibration',     'warning',  'Feed Dispensing Accuracy low (92.1% < 95%). Recalibrate.'),
    11: ('system_fault',          'critical', 'Feeder Node MODBUS communication fault.'),
    12: ('feed_timeout',          'critical', 'Feed Gate Solenoid timeout (> 20s). Solenoid closed to prevent overheating.'),
}


def trigger_test_alert(code, pen_id=1):
    alert_type, severity, msg = CODE_TO_TYPE.get(code, CODE_TO_TYPE[2])
    database.init_db()
    alert_id = database.log_alert(
        pen_id=pen_id,
        alert_type=alert_type,
        severity=severity,
        message=msg,
        baseline_value=10.0,
        threshold_value=25.0,
        actual_value=27.5
    )
    alert_dict = {
        'id': alert_id,
        'pen_id': pen_id,
        'alert_type': alert_type,
        'severity': severity,
        'message': msg,
        'timestamp': time.strftime("%Y-%m-%d %H:%M:%S")
    }
    print(f"[+] Logged Alert #{alert_id} (Pen {pen_id} | {severity.upper()} | Code {code}: {alert_type})")
    alert_service._dispatch_single_alert(alert_dict)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Test CPE3207L LoRa-SMS Alert Pipeline")
    parser.add_argument("--code", type=int, default=2, choices=range(1, 12),
                        help="Alert type code (1..11, default: 2 = NH3 Critical)")
    parser.add_argument("--pen", type=int, default=1, help="Pen ID (1..3, default: 1)")
    parser.add_argument("--all-critical", action="store_true",
                        help="Send all 4 critical alerts (Codes 2, 4, 5, 9) spaced 7 seconds apart")
    args = parser.parse_args()

    if args.all_critical:
        for c in (2, 4, 5, 9):
            trigger_test_alert(c, pen_id=args.pen)
            time.sleep(1.0)
    else:
        trigger_test_alert(args.code, pen_id=args.pen)
