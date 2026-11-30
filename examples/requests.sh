#!/usr/bin/env bash
# 端到端试跑脚本:登记 → 试算 → 用图下线签发被退回 → 重新试算(减图)→ 签发
# → 退回方案恢复 → 无解示例 → 标签归并(聚合 / 旧标签 / 链式归并 / 方案退回 /
# 已签发历史快照 / 失败回滚)。
# 依赖:curl、jq。服务地址用 BASE 环境变量覆盖,默认 http://localhost:8000。
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
GRID_NAME="field-$(date +%s)"

say() { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }

# 发起请求并打印 JSON 响应与 HTTP 状态码;响应体写入全局变量 RESP,状态码写入 CODE
req() {
  local method="$1" path="$2" body="${3:-}" out
  if [ -n "$body" ]; then
    out=$(curl -sS -w $'\n%{http_code}' -X "$method" "$BASE$path" \
      -H 'Content-Type: application/json' -d "$body")
  else
    out=$(curl -sS -w $'\n%{http_code}' -X "$method" "$BASE$path")
  fi
  CODE=$(echo "$out" | tail -n1)
  RESP=$(echo "$out" | sed '$d')
  echo "$RESP" | jq .
  echo "→ HTTP $CODE"
}

say "0. 健康检查 GET /health"
req GET /health

say "1. 建网格 POST /grids"
req POST /grids "{\"name\": \"$GRID_NAME\"}"
GRID=$(echo "$RESP" | jq -r .id)

say "2. 登记曝光 POST /grids/$GRID/exposures"
req POST "/grids/$GRID/exposures" '{"labels": ["E1", "E2", "E3"]}'

say "3. 登记原片与旧叠加图 POST /grids/$GRID/images"
req POST "/grids/$GRID/images" '{"name": "orig-e1", "kind": "original", "weights": {"E1": 1}}'
req POST "/grids/$GRID/images" '{"name": "orig-e2", "kind": "original", "weights": {"E2": 1}}'
req POST "/grids/$GRID/images" '{"name": "orig-e3", "kind": "original", "weights": {"E3": 1}}'
req POST "/grids/$GRID/images" '{"name": "stack-old", "kind": "stack", "weights": {"E1": 1, "E2": 1, "E3": 1}}'
OLD=$(echo "$RESP" | jq -r .id)

say "4. 试算:旧图剔除坏曝光 E2 POST /grids/$GRID/reconstructions"
req POST "/grids/$GRID/reconstructions" "{\"old_image_id\": $OLD, \"bad_exposures\": [\"E2\"]}"
PLAN=$(echo "$RESP" | jq -r .id)

say "5. 用图 orig-e1 下线 PATCH /images/{id}"
USED=$(curl -sS "$BASE/plans/$PLAN" | jq -r '.terms[0].image_id')
req PATCH "/images/$USED" '{"readable": false}'

say "6. 签发方案 POST /plans/$PLAN/issue(用图已下线,预期 409 退回重算)"
req POST "/plans/$PLAN/issue"

say "7. 重新试算(预期改用减图:stack-old - orig-e2)"
req POST "/grids/$GRID/reconstructions" "{\"old_image_id\": $OLD, \"bad_exposures\": [\"E2\"]}"
PLAN2=$(echo "$RESP" | jq -r .id)

say "8. 签发新方案(无关图 orig-e1 已下线,预期仍 200)"
req POST "/plans/$PLAN2/issue"

say "9. orig-e1 重新上线后签发原方案(退回的方案可恢复,预期 200)"
req PATCH "/images/$USED" '{"readable": true}'
req POST "/plans/$PLAN/issue"

say "10. 无解示例:含 E1 的图全部下线后试算(预期 422 无法重建)"
req PATCH "/images/$USED" '{"readable": false}'
req PATCH "/images/$OLD" '{"readable": false}'
req POST "/grids/$GRID/reconstructions" "{\"old_image_id\": $OLD, \"bad_exposures\": [\"E2\"]}"
req PATCH "/images/$USED" '{"readable": true}'
req PATCH "/images/$OLD" '{"readable": true}'

