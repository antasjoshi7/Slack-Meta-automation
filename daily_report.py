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
import re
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
TOP_MIN_SPEND = 300    # a creative needs this much spend (₹, all campaigns) to be ranked
TOP_N = 3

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


def pull_lr_creatives(start, end):
    """Per ad over a date range, from Linkrunner (source of truth for Bid Pass). Its creative id is the Meta ad id."""
    params = {"from": start.isoformat(), "to": end.isoformat(), "limit": 100,
              "sort_field": "spend", "sort_order": "descending", "events": LR_BID_PASS_EVENT}
    data = http_json(LR_API + "?" + urllib.parse.urlencode(params),
                     {"linkrunner-key": os.environ["LINKRUNNER_API_KEY"]})["data"]
    out = {}
    for c in data["campaigns"]:
        if not c.get("meta_campaign_id"):
            continue
        for s in c.get("adSets") or []:
            for a in s.get("adCreatives") or []:
                out[str(a["id"])] = {
                    "name": a.get("name", ""), "thumb": a.get("thumbnail_url"),
                    "campaign_id": str(c["meta_campaign_id"]),
                    "spend": num(a.get("spend")), "installs": num(a.get("installs")),
                    "bid_pass": num((a.get("custom_events") or {}).get(LR_BID_PASS_EVENT, {}).get("count")),
                }
    return out


def pull_meta_ads(day):
    """Per ad for one day, from Meta: attention metrics (hook, hold, link CTR, frequency)."""
    act = os.environ["META_AD_ACCOUNT_ID"]
    rows = meta_get(f"{act}/insights", level="ad", limit=500,
                    time_range=json.dumps({"since": day.isoformat(), "until": day.isoformat()}),
                    fields="ad_id,ad_name,spend,impressions,reach,inline_link_clicks,actions,video_thruplay_watched_actions")
    out = {}
    for r in rows if isinstance(rows, list) else []:
        acts = {a["action_type"]: num(a["value"]) for a in r.get("actions", []) or []}
        thru = sum(num(a["value"]) for a in r.get("video_thruplay_watched_actions", []) or [])
        imp, v3 = num(r.get("impressions")), acts.get("video_view", 0.0)
        out[r["ad_id"]] = {"name": r.get("ad_name", ""), "imp": imp, "v3": v3, "thru": thru,
                           "link": num(r.get("inline_link_clicks")), "reach": num(r.get("reach"))}
    return out


def pull_new_ads(since_dt, until_dt):
    """Ads created since a moment, with Meta spend since launch."""
    act = os.environ["META_AD_ACCOUNT_ID"]
    ads = meta_get(f"{act}/ads", fields="id,name,created_time,campaign_id", limit=200,
                   filtering=json.dumps([{"field": "created_time", "operator": "GREATER_THAN",
                                          "value": int(since_dt.timestamp())}]))
    return [{"id": a["id"], "name": a["name"], "campaign_id": a.get("campaign_id"),
             "created": datetime.fromisoformat(a["created_time"].replace("+0000", "+00:00")).astimezone(IST)}
            for a in ads if isinstance(ads, list)
            if datetime.fromisoformat(a["created_time"].replace("+0000", "+00:00")) < until_dt]


def ad_spend(ad_ids, start, end):
    act = os.environ["META_AD_ACCOUNT_ID"]
    if not ad_ids:
        return {}
    rows = meta_get(f"{act}/insights", level="ad", limit=500, fields="ad_id,spend",
                    time_range=json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
                    filtering=json.dumps([{"field": "ad.id", "operator": "IN", "value": list(ad_ids)}]))
    return {r["ad_id"]: num(r["spend"]) for r in rows if isinstance(rows, list)}


def creative_titles(ad_ids):
    """Video file name per ad (same as the file name in Drive), via the ad account's video library."""
    act = os.environ["META_AD_ACCOUNT_ID"]
    try:
        lib = {v["id"]: v.get("title", "") for v in meta_get(f"{act}/advideos", fields="id,title", limit=500)}
    except RuntimeError:
        return {}
    titles = {}
    for ad_id in ad_ids:
        try:
            ad = meta_get(ad_id, fields="creative{object_story_spec{video_data{video_id}}}")
            vid = ad["creative"]["object_story_spec"]["video_data"]["video_id"]
        except (RuntimeError, KeyError, TypeError):
            continue
        name = (lib.get(vid) or "").rsplit(".", 1)[0].strip()
        # file names like "01" or "48b3efe4…" say nothing; keep the ad name for those
        if name and not re.fullmatch(r"[\d\s_()-]+|[0-9a-fA-F]{16,}", name):
            titles[ad_id] = name
    return titles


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


