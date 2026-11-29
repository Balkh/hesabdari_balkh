#!/usr/bin/env bash
# Disposable, loopback-only real browser verification. Never point at a live ERP.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
EVIDENCE="${RUNNER_TEMP:-$WORK}/party-browser-evidence"
mkdir -p "$EVIDENCE"
PY="$ROOT/backend/.venv/bin/python"
cleanup() {
  for pid in "${VITE_PID:-}" "${DJANGO_PID:-}"; do
    if [ -n "$pid" ]; then kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; fi
  done
  rm -rf "$WORK"
}
trap cleanup EXIT
export ERP_BROWSER_TEST_DB="$WORK/browser.sqlite3"
export DJANGO_SETTINGS_MODULE=erp_browser_test_settings
export PYTHONPATH="$WORK:$ROOT/backend${PYTHONPATH:+:$PYTHONPATH}"
export ERP_BROWSER_EVIDENCE="$EVIDENCE"
cat > "$WORK/erp_browser_test_settings.py" <<'PYSETTINGS'
import os
from config.settings.test import *
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3",
    "NAME": os.environ["ERP_BROWSER_TEST_DB"],
    "OPTIONS": {"transaction_mode": "IMMEDIATE", "timeout": 20}}}
ALLOWED_HOSTS = ["127.0.0.1", "localhost"]
ERP_RBAC_ENFORCEMENT = True
ERP_RBAC_ALLOW_AUTHENTICATED_ONLY = False
PYSETTINGS
cd "$ROOT/backend"
"$PY" manage.py migrate --no-input > "$EVIDENCE/migrate.log" 2>&1
"$PY" manage.py shell -c '
from django.contrib.auth import get_user_model
from security.models import Role, UserRoleAssignment
from parties.services import create_party
for username, role in [("browser-accountant", "ACCOUNTANT"), ("browser-keeper", "WAREHOUSE_KEEPER")]:
    user = get_user_model().objects.create_user(username=username, password="Browser-fixture-only-2026!")
    UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code=role))
create_party(name="Browser seed", name_fa="آزمایش", is_supplier=True, phone="private-fixture")
'
"$PY" manage.py runserver 127.0.0.1:8000 --noreload > "$EVIDENCE/backend.log" 2>&1 &
DJANGO_PID=$!
cd "$ROOT/frontend"
node node_modules/vite/bin/vite.js --host 127.0.0.1 --port 5173 --strictPort > "$EVIDENCE/vite.log" 2>&1 &
VITE_PID=$!
for url in http://127.0.0.1:8000/api/v1/health/ http://127.0.0.1:5173/; do
  ready=0
  for attempt in $(seq 1 60); do
    if curl --silent --fail "$url" >/dev/null; then ready=1; break; fi
    sleep 1
  done
  test "$ready" = 1
done
node tests/party-browser.mjs
cd "$ROOT/backend"
"$PY" manage.py shell -c '
from parties.models import Party
from accounting.models import JournalEntry
from inventory.models import StockMovement
from party_ledger.models import PartyLedgerAttribution
from security.audit_chain import verify_audit_chain
party = Party.objects.get(name="Browser created")
assert party.name_fa == "ویرایش مرورگر" and party.is_customer and party.is_supplier and party.is_active
assert not JournalEntry.objects.exists() and not StockMovement.objects.exists() and not PartyLedgerAttribution.objects.exists()
assert verify_audit_chain()["valid"]
print("Browser persistence, zero financial effects and audit integrity: PASS")
'
