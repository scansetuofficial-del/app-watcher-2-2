"""App Watcher 2 — opens each site in a real browser, finds the app cards,
and sends a Telegram message for every app it has not seen before.

First run on a site only records what is there (no flood of alerts) and
sends one summary message instead.
"""
import json
import os
import re
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).parent
SEEN_FILE = ROOT / "seen.json"
DEBUG_DIR = ROOT / "debug"
SITES = json.loads((ROOT / "sites.json").read_text())
TG_TOKEN = os.environ.get("TG_TOKEN", "").strip()
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "").strip()
DEBUG = os.environ.get("DEBUG", "false").lower() == "true"
IST = timezone(timedelta(hours=5, minutes=30))

# Runs inside the page. Finds every "Play"/"Play Now"/"Download" button, climbs
# up to the card that also holds an image, and reads the app name + icon.
EXTRACT_JS = r"""
() => {
  const btnRe = /^[^a-z0-9]*(play( now)?|download( now)?|install( now)?|get( app)?)\s*$/i;
  // countdown shown on cards that are not launched yet: "18:29:40", "1d 18:29:40", "02 : 10 : 05"
  const timerRe = /^(\d{1,3}(d|days?|din)?)?\d{1,3}:\d{2}:\d{2}$/i;
  const junkRe = /^[^a-z0-9]*(new|hot|play( now)?|download( now)?|install( now)?|get( app)?|top|free|coming soon|launching soon)\s*$/i;
  const txt = e => (e.innerText || e.textContent || '').trim();
  const flat = s => s.replace(/\s+/g, '');
  const isTimer = s => timerRe.test(flat(s));
  const els = [...document.querySelectorAll('a,button,[role=button],div,span,p,time')];
  const buttons = els.filter(e => btnRe.test(txt(e)) && e.querySelectorAll('*').length <= 6);
  const timers = els.filter(e => isTimer(txt(e)) && e.querySelectorAll('*').length <= 20);
  const innermost = list => list.filter(b => !list.some(o => o !== b && b.contains(o)));
  const out = [];
  const read = (b, status) => {
    let card = b.parentElement, d = 0;
    while (card && d < 8 && !card.querySelector('img')) { card = card.parentElement; d++; }
    if (!card) return;
    const imgs = [...card.querySelectorAll('img')];
    const img = imgs.find(i => (i.naturalWidth || i.width) >= 40) || imgs[0];
    const lines = txt(card).split('\n').map(s => s.trim())
      .filter(s => s && !junkRe.test(s) && !isTimer(s) && !/^[\d:\s]+$/.test(s) && !/^\d{1,3}\s*(d|days?|din|h|hrs?|m|min|s|sec)$/i.test(s));
    const link = (b.closest('a') || card.querySelector('a[href]') || (card.closest('a')));
    const src = img ? (img.currentSrc || img.src || img.getAttribute('data-src') || '') : '';
    out.push({
      text: lines.join(' ').slice(0, 80),
      alt: img ? (img.alt || img.title || '').trim() : '',
      src,
      href: link ? link.href : '',
      onclick: (b.getAttribute('onclick') || '').slice(0, 300),
      status,
      timer: status === 'upcoming' ? flat(txt(b)) : '',
    });
  };
  for (const b of innermost(buttons)) read(b, 'live');
  for (const t of innermost(timers)) read(t, 'upcoming');
  return out;
}
"""


def log(*a):
    print(*a, flush=True)


def tg(method, **data):
    if not TG_TOKEN or not TG_CHAT_ID:
        log("!! TG_TOKEN / TG_CHAT_ID missing — not sending:", data.get("text") or data.get("caption"))
        return False
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}",
                          data={"chat_id": TG_CHAT_ID, **data}, timeout=30)
        if not r.ok:
            log("telegram error", r.status_code, r.text[:300])
        return r.ok
    except Exception as e:  # noqa
        log("telegram exception", e)
        return False


def send_text(text):
    return tg("sendMessage", text=text, disable_web_page_preview="true")


