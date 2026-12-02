import tempfile
import unittest
from pathlib import Path

from app import valid_budget
from clarification import ClarificationService
from nuitee import quote


class ClarificationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.database = Path(folder.name) / "test.sqlite3"
        self.service = ClarificationService(self.database)

    def test_partial_answers_persist_without_guessing_occupancy(self):
        calls = []
        initial = self.service.search({"requirements": {"destination": "Napa, US"}}, calls.append)
        self.assertEqual(initial["status"], "clarification_required")
        self.assertEqual({item["id"] for item in initial["questions"]},
                         {"dates", "occupancy", "guest_nationality", "budget"})
        session = initial["session_id"]
        partial = self.service.search({"session_id": session, "proceed_with_defaults": True,
            "requirements": {"dates": {"check_in": "2027-01-12"}, "guest_nationality": "US",
                             "occupancy": [[{"adults": 2, "child_ages": [None]}]]}}, calls.append)
        self.assertEqual(partial["status"], "blocked")
        self.assertEqual(partial["questions"], [])
        complete = ClarificationService(self.database).search({"session_id": session,
            "requirements": {"dates": {"check_out": "2027-01-14"},
                             "occupancy": [[{"adults": 2, "child_ages": [8]}]]}}, calls.append)
        self.assertEqual(complete["status"], "ready")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["hard"]["duration"], [2])
        self.assertEqual(calls[0]["hard"]["destination"], "Napa, US")
        self.assertEqual({item["field"] for item in complete["assumptions"]}, {"budget", "flexibility"})

    def test_hard_budget_cannot_be_bypassed_by_defaults(self):
        result = self.service.handle({"proceed_with_defaults": True, "requirements": {
            "destination": "Napa, US", "dates": {"check_in": "2027-01-12", "check_out": "2027-01-14"},
            "occupancy": [[{"adults": 2, "child_ages": []}]], "guest_nationality": "US",
            "budget": {"kind": "hard", "amount": 400}}})
        self.assertEqual(result["status"], "clarification_required")
        self.assertTrue(any(question["required"] for question in result["questions"] if question["id"] == "budget"))


class QuoteTests(unittest.TestCase):
    def test_quote_uses_supplier_total_and_separately_listed_fees(self):
        hotel = {"id": "supplier-id"}
        layout = [{"adults": 1, "child_ages": [5]}]
        rate = {"adultCount": 1, "childCount": 1, "occupancyNumber": 1, "name": "Room",
                "retailRate": {"total": [{"amount": 300, "currency": "USD"}],
                    "taxesAndFees": [{"included": False, "amount": 25, "currency": "USD", "description": "Hotel fee"}]}}
        offer = {"offerId": "supplier-offer", "offerRetailRate": {"amount": 300, "currency": "USD"}, "rates": [rate]}
        card = quote(hotel, offer, "2027-01-12", 2, layout, "USD")
        self.assertEqual(card["known_total"], 325)
        self.assertFalse(valid_budget(card, {"basis": "stay", "amount": 310}))
        rate["childCount"] = 0
        self.assertIsNone(quote(hotel, offer, "2027-01-12", 2, layout, "USD"))


if __name__ == "__main__":
    unittest.main()
