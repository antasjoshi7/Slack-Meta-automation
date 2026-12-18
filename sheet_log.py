#!/usr/bin/env python3
"""Growth Log: writes daily Meta + Linkrunner numbers to a Google Sheet, so any
Claude chat with Google Drive connected can answer "what moved this week?".

Tabs (each row is updated in place when it is written again, so re-running a day is safe):
    Daily      one row per day: spend, installs, Bid Pass, CAC (Linkrunner is the source of truth)
    Campaigns  one row per campaign per day
    Creatives  one row per ad per day, with video name and attention metrics
    Launches   one row per ad created since logging began: when it launched, when it first got spend
    Changes    budget moves and manual pauses / turn-ons from Meta's activity log
    Read me    what each column means

Usage:
    python3 sheet_log.py                                  # log yesterday and refresh the day before
    python3 sheet_log.py --from 2026-11-29 --to 2026-12-03  # backfill a range
    python3 sheet_log.py --preview                        # print rows instead of sending

Needs SHEET_WEBHOOK_URL (the Google Apps Script web app URL) plus the report's own keys.
"""

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

import daily_report as r

LOG_START = date(2026, 11, 29)  # first day the Slack report covered; launches are tracked from here
REFRESH_DAYS = 2                # Linkrunner keeps attributing late installs, so rewrite recent days


def days_between(a, b):
    return [a + timedelta(days=i) for i in range((b - a).days + 1)]


def ratio(a, b, digits=2):
    return round(a / b, digits) if b else ""


def pull_meta_ad_days(start, end):
    """Per ad per day from Meta: spend, delivery and attention metrics."""
    act = os.environ["META_AD_ACCOUNT_ID"]
    rows = r.meta_get(f"{act}/insights", level="ad", time_increment=1, limit=500,
                      time_range=json.dumps({"since": start.isoformat(), "until": end.isoformat()}),
                      fields="ad_id,ad_name,campaign_id,campaign_name,spend,impressions,reach,"
                             "inline_link_clicks,actions,conversions,video_thruplay_watched_actions")
    if isinstance(rows, dict):
        raise RuntimeError(f"Meta insights error: {rows}")
    out = {}
    for x in rows:
        acts = {a["action_type"]: r.num(a["value"]) for a in x.get("actions", []) or []}
        convs = x.get("conversions", []) or []
        out[(x["ad_id"], x["date_start"])] = {
            "name": x.get("ad_name", ""), "campaign_id": x.get("campaign_id", ""),
            "campaign": x.get("campaign_name", ""),
            "spend": r.num(x.get("spend")), "imp": r.num(x.get("impressions")), "reach": r.num(x.get("reach")),
            "link": r.num(x.get("inline_link_clicks")), "v3": acts.get("video_view", 0.0),
            "thru": sum(r.num(a["value"]) for a in x.get("video_thruplay_watched_actions", []) or []),
            "meta_bp": sum(r.num(c["value"]) for c in convs if c["action_type"].endswith(r.META_BID_PASS_SUFFIX)),
        }
    return out


def sold(orders, revenue, spend):
    """Revenue, orders, AOV, cost per order, ROAS columns."""
    return [round(revenue, 2), int(orders), ratio(revenue, orders), ratio(spend, orders), ratio(revenue, spend)]


