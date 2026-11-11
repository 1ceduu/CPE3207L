/**
 * TimTissis Kiosk Dashboard — Touchscreen Virtual Numpad & Keypad
 * Designed specifically for Raspberry Pi 7" touchscreen kiosk displays (800x480 / 1024x600).
 * Operates entirely within the browser DOM (z-index: 1000) to ensure 100% reliability
 * when Chromium runs in fullscreen / kiosk mode without relying on external OS keyboards.
 */

let activeConfig = null;
let currentBuffer = "";
let isFirstKey = true;

/**
 * Creates and injects the Keypad DOM if not already present.
 */
export function ensureKeypadDOM() {
    if (document.getElementById("virtual-keypad-backdrop")) return;

    const backdrop = document.createElement("div");
    backdrop.id = "virtual-keypad-backdrop";
    backdrop.className = "keypad-modal-backdrop";
    backdrop.onclick = (e) => {
        if (e.target === backdrop) closeKeypad();
    };

    backdrop.innerHTML = `
        <div class="keypad-container" id="virtual-keypad">
            <div class="keypad-header">
                <div class="keypad-title-wrap">
                    <span class="keypad-icon" id="keypad-icon">⌨️</span>
                    <span class="keypad-title" id="keypad-title">Enter Value</span>
                </div>
                <button class="keypad-close" type="button" onclick="window.closeKeypad()">✕</button>
            </div>

            <div class="keypad-screen">
                <div class="keypad-display-left">
                    <span class="keypad-val" id="keypad-val-display">0</span>
                    <span class="keypad-cursor"></span>
                </div>
                <span class="keypad-unit-badge" id="keypad-unit-badge">kg</span>
            </div>

            <div class="keypad-presets" id="keypad-presets-row"></div>

            <div class="keypad-grid" id="keypad-grid">
                <button type="button" class="keypad-key" data-key="1">1</button>
                <button type="button" class="keypad-key" data-key="2">2</button>
                <button type="button" class="keypad-key" data-key="3">3</button>
                <button type="button" class="keypad-key" data-key="4">4</button>
                <button type="button" class="keypad-key" data-key="5">5</button>
                <button type="button" class="keypad-key" data-key="6">6</button>
                <button type="button" class="keypad-key" data-key="7">7</button>
                <button type="button" class="keypad-key" data-key="8">8</button>
                <button type="button" class="keypad-key" data-key="9">9</button>
                <button type="button" class="keypad-key keypad-special" id="keypad-special-btn" data-key=".">.</button>
                <button type="button" class="keypad-key" data-key="0">0</button>
                <button type="button" class="keypad-key keypad-backspace" id="keypad-backspace-btn" data-key="BACKSPACE">⌫</button>
            </div>

            <div class="keypad-actions">
                <button type="button" class="keypad-act-btn clear" onclick="window.keypadClear()">Clear</button>
                <button type="button" class="keypad-act-btn cancel" onclick="window.closeKeypad()">Cancel</button>
                <button type="button" class="keypad-act-btn done" onclick="window.keypadConfirm()">Done ✓</button>
            </div>
        </div>
    `;

    document.body.appendChild(backdrop);

    // Wire up key clicks in the grid
    const grid = backdrop.querySelector("#keypad-grid");
    grid.addEventListener("click", (e) => {
        const btn = e.target.closest(".keypad-key");
        if (!btn) return;
        const key = btn.dataset.key;
        handleKey(key);
    });

    // Wire physical keyboard when numpad is open
    document.addEventListener("keydown", (e) => {
        const modal = document.getElementById("virtual-keypad-backdrop");
        if (!modal || !modal.classList.contains("open")) return;

        if (e.key >= "0" && e.key <= "9") {
            handleKey(e.key);
            e.preventDefault();
        } else if (e.key === "." || e.key === "+") {
            handleKey(e.key);
            e.preventDefault();
        } else if (e.key === "Backspace") {
            handleKey("BACKSPACE");
            e.preventDefault();
        } else if (e.key === "Escape") {
            closeKeypad();
            e.preventDefault();
        } else if (e.key === "Enter") {
            keypadConfirm();
            e.preventDefault();
        }
    });
}

/**
 * Opens the keypad modal with the given configuration options.
 */
