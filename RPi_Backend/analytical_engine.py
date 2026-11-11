"""
Analytical Engine Module — Rolling-Window Anomaly Detection
CPE3207L Thesis: Integrated Automated Feeding and Watering System

Implements all anomaly detection algorithms and threshold rules defined in Section7.tex:
  1. Feed consumption rolling-window baseline (N = 14 sessions, k = 2σ):
     - Warning (Code 6): C_t < μ - 2σ (feed_deviation)
     - Warning (Code 7): >= 20% drop below μ for 2 consecutive sessions (feed_consecutive_drop)
     - Warning (Code 8): C_t > μ + 2σ (overconsumption)
     - Critical (Code 9): >= 30% drop below μ OR no measurable intake (<= 10g) (feed_critical_drop)
  2. Feed Dispensing Accuracy (FDA):
     - Warning (Code 10): FDA < 95% flags module for auger stepper recalibration (fda_recalibration)
  3. Water trough level (5 L max capacity = 100%):
     - Warning (Code 3): < configurable refill threshold (default 40% / 2.0 L) -> auto-refill (water_low)
     - Critical (Code 4): < 30% (1.5 L) (water_critical)
     - Critical (Code 5): Refill timeout > 300s (water_timeout, handled with command_service)
  4. Air quality / Ammonia (MQ-135):
     - Normal: < 10 ppm
     - Caution: 10–19 ppm (logged, no alert)
     - Warning (Code 1): 20–24 ppm (nh3_warning)
     - Critical (Code 2): >= 25 ppm (nh3_critical, immediate LoRa-SMS)
"""

import math
import time
import logging
import threading
from datetime import datetime

import config
import database

logger = logging.getLogger(__name__)

# Cooldown (seconds) before re-triggering the exact same ongoing alert for a pen
# Prevents 1 Hz MODBUS polling from flooding SQLite and SMS while an anomaly persists.
# Escalations (e.g. warning -> critical) bypass the cooldown immediately.
ALERT_COOLDOWN_S = getattr(config, 'ALERT_COOLDOWN_S', 300.0)

_cooldown_lock = threading.Lock()
# Key: (pen_id, category) -> {'alert_type': str, 'severity': str, 'timestamp': float}
_active_alert_state = {}


def _should_emit_alert(pen_id, category, alert_dict):
    """
    Deduplicate continuous 1 Hz sensor alerts per (pen_id, category).
    Emits immediately if:
      - No prior active alert in this category, OR
      - Alert severity escalated (e.g. warning -> critical), OR
      - ALERT_COOLDOWN_S (default 300s) has elapsed since last emission.
    """
    now = time.time()
    key = (pen_id, category)
    with _cooldown_lock:
        prev = _active_alert_state.get(key)
        if prev is None:
            _active_alert_state[key] = {
                'alert_type': alert_dict['type'],
                'severity': alert_dict['severity'],
                'timestamp': now
            }
            return True

        # Immediate trigger if severity escalated to critical
        if prev['severity'] != 'critical' and alert_dict['severity'] == 'critical':
            _active_alert_state[key] = {
                'alert_type': alert_dict['type'],
                'severity': alert_dict['severity'],
                'timestamp': now
            }
            return True

        # Re-emit if cooldown period elapsed and condition still persists
        if (now - prev['timestamp']) >= ALERT_COOLDOWN_S:
            _active_alert_state[key] = {
                'alert_type': alert_dict['type'],
                'severity': alert_dict['severity'],
                'timestamp': now
            }
            return True

        return False


def _clear_alert_state(pen_id, category):
    """Reset alert cooldown state when sensor reading returns to normal band."""
    with _cooldown_lock:
        _active_alert_state.pop((pen_id, category), None)


