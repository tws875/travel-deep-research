"""Persistent, provider-independent clarification for travel search."""
import json
import math
import re
import sqlite3
import sys
import uuid
from datetime import date
from pathlib import Path

QUESTIONS = {
    "destination": "Where should the search look?",
    "dates": "What are the fixed check-in and checkout dates, or the earliest/latest acceptable arrival dates and acceptable stay lengths?",
    "duration": "How many nights are acceptable within the arrival window?",
    "guest_nationality": "What is the lead traveler’s two-letter nationality for supplier rate eligibility?",
    "occupancy": "For each acceptable room layout, how many adults and children are in each room? Include each child's age at check-in and use an empty child list when there are none.",
    "budget": "What budget and currency should guide the search? Is it a hard limit or a preference, and is it per night or per stay?",
    "flexibility": "Are the stated dates fixed, or may the search consider a bounded arrival window and other stay lengths?",
}

FIELDS = set(QUESTIONS)
KINDS = {"hard", "soft", "inferred"}


def positive_int(value):
    return type(value) is int and value > 0


def iso_date(value):
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("Use YYYY-MM-DD dates.")
    return parsed


def require(condition, message):
    if not condition:
        raise ValueError(message)


def normalize(fields):
    """Validate supplied facts and calculate which inputs can drive a rate request."""
    destination = fields.get("destination")
    if destination is not None:
        require(isinstance(destination, str) and destination.strip(), "Provide a destination.")
        fields["destination"] = destination.strip()

    nationality = fields.get("guest_nationality")
    if nationality is not None:
        require(isinstance(nationality, str) and re.fullmatch("[A-Za-z]{2}", nationality),
                "Provide a two-letter guest_nationality.")
        fields["guest_nationality"] = nationality.upper()

    dates = fields.get("dates")
    duration = fields.get("duration")
    flexibility = fields.get("flexibility")
    require(flexibility is None or flexibility in ("fixed", "flexible"), "Flexibility must be fixed or flexible.")
    if duration is not None:
        require(isinstance(duration, list) and duration and all(map(positive_int, duration)),
                "Duration must be an array of positive night counts.")
        fields["duration"] = sorted(set(duration))
    dates_complete = False
    if dates is not None:
        require(isinstance(dates, dict) and dates, "Dates must be a nonempty object.")
        exact = {"check_in", "check_out"}
        flexible = {"earliest_check_in", "latest_check_in"}
        require(dates.keys() <= exact or dates.keys() <= flexible,
                "Use fixed dates or the bounds of an arrival window.")
        for value in dates.values():
            iso_date(value)
        dates_complete = dates.keys() in (exact, flexible)
        if dates.keys() <= exact:
            require(flexibility != "flexible", "Flexible dates require a bounded arrival window.")
            if dates_complete:
                nights = (iso_date(dates["check_out"]) - iso_date(dates["check_in"])).days
                require(nights > 0, "Checkout must follow check-in.")
                require(duration is None or set(duration) == {nights}, "Duration conflicts with exact dates.")
        else:
            require(flexibility != "fixed", "Fixed dates require exact check-in and checkout.")
            if dates_complete:
                require(iso_date(dates["earliest_check_in"]) <= iso_date(dates["latest_check_in"]),
                        "Latest arrival must be on or after earliest arrival.")

    occupancy = fields.get("occupancy")
    occupancy_complete = False
    if occupancy is not None:
        require(isinstance(occupancy, list) and occupancy, "Occupancy must contain at least one room layout.")
        parties = set()
        occupancy_complete = True
        for layout in occupancy:
            require(isinstance(layout, list) and layout, "Each layout must contain at least one room.")
            ages = []
            adults = 0
            complete = True
            for room in layout:
                require(isinstance(room, dict) and room.keys() <= {"adults", "child_ages"},
                        "Each room takes adults and child_ages.")
                count, children = room.get("adults"), room.get("child_ages")
                require(count is None or positive_int(count), "Each room requires at least one adult.")
                require(children is None or (isinstance(children, list)
                        and all(age is None or type(age) is int and 0 <= age < 18 for age in children)),
                        "Child ages must be whole years from 0 to 17, or null if unknown.")
                if count is None or children is None or None in children:
                    complete = False
                else:
                    adults += count
                    ages.extend(children)
            occupancy_complete = occupancy_complete and complete
            if complete:
                parties.add((adults, tuple(sorted(ages))))
        require(len(parties) <= 1, "All room layouts must describe the same travel party.")

    budget = fields.get("budget")
    budget_complete = False
    if budget is not None:
        require(isinstance(budget, dict) and budget.keys() <= {"amount", "currency", "basis", "kind"},
                "Budget takes amount, currency, basis and kind.")
        amount, currency = budget.get("amount"), budget.get("currency")
        basis, kind = budget.get("basis"), budget.get("kind")
        require(amount is None or (type(amount) in (int, float) and 0 < amount < math.inf),
                "Budget amount must be positive and finite.")
        require(currency is None or (isinstance(currency, str) and len(currency) == 3
                and currency.isascii() and currency.isalpha()), "Provide a three-letter budget currency.")
        if currency is not None:
            budget["currency"] = currency.upper()
        require(basis is None or basis in ("night", "stay"), "Budget basis must be night or stay.")
        require(kind is None or kind in ("hard", "soft", "inferred"), "Budget kind must be hard, soft or inferred.")
        budget_complete = all(value is not None for value in (amount, currency, basis, kind))

    missing = []
    if destination is None:
        missing.append("destination")
    if not dates_complete:
        missing.append("dates")
    if dates is not None and "earliest_check_in" in dates and duration is None:
        missing.append("duration")
    if not occupancy_complete:
        missing.append("occupancy")
    if nationality is None:
        missing.append("guest_nationality")
    optional = []
    if not budget_complete and budget and budget.get("kind") == "hard":
        missing.append("budget")
    elif not budget_complete:
        optional.append("budget")
    if dates_complete and flexibility is None and "check_in" in dates:
        optional.append("flexibility")
    return missing, optional


