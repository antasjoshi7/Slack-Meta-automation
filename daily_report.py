#!/usr/bin/env python3
"""Daily Ads Pulse: yesterday's Meta Ads numbers, as Meta and Linkrunner each
report them, posted to Slack.

Usage:
    python3 daily_report.py               # report for yesterday (IST), post to Slack
    python3 daily_report.py --dry-run     # print the message instead of posting
    python3 daily_report.py --date 2026-11-29 --dry-run

Reads keys from environment variables, or from a `.env` file next to this script.
Standard library only, so it runs anywhere with Python 3.9+.
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
META_API = "https://graph.facebook.com/v27.0"
LR_API = "https://api.linkrunner.io/api/v1/reporting/campaigns"
LR_BID_PASS_EVENT = "bidding_pass_purchase_succeeded"
META_BID_PASS_SUFFIX = "Bid_Pass_Purchased"  # app_custom_event.… (Android) and offsite_conversion.fb_pixel_custom.… (iOS web-to-app)
AVG_DAYS = 7
FLAG_THRESHOLD = 0.20  # flag a metric when it moves more than 20% vs its 7-day average

# Meta activity-log events worth showing. Delivery/review issues are left out on purpose.
CHANGE_EVENTS = {
    "update_campaign_budget": "Campaign budget",
    "update_ad_set_budget": "Ad set budget",
    "create_campaign_group": "Campaign created",
    "create_campaign": "Campaign created",
    "create_ad_set": "Ad set created",
    "create_ad": "Ad created",
    "update_campaign_run_status": "Campaign status",
    "update_ad_set_run_status": "Ad set status",
    "update_ad_run_status": "Ad status",
}
STATUS_WORDS = {"active", "paused", "inactive", "deleted", "archived"}


# ---------------------------------------------------------------- config / http

def load_env():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(path):
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    # accept the original key name too
    if not os.environ.get("META_ACCESS_TOKEN") and os.environ.get("meta_app_user_token"):
        os.environ["META_ACCESS_TOKEN"] = os.environ["meta_app_user_token"]
    missing = [k for k in ("META_ACCESS_TOKEN", "META_AD_ACCOUNT_ID", "LINKRUNNER_API_KEY", "SLACK_WEBHOOK_URL")
               if not os.environ.get(k)]
    if missing:
        sys.exit("Missing keys: " + ", ".join(missing))


def http_json(url, headers=None, data=None, retries=1):
    req = urllib.request.Request(url, headers=headers or {}, data=data)
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            body = r.read()
            return json.loads(body) if body.strip().startswith((b"{", b"[")) else body.decode()
    except urllib.error.HTTPError as e:
        if e.code == 429 and retries > 0:
            time.sleep(int(e.headers.get("Retry-After", "61")) + 1)
            return http_json(url, headers, data, retries - 1)
        detail = e.read().decode(errors="replace")[:400]
        raise RuntimeError(f"HTTP {e.code} from {url.split('?')[0]}: {detail}")


def meta_get(path, **params):
    headers = {"Authorization": "Bearer " + os.environ["META_ACCESS_TOKEN"]}
    url = f"{META_API}/{path}?" + urllib.parse.urlencode(params)
    rows = []
    while url:
        page = http_json(url, headers)
        if "data" not in page:
            return page
        rows.extend(page["data"])
        url = page.get("paging", {}).get("next")
    return rows


def num(v):
    """Linkrunner returns numbers as formatted strings like '2,368.52' or '-'."""
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    s = "".join(ch for ch in str(v) if ch.isdigit() or ch in ".-")
    try:
        return float(s) if s not in ("", "-", ".") else 0.0
    except ValueError:
        return 0.0


# ---------------------------------------------------------------- data pulls

def blank():
    return {"spend": 0.0, "impressions": 0.0, "installs": 0.0, "bid_pass": 0.0}


def pull_meta(start, end):
    """Per campaign per day, from Meta Ads Insights."""
    act = os.environ["META_AD_ACCOUNT_ID"]
    rows = meta_get(
        f"{act}/insights", level="campaign", time_increment=1,
        time_range=json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
        fields="campaign_id,campaign_name,objective,spend,impressions,actions,conversions", limit=500,
    )
    if isinstance(rows, dict):
        raise RuntimeError(f"Meta insights error: {rows}")
    out = {}  # (campaign_id, date) -> metrics
    campaigns = {}
    for r in rows:
        acts = {a["action_type"]: num(a["value"]) for a in r.get("actions", [])}
        convs = r.get("conversions", []) or []
        m = blank()
        m["spend"] = num(r.get("spend"))
        m["impressions"] = num(r.get("impressions"))
        m["installs"] = acts.get("mobile_app_install", 0.0)
        m["bid_pass"] = sum(num(c["value"]) for c in convs if c["action_type"].endswith(META_BID_PASS_SUFFIX))
        out[(r["campaign_id"], r["date_start"])] = m
        campaigns[r["campaign_id"]] = {"name": r["campaign_name"], "objective": r.get("objective", "")}
    return out, campaigns


def pull_linkrunner(start, end):
    """Per Meta campaign per day, from the Linkrunner Reporting API (one request)."""
    params = {
        "from": start.isoformat(), "to": end.isoformat(), "granularity": "day",
        "limit": 100, "sort_field": "spend", "sort_order": "descending",
        "events": LR_BID_PASS_EVENT,
    }
    data = http_json(LR_API + "?" + urllib.parse.urlencode(params),
                     {"linkrunner-key": os.environ["LINKRUNNER_API_KEY"]})["data"]
    out = {}
    for c in data["campaigns"]:
        mid = c.get("meta_campaign_id")
        if not mid:
            continue
        for d in c.get("daily", []):
            m = blank()
            m["spend"] = num(d.get("spend"))
            m["impressions"] = num(d.get("impressions"))
            m["installs"] = num(d.get("installs"))
            m["bid_pass"] = num((d.get("custom_events") or {}).get(LR_BID_PASS_EVENT, {}).get("count"))
            out[(str(mid), d["date"])] = m
    return out


def pull_budgets(campaign_ids):
    """Daily budget per campaign: the campaign's own budget, or the sum of its active ad sets' budgets."""
    act = os.environ["META_AD_ACCOUNT_ID"]
    camps = meta_get(f"{act}/campaigns", fields="id,daily_budget,lifetime_budget,effective_status", limit=200,
                     filtering=json.dumps([{"field": "id", "operator": "IN", "value": list(campaign_ids)}]))
    adsets = meta_get(f"{act}/adsets", fields="campaign_id,daily_budget,lifetime_budget,effective_status", limit=500,
                      filtering=json.dumps([{"field": "campaign.id", "operator": "IN", "value": list(campaign_ids)},
                                            {"field": "effective_status", "operator": "IN", "value": ["ACTIVE"]}]))
    budgets = {}
    for c in camps if isinstance(camps, list) else []:
        if c.get("daily_budget"):
            budgets[c["id"]] = ("daily", num(c["daily_budget"]) / 100)
        elif c.get("lifetime_budget"):
            budgets[c["id"]] = ("lifetime", num(c["lifetime_budget"]) / 100)
    for a in adsets if isinstance(adsets, list) else []:
        cid = a["campaign_id"]
        if cid in budgets and budgets[cid][0] != "adsets":
            continue
        if a.get("daily_budget"):
            prev = budgets.get(cid, ("adsets", 0.0))[1]
            budgets[cid] = ("adsets", prev + num(a["daily_budget"]) / 100)
    return budgets


def pull_changes(since_dt, until_dt):
    act = os.environ["META_AD_ACCOUNT_ID"]
    rows = meta_get(f"{act}/activities", limit=200,
                    fields="event_time,event_type,object_name,object_type,extra_data,actor_name",
                    since=int(since_dt.timestamp()), until=int(until_dt.timestamp()))
    changes = []
    for r in rows if isinstance(rows, list) else []:
        label = CHANGE_EVENTS.get(r.get("event_type"))
        if not label:
            continue
        try:
            extra = json.loads(r.get("extra_data") or "{}")
        except ValueError:
            extra = {}
        old, new = extra.get("old_value"), extra.get("new_value")
        if isinstance(old, dict):
            old = old.get("old_value", old.get("value"))
        if isinstance(new, dict):
            new = new.get("new_value", new.get("value"))
        if "status" in label and str(new).lower() not in STATUS_WORDS:
            continue  # skip delivery / review states such as "Update required"
        detail = ""
        if "budget" in label and old is not None and new is not None:
            detail = f"{inr(num(old) / 100)} → {inr(num(new) / 100)}"
        elif "status" in label and new is not None:
            detail = f"{old} → {new}" if old else str(new)
        when = datetime.fromisoformat(r["event_time"].replace("+0000", "+00:00")).astimezone(IST)
        changes.append({"when": when, "label": label, "object": r.get("object_name", ""),
                        "detail": detail, "who": r.get("actor_name", "")})
    changes.sort(key=lambda c: c["when"])
    return changes


# ---------------------------------------------------------------- maths

def total(rows, day, ids=None):
    t = blank()
    for (cid, d), m in rows.items():
        if d == day and (ids is None or cid in ids):
            for k in t:
                t[k] += m[k]
    return t


def derived(t):
    t = dict(t)
    t["cpm"] = t["spend"] / t["impressions"] * 1000 if t["impressions"] else None
    t["cost_per_bid_pass"] = t["spend"] / t["bid_pass"] if t["bid_pass"] else None
    return t


def avg_of(rows, days, ids=None):
    s = blank()
    for d in days:
        t = total(rows, d, ids)
        for k in s:
            s[k] += t[k]
    return derived({k: v / len(days) for k, v in s.items()})


def change(now, base):
    if now is None or not base:
        return None
    return (now - base) / base


# ---------------------------------------------------------------- formatting

def group_in(n):
    """Indian digit grouping: 12,34,567."""
    s = str(int(round(n)))
    neg = s.startswith("-")
    s = s.lstrip("-")
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts + [tail])
    return ("-" if neg else "") + s


def inr(v):
    return "–" if v is None else "₹" + group_in(v)


def count(v):
    return "–" if v is None else group_in(v)


def pct(c):
    if c is None:
        return ""
    arrow = "▲" if c > 0.005 else ("▼" if c < -0.005 else "·")
    return f"{arrow}{abs(c) * 100:.0f}%"


METRICS = [
    # key, label, formatter, higher_is_good
    ("spend", "Spend", inr, None),
    ("impressions", "Impressions", count, None),
    ("cpm", "CPM", inr, False),
    ("installs", "New app downloads", count, True),
    ("bid_pass", "Bid Pass purchases", count, True),
    ("cost_per_bid_pass", "Cost per Bid Pass", inr, False),
]


def build_message(day, meta, lr, campaigns, budgets, changes):
    d = day.isoformat()
    avg_days = [(day - timedelta(days=i)).isoformat() for i in range(1, AVG_DAYS + 1)]
    prev = (day - timedelta(days=1)).isoformat()
    meta_ids = {cid for (cid, dd), m in meta.items() if m["spend"] > 0}
    app_ids = {cid for cid in meta_ids if "APP" in campaigns[cid]["objective"].upper()}

    m_now, l_now = derived(total(meta, d, meta_ids)), derived(total(lr, d, meta_ids))
    m_avg, l_avg = avg_of(meta, avg_days, meta_ids), avg_of(lr, avg_days, meta_ids)
    # Meta can only see installs for app campaigns (Android); web-to-app installs come from Linkrunner.
    lines = [f"{'Metric':<20}{'Meta':>10}{'':>6}  {'Linkrunner':>10}{'':>6}"]
    flags = []
    for key, label, fmt, good in METRICS:
        mv, lv = m_now[key], l_now[key]
        mc, lc = change(mv, m_avg[key]), change(lv, l_avg[key])
        star = "*" if key == "installs" else " "
        lines.append(f"{label:<20}{fmt(mv) + star:>10}{pct(mc):>6}  {fmt(lv):>10}{pct(lc):>6}")
        for src, c in (("Meta", mc), ("Linkrunner", lc)):
            if c is not None and abs(c) >= FLAG_THRESHOLD and good is not None:
                bad = (c < 0) == good
                flags.append(f"{'🔴' if bad else '🟢'} *{label}* ({src}) {pct(c)} vs 7-day avg")
    table = "\n".join(lines)

    gaps = []
    for key, label in (("bid_pass", "Bid Pass purchases"), ("installs", "App downloads (Android)")):
        ids = meta_ids if key == "bid_pass" else app_ids
        mv, lv = total(meta, d, ids)[key], total(lr, d, ids)[key]
        if lv:
            gaps.append(f"{label}: Meta {count(mv)} vs Linkrunner {count(lv)} ({(mv - lv) / lv * 100:+.0f}%)")

    # per campaign
    camp_lines = []
    for cid in sorted(meta_ids, key=lambda c: -meta.get((c, d), blank())["spend"]):
        mm, ll = meta.get((cid, d), blank()), lr.get((cid, d), blank())
        if mm["spend"] <= 0:
            continue
        kind, b = budgets.get(cid, (None, None))
        if kind in ("daily", "adsets") and b:
            budget_txt = f"{inr(b)}/day{' (ad sets)' if kind == 'adsets' else ''} · paced {mm['spend'] / b * 100:.0f}%"
        elif kind == "lifetime":
            budget_txt = f"{inr(b)} lifetime"
        else:
            budget_txt = "budget –"
        cpbp_m = inr(mm["spend"] / mm["bid_pass"]) if mm["bid_pass"] else "–"
        cpbp_l = inr(ll["spend"] / ll["bid_pass"]) if ll["bid_pass"] else "–"
        camp_lines.append(
            f"*{campaigns[cid]['name']}*\n"
            f"Spend {inr(mm['spend'])} · {budget_txt}\n"
            f"Bid Pass: Meta {count(mm['bid_pass'])} ({cpbp_m} each) · Linkrunner {count(ll['bid_pass'])} ({cpbp_l} each)"
        )

    change_lines = []
    for c in changes:
        bits = [c["when"].strftime("%d %b %H:%M"), c["label"], c["object"]]
        if c["detail"]:
            bits.append(c["detail"])
        if c["who"]:
            bits.append(f"by {c['who']}")
        change_lines.append("• " + " · ".join(bits))

    m_prev, l_prev = total(meta, prev, meta_ids), total(lr, prev, meta_ids)
    nice_day = day.strftime("%a %-d %b")
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"Daily Ads Pulse · {nice_day}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text":
            f"Meta Ads account, all campaigns with spend · IST day · arrows compare with the {AVG_DAYS}-day average"}]},
        {"type": "section", "text": {"type": "mrkdwn", "text": "```\n" + table + "\n```"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text":
            "*Meta counts app downloads for Android app campaigns only. iOS web-to-app installs are tracked by Linkrunner."}]},
    ]
    if flags:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*Moved more than 20%*\n" + "\n".join(flags)}})
    if gaps:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*Meta vs Linkrunner*\n" + "\n".join(gaps)}})
    blocks.append({"type": "divider"})
    if camp_lines:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*Campaigns*\n\n" + "\n\n".join(camp_lines)}})
    blocks.append({"type": "section", "text": {"type": "mrkdwn", "text":
        f"*Budget & ad changes since {day.strftime('%-d %b')}, 00:00*\n"
        + ("\n".join(change_lines) if change_lines else "No budget or ad changes.")}})
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text":
        f"{(day - timedelta(days=1)).strftime('%-d %b')}, updated: Bid Pass Meta {count(m_prev['bid_pass'])} · "
        f"Linkrunner {count(l_prev['bid_pass'])}. Meta keeps adding late conversions for up to 7 days."}]})
    fallback = f"Daily Ads Pulse {nice_day}: spend {inr(m_now['spend'])}, Bid Pass Meta {count(m_now['bid_pass'])} / Linkrunner {count(l_now['bid_pass'])}"
    return {"text": fallback, "blocks": blocks}


def post_to_slack(payload):
    res = http_json(os.environ["SLACK_WEBHOOK_URL"], {"Content-Type": "application/json"},
                    json.dumps(payload).encode())
    if res != "ok":
        raise RuntimeError(f"Slack said: {res}")


def as_text(payload):
    out = []
    for b in payload["blocks"]:
        if b["type"] == "header":
            out.append("# " + b["text"]["text"])
        elif b["type"] == "section":
            out.append(b["text"]["text"])
        elif b["type"] == "context":
            out.append("  " + " ".join(e["text"] for e in b["elements"]))
        elif b["type"] == "divider":
            out.append("-" * 60)
    return "\n\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="report day, YYYY-MM-DD (default: yesterday in IST)")
    ap.add_argument("--dry-run", action="store_true", help="print instead of posting to Slack")
    args = ap.parse_args()
    load_env()

    now = datetime.now(IST)
    day = date.fromisoformat(args.date) if args.date else (now - timedelta(days=1)).date()
    start = day - timedelta(days=AVG_DAYS)

    meta, campaigns = pull_meta(start, day)
    lr = pull_linkrunner(start, day)
    spent_ids = {cid for (cid, d), m in meta.items() if d == day.isoformat() and m["spend"] > 0}
    budgets = pull_budgets(spent_ids) if spent_ids else {}
    since = datetime(day.year, day.month, day.day, tzinfo=IST)
    changes = pull_changes(since, min(now, since + timedelta(days=2)))

    payload = build_message(day, meta, lr, campaigns, budgets, changes)
    if args.dry_run:
        print(as_text(payload))
    else:
        post_to_slack(payload)
        print("Posted to Slack.")


if __name__ == "__main__":
    main()