def platform(name):
    n = name.lower().replace("-", "").replace("_", "")
    return "iOS" if ("ios" in n or "webtoapp" in n) else "Android"


DROP_WORDS = {"campaign", "appdownload", "bidpass", "bidpasspurchase", "android", "ios", "webtoapp", "android-bidpass"}


def short_name(name):
    """12thOct_Naman_Campaign_Android_AppDownload_BidPass -> 12thOct Naman"""
    parts = [p for p in re.split(r"[_\s]+", name) if p]
    keep = [p for p in parts if p.lower() not in DROP_WORDS and not re.fullmatch(r"\d{2}-\d{2}-\d{4}", p)]
    out = " ".join(keep).replace("CreativeTestCampaign", "CreativeTest")
    return out or name


GENERIC_TAIL = {"ad", "ads", "adset", "final", "copy", "new", "video", "static"}


def ad_label(name):
    """The descriptive part of an ad name: …_LAL_Whynotformals -> Whynotformals, …_Open_Education_Ad -> Education"""
    for marker in ("_LAL_", "_Open_"):
        if marker in name:
            name = name.split(marker)[-1]
    parts = [p for p in re.split(r"[_\s]+", name) if p]
    while len(parts) > 1 and (parts[-1].lower() in GENERIC_TAIL or parts[-1].isdigit()):
        parts.pop()
    return parts[-1] if parts else name


def colour(c, good):
    """▲4% with a green/red dot for good/bad moves; plain for neutral metrics or tiny moves."""
    if c is None:
        return ""
    if good is None or abs(c) < 0.02:
        return pct(c)
    return ("🟢" if (c > 0) == good else "🔴") + pct(c)


def flag(c, good):
    if c is None or good is None or abs(c) < FLAG_THRESHOLD:
        return ""
    return " 🟢" if (c > 0) == good else " 🔴"


