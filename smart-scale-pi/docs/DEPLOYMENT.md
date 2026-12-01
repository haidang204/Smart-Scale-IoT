# Raspberry Pi deployment — V2.1 development source export

These commands describe a later destination installation; no application, firewall or hardware command was run during export preparation. Supply the model first using [MODEL_SETUP.md](../MODEL_SETUP.md). Windows destination is `<repo>/smart-scale-pi`, used to store/integrate Pi source; run Main on Raspberry Pi Linux, not Windows. Keep Backend Windows and STM32 firmware separate. No automatic firewall installation is included.

## Dependencies

Historical baseline: Debian13 trixie ARM64 / Python3.13.5. New installs have not been tested. Prepare the matching Pi OS repositories, Camera v2/libcamera support, Chromium and Tk for ROI editor. Example OS packages: `python3-venv python3-picamera2 python3-libcamera python3-numpy python3-pil python3-yaml python3-tk chromium iproute2`. Package availability depends on Pi OS release; the two requirements files are proposed direct dependencies, not lockfiles or a full OS image.

```bash
cd /path/to/Smart-Scale-IoT/smart-scale-pi
python3 -m venv --system-site-packages .venv
.venv/bin/python -m pip install -r requirements-main.txt
mkdir -p /home/pi/fruit_cam_test
python3 -m venv --system-site-packages /home/pi/fruit_cam_test/.venv
/home/pi/fruit_cam_test/.venv/bin/python -m pip install -r requirements-ai.txt
```

[ai_service.py](../ai_service.py) hardcodes `/home/pi/fruit_cam_test/.venv/bin/python`. Recreate that path; changing it requires a later source change and verification. Worker packages need compatible ARM64 wheels. Historical torch/torchvision versions may need the original trusted wheel source, which is not recorded here. Stop installation if matching wheels cannot be obtained; do not silently substitute a different inference stack. Product Memory uses optional ai-edge-litert and an archived TFLite model; it is not needed by normal YOLO-only startup. Main still imports numpy/Pillow-dependent research modules.

## Private configuration and Backend

Create a private `.env` from [.env.example](../.env.example), mode0600, with Backend IPv4 URL/port8000 and Device API Key obtained through an operator-approved secret channel. Replace placeholder key; do not commit it. Process environment overrides `.env`. The sanitized sample contains only deployment settings and disabled research switches. Normal Main is YOLO-only. No research dataset/background/model is shipped. Provision the existing Backend API/catalog with the six ai_label→SKU mappings, active products and correct VND/kg prices. A new installation without a cached catalog needs the intended Backend reachable before sales. No sample database/cache is shipped.

For a NEW device only, enroll a unique operator password locally, with hidden input:

```bash
.venv/bin/python -B operator_access.py
```

This creates private `data/operator-access.json`; no default password or HTTP enrollment exists and existing enrollment is not overwritten. Keep all `data/` private: SQLite carts/payment/outbox/notifications/retired ledger, operator hash and connection active/pending/LKG configuration. Never replace an existing device database with an empty one or a pre-retirement backup. Database restore and migration are outside this plan.

## Camera IMX219, UART5 and ROI

Use Raspberry Pi Camera v2 IMX219 with the matching ribbon orientation and the existing mount. The source creates Picamera2 and captures the configured640×480 main stream; Pi OS libcamera/Picamera2 must be available through system-site-packages. Do not open a second camera process while Main is running. No camera discovery/capture was run during export preparation.

Power off safely before wiring; follow the board pinout and existing hardware wiring record. Keep the operator-approved TX→RX, RX←TX and common GND wiring, with matching 3.3V UART logic. The repository does not establish exact Pi/STM32 pin mapping or overlay; obtain the existing wiring diagram and verify actual routing before power-on. Do not infer GPIO pins from the tty name. [serial_reader.py](../serial_reader.py) requires `/dev/ttyAMA5`,115200 and line messages READY/CALIBRATION_REQUIRED/CALIBRATION_SAVED, STATE EMPTY/MOVING/STABLE, WEIGHT grams STABLE and ERROR HX711. Enable the matching Pi UART5 overlay/permissions under the hardware maintainer's procedure; do not change firmware/calibration to make the source fit. Do not run serial_test concurrently with Main.

The shipped [roi_config.json](../roi_config.json) is the current device's actual polygon_crop geometry for640×480, not a universal ROI template. Preserve it for this hardware; a new camera/tray mounting needs operator calibration using [configure_roi.py](../configure_roi.py), [roi_editor.py](../roi_editor.py), [roi_yolo_preview.py](../roi_yolo_preview.py) and [check_camera_fov.py](../check_camera_fov.py). These tools can access camera/write ROI, so schedule separately with Main stopped. No calibration or ROI change was performed for export preparation. Weight calibration is STM32-owned; no new Pi weight-calibration flow is provided.

