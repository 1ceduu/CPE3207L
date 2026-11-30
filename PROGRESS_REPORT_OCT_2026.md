# Progress Report: October 2026

**Project Title:** Integrated Automated Feeding and Watering System with Centralized Data Monitoring for Commercial Piggeries  
**Course / Subject:** CPE3207L (Computer Engineering Capstone / Thesis Project)  
**Institution:** Department of Computer Engineering, University of San Carlos, Cebu City, Philippines  
**Project Group:** Group V  
**Authors:**
- Pace, Vaun Michael C.
- Parras, Paul Andrew F.
- Soriano, Lorenz Anthony L.

**Advisers:**
- Engr. Alvin Joseph S. Macapagal
- Engr. Jan Dave Q. Campañera

---

## Executive Summary

During the month of **October 2026**, the project achieved critical milestones bridging hardware-in-the-loop firmware validation with university-standard documentation. Major achievements include:
1. **Full Firmware Integration:** Developed and bench-tested the comprehensive dual-core FreeRTOS firmware (`FeederNode_Full_Integrated.ino`) orchestrating sensors, actuators, and RS-485 Modbus RTU slave routines without third-party Modbus dependencies.
2. **System Baseline Integration:** Consolidated hardware schematics, firmware test suites, backend monitoring daemons, and laptop kiosk runners into the unified project repository.
3. **Migration to Official USC BSCPE Long-Format Thesis:** Formatted and structured the entire thesis manuscript into the institutional multi-chapter LaTeX standard (`ProjectV.tex` / `thesis.tex`), complete with expanded methodologies, experimental frameworks, master testing matrices, and 500+ bibliographic sources.
4. **Hardware Verification and Testing Matrix Formulation:** Detailed sixteen empirical test protocols covering feed dispensing accuracy (FDA), load cell linearity ($R^2 \ge 0.99$), ultrasonic water level error bounds ($\pm 1.0\text{ cm}$), system uptime ($U_{\text{sys}} \ge 95.0\%$), and alert response accuracy (ARA).

---

## 1. Edge Firmware Integration & Validation

### 1.1 Fully Integrated Feeder Node Firmware (`Test_Firmware/FeederNode_Full_Integrated/`)
- **Dual-Core FreeRTOS Architecture:**
  - **Core 0 (Telemetry & Sensing):** Dedicated to background sensor acquisition (sampling load cell gravimetric weights, ultrasonic distance measurements, and analog gas sensor voltage levels) and streaming real-time JSON telemetry over USB serial.
  - **Core 1 (Deterministic Bus Control):** Dedicated to the zero-dependency RS-485 Modbus RTU slave protocol engine and command parsing, ensuring fast response times without dropping serial bus frames.
- **Embedded Modbus RTU Engine:**
  - Implemented Function Codes `0x03` (Read Holding Registers) and `0x06` (Write Single Register) directly in firmware, removing external third-party library dependencies and guaranteeing deterministic timing.
- **Actuator & Driver Control Optimization:**
  - **Auger Feed Dispensing:** Implemented trapezoidal acceleration/deceleration speed ramps on the DRV8825 stepper driver controlling the NEMA 17 motor to eliminate auger jamming and grain crushing.
  - **Dual Solenoid Protection:** Integrated active-LOW relay management for the 12V push-pull feed cutoff gate solenoid and the 12V water refill solenoid valve with automatic cut-off timers.
- **Sensor Calibration & Fault Tolerances:**
  - Calibrated the HX711 24-bit ADC with non-volatile tare and calibration parameters saved via ESP32 `Preferences` API.
  - Integrated median filtering on the JSN-SR04T / AJ-SR04M waterproof ultrasonic sensor to filter out surface echoes and ripples.
  - Formulated baseline calibration curves for the MQ-135 electrochemical sensor to detect ambient ammonia ($\text{NH}_3$) concentrations.

---

## 2. System Repository Integration & Backend Consolidation

### 2.1 Unified Hardware-Software Repository Baseline
- Formally committed and integrated the core subsystems into version control:
  - **KiCad Hardware Schematics & Netlists:** Isolated `feeder_sensor_module` and `actuation_module` schematics.
  - **Raspberry Pi Backend Daemons (`RPi_Backend/`):** Integrated `poller.py`, `analytical_engine.py`, `alert_service.py`, `command_service.py`, and `database.py`.
  - **Interactive Kiosk Dashboard:** Bundled dynamic frontend prototypes with `run_laptop_kiosk.py` runner and SQLite database engine (`piggery_monitor.db`).