def collect(start, end):
    now = datetime.now(r.IST)
    meta, campaigns = r.pull_meta(start, end)
    lr = r.pull_linkrunner(start, end)              # one call, up to 31 days
    ads = pull_meta_ad_days(start, end)

    lr_ads, lr_orders = {}, {}                      # creatives and orders need one Linkrunner call per day
    for d in days_between(start, end):
        time.sleep(61)
        day_ads, day_camps = r.pull_lr_range(d, d)
        for ad_id, a in day_ads.items():
            lr_ads[(ad_id, d.isoformat())] = a
        for cid, o in day_camps.items():
            lr_orders[(cid, d.isoformat())] = o

    spent_ads = sorted({a for (a, _), m in ads.items() if m["spend"] > 0})
    first = datetime(LOG_START.year, LOG_START.month, LOG_START.day, tzinfo=r.IST)
    launched = r.pull_new_ads(first - timedelta(seconds=1), now)
    titles = r.creative_titles(sorted(set(spent_ads) | {a["id"] for a in launched}))
    names = {a: m["name"] for (a, _), m in ads.items()}
    names.update({a["id"]: a["name"] for a in launched})
    camp_names = {cid: c["name"] for cid, c in campaigns.items()}

    # ---- Daily
    daily = []
    for d in days_between(start, end):
        ds = d.isoformat()
        sp = sum(m["spend"] for (c, dd), m in meta.items() if dd == ds)
        imp = sum(m["impressions"] for (c, dd), m in meta.items() if dd == ds)
        inst = sum(m["installs"] for (c, dd), m in lr.items() if dd == ds)
        bp = sum(m["bid_pass"] for (c, dd), m in lr.items() if dd == ds)
        mbp = sum(m["bid_pass"] for (c, dd), m in meta.items() if dd == ds)
        live = len({c for (c, dd), m in meta.items() if dd == ds and m["spend"] > 0})
        live_ads = len({a for (a, dd), m in ads.items() if dd == ds and m["spend"] > 0})
        orders = sum(o["orders"] for (c, dd), o in lr_orders.items() if dd == ds)
        revenue = sum(o["revenue"] for (c, dd), o in lr_orders.items() if dd == ds)
        daily.append([ds, round(sp, 2), int(imp), ratio(sp * 1000, imp), int(inst), int(bp),
                      ratio(sp, bp), ratio(sp, inst), ratio(bp, inst, 4)] + sold(orders, revenue, sp)
                     + [int(mbp), live, live_ads])

    # ---- Campaigns
    camp_rows = []
    for (cid, ds), m in sorted(meta.items(), key=lambda kv: (kv[0][1], -kv[1]["spend"])):
        o = lr_orders.get((cid, ds), {"orders": 0.0, "revenue": 0.0})
        if m["spend"] <= 0 and not lr.get((cid, ds)) and not o["orders"]:
            continue
        l = lr.get((cid, ds), r.blank())
        name = camp_names.get(cid, "")
        camp_rows.append([ds, cid, name, r.platform(name), round(m["spend"], 2), int(m["impressions"]),
                          int(l["installs"]), int(l["bid_pass"]), ratio(m["spend"], l["bid_pass"]),
                          ratio(m["spend"], l["installs"])] + sold(o["orders"], o["revenue"], m["spend"])
                         + [int(m["bid_pass"])])

    # ---- Creatives
    creative_rows = []
    for (ad_id, ds), m in sorted(ads.items(), key=lambda kv: (kv[0][1], -kv[1]["spend"])):
        if m["spend"] <= 0:
            continue
        l = lr_ads.get((ad_id, ds), {})
        bp, inst = l.get("bid_pass", 0.0), l.get("installs", 0.0)
        creative_rows.append([
            ds, ad_id, m["name"], r.ad_label(m["name"]), titles.get(ad_id, ""), m["campaign_id"], m["campaign"],
            round(m["spend"], 2), int(m["imp"]), int(inst), int(bp), ratio(m["spend"], bp), ratio(m["spend"], inst),
            *sold(l.get("orders", 0.0), l.get("revenue", 0.0), m["spend"]),
            ratio(m["v3"], m["imp"], 4), ratio(m["thru"], m["v3"], 4), ratio(m["link"], m["imp"], 4),
            ratio(m["imp"], m["reach"]), int(m["meta_bp"]), l.get("thumb") or "",
        ])

    # ---- Launches (ads created since logging began, with when Meta started spending on them)
    spend_days = {}
    for (ad_id, ds), m in ads.items():
        if m["spend"] > 0:
            spend_days.setdefault(ad_id, []).append(ds)
    launch_rows = []
    for a in sorted(launched, key=lambda a: a["created"]):
        days = sorted(spend_days.get(a["id"], []))
        launch_rows.append([
            a["id"], a["created"].strftime("%Y-%m-%d %H:%M"), a["name"], r.ad_label(a["name"]),
            titles.get(a["id"], ""), a.get("campaign_id") or "", camp_names.get(a.get("campaign_id"), ""),
            days[0] if days else "", (date.fromisoformat(days[0]) - a["created"].date()).days if days else "",
        ])

    # ---- Changes
    since = datetime(start.year, start.month, start.day, tzinfo=r.IST)
    until = min(now, datetime(end.year, end.month, end.day, tzinfo=r.IST) + timedelta(days=1))
    def real_change(c):
        if "created" in c["label"].lower():
            return False  # launches have their own tab
        if "status" in c["label"]:  # keep manual on/off; drop review and publishing steps like "Pending Review → Active"
            return all(s.strip().lower() in r.STATUS_WORDS for s in c["detail"].split("→"))
        return True
    change_rows = [[c["when"].strftime("%Y-%m-%d %H:%M"), c["label"], c["object"], c["detail"], c["who"]]
                   for c in r.pull_changes(since, until) if real_change(c)]

    return [
        {"name": "Daily", "key": ["Date"], "text": [],
         "header": ["Date", "Spend ₹", "Impressions", "CPM ₹", "Installs (LR)", "Bid Pass (LR)",
                    "CAC ₹ (spend / Bid Pass)", "Cost per install ₹", "Install → Bid Pass rate",
                    "Revenue ₹ (LR orders)", "Orders (LR)", "AOV ₹", "Cost per order ₹", "ROAS", "Bid Pass (Meta's count)", "Campaigns with spend", "Ads with spend"],
         "rows": daily},
        {"name": "Campaigns", "key": ["Date", "Campaign ID"], "text": ["Campaign ID"],
         "header": ["Date", "Campaign ID", "Campaign", "Platform", "Spend ₹", "Impressions", "Installs (LR)",
                    "Bid Pass (LR)", "CAC ₹", "Cost per install ₹", "Revenue ₹ (LR orders)", "Orders (LR)", "AOV ₹",
                    "Cost per order ₹", "ROAS", "Bid Pass (Meta's count)"],
         "rows": camp_rows},
        {"name": "Creatives", "key": ["Date", "Ad ID"], "text": ["Ad ID", "Campaign ID"],
         "header": ["Date", "Ad ID", "Ad name", "Short name", "Video file", "Campaign ID", "Campaign",
                    "Spend ₹", "Impressions", "Installs (LR)", "Bid Pass (LR)", "CAC ₹", "Cost per install ₹",
                    "Revenue ₹ (LR orders)", "Orders (LR)", "AOV ₹", "Cost per order ₹", "ROAS", "Hook rate (3s views / imp)", "Hold rate (ThruPlay / 3s)", "Link CTR", "Frequency",
                    "Bid Pass (Meta's count)", "Thumbnail"],
         "rows": creative_rows},
        {"name": "Launches", "key": ["Ad ID"], "text": ["Ad ID", "Campaign ID"],
         "header": ["Ad ID", "Created (IST)", "Ad name", "Short name", "Video file", "Campaign ID", "Campaign",
                    "First day with spend", "Days from launch to first spend"],
         "rows": launch_rows},
        {"name": "Changes", "key": ["When (IST)", "Change", "Object", "Detail"], "text": [],
         "header": ["When (IST)", "Change", "Object", "Detail", "By"],
         "rows": change_rows},
        {"name": "Read me", "key": ["Topic"], "text": [],
         "header": ["Topic", "Notes"],
         "rows": [
             ["Source of truth", "Installs and Bid Pass come from Linkrunner (LR). Meta's own Bid Pass count is shown "
                                 "for comparison only: it under-counts Android and over-counts iOS web-to-app."],
             ["CAC", "Spend ÷ Linkrunner Bid Pass purchases. Cost per install = spend ÷ Linkrunner installs."],
             ["Orders, revenue", "Linkrunner's order_placed payment event, tracked from early Dec 2026: Orders = count, "
                                 "Revenue = ₹ total, AOV = revenue ÷ orders, cost per order = spend ÷ orders, ROAS = revenue ÷ spend. "
                                 "Campaigns and creatives are ranked by cost per order. Campaign and daily "
                                 "totals can be slightly higher than the sum of creatives, because a few orders reach "
                                 "Linkrunner without a creative attached."],
             ["Spend, impressions", "From Meta Ads, in ₹."],
             ["Updates", "Written every morning for the previous day. The two days before are rewritten too, "
                         "because Linkrunner attributes some installs and purchases late."],
             ["Logging started", f"{LOG_START.isoformat()}. Launches are tracked for ads created on or after this date."],
             ["Launches", "Created = when the ad was made in Meta. First day with spend = when Meta started delivering it."],
             ["Creatives", "One row per ad per day with spend. Video file is the original upload name, the same as "
                           "the file name in the Drive creative folder. Hook rate = 3-second views ÷ impressions; "
                           "hold rate = ThruPlays ÷ 3-second views; link CTR = link clicks ÷ impressions."],
             ["Changes", "Budget changes and manual pauses / turn-ons from Meta's activity log."],
             ["Last written", datetime.now(r.IST).strftime("%Y-%m-%d %H:%M IST")],
         ]},
    ]