## Main, Kiosk and connection settings

Only start once all private configuration and model hashes are verified and no duplicate Main exists:

```bash
cd /path/to/Smart-Scale-IoT/smart-scale-pi
.venv/bin/python -u main.py
# In a separate Pi desktop/VNC terminal once UI is ready:
sh start_kiosk.sh
```

Kiosk uses `http://127.0.0.1:8080`. Use default `run(research=False)`. Main owns camera, UART, AI worker, catalog SSE/polling, cart/outbox, cash/QR and notifications. SIGINT through Main's terminal allows finally cleanup. Do not create a second instance or delete locks/WAL. Cash requires actual receipt of money; QR paid requires Backend ACK. Local retired ledger prevents replay; never reset it to unblock a transaction.

Open local Kiosk settings and unlock with operator password. AUTO proposes saved address then an eligible default gateway; MANUAL accepts IPv4/port. Check and verify on the trusted Windows screen that the Backend AND database are the intended instance; health alone is not identity proof. Discovery does not send Device key. Save is a guarded pending private configuration, not hot-switch or an edit to `.env`. Finish/resolve cart, payment, review, pending outbox and leases first. Within10minutes operator may SIGINT Main and start it once; startup rechecks state and activates eligible pending settings. Otherwise active/LKG remain. Cancel pending or re-enter/check previous configuration; do not bypass guards or alter payment/DB state. HTTP LAN trust remains a limitation.

## NAT loopback on the current device

Operator confirmed LOCAL_PEER_REJECTED was resolved by an exception for loopback before broad POSTROUTING MASQUERADE and persisted with netfilter-persistent; Kiosk unlock succeeded. This is operator evidence, not a firewall audit in this session. The relevant exception shape was `-o lo -s 127.0.0.0/8 -d 127.0.0.0/8 -j RETURN` before matching NAT. A new device may not have this NAT rule/problem. If encountered, a network maintainer must inspect its actual NAT/proxy configuration and separately approve a minimal fix/persistence procedure. No unconditional iptables command, guard bypass or password reset is part of deployment.

## Diagnostics

[operator_diagnostics.py](../operator_diagnostics.py) is off by default. Opt-in `SMART_SCALE_OPERATOR_DIAGNOSTICS=1` is a process-environment setting, not a persistent default. Logging is bounded and records reason/correlation/status and numeric socket peer information; it does not accept request headers, bodies, passwords or session tokens. Runtime diagnostic JSONL stays private under data/ and must not be published. An auth error is not a reason to weaken local-only checks or reset an existing password.

## Tests and maintenance limits

No regression, inference, camera/UART, live HTTP, payment or restart was run for this preparation. Static AST/reference/hash/allowlist checks do not certify a fresh install. AUTO/MANUAL real Wi-Fi-change acceptance remains deferred by operator.

Payment test source [test_payments.py](../tests/test_payments.py) is copied unchanged; [SEPAY_API_EXAMPLES.json](../SEPAY_API_EXAMPLES.json) is newly authored **synthetic configuration**, not the Pi's original capture. It has reserved .invalid QR URLs and a non-account placeholder, with no bank recipient, webhook, credential or raw payment data. Its provenance and static validation are documented in [fixture notes](../tests/SYNTHETIC_PAYMENT_FIXTURES.md). Treat it as a test fixture, never payment configuration. No test requests should be sent to those URLs.

The export keeps Python/JS tests with their local import dependencies. The real TFLite/cache-JPEG integration test and production handoff/cleanup/recovery tests remain excluded. Full regression has not been run. Model contract tests require provisioning the separately withheld production bundle first. Optional research/CLI tests may require additional packages/assets. [requirements-dev.txt](../requirements-dev.txt) contains proposed test dependencies, not certification of a fresh installation.

Maintenance utilities are source only, without approval documents or production evidence. [tools/stable_release_checkpoint.py](../tools/stable_release_checkpoint.py) stays under tools. The synthetic retired_clone_cleanup.py remains at its import-compatible root location. Production cleanup/recovery scripts and dependent tests are withheld from this export because they bind private evidence; all original files remain untouched on Pi. Moving retained utilities under tools requires wrappers and tests later. Never invoke cleanup/recovery as part of source installation. Historical production evidence and bound maintenance utilities are outside this source release; later publication requires a separately reviewed sanitized variant.

## Connection acceptance status

V2.1 is development source, not a new Stable tag. Operator-confirmed Kiosk unlock and persisted NAT fix are accepted as reported. AUTO/MANUAL after a real Wi-Fi change remains intentionally deferred. AUTO provides candidates; it never proves Backend/database identity automatically. No new network acceptance, cold-start proof or hardware certification is claimed.