def cap_new(app, site):
    caption = (f"🆕 Naya app add hua!\n\n"
               f"📱 {app['name']}\n"
               f"🌐 Site: {site['name']} ({site['url']})")
    if app.get("href") and not app["href"].startswith(site["url"]):
        caption += f"\n🔗 {app['href']}"
    caption += f"\n🕒 {datetime.now(IST):%d %b %Y, %I:%M %p} IST"
    return caption


def launch_eta(timer):
    """'18:29:40' or '1d18:29:40' -> datetime in IST when it should go live"""
    m = re.match(r"(?:(\d+)\D+)?(\d+):(\d{2}):(\d{2})$", timer or "")
    if not m:
        return None
    d, h, mi, se = (int(x) if x else 0 for x in m.groups())
    return datetime.now(IST) + timedelta(days=d, hours=h, minutes=mi, seconds=se)


def cap_upcoming(app, site):
    caption = (f"🔜 Naya app aane wala hai!\n\n"
               f"📱 {app['name']}\n"
               f"🌐 Site: {site['name']} ({site['url']})\n"
               f"⏳ Launch mein baaki: {app.get('timer') or '?'}")
    eta = launch_eta(app.get("timer"))
    if eta:
        caption += f"\n🚀 Andaazan launch: {eta:%d %b, %I:%M %p} IST"
    caption += f"\n🕒 {datetime.now(IST):%d %b %Y, %I:%M %p} IST"
    return caption


def cap_launched(app, site):
    caption = (f"✅ App ab LIVE ho gaya!\n\n"
               f"📱 {app['name']}\n"
               f"🌐 Site: {site['name']} ({site['url']})\n"
               f"🕒 {datetime.now(IST):%d %b %Y, %I:%M %p} IST")
    return caption


# ---------- Confirm button + hourly reminders ----------
REMIND_EVERY = timedelta(hours=1)
MAX_REMINDERS = 3  # uske baad apne aap band, taaki spam na ho


def app_id(site, key):
    import hashlib
    return hashlib.md5(f"{site['id']}|{key}".encode()).hexdigest()[:10]


def tg_json(method, **data):
    """like tg() but returns the parsed result (or None)"""
    if not TG_TOKEN:
        return None
    try:
        r = requests.post(f"https://api.telegram.org/bot{TG_TOKEN}/{method}", data=data, timeout=30)
        j = r.json()
        if not j.get("ok"):
            log("telegram", method, "error", r.status_code, r.text[:300])
            return None
        return j["result"]
    except Exception as e:  # noqa
        log("telegram exception", method, e)
        return None


def send_with_confirm(caption, icon, aid):
    """sends the alert with a ✅ Confirm button, returns message_id"""
    kb = json.dumps({"inline_keyboard": [[{"text": "✅ Confirm", "callback_data": f"ok:{aid}"}]]})
    if not TG_TOKEN or not TG_CHAT_ID:
        log("!! TG_TOKEN / TG_CHAT_ID missing — not sending:", caption)
        return None
    res = None
    if icon.startswith("http"):
        res = tg_json("sendPhoto", chat_id=TG_CHAT_ID, photo=icon, caption=caption, reply_markup=kb)
    if not res:
        res = tg_json("sendMessage", chat_id=TG_CHAT_ID, text=caption, reply_markup=kb,
                      disable_web_page_preview="true")
    return res["message_id"] if res else None


def alert(seen, site, app, caption):
    """send an alert and keep reminding every hour until Confirm is pressed"""
    aid = app_id(site, app["key"])
    pend = seen.setdefault("_pending", {})
    old = pend.get(aid)
    if old:  # a newer alert for the same app replaces the old one (e.g. upcoming -> live)
        clear_buttons(old)
    mid = send_with_confirm(caption, app.get("icon", ""), aid)
    pend[aid] = {"caption": caption, "icon": app.get("icon", ""), "name": app["name"],
                 "last_sent": datetime.now(IST).isoformat(timespec="seconds"),
                 "reminders": 0, "msg_ids": [mid] if mid else []}


def clear_buttons(entry, note=None):
    for mid in entry.get("msg_ids", []):
        tg_json("editMessageReplyMarkup", chat_id=TG_CHAT_ID, message_id=mid,
                reply_markup=json.dumps({"inline_keyboard": []}))