def merge(session, update):
    fields = update.get("requirements", {})
    preferences = update.get("preferences", {})
    require(isinstance(fields, dict) and fields.keys() <= FIELDS, "Unknown requirement field.")
    require(isinstance(preferences, dict) and preferences.keys() <= KINDS, "Unknown preference kind.")
    for key, value in fields.items():
        if value is None:
            session["requirements"].pop(key, None)
        elif key == "dates" and isinstance(value, dict):
            prior = session["requirements"].get(key, {})
            date_keys = {"check_in", "check_out"} if value.keys() & {"check_in", "check_out"} else {"earliest_check_in", "latest_check_in"}
            session["requirements"][key] = {**{k: v for k, v in prior.items() if k in date_keys}, **value}
        elif key == "budget" and isinstance(value, dict):
            session["requirements"][key] = {**session["requirements"].get(key, {}), **value}
        else:
            session["requirements"][key] = value
    for kind, values in preferences.items():
        require(isinstance(values, dict), "Each preference kind takes an object keyed by preference name.")
        require(values.keys().isdisjoint(FIELDS), "Use requirements for core search fields.")
        for key, value in values.items():
            for group in session["preferences"].values():
                group.pop(key, None)
            if value is not None:
                session["preferences"][kind][key] = value


def decide(session, defaults):
    fields = session["requirements"]
    missing, optional = normalize(fields)
    questions = [{"id": key, "question": QUESTIONS[key], "required": key in missing}
                 for key in (*missing, *optional)]
    if missing or (optional and not defaults):
        asked = session["asked"]
        session["asked"] = list(dict.fromkeys([*asked, *missing, *optional]))
        new_questions = [q for q in questions if q["id"] not in asked]
        return {
            "status": ("clarification_required" if new_questions else
                       "blocked" if missing else "awaiting_defaults_authorization"),
            "questions": new_questions,
            "unresolved": questions,
        }

    assumptions = []
    hard = {**session["preferences"]["hard"], "destination": fields["destination"],
            "dates": fields["dates"], "occupancy": fields["occupancy"],
            "guest_nationality": fields["guest_nationality"]}
    soft = dict(session["preferences"]["soft"])
    inferred = dict(session["preferences"]["inferred"])
    if "check_in" in fields["dates"]:
        nights = (iso_date(fields["dates"]["check_out"]) - iso_date(fields["dates"]["check_in"])).days
        hard["duration"] = [nights]
        hard["flexibility"] = "fixed"
        if "flexibility" in optional:
            assumptions.append({"field": "flexibility", "value": "fixed",
                                "reason": "Use the supplied check-in and checkout dates."})
    else:
        hard["duration"] = fields["duration"]
        hard["flexibility"] = "flexible"
    if "budget" in optional:
        assumptions.append({"field": "budget", "value": None,
                            "reason": "No complete budget was supplied. Search without a price filter."})
    else:
        budget = dict(fields["budget"])
        kind = budget.pop("kind")
        {"hard": hard, "soft": soft, "inferred": inferred}[kind]["budget"] = budget
    return {"status": "ready", "assumptions": assumptions,
            "search": {"hard": hard, "soft": soft, "inferred": inferred}}


