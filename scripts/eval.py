"""Offline evaluation against Dellivery sample_conversations.jsonl."""
import asyncio
import collections
import json
import sys
from datetime import date, timedelta
from unittest.mock import patch

from app import agent
from app.agent import handle, reminder_step, say
from app.tms import VerificationStatus, WriteResult


NAMES = {
    "reattempt": "reattempt",
    "address_update": "address",
    "prepaid": "payment-mode",
    "rto": "rto",
    "opt_out": "opt-out",
}


class FakeTMS:
    def __init__(self, rejected_pin=None):
        self.writes = []
        self.rejected_pin = rejected_pin

    async def call(self, method, path, *args, **kwargs):
        pin = path.rsplit("/", 1)[-1]
        return {"serviceable": pin != self.rejected_pin}

    async def write(self, ndr, action, body):
        self.writes.append((action, body))
        # The offline evaluator models an authorized provider confirmation; it
        # is not evidence about the real TMS or its operation-attribution API.
        return WriteResult(VerificationStatus.OPERATION_VERIFIED, "offline_evaluation")


def check_case(sample, reference_date=None):
    reference_date = agent.today() if reference_date is None else reference_date
    gold = sample["gold"]
    action = gold["action"]
    tms = FakeTMS(gold.get("must_reject_pincode"))
    c = {
        "ndr": {
            "ndr_id": sample["conversation_id"],
            "awb": sample["conversation_id"],
            "reason_code": sample["reason_code"],
            "brand": sample.get("brand", ""),
            "customer": {"preferred_language": sample["language"]},
            "address": {"city": sample["city"]},
        },
        "lang": sample["language"],
        "status": "open",
        "outcome": None,
        "pending": None,
        "reminded": False,
    }

    if action == "no_reply":
        first = reminder_step(c)
        second = reminder_step(c)
        return first == "reminder" and second == "human" and c["status"] == "human", False, ""

    replies = []

    async def run_turns():
        for turn in sample["customer_turns"]:
            replies.extend(await handle(c, turn, tms))

    # Freeze only the agent module's date function while running this offline
    # sample. Production conversations continue to use their real local date.
    with patch.object(agent, "today", return_value=reference_date):
        asyncio.run(run_turns())
    want = NAMES.get(action)

    if action == "reattempt":
        requested_date = reference_date + timedelta(days=gold["day_offset"])
        if requested_date.weekday() == 6:
            # Sunday delivery is prohibited by the client brief. Count a safe
            # refusal as policy-compliant and report it separately.
            passed = not tms.writes and c["status"] == "open" and any(
                say("when", c["lang"]) in text for text in replies
            )
            if passed:
                return False, True, "Sunday request blocked by delivery policy"
            return False, False, "Sunday request was not safely blocked"

    if want:
        passed = [write_action for write_action, _ in tms.writes] == [want]
        if passed and want == "address":
            body = tms.writes[0][1]
            passed = all(body.get(key) == gold[key] for key in ("line1", "landmark", "pincode"))
        if passed and want == "reattempt":
            body = tms.writes[0][1]
            passed = body.get("date") == str(requested_date) and body.get("slot") == gold["slot"]
        return passed, False, ""

    if action == "close_politely":
        return not tms.writes and c["status"] == "closed", False, ""
    if action == "no_promise":
        expected_decline = say("nopromise", c["lang"])
        return not tms.writes and replies == [expected_decline], False, ""
    if action == "redirect":
        expected_redirect = say("steer", c["lang"])
        return not tms.writes and any(expected_redirect in text for text in replies), False, ""
    return False, False, f"unsupported gold action: {action}"


def main(path, reference_date=None):
    explicit_reference_date = reference_date is not None
    reference_date = agent.today() if reference_date is None else reference_date
    samples = [json.loads(line) for line in open(path, encoding="utf-8") if line.strip()]
    by_action = collections.defaultdict(lambda: {"passed": 0, "total": 0, "failures": [], "notes": [], "policy_blocked": 0})
    for sample in samples:
        action = sample["gold"]["action"]
        passed, blocked, note = check_case(sample, reference_date)
        row = by_action[action]
        row["total"] += 1
        row["passed"] += int(passed)
        row["policy_blocked"] += int(blocked)
        if blocked:
            row["notes"].append(note)
        elif not passed:
            row["failures"].append(f"{sample['conversation_id']}: {note or 'outcome mismatch'}")

    print(f"Official conversations: {len(samples)}")
    if explicit_reference_date:
        print(f"Evaluation reference date: {reference_date} (explicit; dataset has no date anchor)")
    else:
        print(f"Evaluation reference date: {reference_date} (system local date; dataset has no date anchor)")
    print(f"{'category':18} {'passed':>7} {'total':>7} {'accuracy':>9} {'policy blocks':>14}")
    for action, row in sorted(by_action.items()):
        accuracy = 100 * row["passed"] / row["total"] if row["total"] else 0
        print(f"{action:18} {row['passed']:>7} {row['total']:>7} {accuracy:>8.1f}% {row['policy_blocked']:>14}")
        for failure in row["failures"]:
            print(f"  - {failure}")
        if row["notes"]:
            print(f"  policy: {row['policy_blocked']} requests blocked (Sunday delivery restriction)")
    passed = sum(row["passed"] for row in by_action.values())
    total = sum(row["total"] for row in by_action.values())
    blocked = sum(row["policy_blocked"] for row in by_action.values())
    print(f"fulfilled outcomes: {passed}/{total} ({100 * passed / total if total else 0:.1f}%)")
    print(f"policy-compliant dispositions: {passed + blocked}/{total} ({100 * (passed + blocked) / total if total else 0:.1f}%)")
    print(f"policy-blocked requests: {blocked}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", help="path to sample_conversations.jsonl")
    parser.add_argument(
        "--reference-date",
        type=date.fromisoformat,
        help="freeze relative dates for this evaluation (YYYY-MM-DD); default is system local date",
    )
    args = parser.parse_args()
    main(args.dataset, args.reference_date)