def check_feed_anomaly(pen_id, current_consumption_g):
    """
    Check if current feed consumption C_t is anomalous against the previous
    N = 14 completed feeding sessions (Section7.tex §VII-J):
      - Critical drop (Code 9): C_t <= 10g (no measurable intake) OR C_t <= μ * (1 - 0.30)
      - Deviation drop (Code 6): C_t < μ - 2σ
      - Overconsumption (Code 8): C_t > μ + 2σ
    """
    if database.count_feeding_sessions(pen_id) < config.MIN_SESSIONS_FOR_ANOMALY:
        return None

    history = database.get_feeding_history(pen_id, n=config.BASELINE_WINDOW_N)
    actuals = [record['actual_g'] for record in history if record.get('actual_g') is not None]

    if len(actuals) < config.MIN_SESSIONS_FOR_ANOMALY:
        return None

    mean_val = sum(actuals) / len(actuals)
    variance = sum((x - mean_val) ** 2 for x in actuals) / len(actuals)
    std_dev = math.sqrt(variance)

    critical_drop_threshold = mean_val * (1.0 - config.CRITICAL_DROP_PCT / 100.0)
    lower_bound = mean_val - (config.ANOMALY_K * std_dev)
    upper_bound = mean_val + (config.ANOMALY_K * std_dev)

    if current_consumption_g <= 10.0:
        return {
            'type': 'feed_critical_drop',
            'severity': 'critical',
            'message': f'No measurable feed intake detected ({current_consumption_g:.0f}g vs baseline {mean_val:.0f}g).',
            'baseline_value': round(mean_val, 1),
            'threshold_value': round(critical_drop_threshold, 1),
            'actual_value': round(current_consumption_g, 1),
            'immediate_lora': True
        }
    elif current_consumption_g <= critical_drop_threshold:
        return {
            'type': 'feed_critical_drop',
            'severity': 'critical',
            'message': f'Feed intake dropped >= {config.CRITICAL_DROP_PCT}% below baseline ({current_consumption_g:.0f}g vs {mean_val:.0f}g).',
            'baseline_value': round(mean_val, 1),
            'threshold_value': round(critical_drop_threshold, 1),
            'actual_value': round(current_consumption_g, 1),
            'immediate_lora': True
        }
    elif current_consumption_g < lower_bound:
        return {
            'type': 'feed_deviation',
            'severity': 'warning',
            'message': f'Feed intake below 2-sigma band ({current_consumption_g:.0f}g < {lower_bound:.0f}g).',
            'baseline_value': round(mean_val, 1),
            'threshold_value': round(lower_bound, 1),
            'actual_value': round(current_consumption_g, 1)
        }
    elif current_consumption_g > upper_bound:
        return {
            'type': 'overconsumption',
            'severity': 'warning',
            'message': f'Abnormal feed overconsumption ({current_consumption_g:.0f}g > {upper_bound:.0f}g).',
            'baseline_value': round(mean_val, 1),
            'threshold_value': round(upper_bound, 1),
            'actual_value': round(current_consumption_g, 1)
        }

    return None


def check_consecutive_drop(pen_id):
    """
    Check if the last 2 feeding sessions both dropped by >= CONSECUTIVE_DROP_PCT (20%)
    below the rolling mean μ (Section7.tex §VII-J).
    """
    if database.count_feeding_sessions(pen_id) < config.MIN_SESSIONS_FOR_ANOMALY:
        return None

    history = database.get_feeding_history(pen_id, n=config.BASELINE_WINDOW_N)
    actuals = [record['actual_g'] for record in history if record.get('actual_g') is not None]

    if len(actuals) < 2:
        return None

    mean_val = sum(actuals) / len(actuals)
    drop_threshold = mean_val * (1.0 - config.CONSECUTIVE_DROP_PCT / 100.0)

    last_two = actuals[:2]
    if all(val <= drop_threshold for val in last_two):
        return {
            'type': 'feed_consecutive_drop',
            'severity': 'warning',
            'message': f'Feed intake dropped >= {config.CONSECUTIVE_DROP_PCT}% for 2 consecutive sessions.',
            'baseline_value': round(mean_val, 1),
            'threshold_value': round(drop_threshold, 1),
            'actual_value': round(last_two[0], 1)
        }

    return None


