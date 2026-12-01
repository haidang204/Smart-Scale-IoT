# Licensing review status

This is a source integration/export package authorized by the project operator, not a new software license grant. No root project LICENSE identifying a distribution grant was established in the reviewed source. The owner must choose/confirm the project license and third-party obligations before GitHub publication or deployment distribution. Publication remains HOLD pending that decision; the clean archive is provided for operator review/integration.

Ultralytics is an external worker dependency, not vendored here. Its [official licensing page](https://www.ultralytics.com/license) describes AGPL-3.0 and Enterprise options. The production model metadata declares AGPL-3.0, but the audit found no verified grant for the custom training dataset/weights. All four model artifacts are excluded; private-repository status does not override the operator's model-exclusion rule. See [MODEL_SETUP.md](../MODEL_SETUP.md) for exact private provisioning requirements. No license key, invoice, agreement or model artifact is distributed.

Requirements files name external dependencies and historical versions; they do not reproduce third-party distributions or grant new rights. Obtain compatible ARM64 packages from trusted, properly licensed sources. Original worker wheel origin and a clean installation remain unverified.