def build_message(day, meta, lr, campaigns, budgets, changes,
                  creatives=None, ad_stats=None, titles=None, new_ads=None, new_spend=None, new_lr=None,
                  new_titles=None):
    d = day.isoformat()
    avg_days = [(day - timedelta(days=i)).isoformat() for i in range(1, AVG_DAYS + 1)]
    prev = (day - timedelta(days=1)).isoformat()
    meta_ids = {cid for (cid, dd), m in meta.items() if m["spend"] > 0}
    now, avg = derived(total(lr, d, meta_ids)), avg_of(lr, avg_days, meta_ids)
    m_now = derived(total(meta, d, meta_ids))
    nice_day = day.strftime("%a %-d %b")
    titles = titles or {}

    def vs(key, good):
        return colour(change(now[key], avg[key]), good)

    summary = (
        f"*{count(now['bid_pass'])} Bid Pass at {inr(now['cost_per_bid_pass'])} each*"
        f"  ·  {vs('bid_pass', True)} purchases, {vs('cost_per_bid_pass', False)} cost vs 7-day avg\n"
        f"{inr(now['spend'])} spend {vs('spend', None)}  ·  {count(now['installs'])} installs {vs('installs', True)}"
        f"  ·  {inr(now['cpm'])} CPM {vs('cpm', False)}\n"
        f"_Meta's own count: {count(m_now['bid_pass'])} Bid Pass at {inr(m_now['cost_per_bid_pass'])}_"
    )
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"Ads Pulse · {nice_day}"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": summary}},
    ]

    # campaigns
    lines = []
    for cid in sorted(meta_ids, key=lambda c: -meta.get((c, d), blank())["spend"]):
        mm, ll = meta.get((cid, d), blank()), lr.get((cid, d), blank())
        if mm["spend"] <= 0:
            continue
        name = campaigns[cid]["name"]
        kind, b = budgets.get(cid, (None, None))
        spent = f"{inr(mm['spend'])} of {inr(b)} ({mm['spend'] / b * 100:.0f}%)" if kind in ("daily", "adsets") and b \
            else inr(mm["spend"])
        cpbp = f" at {inr(ll['spend'] / ll['bid_pass'])}" if ll["bid_pass"] else ""
        lines.append(f"{platform(name)} · *{short_name(name)}*  —  {spent}  ·  {count(ll['bid_pass'])} Bid Pass{cpbp}"
                     f"  _(Meta {count(mm['bid_pass'])})_")
    if lines:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*Campaigns*\n" + "\n".join(lines)}})

    # best creatives: one row per video, summed across campaigns, ranked by cost per Bid Pass
    if creatives:
        groups = {}
        for ad_id, a in creatives.items():
            if a["spend"] <= 0:
                continue
            g = groups.setdefault(titles.get(ad_id) or a["name"], {"spend": 0.0, "bid_pass": 0.0, "camps": set(), "ads": [],
                                                                  "imp": 0.0, "v3": 0.0, "thru": 0.0, "link": 0.0, "reach": 0.0,
                                                                  "thumb": None, "thumb_spend": -1.0})
            if a.get("thumb") and a["spend"] > g["thumb_spend"]:
                g["thumb"], g["thumb_spend"] = a["thumb"], a["spend"]
            g["spend"] += a["spend"]
            g["bid_pass"] += a["bid_pass"]
            g["camps"].add(a["campaign_id"])
            g["ads"].append((a["spend"], a["name"]))
            for k in ("imp", "v3", "thru", "link", "reach"):
                g[k] += (ad_stats or {}).get(ad_id, {}).get(k, 0.0)
        top = sorted(((t, g) for t, g in groups.items() if g["spend"] >= TOP_MIN_SPEND and g["bid_pass"] > 0),
                     key=lambda tg: (-tg[1]["bid_pass"] / tg[1]["spend"], -tg[1]["bid_pass"]))[:TOP_N]
        rows = []
        for i, (title, g) in enumerate(top, 1):
            ads = [n for _, n in sorted(g["ads"], reverse=True)]
            label = ad_label(ads[0])
            name = label if title == ads[0] else title
            extra = [label] if label.lower() not in title.lower().replace(" ", "") and title != ads[0] else []
            if len(g["camps"]) > 1:
                extra.append(f"{len(g['camps'])} campaigns")
            attn = []
            if g["imp"] and g["v3"]:
                attn.append(f"hook {g['v3'] / g['imp'] * 100:.0f}%")
            if g["v3"]:
                attn.append(f"hold {g['thru'] / g['v3'] * 100:.0f}%")
            if g["imp"]:
                attn.append(f"CTR {g['link'] / g['imp'] * 100:.1f}%")
            if g["reach"]:
                attn.append(f"freq {g['imp'] / g['reach']:.1f}")
            sec = {"type": "section", "text": {"type": "mrkdwn", "text":
                f"{i}. *{name}*" + (f" ({', '.join(extra)})" if extra else "")
                + f"\n{inr(g['spend'] / g['bid_pass'])} each · {count(g['bid_pass'])} Bid Pass · {inr(g['spend'])} spent"
                + (f"\n_{' · '.join(attn)}_" if attn else "")}}
            if g["thumb"]:
                sec["accessory"] = {"type": "image", "image_url": g["thumb"], "alt_text": name[:100]}
            rows.append(sec)
        if rows:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text":
                f"*Best creatives*  _lowest cost per Bid Pass, {inr(TOP_MIN_SPEND)}+ spend_"}})
            blocks.extend(rows)

    # new ads, last 3 days
    if new_ads is not None:
        if new_ads:
            rows = []
            for a in sorted(new_ads, key=lambda a: a["created"]):
                sp = (new_spend or {}).get(a["id"], 0.0)
                bp = (new_lr or {}).get(a["id"], {}).get("bid_pass", 0.0)
                res = f"{inr(sp)} spent" + (f" · {count(bp)} Bid Pass" if bp else "") if sp else "no spend yet"
                video = (new_titles or {}).get(a["id"])
                rows.append(f"{a['created'].strftime('%-d %b')} · *{ad_label(a['name'])}*"
                            + (f" ({video})" if video else "")
                            + f"  _{short_name(campaigns.get(a['campaign_id'], {}).get('name', ''))}_  —  {res}")
            text = "*Launched in the last 3 days*\n" + "\n".join(rows)
        else:
            text = "*Launched in the last 3 days*\nNo new ads."
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": text}})

    # changes: budget moves line by line; pauses/restarts grouped; launches are covered above
    budget_rows, paused, resumed = [], [], []
    for c in changes or []:
        if "budget" in c["label"].lower():
            budget_rows.append(f"{c['when'].strftime('%-d %b %H:%M')} · {short_name(c['object'])} · {c['detail']}")
        elif "status" in c["label"].lower() and c["who"] != "Meta" and " → " in c["detail"]:
            old, new = (x.strip().lower() for x in c["detail"].split(" → ", 1))
            if old in STATUS_WORDS and new in STATUS_WORDS:
                (paused if new in ("paused", "inactive") else resumed).append(ad_label(c["object"]))
    rows = budget_rows[:]
    if paused:
        rows.append("Paused: " + ", ".join(dict.fromkeys(paused)))
    if resumed:
        rows.append("Turned on: " + ", ".join(dict.fromkeys(resumed)))
    if rows:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*Budget & status changes*\n" + "\n".join(rows)}})
    changes = rows

    l_prev, m_prev = total(lr, prev, meta_ids), total(meta, prev, meta_ids)
    foot = [] if changes else ["No budget or ad changes"]
    foot.append(f"{(day - timedelta(days=1)).strftime('%-d %b')} updated: {count(l_prev['bid_pass'])} Bid Pass"
                f" (Meta {count(m_prev['bid_pass'])})")
    foot.append("Linkrunner is the source of truth")
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": "  ·  ".join(foot)}]})
    fallback = (f"Ads Pulse {nice_day}: {count(now['bid_pass'])} Bid Pass at {inr(now['cost_per_bid_pass'])}, "
                f"{inr(now['spend'])} spend")
    return {"text": fallback, "blocks": blocks}


