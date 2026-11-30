# PROJECT SCHEDULE AND TASK MONITORING REPORT (AUGUST TO OCTOBER 2026)
**Department of Computer Engineering — University of San Carlos**  
**Course:** CPE 3301L (CPE Design 1) / CPE 4101L (CPE Design 2)

---

## Document Header & Metadata

- **Term:** [x] 1st Semester AY 2026–2027  
- **Project Title:** Integrated Automated Feeding and Watering System with Centralized Data Monitoring for Commercial Piggeries  
- **Proponents:**  
  - Pace, Vaun Michael C.  
  - Parras, Paul Andrew F.  
  - Soriano, Lorenz Anthony L.  
- **Adviser:** Engr. Alvin Joseph S. Macapagal  
- **Asst. Adviser / Co-Adviser:** Engr. Jan Dave Q. Campañera  

---

## A. Project Schedule and Task Plan

| # | Task / Activity | Expected Output / Deliverable | Assigned Member(s) | Target Date | Actual / Expected Completion | Status |
|---|---|---|---|---|---|---|
| **1** | **Backend Architecture & Modbus Poller** | Functional multi-threaded polling daemon (`poller.py`), analytics anomaly engine (`analytical_engine.py`), and SQLite persistence layer (`database.py`) | Paul Andrew Parras | Aug 15, 2026 | Aug 4, 2026 | **Completed** |
| **2** | **Sensor Characterization & Calibration** | Calibration curves, non-volatile tare saving, and bench test sketches for HX711, ultrasonic (AJ-SR04M / JSN-SR04T), and MQ-135 sensors | Lorenz Anthony Soriano | Aug 25, 2026 | Aug 11, 2026 | **Completed** |
| **3** | **Modular PCB & Hardware Redesign** | Decoupled KiCad schematics and netlists separating low-noise sensing (`feeder_sensor_module`) from high-power inductive actuation (`actuation_module`) with DC-DC buck protection | Vaun Michael Pace | Sep 15, 2026 | Sep 4, 2026 | **Completed** |
| **4** | **Actuation Control & Stepper Tuning** | DRV8825 trapezoidal ramp profile calibration to prevent auger binding; 12V push-pull feed cutoff gate & water solenoid relay timing routines | Lorenz Anthony Soriano, Vaun Michael Pace | Sep 25, 2026 | Oct 1, 2026 | **Completed** |
| **5** | **Laptop Kiosk Bridge & Real-Time Dashboard** | Standalone runner (`run_laptop_kiosk.py`) with SQLite WAL database, dynamic pen discovery, live 2-screen UI sync, modal controls, and diagnostic console | Paul Andrew Parras | Sep 30, 2026 | Sep 30, 2026 | **Completed** |
| **6** | **Integrated Dual-Core FreeRTOS Firmware** | Consolidated firmware (`FeederNode_Full_Integrated.ino`) with Core 0 sensor loop and Core 1 in-house Modbus RTU slave stack (FC 0x03, 0x06) | All (Firmware: Soriano, Pace; Modbus: Parras) | Oct 10, 2026 | Oct 5, 2026 | **Completed** |
| **7** | **USC BSCPE Long-Format Thesis Migration** | Full multi-chapter thesis manuscript (`ProjectV.tex` / `thesis.tex`) with institutional front matter, Chapters 1–5, 550+ references, and 16-metric verification matrix | All (Pace, Parras, Soriano) | Oct 25, 2026 | Oct 30, 2026 | **Completed** |
| **8** | **Mechanical Auger Chute & PCB Enclosure Fabrication** | Assembled PVC hopper mounts, motorized auger chute shaft, and weather-sealed NEMA/IP-rated electronics enclosures | Vaun Michael Pace, Lorenz Anthony Soriano | Oct 31, 2026 | Nov 18, 2026 | **Delayed** |
| **9** | **LoRa-to-GSM Remote Alert Gateway** | Dedicated transceiver module (`LoRa_GSM_Gateway.ino`) receiving telemetry packets and dispatching SMS alerts via SIM800L | Paul Andrew Parras, Lorenz Anthony Soriano | Oct 31, 2026 | Nov 15, 2026 | **Ongoing** |
| **10** | **72-Hour Continuous Persistence & Verification Trial** | Execution of Test 3.2 ($ERC \ge 99\%$) and Test 3.3 ($U_{\text{sys}} \ge 95\%$) long-term logging run | All | Nov 10, 2026 | Nov 22, 2026 | **Ongoing** |

---

## B. Task Accomplishment and Monitoring

