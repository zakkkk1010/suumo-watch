#!/usr/bin/env python3
"""SUUMO から監視対象マンションの中古売出しを集めて docs/data.enc（暗号化）に保存する。
GitHub Actions で1時間ごとに実行される。"""

import json
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup

JST = timezone(timedelta(hours=9))
MAX_PAGES = 25  # 1エリアあたり（1ページ100件）

# 監視する物件・検索エリアは暗号化した config.enc に入っている（公開しないため）
import os
from cryptbox import decrypt, encrypt

PASSPHRASE = os.environ.get("PASSPHRASE", "")
ROOT = Path(__file__).parent
_cfg = decrypt((ROOT / "config.enc").read_text(), PASSPHRASE)
SOURCES = _cfg["sources"]
BUILDINGS = _cfg["buildings"]
OUT = ROOT / "docs" / "data.enc"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "ja,en;q=0.8",
}
DIR = r"(北東|北西|南東|南西|東|西|南|北)"


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    s = re.sub(r"[\s・･]", "", s).replace("シティー", "シティ")
    return s.upper()


def which_building(name: str, src: str) -> int:
    n = norm(name)
    for i, b in enumerate(BUILDINGS):
        if b["src"] != src:
            continue
        if any(norm(k) in n for k in b["keys"]) and not any(norm(x) in n for x in b.get("ex", [])):
            return i
    return -1


def get(url: str) -> str:
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    if not r.encoding or r.encoding.lower() == "iso-8859-1":
        r.encoding = r.apparent_encoding
    return r.text


def parse(html: str):
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for unit in soup.select("div.property_unit"):
        a = unit.select_one("h2 a, .property_unit-title a")
        if not a or not a.get("href"):
            continue
        url = requests.compat.urljoin("https://suumo.jp", a["href"])
        m = re.search(r"nc_(\d+)", url)
        info = {}
        for dl in unit.select("dl"):
            dt, dd = dl.find("dt"), dl.find("dd")
            if dt and dd:
                info[dt.get_text(strip=True)] = dd.get_text(" ", strip=True)

        def g(*keys):
            for k in keys:
                for label, v in info.items():
                    if k in label:
                        return v
            return ""

        img = ""
        for im in unit.select("img"):
            s = im.get("rel") or im.get("data-src") or im.get("src") or ""
            s = s[0] if isinstance(s, list) else s
            if s.startswith("http") and "spacer" not in s and not s.endswith(".gif"):
                img = s
                break
        out.append({
            "id": m.group(1) if m else url,
            "url": url,
            "img": img,
            "name": g("物件名") or a.get_text(strip=True),
            "price": g("販売価格", "価格"),
            "area": re.sub(r"m\s*2", "㎡", g("専有面積")).split("（")[0].strip(),
            "layout": g("間取り"),
            "built": g("築年月"),
            "station": g("沿線・駅"),
        })
    return out


def park_state(t):
    """駐車場の状態：無（そもそも無い）/空無（あるが満車）/空有/近隣（敷地外）/有/''（不明）"""
    t = (t or "").strip()
    if not t or t in ("-", "ー", "－", "―"):
        return ""
    if "空無" in t or "空き無" in t or "空きなし" in t or "満車" in t:
        return "空無"
    if re.match(r"^(無|なし)", t) or "駐車場無" in t or "駐車場なし" in t:
        return "無"
    if "空有" in t or "空き有" in t:
        return "空有"
    if "近隣" in t or "敷地外" in t:
        return "近隣"
    return "有"


def fetch_detail(url: str) -> dict:
    """詳細ページから 向き・所在階・SUUMO掲載日 を取る"""
    res = {"dir": "", "floor": "", "posted": ""}
    try:
        soup = BeautifulSoup(get(url), "html.parser")
    except Exception:
        return res
    for th in soup.find_all(["th", "dt"]):
        label = th.get_text("", strip=True)
        if "向き" in label or "採光" in label:
            td = th.find_next_sibling(["td", "dd"])
            m = re.search(DIR, td.get_text(" ", strip=True)) if td else None
            if m:
                res["dir"] = m.group(1)
                break
    t = soup.get_text(" ", strip=True)
    if not res["dir"]:
        m = re.search(r"(?:主要採光面|向き)[^東西南北0-9]{0,15}" + DIR, t)
        res["dir"] = m.group(1) if m else ""
    m = re.search(r"所在階[^\d]{0,10}(\d+)\s*階", t)
    res["floor"] = m.group(1) if m else ""
    # 情報公開日 があれば優先、なければ 情報提供日 / 情報登録日
    for label in ("情報公開日", "情報提供日", "情報登録日", "掲載開始日"):
        m = re.search(label + r"[^\d]{0,6}(\d{4})[年/\.-](\d{1,2})[月/\.-](\d{1,2})", t)
        if m:
            res["posted"] = f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
            res["posted_label"] = label
            break
    # 駐車場（例：「空有 1万5000円～2万5000円／月」「空無」「無」）
    park = ""
    for th in soup.find_all(["th", "dt"]):
        if "駐車場" in th.get_text("", strip=True):
            td = th.find_next_sibling(["td", "dd"])
            if td:
                park = td.get_text(" ", strip=True)
                break
    if park.strip() in ("-", "ー", "－", "―"):
        park = ""
    res["parking"] = park[:80]
    fees = []
    for m in re.finditer(r"(\d+)万(\d{1,4})?円|(\d{1,3}(?:,\d{3})+|\d{4,6})円", park):
        if m.group(1):
            fees.append(int(m.group(1)) * 10000 + int(m.group(2) or 0))
        else:
            fees.append(int(m.group(3).replace(",", "")))
    fees = [f for f in fees if 3000 <= f <= 100000]
    res["park_min"] = min(fees) if fees else None
    res["park_max"] = max(fees) if fees else None
    res["park_avail"] = park_state(park)
    return res


