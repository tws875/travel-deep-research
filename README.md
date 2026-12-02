# Elsewhere

Elsewhere is an agent-operated hotel discovery prototype. A calling agent submits structured travel intent, resolves clarification in place, and shares a private discovery session with the traveler. The traveler swipes through live supplier quotes and can save or recheck a shortlist.

## Run

Use Python 3.12 and a Nuitée production credential injected as `NUITEE_PRODUCTION_API_KEY`. In Codex Cloud, use the existing HTTP-secret assignment scoped to `api.liteapi.travel`.

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest -v
.venv/bin/python app.py
```

The default listener is `127.0.0.1:3000`. `GET /health` verifies the listener. `TRAVEL_DB` selects the SQLite file. Set `TRAVEL_PREWARM` to a semicolon-separated list such as `Napa, US;Carmel, US` to prewarm the static catalog. The supplier catalog is cached for 24 hours. Quotes always use the rate API.

For hosting, build the Dockerfile and run one replica behind an HTTPS reverse proxy. On a managed proxy network that uses a private trust root, pass the trusted CA bundle as the BuildKit secret `proxy_ca`. The certificate stays outside the image. Inject `NUITEE_PRODUCTION_API_KEY` and `AGENT_API_TOKEN` using the deployment platform's secrets feature. Set `PUBLIC_BASE_URL` to the actual HTTPS origin and mount persistent storage at `/data`. The server returns relative session URLs during local development. Treat session URLs as private bearer links. Disable reverse-proxy logging of session paths and share each link with its intended traveler only.

## Agent REST interface

Use `Authorization: Bearer <agent token>` when a token is configured.

- `POST /api/sessions` creates or resumes a session. Include `session_id` on follow-up turns and send only changed fields.
- `GET /api/sessions/{id}` returns progressive cards, search status, and timing metrics.
- `POST /api/sessions/{id}/preferences` applies new requirements or preferences.
- `GET /api/sessions/{id}/shortlist` returns saved cards.
- `POST /api/sessions/{id}/feedback` accepts `action` of `like`, `pass`, `undo`, or `more`. The first two also take `card_id`.
- `POST /api/sessions/{id}/revalidate` accepts a saved `card_id` and requests a fresh price for the same dates and named rooms.

Example request from an agent after extracting consumer intent

```json
{
  "requirements": {
    "destination": "Napa, US",
    "guest_nationality": "US",
    "dates": {"check_in": "2027-01-15", "check_out": "2027-01-17"},
    "flexibility": "fixed",
    "occupancy": [
      [{"adults": 2, "child_ages": [11, 8, 5]}],
      [{"adults": 1, "child_ages": [11, 8]}, {"adults": 1, "child_ages": [5]}]
    ],
    "budget": {"amount": 1000, "currency": "USD", "basis": "stay", "kind": "soft"}
  },
  "preferences": {
    "hard": {"min_stars": 4},
    "soft": {"amenities": ["Outdoor pool"], "hotel_keywords": ["vineyard"]},
    "inferred": {"amenities": ["Free parking"]}
  }
}
```

For flexible trips use `earliest_check_in` and `latest_check_in` with `duration` as a list of acceptable night counts. Omit unknown fields. Supply an empty `child_ages` array when a room has no children. Specify children's ages at check-in. Each layout must represent the same party. The API accepts structured intent, so the calling agent owns free-text interpretation. A Python caller can inject its own initial text extractor into `ClarificationService`.

A `clarification_required` response includes a session ID and grouped questions. Send partial answers, or explicitly set `proceed_with_defaults: true`. Authorization persists across turns. `blocked` means required facts still prevent live rates. `awaiting_defaults_authorization` means the remaining questions have already been asked and can be answered or waived. `ready` returns the URL and the applied assumptions. Hard constraints supported by the deck include budget, minimum stars, exact catalog amenity names, and keywords in returned room names.

## MCP and search behavior

The stateless JSON Streamable HTTP endpoint is `POST /mcp`. The tools are `travel_session`, `travel_preferences`, `travel_status`, and `travel_shortlist`. They use the same structured parameters as REST. The consumer experience opens as a normal web link. Native embedding would use the MCP Apps extension to expose a UI resource to a compatible host. Muse support and the host’s sandbox and network policy need separate verification. [MCP Apps specification and SDK](https://github.com/modelcontextprotocol/ext-apps)

The first wave sends up to two concurrent rate requests, with up to 20 properties per request. A follow-up wave sends up to two more when inventory runs low or an explicit request for more is received. The prototype caps each session at 12 rate requests, including quote rechecks. Catalog relevance, hotel type diversity, and feedback-derived amenity weights guide selection. Properties are deduplicated in the deck. Results arrive as batches finish.

Cards require supplier prices and a room-by-room match to submitted adult and child counts. Supplier availability is provisional and no booking or prebooking is supported. The app shows separately listed charges, and a hard budget excludes offers whose known charges cannot be totaled in the requested currency. Additional charges can still apply. Quote rechecks may return different terms. Clarification and catalog data survive a restart. The interactive deck, feedback, and shortlist currently live in the running process. The prototype serves one city per session and samples flexible dates within the supplied window.
