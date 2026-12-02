"use strict";
const get = id => document.getElementById(id);
const session = /^\/s\/([a-f0-9-]{36})$/.exec(location.pathname)?.[1];
const api = session ? "/api/sessions/" + session : null;
let state, active, drag;
let busy = false;

function el(tag, value, cls) {
  const node = document.createElement(tag);
  node.textContent = value ?? "";
  if (cls) node.className = cls;
  return node;
}
function button(label, action) {
  const node = el("button", label, "link");
  node.type = "button";
  node.onclick = action;
  return node;
}
function money(amount, currency) {
  if (typeof amount !== "number" || !currency) return "Amount unavailable";
  try { return new Intl.NumberFormat(undefined, {style: "currency", currency}).format(amount); }
  catch { return amount + " " + currency; }
}
const stay = card => card.check_in + " – " + card.check_out + " · " + card.nights + (card.nights === 1 ? " night" : " nights");
const rooms = card => card.rooms.map((room, i) =>
  "Room " + (i + 1) + ": " + room.adults + (room.adults === 1 ? " adult" : " adults") +
  (room.child_ages.length ? ", children ages " + room.child_ages.join(", ") : "")).join(" · ");

function cancellation(card) {
  if (card.cancellation.some(policy => policy.tag === "NRFN")) return "At least one room is nonrefundable";
  if (card.cancellation.some(policy => policy.rules.length)) return "Cancellation rules apply";
  return "Cancellation terms require confirmation";
}
async function request(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)
  });
  const json = await response.json();
  if (!response.ok) throw new Error(json.error || "The request could not complete.");
  return json;
}
function modal(...nodes) {
  get("content").replaceChildren(...nodes);
  if (!get("modal").open) get("modal").showModal();
}
function details(card) {
  const nodes = [el("h2", card.hotel.name), el("p", card.hotel.address || card.hotel.city),
    el("p", stay(card)), el("p", rooms(card)), el("p", card.room_names.join(" · ")),
    el("p", "Accommodation: " + money(card.price, card.currency))];
  for (const fee of card.fees) {
    nodes.push(el("p", "Room " + fee.room + " · " + fee.label + ": " + money(fee.amount, fee.currency)));
  }
  if (card.fees.length && card.known_total !== null) {
    nodes.push(el("p", "Total including listed fees: " + money(card.known_total, card.currency)));
  }
  nodes.push(el("p", "Supplier prices and availability can change. Additional charges may apply.", "fine"),
    el("h3", "Cancellation"), el("p", cancellation(card)));
  for (const [index, policy] of card.cancellation.entries()) {
    for (const rule of policy.rules) {
      const amount = rule.type === "percentage" ? rule.amount + "%" : money(rule.amount, rule.currency);
      nodes.push(el("p", "Room " + (index + 1) + " · " + (rule.cancelTime || "Cancellation rule") +
        " " + (rule.timezone || "") + " · " + amount));
    }
    for (const remark of policy.remarks) if (typeof remark === "string") nodes.push(el("p", remark));
  }
  nodes.push(el("h3", "Amenities"), el("p", card.hotel.amenities.join(" · ") || "Supplier amenities unavailable."),
    el("p", card.hotel.description.replace(/<[^>]*>/g, " ")));
  modal(...nodes);
}
function hotelCard(card) {
  const article = el("article", "", "hotel");
  const photo = el("div", "", "photo");
  if (card.hotel.photo) {
    const image = document.createElement("img");
    image.src = card.hotel.photo;
    image.alt = card.hotel.name;
    image.referrerPolicy = "no-referrer";
    image.onerror = () => image.remove();
    photo.append(image);
  }
  const caption = el("div", "", "caption");
  caption.append(el("p", [card.hotel.city, card.hotel.stars ? card.hotel.stars + " stars" : ""].filter(Boolean).join(" · ")),
    el("h2", card.hotel.name));
  photo.append(caption);
  const body = el("div", "", "body");
  const price = el("div", "", "price-row");
  price.append(el("span", money(card.known_total ?? card.price, card.currency), "price"),
    button("Hotel details", () => details(card)));
  const chips = el("div", "", "chips");
  for (const amenity of card.hotel.amenities.slice(0, 4)) chips.append(el("span", amenity, "chip"));
  body.append(price, el("p", card.known_total !== null ? "Accommodation total · " + card.currency :
    "Accommodation price · separate charges apply", "fine"),
    el("p", stay(card)), el("p", rooms(card), "fine"), chips, el("p", cancellation(card), "fine"),
    el("p", card.hotel.why, "reason"));
  article.append(photo, body);
  article.onpointerdown = event => {
    if (event.target.closest("button")) return;
    drag = [event.clientX, event.clientY, event.pointerId];
    article.setPointerCapture(event.pointerId);
  };
  article.onpointercancel = () => { drag = null; };
  article.onpointerup = event => {
    if (!drag || drag[2] !== event.pointerId) return;
    const x = event.clientX - drag[0], y = event.clientY - drag[1];
    drag = null;
    if (Math.abs(x) > 65 && Math.abs(x) > Math.abs(y) * 1.3) feedback(x > 0 ? "like" : "pass");
  };
  return article;
}
function render(next) {
  const previous = active?.id;
  state = next;
  active = next.cards[0];
  if (previous !== active?.id) get("deck").replaceChildren(...(active ? [hotelCard(active)] : []));
  get("actions").hidden = !active && !next.can_undo;
  get("undo").disabled = !next.can_undo;
  get("pass").disabled = get("like").disabled = !active;
  get("count").textContent = String(next.shortlist.length);
  get("more").hidden = next.searching || Boolean(active) || Boolean(next.error) ||
    next.exhausted || next.metrics.rate_requests >= 12;
  get("notice").textContent = next.error || (next.searching ? "Looking for stays…" :
    !active ? "You’ve reached the end of this deck." : "");
}
async function feedback(action) {
  if (!api || busy) return;
  busy = true;
  try { render(await request(api + "/feedback", {action, card_id: active?.id})); }
  catch (error) { get("notice").textContent = error.message; }
  finally { busy = false; }
}
async function refresh() {
  if (busy || !api) return;
  try { const next = await request(api); if (!busy) render(next); }
  catch (error) { get("notice").textContent = error.message; }
}
for (const id of ["like", "pass", "undo", "more"]) get(id).onclick = () => feedback(id);
get("saved").onclick = () => {
  const nodes = [el("h2", "Your shortlist")];
  for (const card of state?.shortlist || []) {
    const item = el("article", "", "saved-item");
    const result = el("p", "", "fine");
    const verify = button("Check current rate", async () => {
      verify.disabled = true;
      result.textContent = "Checking the supplier…";
      try {
        const updated = await request(api + "/revalidate", {card_id: card.id});
        const offer = updated.offer;
        result.textContent = offer ? "Current quote: " + money(offer.known_total ?? offer.price, offer.currency) +
          (offer.known_total === null ? " · Separate charges may apply." : "") +
          (updated.changed ? " · The price or terms changed." : "") :
          "The supplier did not return the original room configuration.";
      } catch (error) { result.textContent = error.message; }
      finally { verify.disabled = false; }
    });
    item.append(el("h3", card.hotel.name), el("p", stay(card)), button("Hotel details", () => details(card)), verify, result);
    nodes.push(item);
  }
  if (nodes.length === 1) nodes.push(el("p", "Swipe right to save hotels here."));
  modal(...nodes);
};
get("refine").onclick = () => {
  modal(get("form").content.cloneNode(true));
  const form = get("content").querySelector("form");
  form.onsubmit = async event => {
    event.preventDefault();
    const data = new FormData(form);
    const requirements = {}, hard = {}, soft = {};
    const result = form.querySelector("[role=status]");
    if (data.get("amenities")) soft.amenities = data.get("amenities").split(",").map(s => s.trim()).filter(Boolean);
    if (data.get("stars")) hard.min_stars = Number(data.get("stars"));
    if (data.get("check_in") || data.get("check_out")) {
      if (!data.get("check_in") || !data.get("check_out")) { result.textContent = "Enter both dates."; return; }
      requirements.dates = {check_in: data.get("check_in"), check_out: data.get("check_out")};
      requirements.duration = null;
      requirements.flexibility = "fixed";
    }
    try {
      const next = await request(api + "/preferences", {requirements, preferences: {hard, soft}});
      if (next.status === "ready") { get("modal").close(); await refresh(); }
      else result.textContent = next.unresolved.map(question => question.question).join(" ");
    } catch (error) { result.textContent = error.message; }
  };
};
get("close").onclick = () => get("modal").close();
if (api) { refresh(); setInterval(refresh, 450); }
else { get("notice").textContent = "Open a discovery session from your travel agent."; get("refine").disabled = true; }
