# Smart Scale — Raspberry Pi V2.1 development

This package contains the current V2.1 working-tree source, including untracked connection/operator files; it is not an export of the older V2.0 Git tree. The unchanged V2.0 Stable reference is commit `f2f09e4cc56992be413d1b4bb3e863221fc75e4e` / tag `v2.0.0-stable`. No new commit/tag was created.

Production flow: STM32/HX711/load cell → UART5 `/dev/ttyAMA5` at115200 → IMX219 camera/approved ROI → YOLO11n NCNN640 → explicit product confirmation/cart → cash or Backend-confirmed QR → durable outbox/notifications. Local retired-order guard, payment FSM and source remain unchanged. Research source still imported by Main is retained for compatibility; normal startup uses `run(research=False)`.

Start with [deployment](docs/DEPLOYMENT.md), [MODEL_SETUP](MODEL_SETUP.md), [main requirements](requirements-main.txt), [worker requirements](requirements-ai.txt), [test requirements](requirements-dev.txt), [environment example](.env.example) and [synthetic payment fixture notes](tests/SYNTHETIC_PAYMENT_FIXTURES.md).

**Model files and all production/private runtime data are excluded.** Provide the exact separately authorized model bundle and private configuration before running. Do not use this source to replace/reset the database or retired ledger on an existing production device. Source packages alone do not reproduce an OS image, Backend database or worker wheel repository.

The Backend address is pinned during a run. AUTO proposes saved/default-route candidates; health only proves reachability. An authenticated local operator must verify the same Backend AND database before saving. MANUAL uses IPv4/port; save queues a guarded pending configuration and requires controlled restart, not hot-switch. Operator reports Kiosk unlock succeeded after the NAT loopback exception persisted with netfilter-persistent. AUTO/MANUAL on changed Wi-Fi is **not yet accepted**. NAT troubleshooting is conditional; no firewall rule is applied automatically.

The package includes source, UI, current device ROI, operational ROI tools and synthetic tests. No .git, .env, venv, DB/WAL/SHM, operator hash/token, API key, connection runtime JSON, logs, browser profiles, production evidence, backups, old models or datasets are shipped. No full regression, Main/Kiosk startup, inference or hardware acceptance was run for this export. See [licensing notes](docs/LICENSING_NOTES.md) before publication/deployment.


## Monorepo integration

Source is now under `smart-scale-pi/` in the unified repository. See the [Vietnamese root README](../README.md) and [third-party notices](../THIRD_PARTY_NOTICES.md). Windows is the source-storage/integration host, not the Pi runtime. All executable source and test bytes match the transferred Pi export; only integration documentation may differ, as recorded privately. No model bundle is included.
