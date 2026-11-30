"""
Flask REST API Server
CPE3207L Thesis: Integrated Automated Feeding and Watering System

Serves the Kiosk Dashboard (WebsitePrototype/) and exposes RESTful API endpoints
matching both WebsitePrototype/app.js & ui.js and the thesis backend specification:
  - GET  /api/telemetry                 -> {"pens": {"1": {...}, ...}} for live dashboard
  - GET  /api/telemetry/<pen_id>        -> Single pen telemetry
  - GET  /api/telemetry/<pen_id>/history-> Historical telemetry
  - POST /api/command                   -> Hardware command passthrough ("D 1000", "REFILL", "THRESH 40")
  - POST /api/pens/<pen_id>/schedule    -> Save feeding schedule from Feed Settings modal
  - POST /api/pens/<pen_id>/threshold   -> Save water refill threshold from Water modal
  - GET/PUT /api/schedule/<pen_id>      -> Schedule REST endpoints
  - GET/PUT /api/config/<pen_id>        -> Config REST endpoints
  - GET  /api/alerts/<pen_id>           -> Recent alerts for a pen
  - POST /api/override/<pen_id>         -> Manual override dispatch
  - GET  /api/status                    -> System health & 72h uptime (Usys)
"""

import time
import logging
from flask import Flask, jsonify, request, send_from_directory

from config import WEBSITE_DIR, NUM_PENS, DEFAULT_REFILL_THRESHOLD

logger = logging.getLogger(__name__)


def _format_12h(hour_24, minute):
    per = "AM" if hour_24 < 12 else "PM"
    h12 = hour_24 % 12
    if h12 == 0:
        h12 = 12
    return h12, minute, per, f"{h12:02d}:{minute:02d} {per}"


def _to_24h(hour_12, per):
    hour_12 = int(hour_12)
    per = str(per).upper()
    if per == "AM":
        return 0 if hour_12 == 12 else hour_12
    else:
        return 12 if hour_12 == 12 else hour_12 + 12