def check_fda_accuracy(pen_id, target_g, actual_g):
    """
    Compute Feed Dispensing Accuracy (FDA) per Section7.tex Eq. (2):
      FDA = (1 - |M_target - M_actual| / M_target) * 100%
    Flags module for recalibration if FDA < 95%.
    """
    if not target_g or target_g <= 0 or actual_g is None:
        return None

    fda_pct = (1.0 - abs(target_g - actual_g) / float(target_g)) * 100.0
    fda_pct = max(0.0, fda_pct)

    if fda_pct < config.FDA_PASS_THRESHOLD:
        return {
            'type': 'fda_recalibration',
            'severity': 'warning',
            'message': f'Feed Dispensing Accuracy low ({fda_pct:.1f}% < {config.FDA_PASS_THRESHOLD}%). Recalibrate auger.',
            'baseline_value': float(target_g),
            'threshold_value': config.FDA_PASS_THRESHOLD,
            'actual_value': round(fda_pct, 1)
        }
    return None


def check_water_level(pen_id, water_pct):
    """
    Check current water trough level against Section7.tex §VII-J thresholds:
      - Critical (< 30% / 1.5L): water_critical (immediate LoRa-SMS)
      - Warning (< refill_threshold, default 40% / 2.0L): water_low + auto-refill trigger
    Returns (alert_dict_or_None, needs_refill_bool).
    """
    pen_cfg = database.get_pen_config(pen_id)
    refill_threshold = (
        pen_cfg.get('water_refill_threshold', config.DEFAULT_REFILL_THRESHOLD)
        if pen_cfg else config.DEFAULT_REFILL_THRESHOLD
    )

    needs_refill = water_pct < refill_threshold

    if water_pct < config.CRITICAL_WATER_PCT:
        alert = {
            'type': 'water_critical',
            'severity': 'critical',
            'message': f'Water level critically low ({water_pct:.1f}% < {config.CRITICAL_WATER_PCT}% / 1.5L).',
            'baseline_value': 100.0,
            'threshold_value': float(config.CRITICAL_WATER_PCT),
            'actual_value': round(water_pct, 1),
            'immediate_lora': True
        }
        return (alert, True)
    elif needs_refill:
        alert = {
            'type': 'water_low',
            'severity': 'warning',
            'message': f'Water below refill threshold ({water_pct:.1f}% < {refill_threshold}%). Refilling.',
            'baseline_value': 100.0,
            'threshold_value': float(refill_threshold),
            'actual_value': round(water_pct, 1)
        }
        return (alert, True)

    return (None, False)


def check_air_quality(pen_id, nh3_ppm):
    """
    Check ammonia (NH3) concentration against Section7.tex §VII-J bands:
      - Normal:   < 10 ppm (no alert)
      - Caution:  10–19 ppm (logged, no alert)
      - Warning:  20–24 ppm (nh3_warning, queued LoRa-SMS)
      - Critical: >= 25 ppm (nh3_critical, immediate LoRa-SMS)
    """
    if nh3_ppm >= config.NH3_CRITICAL_PPM:
        return {
            'type': 'nh3_critical',
            'severity': 'critical',
            'message': f'Ammonia CRITICAL ({nh3_ppm:.1f} ppm >= {config.NH3_CRITICAL_PPM} ppm). Inspect ventilation/pen.',
            'baseline_value': float(config.NH3_NORMAL_PPM),
            'threshold_value': float(config.NH3_CRITICAL_PPM),
            'actual_value': round(nh3_ppm, 1),
            'immediate_lora': True
        }
    elif nh3_ppm >= config.NH3_WARNING_PPM:
        return {
            'type': 'nh3_warning',
            'severity': 'warning',
            'message': f'Ammonia elevated ({nh3_ppm:.1f} ppm >= {config.NH3_WARNING_PPM} ppm).',
            'baseline_value': float(config.NH3_NORMAL_PPM),
            'threshold_value': float(config.NH3_WARNING_PPM),
            'actual_value': round(nh3_ppm, 1)
        }
    elif nh3_ppm >= config.NH3_NORMAL_PPM:
        logger.debug(f"Pen {pen_id} NH3 caution band: {nh3_ppm:.1f} ppm")
        return None

    return None