export function openKeypad(options) {
    ensureKeypadDOM();
    activeConfig = options || {};

    const backdrop = document.getElementById("virtual-keypad-backdrop");
    const titleEl = document.getElementById("keypad-title");
    const iconEl = document.getElementById("keypad-icon");
    const unitBadge = document.getElementById("keypad-unit-badge");
    const specialBtn = document.getElementById("keypad-special-btn");
    const presetsRow = document.getElementById("keypad-presets-row");

    // Title & Icon
    titleEl.textContent = activeConfig.title || "Enter Value";
    iconEl.textContent = activeConfig.icon || (activeConfig.type === "phone" ? "📱" : "⌨️");

    // Unit
    if (activeConfig.unit) {
        unitBadge.textContent = activeConfig.unit;
        unitBadge.style.display = "inline-flex";
    } else {
        unitBadge.style.display = "none";
    }

    // Determine initial buffer
    let initialVal = "";
    if (activeConfig.initialValue !== undefined) {
        initialVal = String(activeConfig.initialValue);
    } else if (activeConfig.target) {
        initialVal = String(activeConfig.target.value || "");
    }
    currentBuffer = initialVal.trim();
    isFirstKey = true; // First key press can replace initial value if desired

    // Configure special key (row 4, col 1)
    if (activeConfig.type === "phone") {
        specialBtn.textContent = "+";
        specialBtn.dataset.key = "+";
        specialBtn.disabled = false;
        specialBtn.style.opacity = "1";
    } else if (activeConfig.type === "decimal") {
        specialBtn.textContent = ".";
        specialBtn.dataset.key = ".";
        specialBtn.disabled = false;
        specialBtn.style.opacity = "1";
    } else {
        // Integer mode: show '00' or ±
        specialBtn.textContent = "00";
        specialBtn.dataset.key = "00";
        specialBtn.disabled = false;
        specialBtn.style.opacity = "1";
    }

    // Presets Row
    presetsRow.innerHTML = "";
    const presets = activeConfig.presets || [];
    if (presets.length > 0) {
        presetsRow.style.display = "flex";
        presets.forEach((preset) => {
            const pill = document.createElement("button");
            pill.type = "button";
            pill.className = "keypad-preset-pill";
            pill.textContent = (activeConfig.unit && !preset.includes(activeConfig.unit) && activeConfig.type !== "phone")
                ? `${preset} ${activeConfig.unit}`
                : preset;
            pill.onclick = () => {
                currentBuffer = String(preset);
                isFirstKey = false;
                updateDisplay();
            };
            presetsRow.appendChild(pill);
        });

        // Add step adjustments if decimal
        if (activeConfig.type === "decimal") {
            const stepUp = document.createElement("button");
            stepUp.type = "button";
            stepUp.className = "keypad-preset-pill step-pill";
            stepUp.textContent = "+0.1";
            stepUp.onclick = () => {
                let v = parseFloat(currentBuffer || "0") + 0.1;
                currentBuffer = v.toFixed(1);
                isFirstKey = false;
                updateDisplay();
            };
            presetsRow.appendChild(stepUp);

            const stepDown = document.createElement("button");
            stepDown.type = "button";
            stepDown.className = "keypad-preset-pill step-pill";
            stepDown.textContent = "−0.1";
            stepDown.onclick = () => {
                let v = Math.max(0, parseFloat(currentBuffer || "0") - 0.1);
                currentBuffer = v.toFixed(1);
                isFirstKey = false;
                updateDisplay();
            };
            presetsRow.appendChild(stepDown);
        }
    } else {
        presetsRow.style.display = "none";
    }

    updateDisplay();
    backdrop.classList.add("open");
}

/**
 * Handles virtual and physical key strokes.
 */