def check_confirms(seen):
    """read button presses from Telegram since last run"""
    pend = seen.setdefault("_pending", {})
    offset = seen.get("_tg_offset", 0)
    me = tg_json("getMe") or {}
    log("bot:", me.get("username"), me.get("id"))
    hook = tg_json("getWebhookInfo") or {}
    if hook.get("url"):
        log("!! bot par webhook laga hai, getUpdates kaam nahi karega:", hook.get("url"))
    if hook.get("allowed_updates"):
        log("allowed_updates was:", hook.get("allowed_updates"))
    updates = tg_json("getUpdates", offset=offset, timeout=0,
                      allowed_updates=json.dumps(["message", "callback_query"])) or []
    log(f"telegram updates: {len(updates)} -> " + ", ".join(
        [k for u in updates for k in u if k != "update_id"]))
    for u in updates:
        seen["_tg_offset"] = u["update_id"] + 1
        cq = u.get("callback_query")
        if not cq or not str(cq.get("data", "")).startswith("ok:"):
            continue
        chat = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
        if chat != TG_CHAT_ID:
            continue
        aid = cq["data"][3:]
        entry = pend.pop(aid, None)
        tg_json("answerCallbackQuery", callback_query_id=cq["id"], text="✅ Confirmed")
        if entry:
            clear_buttons(entry)
            who = (cq.get("from") or {}).get("first_name", "")
            send_text(f"✅ {entry['name']} confirm ho gaya{(' (' + who + ')') if who else ''}. "
                      f"Ab iska reminder nahi aayega.")
            log("confirmed:", entry["name"])


def send_reminders(seen):
    pend = seen.setdefault("_pending", {})
    now = datetime.now(IST)
    for aid, e in list(pend.items()):
        if e["reminders"] >= MAX_REMINDERS:
            clear_buttons(e)
            pend.pop(aid)
            log("reminders band (limit):", e["name"])
            continue
        if now - datetime.fromisoformat(e["last_sent"]) < REMIND_EVERY - timedelta(minutes=5):
            continue
        e["reminders"] += 1
        clear_buttons(e)  # only the newest message keeps the button
        mid = send_with_confirm(f"⏰ Reminder #{e['reminders']} — abhi tak confirm nahi kiya!\n\n"
                                + e["caption"], e["icon"], aid)
        e["msg_ids"] = [mid] if mid else []
        e["last_sent"] = now.isoformat(timespec="seconds")
        log("reminder sent:", e["name"], e["reminders"])


def name_from_url(u):
    """diwaavt.com -> DiwaAvt-ish fallback; /img/spin-dost.png -> spin dost"""
    if not u:
        return ""
    p = urlparse(u)
    stem = Path(p.path).stem
    stem = re.sub(r"[-_]+", " ", stem)
    stem = re.sub(r"\b[0-9a-f]{8,}\b", "", stem)
    stem = re.sub(r"\b(logo|icon|\d+x\d+)\b", "", stem, flags=re.I).strip()
    return stem


def clean(raw, site_url):
    apps, keys = [], set()
    site_host = urlparse(site_url).netloc.replace("www.", "")
    for r in raw:
        href = r.get("href") or ""
        host = urlparse(href).netloc.replace("www.", "") if href else ""
        if href.startswith("javascript"):
            host, href = "", ""
        ext_host = host if host and host != site_host else ""
        name = r["text"] or r["alt"] or ext_host or name_from_url(r["src"])
        name = re.sub(r"\s+", " ", name).strip()
        if re.fullmatch(r"[\d\s:dhms]*", name, re.I):  # only timer bits, e.g. "4d"
            name = r["alt"] or name_from_url(r["src"]) or name
        if not name:
            continue
        key = name.lower()
        status = r.get("status", "live")
        if key in keys:
            if status == "live":  # same card seen as both -> it is live
                for a in apps:
                    if a["key"] == key:
                        a["status"], a["timer"] = "live", ""
            continue
        keys.add(key)
        apps.append({"key": key, "name": name, "icon": urljoin(site_url, r["src"]) if r["src"] else "",
                     "href": href, "status": status, "timer": r.get("timer", "")})
    return apps