# ============================================================ 标签归并演示
say "11. 标签归并场景:另建网格,演示同一曝光的两批标签 A/B"
req POST /grids "{\"name\": \"$GRID_NAME-merge\"}"
MG=$(echo "$RESP" | jq -r .id)
req POST "/grids/$MG/exposures" '{"labels": ["A", "B", "C", "D"]}'
# 图 img-x:A=2、B=1(归并后应聚合成 A=3);图 cancel:A=1、B=-1(零和省略)
req POST "/grids/$MG/images" '{"name": "img-x", "kind": "stack", "weights": {"A": 2, "B": 1, "C": 4}}'
IMGX=$(echo "$RESP" | jq -r .id)
req POST "/grids/$MG/images" '{"name": "cancel", "kind": "stack", "weights": {"A": 1, "B": -1}}'
CANCEL=$(echo "$RESP" | jq -r .id)
req POST "/grids/$MG/images" '{"name": "orig-c", "kind": "original", "weights": {"C": 1}}'
req POST "/grids/$MG/images" '{"name": "old", "kind": "stack", "readable": false, "weights": {"A": 5, "C": 2}}'

say "12. 试算一个未签发方案(归并后应被退回)"
req POST "/grids/$MG/reconstructions" "{\"old_image_id\": $(curl -sS "$BASE/grids/$MG/images" | jq '.images[] | select(.name=="old") | .id'), \"bad_exposures\": [\"C\"]}"
STALE_PLAN=$(echo "$RESP" | jq -r .id)

say "13. 再试算一个并签发(归并后应保留试算时标签快照)"
req POST "/grids/$MG/reconstructions" "{\"old_image_id\": $(curl -sS "$BASE/grids/$MG/images" | jq '.images[] | select(.name=="old") | .id'), \"bad_exposures\": [\"A\"]}"
ISSUED_PLAN=$(echo "$RESP" | jq -r .id)
req POST "/plans/$ISSUED_PLAN/issue"

say "14. 归并 B → A:POST /grids/$MG/label-merges(权重相加、省略零和、图号沿用)"
req POST "/grids/$MG/label-merges" '{"keep_label": "A", "merge_labels": ["B"]}'
echo "  invalidated_plan_ids 应含未签发方案 $STALE_PLAN,不含已签发方案 $ISSUED_PLAN"

say "15. 查图验证聚合结果 GET /images/{id}(img-x: A=3,C=4;cancel: 空)"
req GET "/images/$IMGX"
req GET "/images/$CANCEL"

say "16. 旧标签 B 仍可登记新图(与 A 同曝光,权重相加)"
req POST "/grids/$MG/images" '{"name": "late", "kind": "original", "weights": {"B": 2, "A": 3}}'

say "17. 未签发方案已退回:GET /plans/$STALE_PLAN 与签发(预期 409 label_merged)"
req GET "/plans/$STALE_PLAN"
req POST "/plans/$STALE_PLAN/issue"

say "18. 已签发方案保留试算时标签与目标权重 GET /plans/$ISSUED_PLAN"
req GET "/plans/$ISSUED_PLAN"

say "19. 按归并后目录重新试算(坏曝光可用旧标签 B 指代,快照写保留标签 A)"
req POST "/grids/$MG/reconstructions" "{\"old_image_id\": $(curl -sS "$BASE/grids/$MG/images" | jq '.images[] | select(.name=="old") | .id'), \"bad_exposures\": [\"B\"]}"

say "20. 链式归并 D → C,再 C → A(多次归并后旧标签都指向最终保留标签 A)"
req POST "/grids/$MG/label-merges" '{"keep_label": "C", "merge_labels": ["D"]}'
req POST "/grids/$MG/label-merges" '{"keep_label": "A", "merge_labels": ["C"]}'
req GET "/grids/$MG/exposures"

say "21. 归并失败整体回滚(引用未登记标签 GHOST,预期 404,目录与方案不变)"
req POST "/grids/$MG/label-merges" '{"keep_label": "A", "merge_labels": ["GHOST"]}'
req GET "/grids/$MG/images"

say "22. 幂等:把已是 A 别名的 B 再次并入(空操作,不退回方案)"
req POST "/grids/$MG/label-merges" '{"keep_label": "A", "merge_labels": ["B"]}'

say "试跑完成"
