"""Morning note: sale lines of the previous working day whose price differs from the item card, each with
the card price, the prices of the same item in two shops (regular and reduced) and the price in the order
the sale came from.

    python pricecheck.py                     # dry run for the previous working day
    python pricecheck.py --date 2026-11-12   # another day
    python pricecheck.py --send [--chat test]

Groups: sold below the card price without a discount mark, below it with a discount mark, above it.
Queries, texts and shop access come from the digest config ("prices" block); the order api from the sync
config, the first shop's database from the mirror config.
"""
import argparse
import datetime as dt
import os
import re
import time
from html import escape
from zoneinfo import ZoneInfo

import requests

import digest
import sync


# ---------- day ----------

def report_day(pc, today):
    """The previous working day: Tuesday -> Monday, Monday -> Friday (days off are skipped)."""
    work = set(pc.get("work_days", [0, 1, 2, 3, 4]))
    d = today - dt.timedelta(days=1)
    for _ in range(7):
        if d.weekday() in work:
            return d
        d -= dt.timedelta(days=1)
    return today - dt.timedelta(days=1)


# ---------- sale lines ----------

class Sale:
    __slots__ = ("point", "check", "at", "art", "name", "qty", "list_price", "price", "dtype", "card",
                 "comment", "type_id", "order", "kind")

    def __init__(self, r):
        (self.point, self.check, self.at, art, name, q, lp, p, self.dtype, card, self.comment, self.type_id) = r
        self.art, self.name = sync.norm(art), sync.norm(name)
        self.qty, self.price = float(q or 0), float(p or 0)
        self.list_price = float(lp) if lp is not None else self.price
        self.card = float(card) if card is not None else None
        self.order, self.kind = None, None

    @property
    def base(self):
        """The card price at the time of the sale, else the price before the discount in the check."""
        return self.card if self.card else self.list_price


def classify(pc, s):
    gap = pc.get("min_diff", 1)
    marked = int(s.dtype or 0) == int(pc.get("discount_type", 2)) and s.price < s.list_price - 0.005
    if s.price > s.base + gap - 0.005:
        return "up"
    if s.price < s.base - gap + 0.005:
        return "disc" if marked else "cut"
    return None


def read_sales(cfg, dcfg, pc, day):
    d0 = dt.datetime.combine(day, dt.time())
    pts = {p["id"] for p in pc["points"]}
    with sync.sql(cfg, cfg["sql"]["db"]) as cn:
        rows = cn.execute(pc["queries"]["lines"], d0, d0 + dt.timedelta(days=1)).fetchall()
        roots = digest.read_roots(cn, dcfg)
    prefixes = sorted(set(roots.values()), key=len, reverse=True)
    out = []
    order_re = re.compile(pc["order_re"])
    for r in rows:
        s = Sale(r)
        if s.point not in pts or s.qty <= 0:
            continue
        s.kind = classify(pc, s)
        if not s.kind:
            continue
        title = digest.strip_category(s.name, prefixes)
        if s.art:
            title = sync.norm(re.sub(r"(?<!\S)" + re.escape(s.art) + r"(?!\S)", " ", title)) or title
        s.name = title
        m = order_re.search(s.comment or "")
        s.order = m.group(1) if m else None
        out.append(s)
    return out


# ---------- item codes ----------

def keys_of(art):
    """An item code and its parent (a size or colour suffix cut off), lower case, most specific first."""
    a = sync.norm(art).casefold()
    out = [a] if a else []
    if "-" in a:
        out.append(a.rsplit("-", 1)[0])
    return out


def pick(table, art):
    for k in keys_of(art):
        if k in table:
            return table[k]
    return None


# ---------- first shop (own database) ----------

def shop_prices(pc, arts, day, log):
    """{code: (price, reduced price or None, on)}: item codes and option value codes."""
    import mirror
    codes = sorted({k for a in arts for k in keys_of(a)})
    if not codes:
        return {}
    mirror.load_config()
    cn, p = mirror.db_connect()
    out = {}
    try:
        with cn.cursor() as cur:
            for q in pc["shop"]["queries"]:
                for i in range(0, len(codes), 500):
                    part = codes[i:i + 500]
                    sql_ = q.format(p=p, codes=", ".join(["%s"] * len(part)))
                    n = sql_.count("%s") - len(part)
                    cur.execute(sql_, [day.isoformat()] * n + part)
                    for r in cur.fetchall():
                        c = sync.norm(r["code"]).casefold()
                        if c and c not in out:
                            pr = float(r["price"] or 0)
                            sp = float(r["special"]) if r.get("special") is not None else None
                            out[c] = (pr, sp if sp is not None and sp < pr - 0.005 else None, int(r["status"] or 0))
    except Exception as e:
        log(f"shop prices failed: {type(e).__name__}")
    finally:
        cn.close()
    return out


