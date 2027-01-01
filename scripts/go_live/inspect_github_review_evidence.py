#!/usr/bin/env python3
"""Read-only GitHub evidence screening for LiftHaul PR #77.

A real APPROVED review on the final SHA is necessary, but never sufficient
to certify independence, human identity or authorization for production.
"""
import argparse
from datetime import datetime
import json
import re
import urllib.request

REPO = "marcuslaysontrenova/lifthaul-os-demo"
PR = 77

def screen_reviews(pr, reviews, expected_sha):
    if not re.fullmatch(r"[0-9a-f]{40}", expected_sha):
        return {"result":"FAIL","reason":"INVALID_SHA"}
    if not isinstance(pr,dict) or pr.get("number")!=PR or pr.get("head",{}).get("sha")!=expected_sha:
        return {"result":"BLOCKED","reason":"HEAD_IDENTITY_MISMATCH"}
    author=(pr.get("user") or {}).get("login")
    author=author.casefold() if isinstance(author,str) else None
    candidates=[]
    # GitHub review history is not a set of current approvals. A later decisive
    # review supersedes an earlier one; comments do not replace a decision.
    latest={}
    ambiguous=set()
    for review in reviews if isinstance(reviews,list) else []:
        if not isinstance(review,dict) or review.get("state") not in ("APPROVED","CHANGES_REQUESTED","DISMISSED"):
            continue
        identity=review.get("user")
        if not isinstance(identity,dict) or not isinstance(identity.get("login"),str):
            continue
        user=identity["login"].casefold()
        if not user or identity.get("type")=="Bot" or user==author:
            continue
        try:
            submitted=datetime.fromisoformat(review["submitted_at"].replace("Z","+00:00"))
            review_id=review["id"]
            if submitted.tzinfo is None or type(review_id) is not int or review_id<=0:
                raise ValueError("invalid review order")
        except (KeyError, ValueError, TypeError, AttributeError):
            ambiguous.add(user)
            continue
        order=(submitted,review_id)
        previous=latest.get(user)
        if previous is None or order>previous[0]:
            latest[user]=(order,review)
        elif order==previous[0] and review!=previous[1]:
            ambiguous.add(user)
    for user,(_,review) in latest.items():
        if (author and user not in ambiguous and review.get("state")=="APPROVED"
                and review.get("commit_id")==expected_sha):
            candidates.append({"review_id":review["id"],"reviewer":review["user"]["login"],
                               "submitted_at":review["submitted_at"],"review_commit":expected_sha})
    return {"result":"BLOCKED","reason":"INDEPENDENT_HUMAN_ELIGIBILITY_PENDING"
            if candidates else "NO_EXACT_HEAD_APPROVED_REVIEW",
            "exact_head_review_candidates":candidates,
            "reviewer_independence_verified":False}

def fetch_json(path):
    url="https://api.github.com/repos/"+REPO+path
    request=urllib.request.Request(url,headers={"Accept":"application/vnd.github+json",
                                                "User-Agent":"LiftHaul-Review-Evidence/1.0"})
    with urllib.request.urlopen(request,timeout=20) as response:
        return json.load(response)

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--expected-sha",required=True)
    args=p.parse_args()
    try:
        pr=fetch_json(f"/pulls/{PR}")
        reviews=fetch_json(f"/pulls/{PR}/reviews?per_page=100")
        result=screen_reviews(pr,reviews,args.expected_sha)
    except Exception:
        result={"result":"BLOCKED","reason":"GITHUB_SOURCE_UNAVAILABLE"}
    print(json.dumps(result,indent=2))
    return 1

if __name__=="__main__":
    raise SystemExit(main())
