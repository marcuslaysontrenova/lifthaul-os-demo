"""Two-connection reversal races; PostgreSQL is explicitly local/opt-in only."""
import os
import sqlite3
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import core
import dbconn
import protected_payment as pp

_ACTOR = {"id": 101, "role": "finance", "tenant_id": 101,
          "perms": {"marketplace.payment.manage"}}
_LOCAL_DSN = os.environ.get("LH_TEST_LOCAL_POSTGRES_DSN", "")


class _BufferedRow:
    def __init__(self, row):
        self.row = row

    def fetchone(self):
        return self.row


class _RaceConnection:
    """Synchronize after both connections independently observe no legacy reversal."""
    def __init__(self, conn, barrier):
        self.conn, self.barrier = conn, barrier

    def execute(self, sql, params=()):
        cur = self.conn.execute(sql, params)
        if sql.startswith("SELECT id FROM mkt_protected_ledger WHERE tx_id=? AND reverses_entry_id=?"):
            row = cur.fetchone()
            self.barrier.wait(timeout=10)
            return _BufferedRow(row)
        return cur

    def __getattr__(self, name):
        return getattr(self.conn, name)


class _FailLedgerInsert:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=()):
        if sql.startswith("INSERT INTO mkt_protected_ledger("):
            raise RuntimeError("synthetic failure after reversal claim")
        return self.conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self.conn, name)


class ReversalConcurrencyContract:
    def connect(self):
        raise NotImplementedError

    def seed(self):
        conn = self.connect()
        try:
            pp.init(conn)
            cur = conn.execute("INSERT INTO mkt_protected_tx(tenant_id,booking_id,carrier_id,state) "
                               "VALUES(101,1,1,'PAYMENT_REQUIRED')")
            tx = cur.lastrowid
            conn.commit()
            original = pp.append_ledger(conn, _ACTOR, tx, "funding", 100)
            return tx, original
        finally:
            conn.close()

    def test_two_connections_race_for_same_original(self):
        tx, original = self.seed()
        barrier = threading.Barrier(2)
        def worker():
            conn = self.connect()
            try:
                try:
                    pp.reverse_ledger_entry(_RaceConnection(conn, barrier), _ACTOR, original,
                                            "synthetic concurrent correction")
                    return "committed"
                except core.ConflictError:
                    return "conflict"
            finally:
                conn.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            tasks = [pool.submit(worker) for _ in range(2)]
            results = [f.result(timeout=20) for f in tasks]
        self.assertCountEqual(results, ["committed", "conflict"])
        conn = self.connect()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM mkt_protected_ledger "
                                          "WHERE event='reversal' AND tx_id=?", (tx,)).fetchone()["c"], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM mkt_protected_reversal_claims "
                                          "WHERE id=?", (original,)).fetchone()["c"], 1)
            self.assertEqual(pp.reconcile(conn, tx, actor=_ACTOR)["funded"], 0)
        finally:
            conn.close()

    def test_legacy_reversal_remains_immutable_without_claim_backfill(self):
        tx, original = self.seed()
        conn = self.connect()
        try:
            conn.execute("INSERT INTO mkt_protected_ledger(tenant_id,tx_id,event,amount,currency,"
                         "reverses_entry_id,reason,created_at) VALUES(101,?,'reversal',-100,'PHP',?,"
                         "'legacy fixture','fixture')", (tx, original))
            conn.commit()
            with self.assertRaises(core.ConflictError):
                pp.reverse_ledger_entry(conn, _ACTOR, original, "denied repeat")
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM mkt_protected_reversal_claims"
                                          ).fetchone()["c"], 0)
            self.assertEqual(pp.reconcile(conn, tx, actor=_ACTOR)["funded"], 0)
        finally:
            conn.close()

    def test_failed_ledger_insert_rolls_back_claim_and_can_retry(self):
        tx, original = self.seed()
        conn = self.connect()
        try:
            with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
                pp.reverse_ledger_entry(_FailLedgerInsert(conn), _ACTOR, original, "fixture")
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM mkt_protected_reversal_claims "
                                          "WHERE id=?", (original,)).fetchone()["c"], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) c FROM mkt_protected_ledger "
                                          "WHERE event='reversal' AND tx_id=?", (tx,)).fetchone()["c"], 0)
            pp.reverse_ledger_entry(conn, _ACTOR, original, "retry after rollback")
            self.assertEqual(pp.reconcile(conn, tx, actor=_ACTOR)["funded"], 0)
        finally:
            conn.close()


