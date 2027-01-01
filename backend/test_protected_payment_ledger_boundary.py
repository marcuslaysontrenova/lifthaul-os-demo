"""Synthetic adversarial protected-ledger and reconciliation boundary contracts."""
import unittest
from unittest.mock import patch

import core
import db
import protected_payment as pp
import server


class ProtectedLedgerBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.c = db.connect(":memory:")
        self.addCleanup(self.c.close)
        self.scope = patch.object(server, "_conn", self.c)
        self.scope.start()
        self.addCleanup(self.scope.stop)
        manage = {"marketplace.payment.create", "marketplace.payment.manage",
                  "marketplace.payment.reconcile"}
        self.a = {"id": 101, "role": "finance", "tenant_id": 101, "perms": manage}
        self.b = {"id": 202, "role": "finance", "tenant_id": 202, "perms": manage}
        self.viewer = {"id": 103, "role": "viewer", "tenant_id": 101,
                       "perms": {"marketplace.trust.view"}}
        self.tx_a = self.tx(self.a, 1)
        self.tx_b = self.tx(self.b, 2)

    def tx(self, actor, key):
        return pp.create_transaction(self.c, actor, booking_id=key, carrier_id=key,
                                     contract_amount=100, protected_amount=100)

    def call(self, method, suffix, actor, body=None):
        path = f"/admin/marketplace/protected-payments/{self.tx_a}/{suffix}"
        handler, params = server._match(method, path)
        self.assertIsNotNone(handler)
        return handler(actor, body or {}, params or {})

    def ledger_count(self):
        return self.c.execute("SELECT COUNT(*) c FROM mkt_protected_ledger").fetchone()["c"]

    def test_cross_tenant_write_denied_before_any_ledger_change(self):
        with self.assertRaises(core.NotFoundError):
            self.call("POST", "ledger", self.b, {"event": "funding", "amount": 90})
        self.assertEqual(self.ledger_count(), 0)

    def test_read_only_actor_cannot_write_or_reverse(self):
        with self.assertRaises(core.ForbiddenError):
            self.call("POST", "ledger", self.viewer, {"event": "funding", "amount": 100})
        original = pp.append_ledger(self.c, self.a, self.tx_a, "funding", 100)
        with self.assertRaises(core.ForbiddenError):
            pp.reverse_ledger_entry(self.c, self.viewer, original, "denied")
        self.assertEqual(self.ledger_count(), 1)

    def test_cross_tenant_reversal_and_missing_transaction_denied(self):
        original = pp.append_ledger(self.c, self.a, self.tx_a, "funding", 100)
        with self.assertRaises(core.NotFoundError):
            pp.reverse_ledger_entry(self.c, self.b, original, "denied")
        with self.assertRaises(core.NotFoundError):
            pp.append_ledger(self.c, self.a, 999999, "funding", 100)
        self.assertEqual(self.ledger_count(), 1)

    def test_reference_to_unrelated_transaction_or_missing_original_denied(self):
        other = pp.append_ledger(self.c, self.b, self.tx_b, "funding", 100)
        with self.assertRaises(core.NotFoundError):
            self.call("POST", "ledger", self.a, {"event": "reversal", "amount": -100,
                                                  "reverses_entry_id": other})
        with self.assertRaises(core.NotFoundError):
            self.call("POST", "ledger", self.a, {"event": "reversal", "amount": -100,
                                                  "reverses_entry_id": 999999})
        with self.assertRaises(core.ValidationError):
            self.call("POST", "ledger", self.a, {"event": "reversal", "amount": -100})
        self.assertEqual(self.ledger_count(), 1)

    def test_reconciliation_is_scoped_to_parent_transaction(self):
        pp.append_ledger(self.c, self.a, self.tx_a, "funding", 100)
        with self.assertRaises(core.NotFoundError):
            self.call("GET", "reconcile", self.b)
        self.assertEqual(self.call("GET", "reconcile", self.a)["funded"], 100)

    def test_read_only_actor_cannot_change_payment_state(self):
        with self.assertRaises(core.ForbiddenError):
            self.call("POST", "transition", self.viewer, {"to_state": "PAYMENT_INTENT_CREATED"})
        self.assertEqual(pp._tx(self.c, self.a, self.tx_a)["state"], "PAYMENT_REQUIRED")
        self.assertEqual(self.c.execute("SELECT COUNT(*) c FROM mkt_protected_state_log").fetchone()["c"], 0)

    def test_payment_operator_can_change_state_without_real_funds(self):
        self.assertEqual(self.call("POST", "transition", self.a,
                                  {"to_state": "PAYMENT_INTENT_CREATED"})["state"],
                         "PAYMENT_INTENT_CREATED")
        self.assertFalse(pp.live_funds_enabled(self.c))

    def test_authorized_ledger_and_reversal_preserve_parent_tenant(self):
        original = self.call("POST", "ledger", self.a, {"event": "funding", "amount": 100})["id"]
        correction = pp.reverse_ledger_entry(self.c, self.a, original, "synthetic correction")
        rows = [dict(r) for r in self.c.execute(
            "SELECT tenant_id,tx_id,amount,reverses_entry_id FROM mkt_protected_ledger ORDER BY id")]
        self.assertEqual(len(rows), 2)
        self.assertEqual([r["tenant_id"] for r in rows], [101, 101])
        self.assertEqual([r["tx_id"] for r in rows], [self.tx_a, self.tx_a])
        self.assertEqual(rows[1]["amount"], -100)
        self.assertEqual(rows[1]["reverses_entry_id"], original)
        self.assertFalse(pp.live_funds_enabled(self.c))


if __name__ == "__main__":
    unittest.main()