TSUBO = 3.30578


def price_man(t: str):
    t = (t or "").replace(",", "").split("～")[0]
    oku = re.search(r"(\d+(?:\.\d+)?)億", t)
    man = re.search(r"(\d+(?:\.\d+)?)万", t)
    if not oku and not man:
        return None
    return (float(oku.group(1)) * 10000 if oku else 0) + (float(man.group(1)) if man else 0)


def area_m2(t: str):
    m = re.search(r"(\d+(?:\.\d+)?)", t or "")
    return float(m.group(1)) if m else None


def tsubo_price(it):
    p, a = price_man(it.get("price")), area_m2(it.get("area"))
    return round(p / (a / TSUBO), 1) if p and a and a > 15 else None


def built_year(t: str):
    m = re.search(r"(\d{4})年", t or "")
    return int(m.group(1)) if m else None


def median(xs):
    xs = sorted(xs)
    n = len(xs)
    if not n:
        return None
    return round(xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2, 1)


def scan(src_key: str):
    url = SOURCES[src_key]
    found, total, stats = {}, 0, []
    for p in range(1, MAX_PAGES + 1):
        items = parse(get(url if p == 1 else f"{url}&pn={p}"))
        if not items:
            break
        total += len(items)
        for it in items:
            tp, by = tsubo_price(it), built_year(it["built"])
            if tp and by:
                stats.append((by, tp))
            b = which_building(it["name"], src_key)
            if b >= 0 and it["id"] not in found:
                it["b"] = b
                found[it["id"]] = it
        if len(items) < 100:
            break
        time.sleep(3)
    return found, total, stats