# ---------- second shop (catalogue api) ----------

def store_prices(pc, arts, log):
    """{code: (price, reduced price or None, on)} from the second shop's catalogue export."""
    st = pc.get("store") or {}
    if not st.get("url"):
        return {}
    pwd = (os.environ.get("STORE_PASSWORD") or st.get("password") or "").strip()
    codes = sorted({sync.norm(a) for a in arts if a} | {sync.norm(a).rsplit("-", 1)[0] for a in arts if "-" in (a or "")})
    out = {}
    try:
        tok = requests.post(st["url"] + "auth/", json={"login": st["login"], "password": pwd},
                            timeout=60).json()["response"]["token"]
        for i in range(0, len(codes), 200):
            j = requests.post(st["url"] + "catalog/export/", timeout=120, json={
                "token": tok, "expr": {"article": codes[i:i + 200]}, "limit": 500}).json()
            for x in (j.get("response") or {}).get("products") or []:
                c = sync.norm(x.get("article")).casefold()
                pr, old = float(x.get("price") or 0), float(x.get("price_old") or 0)
                disc = float(x.get("discount") or 0)
                if old > pr + 0.005:
                    val = (old, pr)
                elif disc > 0:
                    val = (pr, round(pr * (1 - disc / 100)))
                else:
                    val = (pr, None)
                out.setdefault(c, val + (int(x.get("display_in_showcase") or 0),))
            time.sleep(0.5)
    except Exception as e:
        log(f"store prices failed: {type(e).__name__}")
    return out


# ---------- orders ----------

def order_items(cfg, ids, log):
    """{order id: {"lines": {code: (price, reduced or None)}, "extra": order level discount}}"""
    api = cfg["orders_api"]
    key = (os.environ.get("ORDERS_API_KEY") or api.get("key") or "").strip()
    url = api["url"].format(domain=api["domain"])
    ids = sorted(set(ids))
    out = {}
    for i in range(0, len(ids), 50):
        part = ids[i:i + 50]
        params = [("page", 1), ("limit", 100)] + [(f"filter[id][{n}]", v) for n, v in enumerate(part)]
        for attempt in range(5):
            r = requests.get(url, params=params, headers={api["key_header"]: key}, timeout=60)
            if r.status_code != 429:
                break
            time.sleep(api.get("pause", 1.5) * (attempt + 2) * 2)
        if r.status_code != 200:
            log(f"orders failed: http {r.status_code}")
            continue
        for o in r.json().get("data") or []:
            lines, extra = {}, 0.0
            for p in o.get("products") or []:
                c = sync.norm(p.get("parameter")).casefold()
                pr, n = float(p.get("price") or 0), float(p.get("amount") or 1) or 1
                d = float(p.get("discount") or 0)
                if pr <= 0 and d > 0:
                    extra += d  # a discount line for the whole order
                    continue
                if c and c not in lines:
                    red = pr - d / n if d > 0 else None
                    lines[c] = (pr, red if red is not None and red < pr - 0.005 else None)
            out[str(o.get("id"))] = {"lines": lines, "extra": extra}
        time.sleep(api.get("pause", 1.5))
    return out


# ---------- message ----------

def two(price, reduced):
    if reduced is not None:
        return digest.T("pc_two", price=digest.money(price), reduced=digest.money(reduced))
    return digest.money(price)


