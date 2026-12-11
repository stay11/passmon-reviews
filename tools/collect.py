#!/usr/bin/env python3
"""パスモン各アプリの評価数とレビューを集めて data.json に1日1件ずつ記録する。

    python3 tools/collect.py           # 今日の記録がまだ無いときだけ集める
    python3 tools/collect.py --force   # 今日の記録を取り直す

- 評価数と平均：App Store の公開情報（iTunes Lookup API・日本）
- レビューの本文：App Store Connect API（~/scripts/asc_api.py の認証を借りる。鍵はこのフォルダに置かない）
- 過去の評価数は後から取れないので、data.json の counts / avgs は消さないこと
- レビューを書いた人のニックネームは保存しない
"""
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEVELOPER_ID = 1584980968
JST = timezone(timedelta(hours=9))
OUT = Path(__file__).resolve().parent.parent / "data.json"
WAIT = int(os.environ.get("RETRY_WAIT", "60"))


def nfkc(s):
    return unicodedata.normalize("NFKC", s or "").strip()


def is_passmon(name):
    return "たまご" in name or "パスモン" in name


def display_name(name):
    return re.sub(r"\s*[-ー－]\s*パスモン$", "", name).strip()


def retry(fn, what, times=4):
    # スリープ復帰の直後はネットワークがまだ無いことがあるので、少し待ってやり直す
    for i in range(times):
        try:
            return fn()
        except (Exception, SystemExit) as e:
            if i == times - 1:
                raise RuntimeError("%s に失敗しました: %s" % (what, e))
            time.sleep(WAIT)


def lookup(query):
    url = "https://itunes.apple.com/lookup?%s&country=jp&limit=300" % query
    with urllib.request.urlopen(url, timeout=30) as r:
        return [a for a in json.load(r)["results"] if a.get("wrapperType") == "software"]


def fetch_store(known):
    """今 App Store にあるパスモン。前に記録したアプリは、名前が変わっても id で追いかける"""
    found = {a["trackId"]: a for a in retry(lambda: lookup("id=%d&entity=software" % DEVELOPER_ID), "評価数の取得")}
    apps = {i: a for i, a in found.items() if i in known or is_passmon(nfkc(a["trackName"]))}
    # 一覧からは時々もれるので、前回あって今回無いものは id で直接確かめる
    missing = [i for i in known if i not in apps]
    for n in range(0, len(missing), 50):
        ids = ",".join(map(str, missing[n:n + 50]))
        for a in retry(lambda: lookup("id=" + ids), "評価数の確認"):
            apps[a["trackId"]] = a
    return apps


def fetch_reviews(app_id):
    sys.path.insert(0, os.path.expanduser("~/scripts"))
    import asc_api
    rows, _ = asc_api.get_all("/v1/apps/%d/customerReviews" % app_id, {
        "limit": "200", "sort": "-createdDate",
        "fields[customerReviews]": "rating,title,body,createdDate,territory"})
    out = []
    for r in rows:
        x = r["attributes"]
        day = datetime.fromisoformat(x["createdDate"].replace("Z", "+00:00")).astimezone(JST)
        out.append({"a": app_id, "d": day.strftime("%Y-%m-%d"), "s": x["rating"],
                    "t": (x.get("title") or "").strip(), "b": (x.get("body") or "").strip(),
                    "c": x.get("territory") or ""})
    return out


def main():
    force = "--force" in sys.argv
    now = datetime.now(JST)
    today = now.strftime("%Y-%m-%d")
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {"days": [], "apps": [], "reviews": []}
    days = old["days"]
    if today in days and not force:
        print("今日の記録は済んでいます")
        return
    rec = {a["id"]: a for a in old["apps"]}
    live_before = sum(a["live"] for a in old["apps"])

    store = fetch_store(set(rec))
    if not store or len(store) < live_before * 0.7:
        # App Store 側の不調で少なく返ったときに、欠けた記録を残さない
        raise RuntimeError("アプリが少なすぎます（前回 %d 本 → 今回 %d 本）" % (live_before, len(store)))

    if today in days:
        at = days.index(today)
    else:
        at = len(days)
        days.append(today)
        for a in rec.values():
            a["counts"].append(None)
            a["avgs"].append(None)
    for i, s in store.items():
        a = rec.setdefault(i, {"id": i, "counts": [None] * len(days), "avgs": [None] * len(days)})
        a["name"] = display_name(nfkc(s["trackName"]))
        a["icon"] = s.get("artworkUrl100", "").replace("100x100bb", "120x120bb")
        a["version"] = s.get("version", "")
        a["counts"][at] = s.get("userRatingCount", 0)
        a["avgs"][at] = round(s.get("averageUserRating", 0), 2)
    for a in rec.values():
        a["live"] = a["id"] in store

    # レビュー。取れなかったアプリは前回の分を残す
    reviews, failed = [], []
    for n, i in enumerate(sorted(store)):
        try:
            reviews += retry(lambda: fetch_reviews(i), "レビューの取得", times=3 if n == 0 else 2)
        except RuntimeError as e:
            failed.append(i)
            reviews += [r for r in old["reviews"] if r["a"] == i]
            print("%s（%s）" % (e, rec[i]["name"]), file=sys.stderr)
            if len(failed) >= 5 and len(failed) == n + 1:   # 全部だめなら待ち続けない
                rest = set(sorted(store)[n + 1:])
                failed += rest
                reviews += [r for r in old["reviews"] if r["a"] in rest]
                break
    reviews.sort(key=lambda r: (r["d"], r["a"]), reverse=True)

    data = {"updated": now.strftime("%Y-%m-%dT%H:%M:%S+09:00"), "reviewsFailed": len(failed), "days": days,
            "apps": sorted(rec.values(), key=lambda a: a["id"]), "reviews": reviews}
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(OUT)
    total = sum(a["counts"][at] for a in rec.values() if a["live"])
    print("%s：%d本・評価 %d件・レビュー %d件%s" % (today, len(store), total, len(reviews),
          "・レビューを取れなかったアプリ %d本" % len(failed) if failed else ""))


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        print("失敗: %s" % e, file=sys.stderr)
        sys.exit(1)