def build_frontend_pen_object(pen_id, live_data):
    """
    Construct the exact pen object structure expected by WebsitePrototype/app.js
    and WebsitePrototype/ui.js, merging live sensor data with SQLite config,
    schedules, and recent alerts.
    """
    import database as db
    import analytical_engine as ae
    import command_service as cs

    water_pct = round(float(live_data.get('water_pct', live_data.get('waterLevel', 0.0))), 1)
    nh3_ppm   = round(float(live_data.get('nh3_ppm', live_data.get('nh3', 0.0))), 1)
    if 'weight_g' in live_data:
        feed_kg = round(float(live_data.get('weight_g', 0.0)) / 1000.0, 2)
    else:
        feed_kg = round(float(live_data.get('feedRemaining', 0.0)), 2)

    water_fault = bool(live_data.get('water_fault', False)) or cs.is_water_fault_latched(pen_id)
    feed_fault  = bool(live_data.get('feed_fault', False)) or cs.is_feed_fault_latched(pen_id)
    nh3_active  = ae.is_incident_active(pen_id, 'air')
    water_active = ae.is_incident_active(pen_id, 'water')

    if water_fault or feed_fault:
        status, status_class = ('Fault Paused', 'critical')
    else:
        status, status_class = ae.classify_status(water_pct, nh3_ppm)
    card_class = status_class if status_class in ('warning', 'critical') else ""

    pen_cfg = db.get_pen_config(pen_id) or {}
    refill_threshold = int(pen_cfg.get('water_refill_threshold', DEFAULT_REFILL_THRESHOLD))

    # Load schedules from SQLite
    db_schedules = db.get_feeding_schedule(pen_id)
    ui_schedule = []
    settings = {
        'mHour': 6, 'mMin': 0, 'mPer': 'AM', 'mAmount': 2.0,
        'aHour': 12, 'aMin': 0, 'aPer': 'PM', 'aAmount': 1.5
    }
    for s in db_schedules:
        h12, m, per, time_str = _format_12h(int(s['time_hour']), int(s['time_minute']))
        amt = float(s['amount_kg'])
        ui_schedule.append({
            'label': s['label'],
            'time': time_str,
            'amount': f"{amt:.1f} kg"
        })
        if 'morning' in s['label'].lower():
            settings['mHour'], settings['mMin'], settings['mPer'], settings['mAmount'] = h12, m, per, amt
        elif 'midday' in s['label'].lower() or 'afternoon' in s['label'].lower():
            settings['aHour'], settings['aMin'], settings['aPer'], settings['aAmount'] = h12, m, per, amt

    if not ui_schedule:
        ui_schedule = [
            {'label': 'Morning Cycle', 'time': '06:00 AM', 'amount': '2.0 kg'},
            {'label': 'Midday Cycle',  'time': '12:00 PM', 'amount': '1.5 kg'}
        ]

    # Load recent alerts from SQLite for the Alert Log & Pen Card
    db_alerts = db.get_recent_alerts(pen_id, limit=15)
    ui_alerts = []
    for a in db_alerts:
        ts = str(a.get('timestamp', ''))
        time_part = ts.split(' ')[1][:5] if ' ' in ts else ts
        sev = str(a.get('severity', 'info')).lower()
        ui_type = sev if sev in ('warning', 'critical') else 'status'
        ui_alerts.append({
            'time': time_part or '--:--',
            'type': ui_type,
            'text': a.get('message', '')
        })
    if not ui_alerts:
        ui_alerts.append({
            'time': live_data.get('last_updated', '--:--'),
            'type': 'status',
            'text': f"Connected via {live_data.get('source', 'USB Serial')}"
        })

    return {
        'pen_id': pen_id,
        'name': f"Pen {pen_id:02d}",
        'feedRemaining': feed_kg,
        'waterLevel': water_pct,
        'refilling': bool(live_data.get('refilling', False)),
        'dispensing': bool(live_data.get('dispensing', False)),
        'dispensedGrams': float(live_data.get('dispensed_g', 0.0)),
        'targetGrams': int(live_data.get('target_g', 0)),
        'waterFault': water_fault,
        'feedFault': feed_fault,
        'nh3AlertActive': nh3_active,
        'waterAlertActive': water_active,
        'nh3': nh3_ppm,
        'status': status,
        'statusClass': status_class,
        'cardClass': card_class,
        'refillThreshold': refill_threshold,
        'schedule': ui_schedule,
        'settings': settings,
        'alerts': ui_alerts,
        'history': [28, 30, 32, 29, 31, 33, 30],
        'dangerZone': [20, 20, 20, 20, 20, 20, 20],
        'source': live_data.get('source', 'USB Serial'),
        'last_updated': live_data.get('last_updated', '')
    }