class SQLiteReversalConcurrency(ReversalConcurrencyContract, unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "synthetic.sqlite"

    def connect(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        return conn


@unittest.skipUnless(_LOCAL_DSN, "no explicitly authorized local PostgreSQL test DSN")
class PostgreSQLReversalConcurrency(ReversalConcurrencyContract, unittest.TestCase):
    def setUp(self):
        try:
            import psycopg2
            from psycopg2 import sql
            from psycopg2.extensions import parse_dsn
        except ImportError:
            self.skipTest("psycopg2 not installed")
        options = parse_dsn(_LOCAL_DSN)
        # Refuse hosted DSNs, socket/proxy defaults, service aliases, and hostaddr overrides.
        if (options.get("host") not in {"127.0.0.1", "::1"}
                or options.get("hostaddr") or options.get("service") or options.get("options")):
            self.fail("PostgreSQL test requires explicit loopback-only DSN")
        self.psycopg2, self.sql = psycopg2, sql
        self.local_host = options["host"]
        self.schema = "lh_reversal_test_" + uuid.uuid4().hex
        raw = self.open_local_raw()
        try:
            with raw.cursor() as cur:
                cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(self.schema)))
            raw.commit()
        finally:
            raw.close()
        self.addCleanup(self.remove_own_schema)

    def open_local_raw(self):
        # Explicit hostaddr also prevents ambient PGHOSTADDR from overriding
        # the loopback address after DSN validation.
        return self.psycopg2.connect(_LOCAL_DSN, host=self.local_host,
                                    hostaddr=self.local_host, connect_timeout=5)

    def remove_own_schema(self):
        raw = self.open_local_raw()
        try:
            with raw.cursor() as cur:
                cur.execute(self.sql.SQL("DROP SCHEMA {} CASCADE").format(
                    self.sql.Identifier(self.schema)))
            raw.commit()
        finally:
            raw.close()

    def connect(self):
        raw = self.open_local_raw()
        try:
            with raw.cursor() as cur:
                cur.execute(self.sql.SQL("SET search_path TO {}").format(
                    self.sql.Identifier(self.schema)))
                cur.execute("SET lock_timeout TO '10s'")
                cur.execute("SET statement_timeout TO '15s'")
            raw.commit()
            return dbconn.PgConnection(raw)
        except Exception:
            raw.close()
            raise


class PostgreSQLClaimAdapterContract(unittest.TestCase):
    def test_adapter_translates_claim_and_distinguishes_conflict(self):
        try:
            import psycopg2.extras
        except ImportError:
            self.skipTest("psycopg2 not installed for adapter contract")

        class Cursor:
            def __init__(self, count):
                self.rowcount = count
            def execute(self, sql, params):
                self.sql, self.params = sql, params
            def fetchone(self):
                return (17,) if self.rowcount else None

        class Raw:
            def __init__(self, count):
                self.cur = Cursor(count)
            def cursor(self, **kwargs):
                return self.cur

        for count in (1, 0):
            with self.subTest(rowcount=count):
                raw = Raw(count)
                conn = dbconn.PgConnection(raw)
                result = conn.execute(
                    "INSERT INTO mkt_protected_reversal_claims(id) VALUES(?) ON CONFLICT(id) DO NOTHING",
                    (17,))
                self.assertEqual(raw.cur.sql,
                                 "INSERT INTO mkt_protected_reversal_claims(id) VALUES(%s) "
                                 "ON CONFLICT(id) DO NOTHING RETURNING id")
                self.assertEqual(raw.cur.params, (17,))
                self.assertEqual(result.rowcount, count)
                self.assertEqual(result.lastrowid, 17 if count else None)


if __name__ == "__main__":
    unittest.main()
