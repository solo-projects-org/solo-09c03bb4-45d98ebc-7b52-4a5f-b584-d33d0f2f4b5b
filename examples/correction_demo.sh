#!/usr/bin/env bash
# 连续更正与旧版出证示例(仅用 curl;复核用标准库 python3 拼装请求)。
#
# 场景:磅房 weighhouse-01 对某个 UTC 日(运行时自动取唯一日期,可用
# WF_DEMO_DAY 覆盖)连续三次整批发布——
#   v1 首发;v2 只改一张磅单净重并补录一张;v3 把一张磅单从 23:59 挪到 12:00
#   (日末总量抵消,但中途累计值变化,树根随之改变)。
# 随后对同一时窗分别取 v1(旧版)与最新版出证,并逐版在线复核。
#
# 用法: bash examples/correction_demo.sh [BASE]
#
# 每次运行使用唯一的 UTC 日(WF_DEMO_DAY,默认带时间戳),保证该 (磅房, 日)
# 从 v1 开始演示,与服务上既有的其他数据互不影响。
set -euo pipefail

BASE="${1:-http://127.0.0.1:8000}"
WH="weighhouse-01"
STAMP="$(date -u +%Y%m%d%H%M%S)"
# 演示日须为合法 UTC 日期:默认取 2026 年内由时间戳派生的唯一日期,
# 保证该 (磅房, 日) 从 v1 开始;也可用 WF_DEMO_DAY=YYYY-MM-DD 固定。
DAY="${WF_DEMO_DAY:-$(python3 -c "import datetime; print((datetime.date(2026,1,1)+datetime.timedelta(days=${STAMP} % 300)).isoformat())")}"
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="${HERE}/out/correction"
mkdir -p "$OUT"

# 载荷里的 weighed_at 固定为 2026-11-29,需按演示日改写后再提交
make_payload() {  # $1=源文件 $2=目标文件
  python3 - "$1" "$2" "$DAY" <<'PY'
import json, sys
src, dst, day = sys.argv[1:4]
doc = json.load(open(src, encoding="utf-8"))
for slip in doc["slips"]:
    slip["weighed_at"] = day + slip["weighed_at"][10:]
json.dump(doc, open(dst, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
PY
}

post_batch() {  # $1 = 载荷文件
  local tmp="$OUT/$(basename "$1")"
  make_payload "$1" "$tmp"
  curl -sS -X POST \
    "${BASE}/api/weighhouses/${WH}/days/${DAY}/batches" \
    -H 'Content-Type: application/json' -d @"$tmp"
}

get_window() {  # $1=start $2=end $3=版本(可空=最新)
  local url="${BASE}/api/weighhouses/${WH}/days/${DAY}/window?start=$1&end=$2"
  if [ -n "${3:-}" ]; then url="${url}&version=$3"; fi
  curl -sS "$url"
}

echo "== 1) v1 首发 =="
R1="$(post_batch "${HERE}/correction_v1.json")"
echo "$R1" | python3 -m json.tool
echo "$R1" > "$OUT/receipt_v1.json"

echo
echo "== 2) v2 连续更正:WB-0002 净重 9870 -> 9000,补录 WB-0006 =="
R2="$(post_batch "${HERE}/correction_v2.json")"
echo "$R2" | python3 -m json.tool
echo "$R2" > "$OUT/receipt_v2.json"

echo
echo "== 3) v3 连续更正:WB-0005 由 23:59 挪到 12:00(日末总量不变,中途变化) =="
R3="$(post_batch "${HERE}/correction_v3.json")"
echo "$R3" | python3 -m json.tool
echo "$R3" > "$OUT/receipt_v3.json"

echo
echo "== 4) 全部版本回执 =="
curl -sS "${BASE}/api/weighhouses/${WH}/days/${DAY}/receipts" \
  | python3 -m json.tool

echo
echo "== 5) 旧版 v1 出证 [08:00,11:00)(缓存未命中时按原法重建,格式不变) =="
W_OLD="$(get_window 08:00 11:00 1)"
echo "$W_OLD" | python3 -c "import json,sys; d=json.load(sys.stdin); d['proof']='...'; print(json.dumps(d, ensure_ascii=False, indent=2))"
echo "$W_OLD" > "$OUT/window_v1.json"

echo
echo "== 6) 最新版 v3 同窗口出证(命中进程缓存) =="
W_NEW="$(get_window 08:00 11:00)"
echo "$W_NEW" | python3 -c "import json,sys; d=json.load(sys.stdin); d['proof']='...'; print(json.dumps(d, ensure_ascii=False, indent=2))"
echo "$W_NEW" > "$OUT/window_v3.json"

echo
echo "== 7) 逐版在线复核(v1 旧凭证 + v3 新凭证均须 valid) =="
for v in 1 2 3; do
  WV="$(get_window 08:00 11:00 "$v")"
  echo "$WV" > "$OUT/window_v${v}.json"
  python3 - "$OUT/receipt_v${v}.json" "$OUT/window_v${v}.json" "$BASE" <<'PY'
import json, sys, urllib.request
receipt = json.load(open(sys.argv[1], encoding="utf-8"))
window = json.load(open(sys.argv[2], encoding="utf-8"))
base = sys.argv[3]
body = {
    "receipt": {k: receipt[k] for k in
                ("weighhouse", "day", "version", "digest")},
    "window": window["window"],
    "trip_count": window["trip_count"],
    "net_kg": window["net_kg"],
    "proof": window["proof"],
}
req = urllib.request.Request(
    base + "/api/verify", method="POST",
    data=json.dumps(body).encode(),
    headers={"Content-Type": "application/json"})
with urllib.request.urlopen(req) as resp:
    result = json.loads(resp.read())
print(f"v{receipt['version']} 复核: valid={result['valid']} "
      f"车次={result['computed'].get('trip_count')} "
      f"净重={result['computed'].get('net_kg')}")
if not result["valid"]:
    sys.exit(1)
PY
done

echo
echo "== 8) 离线复核 v1 旧版凭证(无需服务端在线即可运行) =="
python3 "$(dirname "$0")/../scripts/verify_proof.py" \
  --receipt "$OUT/receipt_v1.json" --proof "$OUT/window_v1.json"

echo
echo "全部产物已写入 $OUT/"