def item_lines(pc, s, shop, store, orders):
    code = digest.escape(pc["codes"].get(str(s.point), str(s.point)))
    art = f"{escape(s.art)} " if s.art else ""
    pct = digest.pct(abs(s.price - s.base), s.base) if s.base else 0
    head = digest.T("pc_head", code=code, art=art, name=escape(digest.short(s.name, pc.get("name_len", 40))),
                    price=digest.money(s.price), sign="+" if s.price > s.base else "−", p=f"{pct:.0f}",
                    each=f" ×{digest.qty(s.qty)}" if s.qty != 1 else "")
    parts = []
    card_part = digest.T("pc_ts", price=digest.money(s.card) if s.card else "—")
    if s.card and abs(s.list_price - s.card) >= 0.5:
        card_part += digest.T("pc_in_check", price=digest.money(s.list_price))
    parts.append(card_part)
    for label, table in (("pc_shop", shop), ("pc_store", store)):
        v = pick(table, s.art)
        if v is None:
            parts.append(digest.T(label, price="—"))
        else:
            parts.append(digest.T(label, price=two(v[0], v[1])) + ("" if v[2] else digest.T("pc_off")))
    o = orders.get(s.order) if s.order else None
    if not s.order:
        parts.append(digest.T("pc_order", price="—"))
    else:
        v = pick(o["lines"], s.art) if o else None
        price = two(v[0], v[1]) if v else "—"
        tail = digest.T("pc_order_extra", sum=digest.money(o["extra"])) if o and o["extra"] else ""
        parts.append(digest.T("pc_order_no", price=price, no=escape(s.order)) + tail)
    return [head, "    " + " · ".join(parts)]


def price_message(cfg, dcfg, day, snap_time, log):
    pc = dcfg["prices"]
    pc.setdefault("codes", {str(p["id"]): p["code"] for p in dcfg["points"]})
    pc.setdefault("points", dcfg["points"])
    sales = read_sales(cfg, dcfg, pc, day)
    arts = [s.art for s in sales if s.art]
    shop = shop_prices(pc, arts, day, log) if arts else {}
    store = store_prices(pc, arts, log) if arts else {}
    orders = order_items(cfg, [s.order for s in sales if s.order], log)
    log(f"Price lines: {len(sales)}, shop {len(shop)}, store {len(store)}, orders {len(orders)}")

    out = [digest.T("pc_title", date=f"{day:%d.%m.%Y}", wd=digest.wd(day))]
    if snap_time:
        line = digest.T("asof", t=f"{snap_time:%d.%m %H:%M}")
        full = dt.datetime.combine(day, digest.hhmm(pc.get("full_after", "18:30")))
        if snap_time.replace(tzinfo=None) < full:
            line += digest.T("pc_partial")  # the day's last checks may be missing
        out.append(line)
    if not sales:
        out.append("")
        out.append(digest.T("pc_none"))
        return "\n".join(out)
    order = {p["id"]: i for i, p in enumerate(pc["points"])}
    per_block = pc.get("lines_per_block", 12)
    for kind in ("cut", "disc", "up"):
        group = sorted((s for s in sales if s.kind == kind), key=lambda s: (order.get(s.point, 99), s.at or dt.datetime.min))
        if not group:
            continue
        out.append("")
        diff = sum(abs(s.price - s.base) * s.qty for s in group)
        out.append(digest.T(f"pc_group_{kind}", n=len(group), sum=digest.money(diff)))
        for i, s in enumerate(group):
            if i and i % per_block == 0:
                out.append("")  # lets a long list be split into several chat messages
            out += item_lines(pc, s, shop, store, orders)
    return "\n".join(out)


# ---------- run ----------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--chat", help="chat key(s) from the digest config")
    ap.add_argument("--date", help="YYYY-MM-DD, default the previous working day")
    ap.add_argument("--no-restore", action="store_true")
    args = ap.parse_args()

    dcfg = digest.load_digest_config()
    digest.TX.update(dcfg["texts"])
    tz = ZoneInfo(dcfg["tz"])
    log = sync.Log(dcfg.get("quiet", False))
    cfg = sync.load_config()
    if os.environ.get("BACKUP_DIR"):
        cfg["sql"]["backup_dir"] = os.environ["BACKUP_DIR"]
    now = dt.datetime.now(tz)
    day = dt.date.fromisoformat(args.date) if args.date else report_day(dcfg["prices"], now.date())
    snap_time = digest.prepare_db(cfg, log, not args.no_restore)
    text = price_message(cfg, dcfg, day, snap_time, log)
    if args.send:
        token = (os.environ.get("TELEGRAM_TOKEN") or dcfg["telegram"].get("token") or "").strip()
        keys = args.chat or dcfg["prices"].get("chat") or dcfg["telegram"]["chat"]
        digest.send_all(token, digest.resolve_chats(token, dcfg, keys), [text], [], log)
    elif not log.quiet:
        print(text)
        log.status("dry run")


if __name__ == "__main__":
    main()
