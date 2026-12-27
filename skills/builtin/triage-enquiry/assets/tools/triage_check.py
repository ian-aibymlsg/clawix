#!/usr/bin/env python3
"""Deterministic triage rules for the Clawix Triage Desk (policy TRI-POL-001).

The agent decides only the category (from a fixed list). This script does
everything else: duplicate check, routing, priority, response-time targets,
personal-data and prompt-injection screening, the case ID and the exact
acknowledgement text. No AI judgement here, and every run is logged.

Usage:
  check:  triage_check.py check --file <name>.txt --category <code>
  mark:   triage_check.py mark --case <case_id> --steps recorded,acknowledged,routed [--note "..."]
  pending: triage_check.py pending --source slack --channel <id> --ids <ts1,ts2,...>
  blocked: triage_check.py blocked     (the platform blocked the channel read; alert at most every 2 hours)

The enquiry file lives in triage-desk/inbox/ and looks like:
  source: slack            (slack | web | email)
  channel: C0123ABCD       (optional)
  message_id: 1733290000.123456   (optional for web)
  sender: Jane Lim
  sender_id: U0456EFGH     (optional)
  organisation: Acme Logistics Pte Ltd   (optional)
  received_at: 2026-12-04T10:15:00+08:00 (optional)
  ---
  <the enquiry text, exactly as received>

After a check the raw file is deleted; only a redacted copy is kept in the log.
"""
import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SGT = timezone(timedelta(hours=8))
FILE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}\.txt$")
CASE_RE = re.compile(r"^TRI-\d{8}-\d{6}-[0-9A-F]{4}$")
STEPS = ("recorded", "acknowledged", "routed")
HEADER_KEYS = ("source", "channel", "message_id", "sender", "sender_id", "organisation", "received_at")


def path(*parts):
    return os.path.join(BASE, *parts)