def create_app():
    """Create and configure the Flask application."""
    app = Flask(__name__, static_folder=WEBSITE_DIR)

    try:
        from flask_cors import CORS
        CORS(app)
    except ImportError:
        logger.warning("flask-cors not installed — CORS headers disabled")

    # ──────────────────────────────────────────────────────────────
    # Static File Serving (Kiosk Dashboard)
    # ──────────────────────────────────────────────────────────────
    @app.route('/')
    def serve_index():
        return send_from_directory(WEBSITE_DIR, 'index.html')

    @app.route('/<path:path>')
    def serve_static(path):
        return send_from_directory(WEBSITE_DIR, path)

    # ──────────────────────────────────────────────────────────────
    # Telemetry Endpoints (Matches WebsitePrototype/app.js `data.pens`)
    # ──────────────────────────────────────────────────────────────
    @app.route('/api/telemetry', methods=['GET'])
    def get_all_telemetry():
        import poller

        pens_dict = {}
        latest_all = poller.get_latest()
        for pen_id, data in latest_all.items():
            if data:
                pens_dict[str(pen_id)] = build_frontend_pen_object(int(pen_id), data)

        return jsonify({'pens': pens_dict})

    @app.route('/api/telemetry/<int:pen_id>', methods=['GET'])
    def get_pen_telemetry(pen_id):
        if pen_id < 1 or pen_id > NUM_PENS:
            return jsonify({'error': f'Invalid pen_id {pen_id}'}), 400

        import poller
        data = poller.get_latest(pen_id)
        if not data:
            return jsonify({'error': 'No telemetry data available'}), 404

        return jsonify(build_frontend_pen_object(pen_id, data))

    @app.route('/api/telemetry/<int:pen_id>/history', methods=['GET'])
    def get_telemetry_history(pen_id):
        if pen_id < 1 or pen_id > NUM_PENS:
            return jsonify({'error': f'Invalid pen_id {pen_id}'}), 400

        import database as db
        hours = request.args.get('hours', 24, type=int)
        hours = max(1, min(720, hours))
        return jsonify(db.get_telemetry_history(pen_id, hours=hours))

    # ──────────────────────────────────────────────────────────────
    # Frontend Hardware Command & Settings Endpoints (app.js / ui.js)
    # ──────────────────────────────────────────────────────────────
    @app.route('/api/command', methods=['POST'])
    def handle_hardware_command():
        """
        Receives commands from WebsitePrototype/app.js sendHardwareCommand(cmd),
        such as 'D 1000', 'REFILL', 'THRESH 45', 'TARE', 'ESTOP'.
        """
        import poller
        import database as db

        data = request.get_json(silent=True) or {}
        cmd = str(data.get('command', '')).strip()
        pen_id = int(data.get('pen_id', 1))

        if not cmd:
            return jsonify({'error': 'Missing command'}), 400

        sent = poller.send_usb_command(cmd)
        upper = cmd.upper()
        if upper.startswith('D '):
            try:
                grams = float(cmd.split()[1])
                db.log_manual_override(pen_id, 'feed', round(grams / 1000.0, 2))
                db.log_feeding_event(pen_id, grams, grams, 'manual_override')
            except Exception:
                pass
        elif upper.startswith('REFILL'):
            db.log_manual_override(pen_id, 'water', 100.0)

        return jsonify({'status': 'ok', 'command': cmd, 'dispatched': sent})

    @app.route('/api/pens/<int:pen_id>/schedule', methods=['POST'])
    def save_pen_schedule_ui(pen_id):
        """Matches WebsitePrototype/ui.js saveSettings() POST /api/pens/<id>/schedule."""
        import database as db

        data = request.get_json(silent=True) or {}
        s = data.get('settings')
        if not s:
            return jsonify({'error': 'Missing settings object'}), 400

        m_hour24 = _to_24h(s.get('mHour', 6), s.get('mPer', 'AM'))
        m_min    = int(s.get('mMin', 0))
        m_amt    = float(s.get('mAmount', 2.0))

        a_hour24 = _to_24h(s.get('aHour', 12), s.get('aPer', 'PM'))
        a_min    = int(s.get('aMin', 0))
        a_amt    = float(s.get('aAmount', 1.5))

        db.update_feeding_schedule(pen_id, 'Morning Cycle', m_hour24, m_min, m_amt)
        db.update_feeding_schedule(pen_id, 'Midday Cycle', a_hour24, a_min, a_amt)
        return jsonify({'status': 'ok', 'pen_id': pen_id})

    @app.route('/api/pens/<int:pen_id>/threshold', methods=['POST'])
    def save_pen_threshold_ui(pen_id):
        """Matches WebsitePrototype/ui.js saveWaterThreshold() POST /api/pens/<id>/threshold."""
        import database as db
        import poller

        data = request.get_json(silent=True) or {}
        threshold = int(data.get('threshold', DEFAULT_REFILL_THRESHOLD))
        db.update_water_threshold(pen_id, threshold)
        poller.send_usb_command(f"THRESH {threshold}")
        return jsonify({'status': 'ok', 'pen_id': pen_id, 'threshold': threshold})

    @app.route('/api/pens/<int:pen_id>/restore', methods=['POST'])
    def restore_pen_anomaly_ui(pen_id):
        """Caretaker-confirmed anomaly restoration: POST /api/pens/<id>/restore."""
        import command_service as cs
        import analytical_engine as ae
        import database as db
        import poller

        data = request.get_json(silent=True) or {}
        target = str(data.get('target', 'all')).lower().strip()
        restored = []

        if target in ('water', 'all'):
            cs.restore_water_fault(pen_id)
            restored.append('water')
        if target in ('feed', 'all'):
            cs.restore_feed_fault(pen_id)
            restored.append('feed')
        if target in ('nh3', 'air', 'all'):
            ae.acknowledge_incident(pen_id, 'air')
            db.log_alert(pen_id, 'status', 'info', 'Caretaker confirmed pen cleaned/ventilated — ammonia alert acknowledged')
            restored.append('nh3')
        if target == 'all':
            poller.send_usb_command("RESET")

        return jsonify({'status': 'restored', 'pen_id': pen_id, 'restored': restored})

    # ──────────────────────────────────────────────────────────────
    # Caretaker Alert Contact Endpoints
    # ──────────────────────────────────────────────────────────────
    @app.route('/api/settings/caretaker', methods=['GET'])
    def get_caretaker_settings():
        import database as db
        phone = db.get_caretaker_phone()
        return jsonify({
            'phone': phone,
            'carrier': 'Air780E LTE Cat-1 (Active)',
            'rf_band': '433.0 MHz LoRa (SX1278)'
        })

    @app.route('/api/settings/caretaker', methods=['POST'])
    def save_caretaker_settings():
        import database as db
        import alert_service
        data = request.get_json(silent=True) or {}
        phone = str(data.get('phone', '')).strip()
        if not phone:
            return jsonify({'error': 'Missing phone number'}), 400
        saved = alert_service.dispatch_phone_update(phone)
        return jsonify({'status': 'ok', 'phone': saved})

    @app.route('/api/alerts/test', methods=['POST'])
    def trigger_test_alert():
        import database as db
        import alert_service
        data = request.get_json(silent=True) or {}
        raw_phone = str(data.get('phone', '')).strip()
        if raw_phone:
            phone = db.save_caretaker_phone(raw_phone)
        else:
            phone = db.get_caretaker_phone()
        alert_dict = {
            'id': 999,
            'pen_id': 1,
            'phone': phone,
            'alert_type': 'nh3_critical',
            'severity': 'critical',
            'message': f'Manual Test Alert dispatched from Dashboard to {phone}',
            'timestamp': time.strftime("%Y-%m-%d %H:%M:%S")
        }
        alert_service.process_alert(alert_dict)
        return jsonify({'status': 'ok', 'phone': phone})

    # ──────────────────────────────────────────────────────────────
    # Feeding Schedule Endpoints
    # ──────────────────────────────────────────────────────────────
    @app.route('/api/schedule/<int:pen_id>', methods=['GET'])
    def get_schedule(pen_id):
        if pen_id < 1 or pen_id > NUM_PENS:
            return jsonify({'error': f'Invalid pen_id {pen_id}'}), 400
        import database as db
        return jsonify(db.get_feeding_schedule(pen_id))

    @app.route('/api/schedule/<int:pen_id>', methods=['PUT'])
    def update_schedule(pen_id):
        if pen_id < 1 or pen_id > NUM_PENS:
            return jsonify({'error': f'Invalid pen_id {pen_id}'}), 400

        import database as db
        data = request.get_json()
        if not data or 'schedules' not in data:
            return jsonify({'error': 'Missing schedules array'}), 400

        for sched in data['schedules']:
            label = sched.get('label')
            hour = sched.get('time_hour')
            minute = sched.get('time_minute', 0)
            amount = sched.get('amount_kg')
            if not all([label, hour is not None, amount]):
                return jsonify({'error': f'Invalid schedule entry: {sched}'}), 400
            db.update_feeding_schedule(pen_id, label, int(hour), int(minute), float(amount))

        return jsonify({'status': 'ok', 'message': f'Schedule updated for Pen {pen_id}'})

    # ──────────────────────────────────────────────────────────────
    # Pen Configuration Endpoints
    # ──────────────────────────────────────────────────────────────
    @app.route('/api/config/<int:pen_id>', methods=['GET'])
    def get_config(pen_id):
        if pen_id < 1 or pen_id > NUM_PENS:
            return jsonify({'error': f'Invalid pen_id {pen_id}'}), 400
        import database as db
        cfg = db.get_pen_config(pen_id)
        if not cfg:
            return jsonify({'error': 'Pen config not found'}), 404
        return jsonify(cfg)

    @app.route('/api/config/<int:pen_id>', methods=['PUT'])
    def update_config(pen_id):
        if pen_id < 1 or pen_id > NUM_PENS:
            return jsonify({'error': f'Invalid pen_id {pen_id}'}), 400
        import database as db
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Missing request body'}), 400
        if 'water_refill_threshold' in data:
            db.update_water_threshold(pen_id, int(data['water_refill_threshold']))
        return jsonify({'status': 'ok', 'message': f'Config updated for Pen {pen_id}'})

    # ──────────────────────────────────────────────────────────────
    # Alert Endpoints
    # ──────────────────────────────────────────────────────────────
    @app.route('/api/alerts/<int:pen_id>', methods=['GET'])
    def get_alerts(pen_id):
        if pen_id < 1 or pen_id > NUM_PENS:
            return jsonify({'error': f'Invalid pen_id {pen_id}'}), 400
        import database as db
        limit = max(1, min(100, request.args.get('limit', 20, type=int)))
        return jsonify(db.get_recent_alerts(pen_id, limit=limit))

    @app.route('/api/alerts/unacknowledged', methods=['GET'])
    def get_unacknowledged():
        import database as db
        return jsonify(db.get_unacknowledged_alerts())

    @app.route('/api/alerts/<int:alert_id>/acknowledge', methods=['POST'])
    def ack_alert(alert_id):
        import database as db
        db.acknowledge_alert(alert_id)
        return jsonify({'status': 'ok', 'message': f'Alert {alert_id} acknowledged'})

    # ──────────────────────────────────────────────────────────────
    # Manual Override Endpoint
    # ──────────────────────────────────────────────────────────────
    @app.route('/api/override/<int:pen_id>', methods=['POST'])
    def trigger_override(pen_id):
        if pen_id < 1 or pen_id > NUM_PENS:
            return jsonify({'error': f'Invalid pen_id {pen_id}'}), 400
        import command_service as cs
        data = request.get_json()
        if not data:
            return jsonify({'error': 'Missing request body'}), 400
        override_type = data.get('type')
        amount = data.get('amount')
        if override_type not in ('feed', 'water'):
            return jsonify({'error': 'type must be "feed" or "water"'}), 400
        if amount is None or float(amount) <= 0:
            return jsonify({'error': 'amount must be a positive number'}), 400
        result = cs.dispatch_manual_override(pen_id, override_type, float(amount))
        return jsonify({'status': 'ok', 'details': result})

    # ──────────────────────────────────────────────────────────────
    # Feeding History & System Status
    # ──────────────────────────────────────────────────────────────
    @app.route('/api/feeding-history/<int:pen_id>', methods=['GET'])
    def get_feeding_history(pen_id):
        if pen_id < 1 or pen_id > NUM_PENS:
            return jsonify({'error': f'Invalid pen_id {pen_id}'}), 400
        import database as db
        n = request.args.get('n', 14, type=int)
        hours = request.args.get('hours', 168, type=int)
        if request.args.get('hours'):
            return jsonify(db.get_feeding_events_range(pen_id, hours=hours))
        return jsonify(db.get_feeding_history(pen_id, n=n))

    @app.route('/api/status', methods=['GET'])
    def get_status():
        import database as db
        import poller
        uptime = db.calculate_uptime(hours=72)
        connections = {}
        for pen_id in range(1, NUM_PENS + 1):
            data = poller.get_latest(pen_id)
            connections[pen_id] = {
                'connected': bool(data),
                'source': data.get('source', 'No connection') if data else 'No connection',
                'last_updated': data.get('last_updated', '') if data else '',
            }
        return jsonify({'uptime_pct': uptime, 'connections': connections, 'num_pens': NUM_PENS})

    return app


def start_server(app):
    """Start the Flask server. Called from main.py."""
    from config import SERVER_HOST, SERVER_PORT
    logger.info(f"Flask server starting on {SERVER_HOST}:{SERVER_PORT}")
    app.run(host=SERVER_HOST, port=SERVER_PORT, debug=False, use_reloader=False)
