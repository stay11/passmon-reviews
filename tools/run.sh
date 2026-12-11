#!/bin/bash
# 評価数・レビュー・検索順位を集めて、公開ページへ送る。全部で15分ほどかかる。
# launchd（com.rsoejima.passmon-reviews）から毎日 7:00・12:30・21:00 とログイン時に動く。
# 同じ日のうちは、その日の記録を新しい数字に置き換える。21:00 の数字がその日の確定になる。
set -u
export LC_ALL=en_US.UTF-8
cd "$(dirname "$0")/.." || exit 1
RETRY_WAIT="${RETRY_WAIT:-60}"
export RETRY_WAIT

log() { echo "$(date '+%F %T') $1"; }
fail() {
  log "失敗: $1"
  osascript -e "display notification \"$1\" with title \"アプリの評価とレビュー\""
  exit 1
}

out=$(/usr/bin/python3 tools/collect.py 2>&1); code=$?
log "$out"
[ "$code" = "0" ] || fail "評価数を集められませんでした（次の回でやり直します）"

git add data.json || fail "git add に失敗しました"
git diff --cached --quiet || git commit -q -m "記録 $(date "+%F %H:%M")" || fail "コミットに失敗しました"
[ "$(git rev-list --count origin/main..HEAD)" = "0" ] && exit 0

for attempt in 1 2 3; do
  if git push -q origin main; then log "送信しました"; exit 0; fi
  [ "$attempt" -lt 3 ] && sleep "$RETRY_WAIT"
done
fail "送信できませんでした（次の回でまとめて送ります）"