def classify_status(water_pct, nh3_ppm):
    """
    Classify the overall status of the pen for dashboard UI color-coding
    (Green = Normal, Yellow = Warning, Red = Critical).
    """
    pen_cfg = database.get_pen_config(1)
    refill_threshold = (
        pen_cfg.get('water_refill_threshold', config.DEFAULT_REFILL_THRESHOLD)
        if pen_cfg else config.DEFAULT_REFILL_THRESHOLD
    )
    if water_pct < config.CRITICAL_WATER_PCT or nh3_ppm >= config.NH3_CRITICAL_PPM:
        return ('Critical', 'critical')
    elif water_pct < refill_threshold or nh3_ppm >= config.NH3_WARNING_PPM:
        return ('Warning', 'warning')
    else:
        return ('Normal', 'normal')


def _persist_and_format_alert(pen_id, alert):
    """Insert alert into SQLite and return full dict ready for alert_service."""
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    alert_id = database.log_alert(
        pen_id=pen_id,
        alert_type=alert['type'],
        severity=alert['severity'],
        message=alert['message'],
        baseline_value=alert.get('baseline_value'),
        threshold_value=alert.get('threshold_value'),
        actual_value=alert.get('actual_value')
    )
    return {
        'id': alert_id,
        'pen_id': pen_id,
        'alert_type': alert['type'],
        'type': alert['type'],
        'severity': alert['severity'],
        'message': alert['message'],
        'baseline_value': alert.get('baseline_value'),
        'threshold_value': alert.get('threshold_value'),
        'actual_value': alert.get('actual_value'),
        'timestamp': now_str
    }


def process_reading(pen_id, weight_g, water_pct, nh3_ppm):
    """
    Main entry point for evaluating live telemetry from a feeder node.
    Applies cooldown deduplication, triggers automated water refill when needed,
    and logs newly triggered alerts to SQLite.
    """
    persisted_alerts = []

    pen_cfg = database.get_pen_config(pen_id)
    anomaly_active = bool(pen_cfg.get('anomaly_detection_active', 0)) if pen_cfg else False

    if not anomaly_active and database.count_feeding_sessions(pen_id) >= config.MIN_SESSIONS_FOR_ANOMALY:
        database.set_anomaly_detection_active(pen_id, True)
        logger.info(f"Auto-enabled feed anomaly detection for Pen {pen_id} (14 sessions reached)")

    # 1. Check Water Level
    water_alert, needs_refill = check_water_level(pen_id, water_pct)
    if water_alert:
        if _should_emit_alert(pen_id, 'water', water_alert):
            persisted_alerts.append(_persist_and_format_alert(pen_id, water_alert))
            if needs_refill:
                try:
                    import command_service
                    command_service.dispatch_water_refill(pen_id)
                except Exception as e:
                    logger.debug(f"Auto-refill dispatch skipped: {e}")
    else:
        _clear_alert_state(pen_id, 'water')

    # 2. Check Air Quality (Ammonia NH3)
    air_alert = check_air_quality(pen_id, nh3_ppm)
    if air_alert:
        if _should_emit_alert(pen_id, 'air', air_alert):
            persisted_alerts.append(_persist_and_format_alert(pen_id, air_alert))
    else:
        _clear_alert_state(pen_id, 'air')

    return persisted_alerts


def process_feeding_complete(pen_id, actual_g, target_g=None):
    """
    Evaluate feed consumption anomalies and FDA accuracy immediately after a
    feeding session completes.
    """
    persisted_alerts = []

    # Check FDA Dispensing Accuracy if target_g is provided
    if target_g is not None:
        fda_alert = check_fda_accuracy(pen_id, target_g, actual_g)
        if fda_alert:
            persisted_alerts.append(_persist_and_format_alert(pen_id, fda_alert))

    pen_cfg = database.get_pen_config(pen_id)
    if pen_cfg and pen_cfg.get('anomaly_detection_active', 0):
        feed_alert = check_feed_anomaly(pen_id, actual_g)
        if feed_alert:
            persisted_alerts.append(_persist_and_format_alert(pen_id, feed_alert))

        consecutive_alert = check_consecutive_drop(pen_id)
        if consecutive_alert:
            persisted_alerts.append(_persist_and_format_alert(pen_id, consecutive_alert))

    return persisted_alerts
