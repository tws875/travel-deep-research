"""Agent-facing REST and MCP server and mobile discovery session."""
import hmac
import json
import logging
import os
import re
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, timedelta, timezone, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from clarification import ClarificationService
from nuitee import Nuitee, SupplierError, rank

WEB = Path(__file__).with_name("web")
MAX_RATE_CALLS = 12
PUBLIC_BASE = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
AGENT_TOKEN = os.getenv("AGENT_API_TOKEN")
if PUBLIC_BASE and (urlsplit(PUBLIC_BASE).scheme != "https" or not AGENT_TOKEN):
    raise SystemExit("Public sessions require an HTTPS PUBLIC_BASE_URL and AGENT_API_TOKEN.")


def scenarios(hard):
    dates = hard["dates"]
    today = datetime.now(timezone.utc).date()
    if "check_in" in dates:
        first = last = date.fromisoformat(dates["check_in"])
    else:
        first = date.fromisoformat(dates["earliest_check_in"])
        last = date.fromisoformat(dates["latest_check_in"])
    first = max(first, today)
    if first > last:
        raise ValueError("The arrival dates are in the past.")
    span = (last - first).days
    offsets = [0] if not span else list(dict.fromkeys([0, span, span // 2, min(1, span)]))
    return [(str(first + timedelta(days=offset)), nights, layout)
            for offset in offsets for nights in hard["duration"] for layout in hard["occupancy"]]


def search_inputs(hard, soft, inferred):
    fixed = {"destination", "dates", "duration", "flexibility", "occupancy", "guest_nationality", "budget"}
    supported = {"amenities", "min_stars", "room_keywords"}
    if hard.keys() - fixed - supported:
        raise ValueError("Unsupported hard constraints: " + ", ".join(sorted(hard.keys() - fixed - supported)))
    for group in (hard, soft, inferred):
        for key in ("amenities", "room_keywords", "hotel_keywords"):
            if key in group:
                v = group[key]
                if not isinstance(v, list) or not all(isinstance(name, str) and name.strip() for name in v):
                    raise ValueError(f"{key} must be an array of nonempty names.")
        if "min_stars" in group and (type(group["min_stars"]) not in (int, float) or not 0 < group["min_stars"] <= 5):
            raise ValueError("min_stars must be between 1 and 5.")
    return hard["guest_nationality"]


def valid_budget(offer, budget):
    if not budget:
        return True
    cap = budget["amount"] * (offer["nights"] if budget["basis"] == "night" else 1)
    return offer["known_total"] is not None and offer["known_total"] <= cap


class Discovery:
    def __init__(self, supplier):
        self.supplier = supplier
        self.coordinators = ThreadPoolExecutor(4)
        self.rates = ThreadPoolExecutor(10)
        self.sessions = {}
        self.lock = threading.RLock()

    def update(self, session_id, search):
        hard, soft, inferred = (search[kind] for kind in ("hard", "soft", "inferred"))
        candidates = scenarios(hard)
        nationality = search_inputs(hard, soft, inferred)
        budget = hard.get("budget") or soft.get("budget") or inferred.get("budget")
        currency = budget["currency"] if budget else "USD"
        assumptions = []
        if "," not in hard["destination"]:
            assumptions.append({"field": "destination_country", "value": "US"})
        if not budget:
            assumptions.append({"field": "quote_currency", "value": "USD"})
        with self.lock:
            state = self.sessions.get(session_id)
            if state and state["search"] == search:
                state["suspended"] = False
                return state, assumptions
            if state and state["busy"]:
                raise ValueError("A search is still running. Wait before changing the search constraints.")
            previous = state or {}
            state = {"id": session_id, "search": search, "nationality": nationality, "currency": currency,
                     "candidates": candidates, "cards": {}, "decisions": {}, "history": [],
                     "saved": previous.get("saved", {}), "inferred": Counter(previous.get("inferred", {})),
                     "searched": set(), "exhausted": False, "suspended": False, "busy": True, "status": "searching", "error": None,
                     "started": time.perf_counter(), "wave_started": None,
                     "metrics": {"rate_requests": previous.get("metrics", {}).get("rate_requests", 0),
                                 "first_card_ms": None, "first_five_ms": None, "replenishment_ms": None}}
            self.sessions[session_id] = state
            self.coordinators.submit(self.wave, state, True)
            return state, assumptions

    def wave(self, state, initial):
        hard, soft, inferred = (state["search"][kind] for kind in ("hard", "soft", "inferred"))
        try:
            hotels = self.supplier.properties(hard["destination"])
            with self.lock:
                weights = Counter({str(x).casefold(): 1 for x in inferred.get("amenities", [])})
                weights.update(state["inferred"])
                eligible = rank(hotels, hard, soft, {"amenities": weights})
                room_scenarios = state["candidates"][:3] if initial else state["candidates"]
                count = min(2, MAX_RATE_CALLS - state["metrics"]["rate_requests"])
                jobs = []
                for scenario in room_scenarios:
                    ci, nights, rooms = scenario
                    identifier = (ci, nights, json.dumps(rooms, sort_keys=True))
                    available = [hotel for hotel in eligible if
                                 (identifier, hotel["id"]) not in state["searched"]
                                 and hotel["id"] not in state["decisions"]]
                    if available and len(jobs) < count:
                        jobs.append((identifier, scenario, available[:20]))
                while jobs and len(jobs) < count:
                    identifier, scenario, first_batch = jobs[0]
                    used = {hotel["id"] for key, _, batch in jobs if key == identifier for hotel in batch}
                    more = [hotel for hotel in eligible if hotel["id"] not in used
                            and (identifier, hotel["id"]) not in state["searched"]
                            and hotel["id"] not in state["decisions"]][:20]
                    if not more:
                        break
                    jobs.append((identifier, scenario, more))
                for identifier, _, batch in jobs:
                    state["searched"].update((identifier, hotel["id"]) for hotel in batch)
                state["metrics"]["rate_requests"] += len(jobs)
                state["exhausted"] = not jobs
                state["wave_started"] = None if not jobs else state["wave_started"]
            futures = [self.rates.submit(self.query, state, scenario, batch) for _, scenario, batch in jobs]
            for future in as_completed(futures):
                try:
                    cards = future.result()
                except SupplierError as exc:
                    with self.lock:
                        state["error"] = str(exc)
                    continue
                with self.lock:
                    before = len(state["cards"])
                    for card in cards:
                        existing = state["cards"].get(card["hotel_id"])
                        if card["hotel_id"] in state["decisions"] or existing:
                            continue
                        card["id"] = uuid.uuid4().hex
                        state["cards"][card["hotel_id"]] = card
                    now = time.perf_counter()
                    metrics = state["metrics"]
                    size = len(state["cards"])
                    if size and metrics["first_card_ms"] is None:
                        metrics["first_card_ms"] = round((now - state["started"]) * 1000)
                    if size >= 5 and metrics["first_five_ms"] is None:
                        metrics["first_five_ms"] = round((now - state["started"]) * 1000)
                    if size > before and state["wave_started"] is not None:
                        metrics["replenishment_ms"] = round((now - state["wave_started"]) * 1000)
                        state["wave_started"] = None
            with self.lock:
                state["status"] = "ready" if state["cards"] else "no_offers"
                if state["error"] and not state["cards"]:
                    state["status"] = "supplier_error"
        except (SupplierError, ValueError) as exc:
            with self.lock:
                state["status"] = "supplier_error"
                state["error"] = str(exc)
        except Exception:
            logging.error("Unexpected discovery error.", exc_info=True)
            with self.lock:
                state["status"] = "supplier_error"
                state["error"] = "Search could not complete."
        finally:
            with self.lock:
                state["busy"] = False

    def query(self, state, scenario, hotels):
        hard, soft = (state["search"][kind] for kind in ("hard", "soft"))
        arrival, nights, layout = scenario
        best = {}
        for hotel, offer in self.supplier.rates(hotels, arrival, nights, layout,
                                                state["currency"], state["nationality"]):
            names = " ".join(offer["room_names"]).casefold()
            if any(word.casefold() not in names for word in hard.get("room_keywords", [])):
                continue
            if not valid_budget(offer, hard.get("budget")):
                continue
            in_budget = valid_budget(offer, soft.get("budget"))
            room_matches = sum(word.casefold() in names for word in soft.get("room_keywords", []))
            score = (not in_budget, -room_matches, offer["known_total"] or offer["price"])
            if hotel["id"] not in best or score < best[hotel["id"]][0]:
                best[hotel["id"]] = (score, {**offer, "hotel": hotel, "nationality": state["nationality"]})
        # Preserve catalog relevance within each completed batch.
        return [best[hotel["id"]][1] for hotel in hotels if hotel["id"] in best]

    def snapshot(self, session_id):
        with self.lock:
            state = self.sessions[session_id]
            cards = [card for key, card in state["cards"].items() if key not in state["decisions"]]
            return {"status": state["status"], "searching": state["busy"],
                    "cards": cards[:10], "remaining_cards": len(cards),
                    "shortlist": list(state["saved"].values()),
                    "metrics": dict(state["metrics"]), "error": state["error"],
                    "exhausted": state["exhausted"] or state["suspended"],
                    "can_undo": bool(state["history"])}

    def cheapest_rate(self, destination, check_in, check_out, rooms, currency, guest_nationality):
        arrival, departure = date.fromisoformat(check_in), date.fromisoformat(check_out)
        nights = (departure - arrival).days
        if arrival < datetime.now(timezone.utc).date() or not 1 <= nights <= 30:
            raise ValueError("Use future dates for a stay of 1–30 nights.")
        if not isinstance(rooms, list) or not 1 <= len(rooms) <= 8:
            raise ValueError("Provide 1–8 rooms with exact occupancy.")
        for room in rooms:
            if (not isinstance(room, dict) or type(room.get("adults")) is not int
                    or not 1 <= room["adults"] <= 8 or not isinstance(room.get("child_ages"), list)
                    or len(room["child_ages"]) > 8
                    or any(type(age) is not int or not 0 <= age <= 17 for age in room["child_ages"])):
                raise ValueError("Each room needs adults and a child_ages array of ages at check-in.")
        if not re.fullmatch("[A-Z]{3}", currency) or not re.fullmatch("[A-Z]{2}", guest_nationality):
            raise ValueError("Provide uppercase currency and guest nationality codes.")
        hotels = list({hotel["id"]: hotel for hotel in self.supplier.properties(destination)}.values())
        checked = hotels[:100]
        batches = [checked[index:index + 20] for index in range(0, len(checked), 20)]

        def rates(batch):
            return list(self.supplier.rates(batch, check_in, nights, rooms, currency, guest_nationality))

        priced = [pair for batch in self.rates.map(rates, batches) for pair in batch]
        comparable = [(hotel, quote) for hotel, quote in priced if quote["known_total"] is not None]
        result = {"catalog_hotels": len(hotels), "hotels_requested": len(checked),
                  "hotels_with_matched_rates": len({hotel["id"] for hotel, _ in priced}),
                  "hotels_with_known_totals": len({hotel["id"] for hotel, _ in comparable}),
                  "catalog_capped": len(hotels) > len(checked), "rate_requests": len(batches),
                  "price_scope": "Lowest known total among returned occupancy-matched offers. "
                                 "Totals cover all rooms and nights plus separately listed known fees. "
                                 "Additional charges may apply."}
        if not comparable:
            return {**result, "status": "no_comparable_quote"}
        hotel, lowest = min(comparable, key=lambda pair: pair[1]["known_total"])
        fresh = [quote for _, quote in rates([hotel]) if quote["known_total"] is not None
                 and all(quote[key] == lowest[key] for key in ("room_names", "cancellation", "board"))]
        verified = min(fresh, key=lambda quote: quote["known_total"], default=None)
        status = ("verified" if verified and verified["known_total"] == lowest["known_total"]
                  else "price_changed" if verified else "original_terms_unavailable")
        return {**result, "status": status, "rate_requests": len(batches) + 1,
                "hotel": {"id": hotel["id"], "name": hotel["name"]},
                "lowest_observed_quote": lowest, "rechecked_quote": verified}

    def rate_summary(self, session_id):
        with self.lock:
            cards = list(self.sessions[session_id]["cards"].values())
        lowest = {}
        for card in cards:
            if card["known_total"] is None:
                continue
            currency = card["currency"]
            if currency not in lowest or card["known_total"] < lowest[currency]["known_total"]:
                lowest[currency] = card
        return {"priced_hotel_count": len(cards), "lowest_known_total_by_currency": lowest,
                "rate_source": "Nuitée live rates",
                "price_scope": "Lowest among hotels checked in the session. The quote covers all rooms "
                               "for the full stay. Known totals include separately listed same-currency "
                               "fees with known amounts. Additional charges may apply."}

    def feedback(self, session_id, action, card_id=None):
        with self.lock:
            state = self.sessions[session_id]
            if action == "undo":
                if state["history"]:
                    key = state["history"].pop()
                    previous = state["decisions"].pop(key)
                    card = state["cards"][key]
                    state["saved"].pop(card["id"], None)
                    self.learn(state, card, -previous)
            elif action in ("like", "pass"):
                key = next((key for key, card in state["cards"].items() if card["id"] == card_id), None)
                if key is None or key in state["decisions"]:
                    raise ValueError("Card is no longer active.")
                value = 1 if action == "like" else -1
                state["history"].append(key)
                state["decisions"][key] = value
                card = state["cards"][key]
                if value > 0:
                    state["saved"][card["id"]] = card
                self.learn(state, card, value)
            elif action != "more":
                raise ValueError("Unknown card action.")
            remaining = len(state["cards"]) - len(state["decisions"])
            if (action == "more" or action in ("like", "pass") and remaining <= 3) and not state["busy"]:
                if state["metrics"]["rate_requests"] < MAX_RATE_CALLS and not (state["error"] or state["exhausted"] or state["suspended"]):
                    state["busy"] = True
                    state["wave_started"] = time.perf_counter()
                    self.coordinators.submit(self.wave, state, False)
            return self.snapshot(session_id)

    @staticmethod
    def learn(state, card, weight):
        for amenity in card["hotel"]["amenities"]:
            state["inferred"][amenity.casefold()] += weight * 0.15

    def revalidate(self, session_id, card_id, *, agent=False):
        with self.lock:
            state = self.sessions[session_id]
            card = state["saved"].get(card_id)
            if not card and agent:
                card = next((item for item in state["cards"].values() if item["id"] == card_id), None)
            if not card:
                raise ValueError("Select a card from this session to check its current rate.")
            if state["metrics"]["rate_requests"] >= MAX_RATE_CALLS or state["error"] or state["suspended"]:
                raise ValueError("This session cannot send additional rate requests.")
            state["metrics"]["rate_requests"] += 1
        offers = [offer for _, offer in self.supplier.rates(
            [card["hotel"]], card["check_in"], card["nights"], card["rooms"],
            card["currency"], card["nationality"]) if offer["room_names"] == card["room_names"]
            and (not agent or [item["tag"] for item in offer["cancellation"]]
                 == [item["tag"] for item in card["cancellation"]])]
        if not offers:
            return {"status": "original_room_unavailable"}
        fresh = min(offers, key=lambda offer: (agent and offer["known_total"] is None,
                                              offer["known_total"] or offer["price"]))
        return {"status": "fresh_quote", "offer": fresh,
                "changed": any(fresh[key] != card[key] for key in ("price", "fees", "cancellation"))}


TOOL_NAMES = ("travel_session", "travel_preferences", "travel_status", "travel_shortlist", "travel_verify_rate", "travel_cheapest_rate")
SESSION_SCHEMA = {"type": "object", "properties": {
    "session_id": {"type": "string"}, "requirements": {"type": "object"},
    "preferences": {"type": "object"}, "proceed_with_defaults": {"type": "boolean"}}, "additionalProperties": False}
ID_SCHEMA = {"type": "object", "properties": {"session_id": {"type": "string"}}, "required": ["session_id"]}

VERIFY_SCHEMA = {"type": "object", "properties": {
    **ID_SCHEMA["properties"], "card_id": {"type": "string"}},
    "required": ["session_id", "card_id"], "additionalProperties": False}

CHEAPEST_SCHEMA = {"type": "object", "properties": {
    "destination": {"type": "string", "description": "City, CC, for example Santa Cruz, US"},
    "check_in": {"type": "string", "format": "date"},
    "check_out": {"type": "string", "format": "date"},
    "rooms": {"type": "array", "items": {"type": "object", "properties": {
        "adults": {"type": "integer"}, "child_ages": {"type": "array", "items": {"type": "integer"}}},
        "required": ["adults", "child_ages"], "additionalProperties": False}},
    "currency": {"type": "string"}, "guest_nationality": {"type": "string"}},
    "required": ["destination", "check_in", "check_out", "rooms", "currency", "guest_nationality"],
    "additionalProperties": False}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # Interactive paths contain a bearer capability.
        pass

    def reply(self, status, data=None, content_type="application/json"):
        encoded = b"" if data is None else data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' https:; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(encoded)

    def body(self):
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= 32768:
            raise ValueError("Request body must be between 1 and 32768 bytes.")
        data = json.loads(self.rfile.read(size))
        if not isinstance(data, dict):
            raise ValueError("Request body must be an object.")
        return data

    def authenticated(self):
        return not AGENT_TOKEN or hmac.compare_digest(
            self.headers.get("Authorization", ""), f"Bearer {AGENT_TOKEN}"
        )

    def session(self, body):
        discovery = self.server.discovery
        old_id = body.get("session_id")
        if old_id and any(key in body for key in ("requirements", "preferences", "proceed_with_defaults")):
            with discovery.lock:
                if old_id in discovery.sessions and discovery.sessions[old_id]["busy"]:
                    raise ValueError("Wait for the current search before refining preferences.")
        result = self.server.clarification.handle(body)
        if result["status"] == "ready":
            state, assumptions = self.server.discovery.update(result["session_id"], result["search"])
            result["assumptions"] += assumptions
            result["interactive_url"] = f"{PUBLIC_BASE}/s/{state['id']}"
            result["hosted"] = bool(PUBLIC_BASE)
            result["discovery_status"] = state["status"]
        elif old_id:
            with discovery.lock:
                if old_id in discovery.sessions:
                    discovery.sessions[old_id]["suspended"] = True
        return result

    def mcp(self, message):
        method, ident = message.get("method"), message.get("id")
        args = message.get("params") or {}
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "travel-discovery", "version": "0.2.0"},
                      "instructions": "Use Elsewhere for live hotel availability, occupancy-matched prices, "
                                      "rate verification, and optional traveler discovery. For cheapest price and recheck, "
                                      "use travel_cheapest_rate. For discovery use travel_session, "
                                      "then travel_status. Use travel_verify_rate to refresh a selected quote."}
        elif method == "notifications/initialized":
            return None
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [{"name": name,
                                 "description": description,
                                 "inputSchema": (SESSION_SCHEMA if index < 2 else {"travel_verify_rate": VERIFY_SCHEMA,
                                                  "travel_cheapest_rate": CHEAPEST_SCHEMA}.get(name, ID_SCHEMA))}
                                for index, (name, description) in enumerate(zip(TOOL_NAMES, (
                                    "Search live hotel availability and supplier rates for exact dates and room-by-room occupancy. Returns clarification questions or a session ID. Use travel_status to compare prices.",
                                    "Update a travel session's structured constraints or preferences.",
                                    "Compare live supplier hotel rates for a session, including the lowest known totals, room configuration, fees, refundability and quote timestamps. Use travel_verify_rate to refresh a quote.",
                                    "Get the saved hotel shortlist.",
                                    "Refresh the live rate and availability for a result or saved hotel with the same dates, occupancy, room names and refundability. Search only.",
                                    "Find the cheapest live hotel quote for exact dates and room occupancy, scan up to 100 catalog hotels, and immediately recheck the lowest offer in one call. No session or deck required.",
                                )))]}
        elif method == "tools/call" and args.get("name") in TOOL_NAMES:
            params = args.get("arguments") or {}
            name = args["name"]
            try:
                if name == TOOL_NAMES[1] and not params.get("session_id"):
                    raise ValueError("Preference updates require an existing session_id.")
                if name in TOOL_NAMES[:2]:
                    payload = self.session(params)
                elif name == "travel_cheapest_rate":
                    payload = self.server.discovery.cheapest_rate(**params)
                elif name == "travel_verify_rate":
                    payload = self.server.discovery.revalidate(params["session_id"], params["card_id"], agent=True)
                else:
                    payload = self.server.discovery.snapshot(params["session_id"])
                    if name == TOOL_NAMES[3]:
                        payload = {"shortlist": payload["shortlist"]}
                    else:
                        payload.update(self.server.discovery.rate_summary(params["session_id"]))
                result = {"content": [{"type": "text", "text": json.dumps(payload)}]}
            except (KeyError, SupplierError, ValueError, TypeError) as exc:
                result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
        else:
            return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "Method not found"}}
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    def route(self, post):
        path = urlsplit(self.path).path
        if not post:
            if path == "/mcp":
                return self.reply(405, {"error": "MCP uses HTTP POST on this server."})
            if path == "/health":
                return self.reply(200, {"status": "ok"})
            assets = {"/app.js": ("app.js", "text/javascript"), "/style.css": ("style.css", "text/css")}
            if path == "/" or re.fullmatch(r"/s/[a-f\d-]{36}", path):
                assets[path] = ("index.html", "text/html")
            if path in assets:
                name, content_type = assets[path]
                return self.reply(200, (WEB / name).read_bytes(), content_type)
        if post and path in ("/api/sessions", "/mcp"):
            if not self.authenticated():
                return self.reply(401, {"error": "Agent authorization required."})
            body = self.body()
            if path == "/mcp":
                result = self.mcp(body)
                return self.reply(202 if result is None else 200, result)
            return self.reply(200, self.session(body))
        match = re.fullmatch(r"/api/sessions/([a-f\d-]{36})(?:/(feedback|shortlist|revalidate|preferences))?", path)
        if match:
            session_id, action = match.groups()
            discovery = self.server.discovery
            if not post and action in (None, "shortlist"):
                state = discovery.snapshot(session_id)
                return self.reply(200, {"shortlist": state["shortlist"]} if action else state)
            if post and action == "preferences":
                body = self.body()
                current = discovery.snapshot(session_id)
                if current["searching"]:
                    raise ValueError("Wait for the current search before refining preferences.")
                return self.reply(200, self.session({**body, "session_id": session_id}))
            if post and action in ("feedback", "revalidate"):
                body = self.body()
                result = (discovery.feedback(session_id, body.get("action"), body.get("card_id"))
                          if action == "feedback" else discovery.revalidate(session_id, body.get("card_id")))
                return self.reply(200, result)
        return self.reply(404, {"error": "Not found."})

    def dispatch(self, post):
        try:
            self.route(post)
        except KeyError:
            self.reply(404, {"error": "Session or required field not found."})
        except (ValueError, TypeError) as exc:
            self.reply(400, {"error": str(exc)})
        except SupplierError as exc:
            self.reply(502, {"error": str(exc)})

    def do_GET(self):
        self.dispatch(False)

    def do_POST(self):
        self.dispatch(True)


def main():
    os.umask(0o077)
    database = Path(os.getenv("TRAVEL_DB", "travel.sqlite3"))
    server = ThreadingHTTPServer((os.getenv("HOST", "127.0.0.1"), int(os.getenv("PORT", "3000"))), Handler)
    server.clarification = ClarificationService(database)
    server.discovery = Discovery(Nuitee(database))
    print(f"Travel discovery listening on port {server.server_port}", flush=True)
    for destination in os.getenv("TRAVEL_PREWARM", "").split(";"):
        if destination.strip():
            server.discovery.coordinators.submit(server.discovery.supplier.properties, destination.strip())
    server.serve_forever()


if __name__ == "__main__":
    main()