def scrape(page, site):
    page.goto(site["url"], wait_until="domcontentloaded", timeout=60000)
    try:
        page.wait_for_load_state("networkidle", timeout=20000)
    except Exception:
        pass
    # scroll slowly so lazy-loaded cards appear
    for _ in range(15):
        page.mouse.wheel(0, 1200)
        time.sleep(0.6)
    page.evaluate("window.scrollTo(0, 0)")
    time.sleep(1.5)
    raw = page.evaluate(EXTRACT_JS)
    apps = clean(raw, site["url"])
    if DEBUG:
        DEBUG_DIR.mkdir(exist_ok=True)
        page.screenshot(path=str(DEBUG_DIR / f"{site['id']}.png"), full_page=True)
        (DEBUG_DIR / f"{site['id']}.json").write_text(
            json.dumps({"final_url": page.url, "title": page.title(), "raw": raw, "apps": apps},
                       ensure_ascii=False, indent=1))
        (DEBUG_DIR / f"{site['id']}.txt").write_text(page.inner_text("body")[:20000])
    return apps


def main():
    seen = json.loads(SEEN_FILE.read_text()) if SEEN_FILE.exists() else {}
    now = datetime.now(IST).isoformat(timespec="seconds")
    summary = []
    check_confirms(seen)
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--disable-blink-features=AutomationControlled"])
        ctx = browser.new_context(
            viewport={"width": 1366, "height": 900}, locale="en-IN", timezone_id="Asia/Kolkata",
            user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"))
        for site in SITES:
            state = seen.setdefault(site["id"], {"apps": {}, "broken": False})
            page = ctx.new_page()
            try:
                apps = scrape(page, site)
            except Exception as e:
                log(f"[{site['id']}] error: {e}")
                apps = []
            finally:
                page.close()
            log(f"[{site['id']}] found {len(apps)} apps: {[a['name'] for a in apps]}")

            if not apps:
                if not state.get("broken"):
                    send_text(f"⚠️ App Watcher: {site['name']} ({site['url']}) par koi app nahi mila. "
                              f"Site down ho sakti hai ya layout badla hai. Theek hone par apne aap chalega.")
                    state["broken"] = True
                continue
            if state.get("broken"):
                state["broken"] = False

            first_run = not state["apps"]
            new = [a for a in apps if a["key"] not in state["apps"]]
            # was "upcoming" before, now has Play Now -> launched
            went_live = [a for a in apps if a["key"] in state["apps"] and a["status"] == "live"
                         and state["apps"][a["key"]].get("status") == "upcoming"]
            for a in new:
                state["apps"][a["key"]] = {"name": a["name"], "icon": a["icon"], "href": a["href"],
                                           "first_seen": now, "status": a["status"]}
            for a in went_live:
                state["apps"][a["key"]].update(status="live", launched=now)
            if first_run:
                summary.append(f"• {site['name']}: {len(apps)} apps — " + ", ".join(a["name"] for a in apps))
            else:
                for a in new:
                    log(f"[{site['id']}] NEW ({a['status']}): {a['name']} {a['timer']}")
                    if a["status"] == "upcoming":
                        alert(seen, site, a, cap_upcoming(a, site))
                    else:
                        alert(seen, site, a, cap_new(a, site))
                for a in went_live:
                    log(f"[{site['id']}] LAUNCHED: {a['name']}")
                    alert(seen, site, a, cap_launched(a, site))
        browser.close()

    send_reminders(seen)
    if summary:
        send_text("✅ App Watcher chalu ho gaya!\nHar 10 min check hoga. Abhi ye apps dikh rahe hain "
                  "(inpe alert nahi aayega, sirf naye par aayega):\n\n" + "\n".join(summary))
    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=1, sort_keys=True))
    # one small commit per day keeps GitHub from pausing the schedule (60-day rule)
    (ROOT / "heartbeat.txt").write_text(f"{datetime.now(IST):%Y-%m-%d}\n")


if __name__ == "__main__":
    sys.exit(main())
