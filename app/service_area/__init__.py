"""M6: pincode-based customer service area (Visakhapatnam pilot).

OFF by default (`Settings.service_area_enforcement_enabled`). When off,
nothing here is loaded and customer booking behaves exactly as before.
When on, the Owner-approved configuration (`config.py`) is validated in
full at startup — any problem refuses startup, never accept-all — and each
NEW customer booking's pin must fall inside an ENABLED pincode whose
territory exists and is active (`check.py`). No booking field, database
column or migration is involved. See `docs/service_area_pincodes.md`."""