function handleKey(key) {
    if (key === "BACKSPACE") {
        if (currentBuffer.length > 0) {
            currentBuffer = currentBuffer.slice(0, -1);
        }
        isFirstKey = false;
        updateDisplay();
        return;
    }

    // If first key pressed on a non-empty field, decide whether to replace or append
    if (isFirstKey) {
        // If typing a digit or prefix and field had default text, replace it
        if (key >= "0" && key <= "9") {
            currentBuffer = key;
            isFirstKey = false;
            updateDisplay();
            return;
        }
        isFirstKey = false;
    }

    if (key === ".") {
        if (activeConfig && activeConfig.type === "decimal") {
            if (!currentBuffer.includes(".")) {
                currentBuffer = (currentBuffer === "" ? "0." : currentBuffer + ".");
            }
        }
    } else if (key === "+") {
        if (activeConfig && activeConfig.type === "phone") {
            if (!currentBuffer.startsWith("+")) {
                currentBuffer = "+" + currentBuffer;
            }
        }
    } else if (key === "00") {
        if (currentBuffer !== "" && currentBuffer !== "0") {
            currentBuffer += "00";
        }
    } else {
        // Normal digit (0-9)
        // Length limits
        if (activeConfig && activeConfig.type === "phone") {
            if (currentBuffer.length < 16) {
                currentBuffer += key;
            }
        } else {
            // Numeric inputs
            if (currentBuffer === "0" && key !== ".") {
                currentBuffer = key;
            } else if (currentBuffer.length < 8) {
                currentBuffer += key;
            }
        }
    }

    updateDisplay();
}

/**
 * Updates the big live display with current buffer.
 */
function updateDisplay() {
    const displayEl = document.getElementById("keypad-val-display");
    if (!displayEl) return;

    if (currentBuffer === "") {
        displayEl.textContent = "—";
        displayEl.style.opacity = "0.45";
    } else {
        displayEl.textContent = currentBuffer;
        displayEl.style.opacity = "1";
    }
}

/**
 * Clears the current input buffer.
 */
export function keypadClear() {
    currentBuffer = "";
    isFirstKey = false;
    updateDisplay();
}

/**
 * Closes the keypad modal without applying.
 */
export function closeKeypad() {
    const backdrop = document.getElementById("virtual-keypad-backdrop");
    if (backdrop) backdrop.classList.remove("open");
    activeConfig = null;
    currentBuffer = "";
}

/**
 * Confirms and commits the entered value to the target input or callback.
 */
export function keypadConfirm() {
    if (!activeConfig) {
        closeKeypad();
        return;
    }

    let finalVal = currentBuffer.trim();

    // Validation & formatting based on type
    if (activeConfig.type === "phone") {
        // Auto format 09... to +639... if requested
        if (finalVal.startsWith("09") && finalVal.length === 11) {
            finalVal = "+63" + finalVal.substring(1);
        } else if (!finalVal.startsWith("+") && finalVal.startsWith("63")) {
            finalVal = "+" + finalVal;
        }
    } else if (activeConfig.type === "decimal") {
        let num = parseFloat(finalVal);
        if (isNaN(num)) num = activeConfig.min !== undefined ? activeConfig.min : 0.0;
        if (activeConfig.min !== undefined) num = Math.max(activeConfig.min, num);
        if (activeConfig.max !== undefined) num = Math.min(activeConfig.max, num);
        finalVal = num.toFixed(1);
    } else if (activeConfig.type === "integer") {
        let num = parseInt(finalVal, 10);
        if (isNaN(num)) num = activeConfig.min !== undefined ? activeConfig.min : 0;
        if (activeConfig.min !== undefined) num = Math.max(activeConfig.min, num);
        if (activeConfig.max !== undefined) num = Math.min(activeConfig.max, num);
        // Pad 2 digits for time fields if needed
        if (activeConfig.padZero && num < 10) {
            finalVal = String(num).padStart(2, "0");
        } else {
            finalVal = String(num);
        }
    }

    // Deliver to target element if present
    if (activeConfig.target) {
        const el = activeConfig.target;
        el.value = finalVal;

        // Dispatch input and change events so bound listeners execute
        el.dispatchEvent(new Event("input", { bubbles: true }));
        el.dispatchEvent(new Event("change", { bubbles: true }));
    }

    // Call custom confirmation callback if provided
    if (typeof activeConfig.onConfirm === "function") {
        activeConfig.onConfirm(finalVal);
    }

    closeKeypad();
}

/**
 * Predefined opener for standard dashboard inputs.
 */