def post_to_slack(payload):
    def send(p):
        try:
            return http_json(os.environ["SLACK_WEBHOOK_URL"], {"Content-Type": "application/json"}, json.dumps(p).encode())
        except RuntimeError as e:
            return str(e)
    res = send(payload)
    if res != "ok":
        # Thumbnails come from Meta's CDN; if Slack can't fetch one, resend without images.
        for b in payload["blocks"]:
            b.pop("accessory", None)
        res = send(payload)
    if res != "ok":
        raise RuntimeError(f"Slack said: {res}")


def as_text(payload):
    out = []
    for b in payload["blocks"]:
        if b["type"] == "header":
            out.append("# " + b["text"]["text"])
        elif b["type"] == "section":
            if "text" in b:
                out.append(b["text"]["text"] + ("   [thumbnail]" if "accessory" in b else ""))
            if "fields" in b:
                out.append("\n".join("  | " + f["text"].replace("\n", "  ") for f in b["fields"]))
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

    creatives, ad_stats, titles = {}, {}, {}
    new_ads, new_spend, new_lr, new_titles = None, {}, {}, {}
    try:
        time.sleep(61)  # Linkrunner allows one request per minute
        creatives = pull_lr_creatives(day, day)
        ad_stats = pull_meta_ads(day)
        titles = creative_titles([k for k, a in creatives.items() if a["spend"] > 0])
    except Exception as e:  # creatives are a bonus; never block the main report
        print(f"Creative section skipped: {e}", file=sys.stderr)
    try:
        first = day - timedelta(days=2)
        new_ads = pull_new_ads(datetime(first.year, first.month, first.day, tzinfo=IST),
                               min(now, datetime(day.year, day.month, day.day, tzinfo=IST) + timedelta(days=2)))
        if new_ads:
            new_titles = creative_titles([a["id"] for a in new_ads])
            new_spend = ad_spend([a["id"] for a in new_ads], first, day)
            if any(new_spend.values()):
                time.sleep(61)
                new_lr = pull_lr_creatives(first, day)
    except Exception as e:
        print(f"New-ads section skipped: {e}", file=sys.stderr)

    payload = build_message(day, meta, lr, campaigns, budgets, changes, creatives, ad_stats, titles,
                            new_ads, new_spend, new_lr, new_titles)
    if args.dry_run:
        print(as_text(payload))
    else:
        post_to_slack(payload)
        print("Posted to Slack.")


if __name__ == "__main__":
    main()