class ClarificationService:
    """One JSON-compatible request per turn. Inject an extractor for initial free text."""

    def __init__(self, database, extractor=None):
        self.database = database
        self.extractor = extractor

    def handle(self, request):
        require(isinstance(request, dict), "The request must be an object.")
        session_id = request.get("session_id")
        require(session_id is None or isinstance(session_id, str) and session_id, "Invalid session_id.")
        defaults = request.get("proceed_with_defaults", False)
        require(type(defaults) is bool, "proceed_with_defaults must be a boolean.")
        require(request.keys() <= {"session_id", "requirements", "preferences", "text", "proceed_with_defaults"},
                "Unknown request field.")
        extracted = None
        if "text" in request:
            require(session_id is None and self.extractor is not None,
                    "Normalize free text into structured fields or configure an extractor for initial requests.")
            require(isinstance(request["text"], str) and request["text"].strip(), "Provide nonempty free text.")
            extracted = self.extractor(request["text"])
            require(isinstance(extracted, dict), "The extractor must return structured fields.")

        connection = sqlite3.connect(self.database)
        try:
            with connection:
                connection.execute("CREATE TABLE IF NOT EXISTS sessions (id TEXT PRIMARY KEY, state TEXT NOT NULL)")
                connection.execute("BEGIN IMMEDIATE")
                if session_id:
                    record = connection.execute("SELECT state FROM sessions WHERE id = ?", (session_id,)).fetchone()
                    if record is None:
                        return {"status": "unknown_session", "session_id": session_id}
                    session = json.loads(record[0])
                else:
                    session_id = str(uuid.uuid4())
                    session = {"requirements": {}, "preferences": {kind: {} for kind in KINDS}, "asked": []}
                if extracted is not None:
                    merge(session, extracted)
                merge(session, request)
                if "proceed_with_defaults" in request:
                    session["defaults"] = defaults
                result = decide(session, session.get("defaults", False))
                connection.execute("INSERT INTO sessions VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET state=excluded.state",
                                   (session_id, json.dumps(session, allow_nan=False)))
                return {**result, "session_id": session_id, "known": session["requirements"],
                        "preferences": session["preferences"]}
        finally:
            connection.close()

    def search(self, request, engine):
        """Invoke the downstream engine only when the session is cleared for search."""
        result = self.handle(request)
        if result["status"] == "ready":
            result["results"] = engine(result["search"])
        return result


if __name__ == "__main__":
    try:
        response = ClarificationService(Path(sys.argv[1])).handle(json.load(sys.stdin))
    except (ValueError, TypeError, IndexError) as error:
        response = {"status": "invalid_request", "message": str(error)}
    print(json.dumps(response, allow_nan=False))