| Team Member | Assigned Task(s) | Accomplishment during Period | Output / Evidence | % Accomplished | Status |
|---|---|---|---|---|---|
| **Paul Andrew F. Parras** | Central backend daemons; RS-485 Modbus protocol engine; SQLite persistence layer; Kiosk runner & dynamic frontend integration; LoRa-to-GSM alert bridge. | • Developed complete `RPi_Backend/` suite (`poller.py`, `analytical_engine.py`, `alert_service.py`, `database.py`).<br>• Built standalone `run_laptop_kiosk.py` runner with SQLite WAL mode.<br>• Overhauled `WebsitePrototype/` (`app.js`, `ui.js`, `keypad.js`) for two-way Screen 1/Screen 2 sync and diagnostic terminal.<br>• Authored deterministic Modbus RTU slave routines (FC 0x03, 0x06) inside `FeederNode_Full_Integrated.ino`. | • 8,680+ lines committed in Git (`2b87cdd`, `f935b61`).<br>• Working SQLite database (`piggery_monitor.db`).<br>• Passing Modbus poll cycles at 115200 baud without dropped frames. | **90%** | **Completed / Ahead** |
| **Lorenz Anthony L. Soriano** | Sensor calibration & characterization; ADC filtering; actuator drivers & stepper motor tuning; dual-core FreeRTOS firmware; LoRa gateway firmware. | • Calibrated HX711 load cell with non-volatile tare in ESP32 `Preferences`.<br>• Tested ultrasonic sensors (AJ-SR04M & JSN-SR04T) and implemented median ripple filtering.<br>• Optimized DRV8825 stepper acceleration ramps for auger dispensing (`StepperMotor_DRV8825_Test.ino`).<br>• Co-developed `FeederNode_Full_Integrated.ino` FreeRTOS task partition. | • Firmware sketches in `Test_Firmware/`.<br>• Linear load cell calibration data ($R^2 \ge 0.99$).<br>• Standalone driver tests for stepper and 12V push-pull solenoid. | **85%** | **Completed / Ongoing** |
| **Vaun Michael C. Pace** | Modular KiCad schematic & netlist redesign; power isolation & DC-DC regulation; mechanical hopper & chute drafting; USC thesis manuscript formatting. | • Decoupled monolithic schematic into `feeder_sensor_module` and `actuation_module` in KiCad.<br>• Validated 12V-to-5V buck regulation preventing inductive brownouts.<br>• Ported manuscript into USC BSCPE Long-Format template (`ProjectV.tex`), structuring Chapters 1–5 and 550+ citations.<br>• Formulated Chapter 4 Master Verification Matrix (Table 4.1). | • KiCad schematics & netlists in `Hardware_Design/`.<br>• Compiled PDF manuscript (`ProjectV.pdf`).<br>• Signed approval documentation (`GroupV_Approval_Signed.pdf`). | **85%** | **Completed / Ongoing** |

---

## C. Schedule Variance and Issues

| Task / Deliverable | Planned Completion | Actual / Expected Completion | Variance | Reason for Variance | Corrective Action / Adjustment |
|---|---|---|---|---|---|
| **1. Modular Hardware Schematics** | Sep 15, 2026 | Sep 4, 2026 | **-11 days (Ahead)** | Decoupled sensor and actuation circuitry early to prevent high inductive motor noise on sensor ADC lines. | Finalized KiCad netlists early; enabled parallel firmware development. |
| **2. Stepper Auger Dispensing Tuning** | Sep 25, 2026 | Oct 1, 2026 | **+6 days** | Abrupt start/stop caused feed binding and grain crushing during initial auger trials. | Implemented trapezoidal acceleration/deceleration speed ramps in DRV8825 driver firmware. |
| **3. Integrated Dual-Core Firmware** | Oct 10, 2026 | Oct 5, 2026 | **-5 days (Ahead)** | Elimination of external third-party Modbus libraries simplified FreeRTOS dual-core task synchronization. | Bench-tested Core 0 sensor telemetry and Core 1 Modbus engine on ESP32 development boards. |
| **4. USC BSCPE Long-Format Manuscript** | Oct 25, 2026 | Oct 30, 2026 | **+5 days** | Extensive restructuring required to format Chapters 1–5, compile 550+ references, and formalize the 16-metric test matrix. | Successfully built and verified `ProjectV.pdf` with automated proofing scan scripts (`proofing_scan.py`). |
| **5. Mechanical Fabrication & PCB Enclosures** | Oct 31, 2026 | Nov 18, 2026 | **+18 days (Delayed)** | Material acquisition delays for sanitary PVC hopper cones and custom weatherproof NEMA enclosures. | Repurposed modular bench-test frames to validate electronics while final physical enclosures are assembled. |
| **6. LoRa-to-GSM Remote Gateway** | Oct 31, 2026 | Nov 15, 2026 | **+15 days** | Focus prioritized on core RS-485 wired bus stability and SQLite persistence before expanding to wireless LoRa links. | Transceiver firmware (`LoRa_GSM_Gateway.ino`) scheduled for bench verification following physical enclosure assembly. |

---

## D. Upcoming Tasks

| # | Task / Activity | Expected Output | Assigned Member(s) | Target Completion Date | Required Resources / Support |
|---|---|---|---|---|---|
| **1** | **Mechanical Enclosure & Auger Mounting** | Assembled physical feeder rig with hopper, auger chute, and load cell mount | Vaun Michael Pace, Lorenz Anthony Soriano | Nov 18, 2026 | Workshop tools, PVC pipes, brackets, 3D printed/acrylic mounts |
| **2** | **LoRa-to-GSM Remote Gateway Validation** | End-to-end alert transmission from host controller to caretaker phone | Paul Andrew Parras, Lorenz Anthony Soriano | Nov 15, 2026 | LoRa RFM95 / SX1278 transceiver, SIM800L GSM module, active SIM card |
| **3** | **72-Hour Continuous Logging Run** | Verified test logs meeting $U_{\text{sys}} \ge 95\%$ and $ERC \ge 99\%$ criteria | All members | Nov 22, 2026 | Raspberry Pi 4 Model B, ESP32 nodes, uninterruptible power supply (UPS) |
| **4** | **Chapter 4 Empirical Data Population** | Populated calibration and accuracy tables in `Chapter4/chapter4.tex` | All members | Nov 25, 2026 | Bench testing logs, digital scale, graduated cylinder, dipstick |
| **5** | **Manuscript Defect Scrubbing & Pre-Defense Review** | Clean, defect-free PDF draft reviewed by thesis advisers | All members | Nov 28, 2026 | `scripts/proofing_scan.py`, adviser consultation feedback |