def main():
    prev_data = {}
    prev = {}
    if OUT.exists():
        try:
            prev_data = decrypt(OUT.read_text(), PASSPHRASE)
            old_names = [b["name"] for b in prev_data.get("buildings", [])]
            new_index = {b["name"]: i for i, b in enumerate(BUILDINGS)}
            for it in prev_data.get("items", []):
                # 物件の並びが変わっても引き継げるよう名前で対応付け
                if 0 <= it.get("b", -1) < len(old_names) and old_names[it["b"]] in new_index:
                    it["b"] = new_index[old_names[it["b"]]]
                    prev[it["id"]] = it
        except Exception:
            pass

    now = datetime.now(JST).isoformat(timespec="minutes")
    used = sorted({b["src"] for b in BUILDINGS})
    found, total, errors, failed = {}, 0, [], set()
    area_stats = {}
    for key in used:
        try:
            f, n, st = scan(key)
            area_stats[key] = st
            found.update(f)
            total += n
            if n == 0:
                failed.add(key)
                errors.append(f"{key}: 一覧が空")
        except Exception as e:
            failed.add(key)
            errors.append(f"{key}: {e}")
        time.sleep(3)

    # 取得に失敗したエリアは前回の結果を残す
    for pid, it in prev.items():
        if BUILDINGS[it["b"]]["src"] in failed and pid not in found:
            found[pid] = it

    # 初めて追加されたエリアは「初回」扱い（既存分をNEWにしない）
    prev_srcs = prev_data.get("srcs", [])
    new_srcs = {b["src"] for b in BUILDINGS} - set(prev_srcs)

    for it in found.values():
        old = prev.get(it["id"])
        it["first_seen"] = old["first_seen"] if old else now
        it["initial"] = bool(old.get("initial")) if old else (BUILDINGS[it["b"]]["src"] in new_srcs)
        if old and old.get("posted") is not None and "posted" in old and old.get("detail_v") == 3:
            for k in ("dir", "floor", "posted", "posted_label", "parking", "park_min", "park_max", "park_avail"):
                it[k] = old.get(k, "")
            it["detail_v"] = 3
        else:
            time.sleep(2)
            it.update(fetch_detail(it["url"]))
            it["detail_v"] = 3

    # ---- 坪単価と相場判定 ----
    history = prev_data.get("history", {})
    # 物件リストの並びが変わっても、履歴の物件番号を名前で付け直す
    _old = [b["name"] for b in prev_data.get("buildings", [])]
    _new = {b["name"]: i for i, b in enumerate(BUILDINGS)}
    for h in history.values():
        if "bn" not in h and 0 <= h.get("b", -1) < len(_old):
            h["bn"] = _old[h["b"]]
        h["b"] = _new.get(h.get("bn"), -1)
    for it in found.values():
        it["tsubo"] = tsubo_price(it)
        if it["tsubo"]:
            history[it["id"]] = {"b": it["b"], "bn": BUILDINGS[it["b"]]["name"], "tsubo": it["tsubo"], "area": it.get("area"),
                                 "floor": it.get("floor"), "seen": now[:10]}
    for h in history.values():  # 名前が変わった場合に備えて b を検証
        h["b"] = h["b"] if h["b"] < len(BUILDINGS) else -1

    bench = {}
    for bi, b in enumerate(BUILDINGS):
        years = [built_year(it["built"]) for it in found.values() if it["b"] == bi and built_year(it["built"])]
        by = years[0] if years else (int(re.search(r"(\d{4})年築", b["info"]).group(1)) if re.search(r"(\d{4})年築", b["info"]) else None)
        st = area_stats.get(b["src"]) or prev_data.get("bench", {}).get(str(bi), {}).get("_peer_cache")
        peer = None
        if isinstance(st, list) and by:
            near = [tp for (y, tp) in st if abs(y - by) <= 5]
            if len(near) >= 10:
                peer = {"median": median(near), "n": len(near), "years": f"{by-5}〜{by+5}年築"}
        if peer is None:
            peer = prev_data.get("bench", {}).get(str(bi), {}).get("peer")
        bench[str(bi)] = {"peer": peer}

    for it in found.values():
        tp = it.get("tsubo")
        it["judge"] = None
        if not tp:
            continue
        # 同じ建物の他の住戸（重複掲載＝同じ面積・階は除く）
        own = {}
        for hid, h in history.items():
            if h["b"] != it["b"] or hid == it["id"]:
                continue
            if h.get("area") == it.get("area") and h.get("floor") == it.get("floor"):
                continue
            own[(h.get("area"), h.get("floor"))] = h["tsubo"]
        own_vals = list(own.values())
        # 判定は「同じマンション」の記録のみ（3件以上）
        if len(own_vals) >= 3:
            ref = median(own_vals)
            diff = round((tp - ref) / ref * 100)
            label = "割安" if diff <= -8 else "割高" if diff >= 8 else "適正"
            it["judge"] = {"label": label, "diff": diff, "ref": ref,
                           "basis": "同じマンションの売出し記録", "n": len(own_vals)}
        # 近隣（同エリア・築年が近い物件）は参考値
        pe = bench[str(it["b"])]["peer"]
        it["peer_ref"] = ({"ref": pe["median"], "n": pe["n"], "years": pe["years"],
                           "diff": round((tp - pe["median"]) / pe["median"] * 100)} if pe else None)

    # 駐車場料金の記録（建物ごと。空きがない時でも、過去に載った料金を使う）
    # 駐車場の状態を建物ごとに記録（最後に確認できた状態）
    park_state_map = prev_data.get("park_state", {})
    for it in found.values():
        st = park_state(it.get("parking"))
        if st:
            nm = BUILDINGS[it["b"]]["name"]
            park_state_map[nm] = {"state": st, "seen": now[:10]}
    park_fees = prev_data.get("park_fees", {})
    for it in found.values():
        if it.get("park_min"):
            nm = BUILDINGS[it["b"]]["name"]
            cur = park_fees.get(nm, {})
            park_fees[nm] = {"lo": min(it["park_min"], cur.get("lo", 10**9)),
                             "hi": max(it.get("park_max") or it["park_min"], cur.get("hi", 0)),
                             "seen": now[:10]}

    data = {
        "checked_at": now,
        "park_fees": park_fees,
        "park_state": park_state_map,
        "history": history,
        "bench": bench,
        "scanned": total,
        "buildings": BUILDINGS,
        "srcs": sorted(set(prev_srcs) | (set(used) - failed)),
        # 各エリアの監視開始時刻（この時刻に見つかった物件はそれ以前から掲載中）
        "watch_start": {**prev_data.get("watch_start", {}),
                        **{k: now for k in (set(used) - failed) - set(prev_srcs)}},
        "items": sorted(found.values(), key=lambda x: (x["b"], x.get("posted") or x["first_seen"])),
        "error": " / ".join(errors),
    }
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(encrypt(data, PASSPHRASE))
    print(f"確認 {total}件、対象 {len(found)}件", errors)


if __name__ == "__main__":
    main()