---

## 3. Thesis Manuscript & Institutional Migration (USC BSCPE Long Format)

### 3.1 Migration to Official Department Thesis Template
- Ported the research manuscript into the official University of San Carlos Bachelor of Science in Computer Engineering Long Format Thesis Template (`USC BSCPE Long Format Thesis Template/ProjectV.tex`):
  - **Front Matter:** Added institutional title pages, university crest, approval declaration, acknowledgments, and abstract.
  - **Chapter 1 (Introduction):** Outlined general and specific project objectives, problem background, scope, and technical limitations.
  - **Chapter 2 (Review of Related Literature):** Compiled comprehensive thematic reviews supported by over 550 peer-reviewed references across livestock automation, sensor telemetry, and biosecurity.
  - **Chapter 3 (Methodology):** Formulated detailed hardware architecture specifications, hopper/trough volumetric equations, circuit block diagrams, FreeRTOS state machines, and RS-485 Modbus register maps.
  - **Chapter 4 (Results and Discussion):** Formulated the experimental testing framework, master verification matrix, baseline calibration tables, and statistical acceptance protocols.
  - **Chapter 5 (Conclusion & Recommendations):** Structured the project synthesis and scalability roadmap for commercial deployments.

### 3.2 Master Testing & Performance Verification Matrix Formulation
- Established sixteen quantitative evaluation protocols with defined acceptance criteria:
  - **Feed Dispensing Accuracy (FDA):** Mean $\ge 95.0\%$ accuracy across 90 test trials.
  - **Schedule Execution Verification:** Autonomous execution within $\pm 30\text{ s}$ of scheduled feeding time.
  - **Load Cell Calibration Linearity:** Correlation coefficient $R^2 \ge 0.99$ and error $\le \pm 2.0\%$ across 10 calibration runs.
  - **Water Level Sensor Accuracy:** Measurement accuracy within $\pm 1.0\text{ cm}$ of physical dipstick measurements with refill triggering at $< 40\%$ trough capacity.
  - **MQ-135 Gas Detection Accuracy:** Reliable critical alert triggering at $\ge 25\text{ ppm}$ in at least 9 out of 10 exposure trials.
  - **System Uptime & Data Persistence:** Target system uptime $U_{\text{sys}} \ge 95.0\%$ and event-record completeness $ERC \ge 99.0\%$ over a 72-hour continuous trial.
  - **Alert Response Accuracy (ARA):** Detection and dispatch within $\le 1.0\text{ s}$ of an anomaly event.

---

## 4. Summary of October Deliverables

| Deliverable Area | Technical Achievements & Artifacts |
| :--- | :--- |
| **Edge Firmware** | Dual-core FreeRTOS sketch (`FeederNode_Full_Integrated.ino`) integrating HX711, JSN-SR04T, MQ-135, DRV8825 stepper, and zero-dependency Modbus RTU slave engine. |
| **System Integration** | Integrated KiCad hardware netlists, backend Python daemons, and laptop kiosk dashboard into unified Git history. |
| **Thesis Documentation** | Complete compilation of the USC BSCPE Long Format Thesis (`ProjectV.pdf`), featuring Chapters 1 through 5, institutional front matter, and 550+ citations. |
| **Testing Protocols** | Formulation of Chapter 4's 16-metric experimental verification framework and quantitative master testing matrix. |

---

## 5. Next Steps (Planned for November 2026)
1. **Automated Manuscript Verification:** Implement static defect and consistency proofing scripts to audit references, equations, and cross-references.
2. **LoRa-to-GSM Remote Gateway Firmware:** Complete firmware routines for the remote alert transceiver module (`LoRa_GSM_Gateway/`).
3. **Hardware Assembly & Physical Enclosure:** Assemble mechanical hopper mounts, auger shafts, and modular PCB enclosures for live piggery bench testing.
4. **Long-Term Persistence Run:** Execute the 72-hour automated telemetry logging trial to satisfy the master verification criteria.