export function openKeypadFor(targetId) {
    ensureKeypadDOM();

    if (targetId === "caretaker-phone-input") {
        const el = document.getElementById(targetId);
        openKeypad({
            target: el,
            title: "Caretaker Mobile Number",
            icon: "📱",
            type: "phone",
            unit: "Mobile",
            presets: ["+639", "09", "+63"]
        });
    } else if (targetId === "morning-amount") {
        const el = document.getElementById(targetId);
        openKeypad({
            target: el,
            title: "Morning Feed Amount",
            icon: "🌅",
            type: "decimal",
            unit: "kg",
            min: 0.1,
            max: 20.0,
            step: 0.1,
            presets: ["0.5", "1.0", "1.5", "2.0", "2.5"]
        });
    } else if (targetId === "midday-amount") {
        const el = document.getElementById(targetId);
        openKeypad({
            target: el,
            title: "Midday Feed Amount",
            icon: "☀️",
            type: "decimal",
            unit: "kg",
            min: 0.1,
            max: 20.0,
            step: 0.1,
            presets: ["0.5", "1.0", "1.5", "2.0", "2.5"]
        });
    } else if (targetId === "water-threshold-input") {
        const el = document.getElementById(targetId);
        openKeypad({
            target: el,
            title: "Water Refill Threshold",
            icon: "💧",
            type: "integer",
            unit: "%",
            min: 10,
            max: 80,
            presets: ["30", "40", "45", "50"]
        });
    } else if (targetId === "morning-hour" || targetId === "midday-hour") {
        const el = document.getElementById(targetId);
        const isMorning = targetId.startsWith("morning");
        openKeypad({
            target: el,
            title: `${isMorning ? "Morning" : "Midday"} Start Hour`,
            icon: "🕒",
            type: "integer",
            unit: "hr",
            min: 1,
            max: 12,
            padZero: true,
            presets: ["06", "07", "11", "12"]
        });
    } else if (targetId === "morning-min" || targetId === "midday-min") {
        const el = document.getElementById(targetId);
        const isMorning = targetId.startsWith("morning");
        openKeypad({
            target: el,
            title: `${isMorning ? "Morning" : "Midday"} Start Minute`,
            icon: "⏱️",
            type: "integer",
            unit: "min",
            min: 0,
            max: 59,
            padZero: true,
            presets: ["00", "15", "30", "45"]
        });
    } else if (targetId === "feed-override") {
        const valEl = document.getElementById("feed-dispatch-val");
        const currentVal = valEl ? valEl.textContent : "1.0";
        openKeypad({
            initialValue: currentVal,
            title: "Manual Override Feed Amount",
            icon: "🌾",
            type: "decimal",
            unit: "kg",
            min: 0.5,
            max: 10.0,
            step: 0.5,
            presets: ["0.5", "1.0", "1.5", "2.0", "3.0"],
            onConfirm: (val) => {
                const num = parseFloat(val) || 1.0;
                import("./data.js").then(({ state }) => {
                    state.feedDispatch = num;
                    if (valEl) valEl.textContent = num.toFixed(1);
                });
            }
        });
    }
}

/**
 * Automatically binds click / touch handlers to all dashboard inputs.
 */
export function autoBindKeypad() {
    ensureKeypadDOM();

    const targets = [
        "caretaker-phone-input",
        "morning-amount",
        "midday-amount",
        "water-threshold-input",
        "morning-hour",
        "morning-min",
        "midday-hour",
        "midday-min"
    ];

    targets.forEach((id) => {
        const el = document.getElementById(id);
        if (el) {
            el.addEventListener("click", (e) => {
                e.preventDefault();
                openKeypadFor(id);
            });
            el.setAttribute("readonly", "readonly"); // Prevents OS keyboard collision while our virtual numpad is used
            el.style.cursor = "pointer";
        }
    });

    // Also bind manual override feed display if present
    const overrideVal = document.getElementById("feed-dispatch-val");
    if (overrideVal) {
        overrideVal.style.cursor = "pointer";
        overrideVal.title = "Tap to enter exact feed amount";
        overrideVal.addEventListener("click", () => openKeypadFor("feed-override"));
    }
}

// Bind helper methods to window for direct HTML onclick access
window.openKeypad = openKeypad;
window.openKeypadFor = openKeypadFor;
window.closeKeypad = closeKeypad;
window.keypadClear = keypadClear;
window.keypadConfirm = keypadConfirm;
window.autoBindKeypad = autoBindKeypad;
