#!/usr/bin/env python3
"""自分の全アプリの評価数・レビュー・検索順位を集めて data.json に1日1件ずつ記録する。

1日に何度動かしてもよい。同じ日のうちは、その日の記録を新しい数字に置き換える（最後に集めた数字がその日の確定）。

    python3 tools/collect.py           # 集める。2時間以内に集めていれば、取れなかったものだけ
    python3 tools/collect.py --force   # 2時間以内でも全部取り直す

- 評価数と平均：App Store の公開情報（iTunes Lookup API・日本）。必ずアプリの ID を並べて問い合わせる
  - 開発者の ID でまとめて取ると、評価数が古いまま返る（2026-12-12 に3本が1件ずつ古かった。ID で取ると Web 版 App Store と一致）
  - 開発者の ID での問い合わせは、アプリの一覧を知るためだけに使う
- レビューの本文と返信：App Store Connect API（~/scripts/asc_api.py の認証を借りる。鍵はこのフォルダに置かない）
- 検索順位：iTunes Search API（日本・iPhone アプリ・上から200本）。調べる言葉は tools/keywords.tsv
  - lang=ja_jp を必ず付ける。付けないと同じ言葉でも順位が毎回変わる（2026-12-11 に4回ずつ試して確認）
- 過去の評価数と順位は後から取れないので、data.json の counts / avgs / ranks は消さないこと
- レビューを書いた人のニックネームは保存しない
"""
import json
import os
import re
import sys
import time
import unicodedata
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEVELOPER_ID = 1584980968
JST = timezone(timedelta(hours=9))
OUT = Path(__file__).resolve().parent.parent / "data.json"
WORDS = Path(__file__).resolve().parent / "keywords.tsv"
FRESH = timedelta(hours=2)   # ログイン時の実行が、決まった時刻の直後に重なったときは集め直さない
SEARCH_GAP = 3.3   # App Store の検索は1分に20回ほどまで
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
    """今 App Store にある自分のアプリを全部。数字は ID を並べた問い合わせのものを使う"""
    listed = {a["trackId"]: a for a in retry(lambda: lookup("id=%d&entity=software" % DEVELOPER_ID), "アプリの一覧の取得")}
    ids = sorted(set(listed) | set(known))
    apps = {}
    for n in range(0, len(ids), 50):
        part = ",".join(map(str, ids[n:n + 50]))
        for a in retry(lambda: lookup("id=" + part), "評価数の取得"):
            apps[a["trackId"]] = a
    # ID で返らなかったものだけ、一覧の数字で補う
    for i, a in listed.items():
        apps.setdefault(i, a)
    return apps


def fetch_reviews(app_id):
    sys.path.insert(0, os.path.expanduser("~/scripts"))
    import asc_api
    rows, extra = asc_api.get_all("/v1/apps/%d/customerReviews" % app_id, {
        "limit": "200", "sort": "-createdDate", "include": "response",
        "fields[customerReviews]": "rating,title,body,createdDate,territory,response",
        "fields[customerReviewResponses]": "responseBody,lastModifiedDate,state"})
    replies = {x["id"]: x["attributes"] for x in extra if x["type"] == "customerReviewResponses"}
    out = []
    for r in rows:
        x = r["attributes"]
        one = {"a": app_id, "d": jst_day(x["createdDate"]), "s": x["rating"],
               "t": (x.get("title") or "").strip(), "b": (x.get("body") or "").strip(),
               "c": x.get("territory") or ""}
        ref = ((r.get("relationships") or {}).get("response") or {}).get("data")
        rep = replies.get(ref["id"]) if ref else None
        if rep:
            one["r"] = (rep.get("responseBody") or "").strip()
            one["rd"] = jst_day(rep["lastModifiedDate"]) if rep.get("lastModifiedDate") else ""
            if rep.get("state") == "PENDING_PUBLISH":
                one["rp"] = 1   # 返信は送ったが、App Store にはまだ出ていない
        out.append(one)
    return out