def send(tabs):
    url = os.environ.get("SHEET_WEBHOOK_URL")
    if not url:
        sys.exit("Missing SHEET_WEBHOOK_URL")
    body = json.dumps({"tabs": tabs}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as resp:  # Apps Script answers via a redirect; urllib follows it
        text = resp.read().decode()
    try:
        result = json.loads(text)
    except ValueError:
        raise RuntimeError(f"Unexpected reply from the sheet: {text[:300]}")
    if not result.get("ok"):
        raise RuntimeError(f"Sheet error: {result}")
    return result


def run(start, end, preview=False):
    tabs = collect(start, end)
    if preview:
        for t in tabs:
            print(f"\n== {t['name']} ({len(t['rows'])} rows)")
            print(" | ".join(t["header"]))
            for row in t["rows"][:8]:
                print(" | ".join(str(v) for v in row))
        return
    result = send(tabs)
    print("Sheet updated: " + ", ".join(f"{k} +{v['added']}/~{v['updated']}" for k, v in result["tabs"].items()))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", help="first day, YYYY-MM-DD")
    ap.add_argument("--to", dest="end", help="last day, YYYY-MM-DD (default: yesterday in IST)")
    ap.add_argument("--preview", action="store_true", help="print the rows instead of sending them")
    args = ap.parse_args()
    r.load_env()
    end = date.fromisoformat(args.end) if args.end else (datetime.now(r.IST) - timedelta(days=1)).date()
    start = date.fromisoformat(args.start) if args.start else end - timedelta(days=REFRESH_DAYS)
    run(max(start, LOG_START), end, args.preview)


if __name__ == "__main__":
    main()
