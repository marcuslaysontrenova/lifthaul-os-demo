"""Synthetic reversal and reconciliation contracts; no external calls or live funds."""
import unittest

import core
import db
import protected_payment as pp


class ReversalIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.c = db.connect(":memory:")
        self.addCleanup(self.c.close)
        self.a = {"id": 101, "role": "finance", "tenant_id": 101,
                  "perms": {"marketplace.payment.create", "marketplace.payment.manage",
                            "marketplace.payment.view"}}
        self.tx = pp.create_transaction(self.c, self.a, booking_id=1, carrier_id=1,
                                        contract_amount=1000, protected_amount=1000)

    def add(self, event, amount, **kwargs):
        return pp.append_ledger(self.c, self.a, self.tx, event, amount, **kwargs)

    def reverse(self, entry):
        return pp.reverse_ledger_entry(self.c, self.a, entry, "synthetic correction")

    def reconcile(self):
        return pp.reconcile(self.c, self.tx, actor=self.a)

    def count(self):
        return self.c.execute("SELECT COUNT(*) c FROM mkt_protected_ledger").fetchone()["c"]

    def legacy(self, original, amount, tenant=101):
        self.c.execute("INSERT INTO mkt_protected_ledger(tenant_id,tx_id,event,amount,currency,"
                       "reverses_entry_id,reason,created_at) VALUES(?,?,'reversal',?,'PHP',?,'fixture','fixture')",
                       (tenant, self.tx, amount, original))
        self.c.commit()

    def test_funding_reversal_offsets_only_its_origin(self):
        original = self.add("funding", 100)
        self.add("funding", 250)
        self.reverse(original)
        r = self.reconcile()
        self.assertEqual(r["funded"], 250)
        self.assertEqual(r["remaining_protected"], 250)
        self.assertTrue(r["balanced"])
        self.assertEqual(self.c.execute("SELECT amount FROM mkt_protected_ledger WHERE id=?",
                                        (original,)).fetchone()["amount"], 100)

    def test_release_refund_and_each_fee_reversal_net_in_own_category(self):
        self.add("funding", 1000)
        for event, amount in (("release", 120), ("refund", 50), ("platform_fee", 20),
                              ("provider_fee", 10), ("tax", 5)):
            self.reverse(self.add(event, amount))
        r = self.reconcile()
        self.assertEqual((r["funded"], r["released"], r["refunded"], r["fees"],
                          r["remaining_protected"]), (1000, 0, 0, 0, 1000))
        self.assertTrue(r["balanced"])
        self.assertTrue(pp.run_integrity(self.c)["ok"])

    def test_customer_and_carrier_projections_reflect_net_amounts(self):
        self.add("funding", 300)
        self.reverse(self.add("release", 100))
        self.reverse(self.add("refund", 50))
        self.reverse(self.add("funding", 75))
        customer = pp.customer_view(self.c, self.a, self.tx)
        carrier = pp.carrier_settlement(self.c, self.a, self.tx)
        self.assertEqual((customer["funded_amount"], customer["released_amount"],
                          customer["refunded_amount"]), (300, 0, 0))
        self.assertEqual((carrier["released_amount"], carrier["held_amount"]), (0, 300))

    def test_invalid_amounts_and_duplicate_reversals_leave_history_unchanged(self):
        original = self.add("funding", 100)
        for bad in (100, -99, -101, float("nan"), float("inf"), True, None, "-100"):
            with self.subTest(amount=bad):
                with self.assertRaises(core.ValidationError):
                    self.add("reversal", bad, reverses_entry_id=original, reason="fixture")
                self.assertEqual(self.count(), 1)
        self.reverse(original)
        with self.assertRaises(core.ConflictError):
            self.reverse(original)
        self.assertEqual(self.count(), 2)

    def test_reversal_of_reversal_requires_separate_reviewed_entry(self):
        original = self.add("funding", 100)
        rev = self.reverse(original)
        with self.assertRaises(core.ValidationError):
            self.reverse(rev)
        self.assertEqual(self.count(), 2)

    def test_malformed_historical_reversal_blocks_daily_reconciliation(self):
        self.add("funding", 100)
        self.legacy(999999, -100)
        r = self.reconcile()
        self.assertFalse(r["balanced"])
        self.assertEqual(r["flag"], "LEDGER_INTEGRITY_ERROR")
        self.assertTrue(pp.daily_reconciliation(self.c, self.a)["settlement_blocked"])
        self.assertFalse(pp.run_integrity(self.c)["ok"])

    def test_duplicate_historical_reversal_blocks_settlement(self):
        original = self.add("funding", 100)
        self.reverse(original)
        self.legacy(original, -100)
        self.c.execute("UPDATE mkt_protected_tx SET state='RELEASE_CONFIRMED' WHERE id=?",
                       (self.tx,))
        self.c.commit()
        self.assertFalse(self.reconcile()["balanced"])
        with self.assertRaises(core.ConflictError):
            pp.transition(self.c, self.a, self.tx, "SETTLED")
        self.assertEqual(pp._tx(self.c, self.a, self.tx)["state"], "RELEASE_CONFIRMED")

    def test_legacy_wrong_amount_and_tenant_reversal_fail_closed(self):
        original = self.add("funding", 100)
        self.legacy(original, -99)
        self.legacy(original, -100, tenant=202)
        self.assertFalse(self.reconcile()["balanced"])
        with self.assertRaises(core.ConflictError):
            pp.customer_view(self.c, self.a, self.tx)

    def test_no_live_funds_enabled(self):
        self.reverse(self.add("funding", 100))
        self.assertFalse(pp.live_funds_enabled(self.c))


if __name__ == "__main__":
    unittest.main()