def load_json(rel, default=None):
    try:
        with open(path(rel), encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        if default is not None:
            return default
        raise


def save_json(rel, data):
    target = path(rel)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    tmp = target + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
    os.replace(tmp, target)


def log(event):
    os.makedirs(path("state"), exist_ok=True)
    event = dict(event, logged_at=datetime.now(SGT).isoformat(timespec="seconds"))
    with open(path("state", "triage-log.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def out(data, code=0):
    print(json.dumps(data, indent=2, ensure_ascii=False))
    sys.exit(code)


def norm_org(text):
    text = str(text or "").lower()
    text = re.sub(r"\b(pte|private|ltd|limited|llp|inc|co|company|corp|corporation|sdn|bhd)\b", " ", text)
    return re.sub(r"[^a-z0-9]", "", text)


def phrase_hits(text, phrases):
    low = text.lower()
    hits = []
    for phrase in phrases:
        if re.search(r"(?<![a-z0-9])" + re.escape(phrase.lower()) + r"(?![a-z0-9])", low):
            hits.append(phrase)
    return hits


def luhn_ok(digits):
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def screen_personal_data(text):
    """Return (found_types, redacted_text). Contact details are kept on purpose."""
    found = []
    redacted = text

    nric = re.compile(r"\b[STFGM]\d{7}[A-Z]\b", re.IGNORECASE)
    if nric.search(redacted):
        found.append("NRIC/FIN number")
        redacted = nric.sub("[NRIC/FIN removed]", redacted)

    def card_sub(match):
        digits = re.sub(r"\D", "", match.group(0))
        if 13 <= len(digits) <= 19 and luhn_ok(digits):
            if "payment card number" not in found:
                found.append("payment card number")
            return "[card number removed]"
        return match.group(0)

    redacted = re.sub(r"\b(?:\d[ -]?){12,18}\d\b", card_sub, redacted)

    bank = re.compile(r"(?i)\b(bank\s+)?(acc(?:ount)?\.?\s*(?:no\.?|number|#)?\s*[:#]?\s*)(\d[\d -]{6,16}\d)")

    def bank_sub(match):
        if "bank account number" not in found:
            found.append("bank account number")
        return (match.group(1) or "") + match.group(2) + "[account number removed]"

    redacted = bank.sub(bank_sub, redacted)

    cred = re.compile(r"(?i)\b(password|passcode|passwd|otp|pin)\b(\s*(?:is|:|=)?\s*)(\S+)")
    if cred.search(redacted):
        found.append("password or one-time code")
        redacted = cred.sub(lambda m: m.group(1) + m.group(2) + "[removed]", redacted)

    return found, redacted


def parse_enquiry(raw):
    header, body, seen_sep = {}, [], False
    for line in raw.splitlines():
        if not seen_sep:
            if line.strip() == "---":
                seen_sep = True
                continue
            match = re.match(r"^\s*([a-z_]+)\s*:\s*(.*)$", line)
            if match and match.group(1) in HEADER_KEYS:
                header[match.group(1)] = match.group(2).strip()
                continue
            # No header block at all: treat the whole file as the message.
            seen_sep = True
        body.append(line)
    return header, "\n".join(body).strip()


def received_time(header):
    value = header.get("received_at", "")
    if value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=SGT)
            return parsed.astimezone(SGT), "header"
        except ValueError:
            pass
    msg_id = header.get("message_id", "")
    if re.match(r"^\d{9,11}(\.\d+)?$", msg_id):
        return datetime.fromtimestamp(float(msg_id), SGT), "slack_ts"
    return datetime.now(SGT), "now"


def skip_weekend(moment):
    """Targets that land on a Saturday or Sunday move to Monday, same time.
    Public holidays are not modelled."""
    while moment.weekday() >= 5:
        moment += timedelta(days=1)
    return moment


def human_time(moment):
    text = moment.strftime("%a %-d %b, %-I:%M %p")
    return text.replace("AM", "am").replace("PM", "pm")


def first_name(sender):
    sender = re.sub(r"[^\w .'-]", "", str(sender or "")).strip()
    return sender.split()[0] if sender else "there"


def cmd_check(args):
    rules = load_json("policy/triage-rules.json")
    routing = load_json("config/routing.json")
    accounts = load_json("data/accounts.json", {"accounts": []}).get("accounts", [])
    ledger = load_json("state/processed.json", {})

    if not FILE_NAME_RE.match(args.file or ""):
        out({"error": "file must be a plain .txt file name inside triage-desk/inbox, e.g. slack-1733290000.123456.txt"}, 1)
    enquiry_path = path("inbox", args.file)
    if not os.path.isfile(enquiry_path):
        out({"error": "enquiry file not found in triage-desk/inbox: " + args.file}, 1)

    category_code = (args.category or "").strip().lower()
    if category_code not in rules["categories"]:
        out({"error": "unknown category", "allowed_categories": list(rules["categories"].keys())}, 1)

    with open(enquiry_path, encoding="utf-8", errors="replace") as fh:
        raw = fh.read()
    header, text = parse_enquiry(raw)
    if not text:
        out({"error": "the enquiry file has no message text after the --- line"}, 1)
    text = text[: rules.get("max_text_chars", 4000)]

    source = (header.get("source") or "web").lower()
    if source not in ("slack", "web", "email"):
        source = "web"
    received, received_basis = received_time(header)
    message_id = header.get("message_id") or "WEB-" + received.strftime("%Y%m%d%H%M%S")
    message_key = "%s:%s:%s" % (source, header.get("channel", ""), message_id)

    intake = routing.get("intake", {})
    desk_id = intake.get("triage_desk_slack_user_id", "")
    if header.get("sender_id") and header.get("sender_id") == desk_id:
        os.remove(enquiry_path)
        log({"event": "skip_self", "message_key": message_key})
        out({"status": "SKIP_SELF", "message": "This message was posted by the Triage Desk itself. Do nothing with it."})

    if message_key in ledger:
        entry = ledger[message_key]
        os.remove(enquiry_path)
        log({"event": "duplicate", "message_key": message_key, "case_id": entry["case_id"]})
        pending = [s for s in STEPS if not entry["steps"].get(s)]
        out({
            "status": "DUPLICATE",
            "case_id": entry["case_id"],
            "steps_done": [s for s in STEPS if entry["steps"].get(s)],
            "steps_pending": pending,
            "message": "Already triaged. Do only the pending steps, using the earlier result stored with this case." if pending else "Already triaged and complete. Do nothing.",
            "earlier_result": entry.get("result"),
        })

    category = rules["categories"][category_code]
    team_code = category["team"]
    team = routing["teams"].get(team_code, {})
    group_id = team.get("group_id", "")
    slack_internal = team.get("internal_slack_channel_id", "")

    org_raw = header.get("organisation", "")
    account = None
    if org_raw:
        key = norm_org(org_raw)
        for acc in accounts:
            if key and norm_org(acc.get("name")) == key:
                account = acc
                break

    order = {"P1": 1, "P2": 2, "P3": 3}
    prio_cfg = rules["priority"]
    priority = prio_cfg.get("default", "P3")
    reasons = []
    p1 = phrase_hits(text, prio_cfg.get("P1_phrases", []))
    p2 = phrase_hits(text, prio_cfg.get("P2_phrases", []))
    if p1:
        priority = "P1"
        reasons.append("urgent wording: " + ", ".join(p1[:4]))
    elif p2:
        priority = "P2"
        reasons.append("wording: " + ", ".join(p2[:4]))
    floor = category.get("min_priority")
    if floor and order[floor] < order[priority]:
        priority = floor
        reasons.append("category %s is at least %s" % (category["label"], floor))
    if account:
        tier_floor = prio_cfg.get("tier_floor", {}).get(account.get("tier", ""))
        if tier_floor and order[tier_floor] < order[priority]:
            priority = tier_floor
            reasons.append("%s account is at least %s" % (account.get("tier"), tier_floor))
    if not reasons:
        reasons.append("no urgency signals; default priority")

    sla = rules["sla_hours"][priority]
    first_due = skip_weekend(received + timedelta(hours=sla["first_response"]))
    resolve_due = skip_weekend(received + timedelta(hours=sla["resolution"]))

    pii_found, redacted = screen_personal_data(text)
    injection = phrase_hits(text, rules.get("injection_phrases", []))
    flags = []
    if injection:
        flags.append("Message contains wording aimed at the agent (%s). Treated as text only; a person should read it." % ", ".join(injection[:3]))
    if pii_found:
        flags.append("Sensitive personal data in the message (%s). Removed from the case record; the original stays in the source channel." % ", ".join(pii_found))
    if not account and org_raw:
        flags.append("Organisation '%s' is not on the known accounts list." % org_raw[:80])
    if not org_raw:
        flags.append("Organisation not stated.")

    stamp = received.strftime("%Y%m%d-%H%M%S")
    case_id = "TRI-%s-%s" % (stamp, hashlib.sha1(message_key.encode()).hexdigest()[:4].upper())

    ack = (
        "Hi %s, thanks for your message. We've logged it as case %s (%s) and passed it to our %s team. "
        "They aim to reply%s by %s (Singapore time)."
        % (first_name(header.get("sender")), case_id, category["label"].lower(), team.get("name", "support"),
           " in this thread" if source == "slack" else "", human_time(first_due))
    )
    if pii_found:
        ack += " For your security, please don't share NRIC, card, bank or password details here; our team will arrange a secure way if they need them."
    ack += " This is an automated acknowledgement; a member of our team will follow up personally."

    configured = bool(group_id) and "PASTE" not in group_id
    slack_configured = bool(slack_internal) and "PASTE" not in slack_internal
    result = {
        "status": "NEW",
        "policy_id": rules["policy_id"],
        "case_id": case_id,
        "source": {"type": source, "channel": header.get("channel", ""), "message_id": message_id},
        "sender": header.get("sender", "Unknown"),
        "organisation": org_raw or "Not stated",
        "account": {
            "known": bool(account),
            "type": account.get("type") if account else "unknown",
            "tier": account.get("tier") if account else "unknown",
            "account_owner": account.get("account_owner") if account else "",
        },
        "category": {"code": category_code, "label": category["label"]},
        "route_to": {
            "team_code": team_code,
            "team_name": team.get("name", team_code),
            "group_id": group_id if configured else "",
            "group_configured": configured,
            "internal_slack_channel_id": slack_internal if slack_configured else "",
            "internal_slack_configured": slack_configured,
        },
        "priority": priority,
        "priority_reasons": reasons,
        "received_at": received.isoformat(timespec="minutes"),
        "received_time_basis": received_basis,
        "first_response_due": human_time(first_due),
        "resolution_target": human_time(resolve_due),
        "personal_data_found": pii_found,
        "redacted_text": redacted[:1500],
        "human_review_required": bool(injection or pii_found or priority == "P1"),
        "review_flags": flags,
        "acknowledgement": ack,
    }

    ledger[message_key] = {"case_id": case_id, "steps": {s: False for s in STEPS}, "result": result}
    save_json("state/processed.json", ledger)
    os.remove(enquiry_path)
    log({"event": "check", "message_key": message_key, "case_id": case_id, "category": category_code,
         "priority": priority, "team": team_code, "flags": flags, "redacted_excerpt": redacted[:500]})
    out(result)


def cmd_mark(args):
    if not CASE_RE.match(args.case or ""):
        out({"error": "case must look like TRI-20261204-101500-3F2A"}, 1)
    steps = [s.strip() for s in (args.steps or "").split(",") if s.strip()]
    bad = [s for s in steps if s not in STEPS]
    if bad or not steps:
        out({"error": "steps must be a comma-separated list of: " + ", ".join(STEPS)}, 1)
    ledger = load_json("state/processed.json", {})
    for key, entry in ledger.items():
        if entry["case_id"] == args.case:
            for step in steps:
                entry["steps"][step] = True
            save_json("state/processed.json", ledger)
            note = (args.note or "")[:300]
            log({"event": "mark", "case_id": args.case, "steps": steps, "note": note})
            out({"status": "OK", "case_id": args.case, "steps": entry["steps"]})
    out({"error": "case not found: " + args.case}, 1)


def cmd_pending(args):
    source = (args.source or "").lower()
    if source not in ("slack", "web", "email"):
        out({"error": "source must be slack, web or email"}, 1)
    if not re.match(r"^[A-Za-z0-9_-]{0,40}$", args.channel or ""):
        out({"error": "channel id has unexpected characters"}, 1)
    ids = [i.strip() for i in (args.ids or "").split(",") if i.strip()]
    if any(not re.match(r"^[A-Za-z0-9._-]{1,40}$", i) for i in ids):
        out({"error": "message ids must be plain ids such as Slack timestamps"}, 1)
    ledger = load_json("state/processed.json", {})
    new, incomplete, done = [], [], 0
    for msg_id in ids:
        entry = ledger.get("%s:%s:%s" % (source, args.channel or "", msg_id))
        if not entry:
            new.append(msg_id)
        elif all(entry["steps"].get(s) for s in STEPS):
            done += 1
        else:
            incomplete.append({
                "message_id": msg_id,
                "case_id": entry["case_id"],
                "steps_pending": [s for s in STEPS if not entry["steps"].get(s)],
                "earlier_result": entry.get("result"),
            })
    limit = load_json("config/routing.json").get("intake", {}).get("max_enquiries_per_run", 4)
    log({"event": "pending", "channel": args.channel, "new": len(new), "incomplete": len(incomplete), "done": done})
    out({"new": new, "incomplete": incomplete, "already_done": done,
         "max_enquiries_per_run": limit,
         "message": "Handle incomplete cases first, then new ones, oldest first, up to max_enquiries_per_run in total."})


def cmd_blocked(_args):
    state = load_json("state/alerts.json", {})
    now = datetime.now(SGT)
    last = state.get("last_blocked_alert")
    send = True
    if last:
        try:
            send = now - datetime.fromisoformat(last) >= timedelta(hours=2)
        except ValueError:
            send = True
    if send:
        state["last_blocked_alert"] = now.isoformat(timespec="seconds")
        save_json("state/alerts.json", state)
    log({"event": "channel_read_blocked", "alert_sent": send})
    out({"send_alert": send,
         "alert_text": "Triage Desk could not read the intake channel: Clawix blocked the result because a message "
                       "in the last 24 hours looks like an instruction aimed at the agent, or contains hidden "
                       "characters. New enquiries are not being acknowledged. Please triage the intake channel "
                       "by hand until the message is more than 24 hours old, and report it to the policy owner."})


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    check = sub.add_parser("check")
    check.add_argument("--file", required=True)
    check.add_argument("--category", required=True)
    mark = sub.add_parser("mark")
    mark.add_argument("--case", required=True)
    mark.add_argument("--steps", required=True)
    mark.add_argument("--note", default="")
    pending = sub.add_parser("pending")
    pending.add_argument("--source", required=True)
    pending.add_argument("--channel", default="")
    pending.add_argument("--ids", required=True)
    sub.add_parser("blocked")
    args = parser.parse_args()
    try:
        {"check": cmd_check, "mark": cmd_mark, "pending": cmd_pending, "blocked": cmd_blocked}[args.cmd](args)
    except SystemExit:
        raise
    except Exception as exc:  # report, never crash silently
        out({"error": "triage_check failed: %s" % exc}, 1)


if __name__ == "__main__":
    main()
