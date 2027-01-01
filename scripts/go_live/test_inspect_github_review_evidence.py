import unittest
from scripts.go_live.inspect_github_review_evidence import screen_reviews
SHA="a"*40
def pr(): return {"number":77,"head":{"sha":SHA},"user":{"login":"owner"}}
def review(state="APPROVED",sha=SHA,user="reviewer",kind="User"):
    return {"id":101,"state":state,"commit_id":sha,
            "user":{"login":user,"type":kind},"submitted_at":"2026-10-25T13:00:00Z"}
class ReviewSourceTests(unittest.TestCase):
    def test_no_review_blocks(self):
        self.assertEqual(screen_reviews(pr(),[],SHA)["reason"],"NO_EXACT_HEAD_APPROVED_REVIEW")
    def test_author_and_bot_do_not_count(self):
        self.assertEqual(screen_reviews(pr(),[review(user="owner"),review(user="bot",kind="Bot")],SHA)["exact_head_review_candidates"],[])
    def test_stale_sha_does_not_count(self):
        self.assertEqual(screen_reviews(pr(),[review(sha="b"*40)],SHA)["exact_head_review_candidates"],[])
    def test_apparent_approval_still_requires_independence(self):
        x=screen_reviews(pr(),[review()],SHA)
        self.assertEqual(x["result"],"BLOCKED")
        self.assertEqual(len(x["exact_head_review_candidates"]),1)
        self.assertFalse(x["reviewer_independence_verified"])
    def test_head_mismatch_blocks(self):
        self.assertEqual(screen_reviews(pr(),[review()],"b"*40)["reason"],"HEAD_IDENTITY_MISMATCH")
PR = {'number': 77, 'head': {'sha': SHA}, 'user': {'login': 'author'}}

def ordered_review(id_, state, timestamp, login='reviewer', sha=SHA):
    return {'id': id_, 'state': state, 'commit_id': sha,
            'submitted_at': timestamp, 'user': {'login': login, 'type': 'User'}}

class ExactHeadReviewSupersession(unittest.TestCase):
    def test_later_changes_requested_supersedes_earlier_approval(self):
        approved = ordered_review(100, 'APPROVED', '2026-12-20T10:00:00Z')
        requested = ordered_review(101, 'CHANGES_REQUESTED', '2026-12-20T11:00:00Z')
        for records in ([approved, requested], [requested, approved]):
            with self.subTest(reverse=records[0]['id'] == 101):
                out = screen_reviews(PR, records, SHA)
                self.assertEqual(out['exact_head_review_candidates'], [])
                self.assertEqual(out['reason'], 'NO_EXACT_HEAD_APPROVED_REVIEW')
                self.assertFalse(out['reviewer_independence_verified'])

    def test_later_approval_and_comment_remain_candidate_not_authorization(self):
        changes = ordered_review(100, 'CHANGES_REQUESTED', '2026-12-20T10:00:00Z')
        approved = ordered_review(101, 'APPROVED', '2026-12-20T11:00:00Z')
        comment = ordered_review(102, 'COMMENTED', '2026-12-20T12:00:00Z')
        out = screen_reviews(PR, [comment, approved, changes], SHA)
        self.assertEqual([x['review_id'] for x in out['exact_head_review_candidates']], [101])
        self.assertEqual(out['result'], 'BLOCKED')
        self.assertFalse(out['reviewer_independence_verified'])

    def test_other_reviewer_decision_does_not_erase_candidate(self):
        approved = ordered_review(100, 'APPROVED', '2026-12-20T10:00:00Z')
        another = ordered_review(101, 'CHANGES_REQUESTED', '2026-12-20T11:00:00Z', 'another')
        out = screen_reviews(PR, [approved, another], SHA)
        self.assertEqual([x['review_id'] for x in out['exact_head_review_candidates']], [100])
        self.assertFalse(out['reviewer_independence_verified'])


if __name__=="__main__":
    unittest.main()