def jst_day(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(JST).strftime("%Y-%m-%d")


def read_words():
    words = {}
    for n, line in enumerate(WORDS.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        cols = line.split("\t")
        if len(cols) < 3 or not cols[0].strip().isdigit():
            raise RuntimeError("keywords.tsv の %d 行目を読めません" % n)
        words[int(cols[0])] = list(dict.fromkeys(w.strip() for w in cols[2].split("、") if w.strip()))
    return words


def search(word):
    url = "https://itunes.apple.com/search?" + urllib.parse.urlencode(
        {"term": word, "country": "jp", "entity": "software", "limit": 200, "lang": "ja_jp"})
    with urllib.request.urlopen(url, timeout=30) as r:
        ids = [x.get("trackId") for x in json.load(r)["results"]]
    if not ids:
        raise RuntimeError("検索結果が空です")
    return ids


def save(data):
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    tmp.replace(OUT)


def step_store(data, now):
    days, rec = data["days"], {a["id"]: a for a in data["apps"]}
    today = now.strftime("%Y-%m-%d")
    live_before = sum(a["live"] for a in data["apps"])
    store = fetch_store(set(rec))
    if not store or len(store) < live_before * 0.7:
        # App Store 側の不調で少なく返ったときに、欠けた記録を残さない
        raise RuntimeError("アプリが少なすぎます（前回 %d 本 → 今回 %d 本）" % (live_before, len(store)))
    if today not in days:
        days.append(today)
        for a in rec.values():
            a["counts"].append(None)
            a["avgs"].append(None)
        for k in data["ranks"]:
            k["r"].append(None)
    at = days.index(today)
    for i, s in store.items():
        name = nfkc(s["trackName"])
        a = rec.setdefault(i, {"id": i, "counts": [None] * len(days), "avgs": [None] * len(days)})
        if a.get("g") != "p":   # 一度パスモンに入ったものは、名前が変わってもパスモンのまま
            a["g"] = "p" if is_passmon(name) else "o"
        a["name"] = display_name(name)
        a["icon"] = s.get("artworkUrl100", "").replace("100x100bb", "120x120bb")
        a["version"] = s.get("version", "")
        a["counts"][at] = s.get("userRatingCount", 0)
        a["avgs"][at] = round(s.get("averageUserRating", 0), 2)
    for a in rec.values():
        a["live"] = a["id"] in store
    data["apps"] = sorted(rec.values(), key=lambda a: a["id"])
    data["updated"] = now.strftime("%Y-%m-%dT%H:%M:%S+09:00")


def step_reviews(data):
    # 取れなかったアプリは前回の分を残す
    live = [a for a in data["apps"] if a["live"]]
    old, reviews, failed = data["reviews"], [], set()
    for n, a in enumerate(live):
        if len(failed) >= 5 and len(failed) == n:   # 最初から全部だめなら待ち続けない
            failed.add(a["id"])
        else:
            try:
                reviews += retry(lambda: fetch_reviews(a["id"]), "レビューの取得", times=3 if n == 0 else 2)
                continue
            except RuntimeError as e:
                failed.add(a["id"])
                print("%s（%s）" % (e, a["name"]), file=sys.stderr)
        reviews += [r for r in old if r["a"] == a["id"]]
    data["reviews"] = sorted(reviews, key=lambda r: (r["d"], r["a"]), reverse=True)
    data["reviewsFailed"] = len(failed)


def sync_words(data):
    """keywords.tsv に合わせる。消した言葉は、順位の記録を残したまま表示だけ止める"""
    words, rows = read_words(), {(k["a"], k["w"]): k for k in data["ranks"]}
    for k in data["ranks"]:
        k["on"] = False
    for a in data["apps"]:
        if not a["live"]:
            continue
        if a["id"] not in words:
            print("言葉が未設定（tools/keywords.tsv に足す）: %d %s" % (a["id"], a["name"]))
        for w in words.get(a["id"], []):
            k = rows.get((a["id"], w))
            if not k:
                k = {"a": a["id"], "w": w, "r": [None] * len(data["days"])}
                data["ranks"].append(k)
            k["on"] = True


def step_ranks(data, at, force):
    """順位：1〜200、200本の中に無ければ 0、調べられなかったら None（その日にもう取れていれば前の数字のまま）"""
    todo = {}
    for k in data["ranks"]:
        if k["on"] and (force or k["r"][at] is None):
            todo.setdefault(k["w"], []).append(k)
    failed = 0
    for n, (w, rows) in enumerate(todo.items()):
        if n:
            time.sleep(SEARCH_GAP)
        try:
            ids = retry(lambda: search(w), "「%s」の検索" % w, times=3)
        except RuntimeError as e:
            print(e, file=sys.stderr)
            failed += 1
            if failed >= 3:   # 続けて断られているなら、次の回に回す
                print("検索順位の残りは次の回で調べます", file=sys.stderr)
                break
            continue
        for k in rows:
            k["r"][at] = ids.index(k["a"]) + 1 if k["a"] in ids else 0


def main():
    force = "--force" in sys.argv
    now = datetime.now(JST)
    today = now.strftime("%Y-%m-%d")
    data = {"updated": "", "reviewsFailed": 0, "days": [], "apps": [], "reviews": [], "ranks": []}
    if OUT.exists():
        data.update(json.loads(OUT.read_text(encoding="utf-8")))
    new = force or today not in data["days"] or now - datetime.fromisoformat(data["updated"]) >= FRESH
    if new:
        step_store(data, now)
    at = data["days"].index(today)
    if new or data["reviewsFailed"]:
        step_reviews(data)
    sync_words(data)
    save(data)   # 順位は数分かかるので、ここまでを先に残す
    step_ranks(data, at, new)
    save(data)
    live = [a for a in data["apps"] if a["live"]]
    on = [k for k in data["ranks"] if k["on"]]
    print("%s：%d本・評価 %d件・レビュー %d件（取れなかったアプリ %d本）・検索順位 %d組（未取得 %d組）" % (
        today, len(live), sum(a["counts"][at] or 0 for a in live), len(data["reviews"]), data["reviewsFailed"],
        len(on), sum(k["r"][at] is None for k in on)))


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as e:
        print("失敗: %s" % e, file=sys.stderr)
        sys.exit(1)
