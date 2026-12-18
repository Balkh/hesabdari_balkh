"""Red-first regression for concurrent overlapping fiscal period creation."""
import queue
import threading
import time
from unittest import skipUnless
from unittest.mock import patch

from django.db import close_old_connections, connection, connections
from django.db.models.query import QuerySet
from security.test_support import AuditTriggerAwareTransactionTestCase
from security.audit_chain import verify_audit_chain

from .models import FiscalPeriod
from .services import PeriodValidationError, create_period


@skipUnless(connection.vendor == "postgresql", "Independent PostgreSQL transactions required")
class FiscalPeriodOverlapRaceTests(AuditTriggerAwareTransactionTestCase):
    def test_concurrent_overlapping_period_creation_has_one_winner(self):
        first_checked = threading.Event()
        second_checked = threading.Event()
        release = threading.Event()
        pids = queue.Queue()
        results = queue.Queue()
        original_first = QuerySet.first

        def observe_overlap(queryset):
            result = original_first(queryset)
            if queryset.model is FiscalPeriod and result is None:
                name = threading.current_thread().name
                if name == "period-race-first":
                    first_checked.set()
                    if not release.wait(30):
                        raise AssertionError("First writer was not released")
                elif name == "period-race-second":
                    second_checked.set()
            return result

        def attempt(name):
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    pids.put((name, cursor.fetchone()[0]))
                result = create_period(name=name, start_date="2026-01-01", end_date="2026-01-31")
                results.put(("created", result.pk))
            except PeriodValidationError as exc:
                results.put(("rejected", str(exc)))
            except Exception as exc:
                results.put(("unexpected", repr(exc)))
            finally:
                connections.close_all()

        first = threading.Thread(target=attempt, args=("period-race-first",), name="period-race-first")
        second = threading.Thread(target=attempt, args=("period-race-second",), name="period-race-second")
        started_second = False
        observation = None
        with patch.object(QuerySet, "first", observe_overlap):
            first.start()
            try:
                self.assertEqual(pids.get(timeout=15)[0], first.name)
                self.assertTrue(first_checked.wait(15), "First overlap check not reached")
                second.start()
                started_second = True
                name, pid = pids.get(timeout=15)
                self.assertEqual(name, second.name)
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    if second_checked.is_set():
                        observation = "both overlap checks saw no period"
                        break
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT wait_event_type FROM pg_stat_activity WHERE pid = %s", [pid])
                        row = cursor.fetchone()
                    if row and row[0] == "Lock":
                        observation = "second writer serialized by database lock"
                        break
                    if not second.is_alive():
                        observation = "second writer finished"
                        break
                    time.sleep(0.02)
                self.assertIsNotNone(observation, "Could not establish the concurrent ordering")
            finally:
                release.set()
                first.join(45)
                if started_second:
                    second.join(45)
        self.assertFalse(first.is_alive() or second.is_alive())
        outcomes = [results.get_nowait(), results.get_nowait()]
        self.assertTrue(verify_audit_chain()["valid"])
        self.assertEqual(sorted(kind for kind, _ in outcomes), ["created", "rejected"],
                         f"{observation}; outcomes={outcomes}; stored={FiscalPeriod.objects.count()}")
        self.assertEqual(FiscalPeriod.objects.count(), 1)
