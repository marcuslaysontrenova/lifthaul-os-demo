import unittest
from scripts.go_live.validate_gate_closure import validate, G5, G6

SHA = "a" * 40

class GateClosureTests(unittest.TestCase):
    def test_missing_evidence_blocks(self):
        out = validate({"identity": {"release_sha": SHA, "deployment_id": "dep"}, "criteria": {}}, SHA)
        self.assertEqual(out["gates"]["gate5"]["result"], "BLOCKED")
        self.assertEqual(out["gates"]["gate6"]["result"], "BLOCKED")
    def test_wrong_release_blocks(self):
        self.assertEqual(validate({"identity":{"release_sha":"b"*40,"deployment_id":"dep"}}, SHA)["result"], "BLOCKED")
    def test_editable_approval_cannot_self_certify(self):
        criteria = {k: {"status":"PASS","evidence_ref":"self-entered:approved","release_sha": SHA} for k in G5 + G6}
        out = validate({"identity":{"release_sha":SHA,"deployment_id":"dep"},"criteria":criteria},SHA)
        self.assertEqual(out["gates"]["gate5"]["criteria"]["independent_human_review"],"BLOCKED")
        self.assertEqual(out["gates"]["gate6"]["criteria"]["independent_recovery_witness_signoff"],"BLOCKED")
    def test_explicit_failure_fails_gate(self):
        out = validate({"identity":{"release_sha":SHA,"deployment_id":"dep"},"criteria":{"rbac_cross_role":{"status":"FAIL"}}},SHA)
        self.assertEqual(out["gates"]["gate5"]["result"],"FAIL")

class MalformedEvidenceContracts(unittest.TestCase):
    def test_invalid_release_sha_never_raises(self):
        for sha in (None, 1, [], {}, True, "", "a" * 39, "G" * 40):
            with self.subTest(sha=sha):
                self.assertEqual(validate({}, sha),
                                 {"result": "FAIL", "reason": "INVALID_INPUT"})

    def test_identity_and_criteria_require_objects(self):
        identity = {"release_sha": SHA, "deployment_id": "dep"}
        for value in (None, False, 0, "", [], [1], True, 1, "invalid"):
            with self.subTest(field="identity", value=value):
                self.assertEqual(validate({"identity": value}, SHA)["result"], "BLOCKED")
            with self.subTest(field="criteria", value=value):
                self.assertEqual(validate({"identity": identity, "criteria": value},
                                          SHA)["result"], "BLOCKED")

    def test_deployment_identity_requires_nonblank_string(self):
        for value in (None, False, True, 0, 123, [], ["dep"], {}, {"id": "dep"}, "", "  "):
            with self.subTest(value=value):
                out = validate({"identity": {"release_sha": SHA,
                                             "deployment_id": value}}, SHA)
                self.assertEqual(out["result"], "BLOCKED")

    def test_protected_persona_attestation_never_self_certifies(self):
        identity = {"release_sha": SHA, "deployment_id": "dep"}
        for status, expected in (("PASS", "BLOCKED"), ("FAIL", "FAIL")):
            with self.subTest(status=status):
                criteria = {"protected_personas_attested": {
                    "status": status, "evidence_ref": "self-entered:approved",
                    "release_sha": SHA}}
                out = validate({"identity": identity, "criteria": criteria}, SHA)
                self.assertEqual(out["gates"]["gate5"]["criteria"]
                                 ["protected_personas_attested"], expected)
                self.assertEqual(out["gates"]["gate5"]["result"], expected)

    def test_omitted_criteria_remains_blocked_and_preserves_identity(self):
        out = validate({"identity": {"release_sha": SHA, "deployment_id": "dep"}}, SHA)
        self.assertEqual(out["release_sha"], SHA)
        self.assertEqual(out["deployment_id"], "dep")
        self.assertEqual(out["gates"]["gate5"]["result"], "BLOCKED")
        self.assertEqual(out["gates"]["gate6"]["result"], "BLOCKED")


if __name__ == "__main__":
    unittest.main()
