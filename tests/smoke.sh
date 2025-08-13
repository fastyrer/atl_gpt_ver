#!/usr/bin/env bash
set -euo pipefail

# Требуются curl и jq
for c in curl jq; do command -v "$c" >/dev/null || { echo "Missing $c"; exit 1; }; done

API_BASE="${API_BASE:-http://localhost:8000}"

# Настрой переменные окружения:
#   export ADMIN_TG_ID=1350467937
#   export TEST_TG_ID=215401291
#   export TEST_DEPT_SLUG=kusto
#   export TEST_CHANNEL_ID=-1002624479115   # опционально
ADMIN_TG_ID="${ADMIN_TG_ID:-}"
TEST_TG_ID="${TEST_TG_ID:-$ADMIN_TG_ID}"
TEST_DEPT_SLUG="${TEST_DEPT_SLUG:-kusto}"
TEST_CHANNEL_ID="${TEST_CHANNEL_ID:-}"

if [[ -z "$ADMIN_TG_ID" ]]; then echo "Set ADMIN_TG_ID"; exit 1; fi
if [[ -z "$TEST_TG_ID" ]]; then echo "Set TEST_TG_ID"; exit 1; fi

# Один временный файл для тела ответа
BODY="$(mktemp -t smoke.XXXXXX)"
trap 'rm -f "$BODY"' EXIT
STATUS=0

req() {
  local method="$1"; shift
  local path="$1"; shift
  local data="${1:-}"; shift || true
  local admin="${1:-no}"

  local headers=(-H "Content-Type: application/json")
  if [[ "$admin" == "yes" ]]; then
    headers+=(-H "X-Admin-Id: $ADMIN_TG_ID")
  fi

  STATUS=$(curl -sS -w "%{http_code}" -o "$BODY" -X "$method" "${headers[@]}" \
      ${data:+-d "$data"} "$API_BASE$path")
}

ok()      { jq -e '.ok == true' "$BODY" >/dev/null 2>&1; }
getv()    { jq -r "$1" "$BODY"; }
assert()  { [[ "$STATUS" == "$1" ]] || { echo "FAIL: expected $1, got $STATUS"; echo "--- Body ---"; cat "$BODY"; exit 1; }; }
step()    { echo; echo "==> $*"; }

# Случайный номер телефона: 11 цифр, начинается с 7
RND=$((RANDOM%9000+1000))       # 4 цифры
TEST_PHONE="7${RND}654321"      # 1 + 4 + 6 = 11

# 1) Health
step "Health"
req GET "/api/health"
assert 200
jq -e '.status=="ok"' "$BODY" >/dev/null || { echo "FAIL /api/health"; cat "$BODY"; exit 1; }
echo "PASS /api/health"

# 2) Departments
step "Departments"
req GET "/api/departments"
assert 200
DEPT_ID=$(jq -r --arg s "$TEST_DEPT_SLUG" '[.[] | select(.slug==$s)][0].id // empty' "$BODY")
[[ -n "$DEPT_ID" ]] || { echo "FAIL: dept $TEST_DEPT_SLUG not found"; exit 1; }
echo "PASS: found $TEST_DEPT_SLUG (id=$DEPT_ID)"

# 3) Admin: add/update user
step "Admin: add user phone=$TEST_PHONE to dept=$TEST_DEPT_SLUG"
req POST "/api/admin/users" "{\"phone_number\":\"$TEST_PHONE\",\"department_slug\":\"$TEST_DEPT_SLUG\",\"role\":\"user\"}" yes
assert 200; ok || { echo "FAIL add user"; cat "$BODY"; exit 1; }
USER_ID=$(getv '.id')
echo "USER_ID=$USER_ID"

# 4) Public: users.check (link telegram_id)
step "User check (link telegram_id=$TEST_TG_ID)"
req POST "/api/users/check" "{\"telegram_id\":$TEST_TG_ID,\"phone_number\":\"+$TEST_PHONE\"}"
assert 200
RET_UID=$(getv '.user_id')
RET_DID=$(getv '.department_id')
[[ "$RET_UID" == "$USER_ID" ]] || { echo "FAIL: user_id mismatch"; cat "$BODY"; exit 1; }
echo "PASS: users.check linked telegram_id; department_id=$RET_DID"

# 5) Public: by_telegram
step "User by telegram ($TEST_TG_ID)"
req GET "/api/users/by_telegram/$TEST_TG_ID"
assert 200
BT_UID=$(getv '.user_id')
[[ "$BT_UID" == "$USER_ID" ]] || { echo "FAIL: by_telegram wrong user"; cat "$BODY"; exit 1; }
echo "PASS: by_telegram"

# 6) Admin: set department channel (если указан TEST_CHANNEL_ID)
if [[ -n "$TEST_CHANNEL_ID" ]]; then
  step "Admin: set channel_id for $TEST_DEPT_SLUG = $TEST_CHANNEL_ID"
  req PATCH "/api/admin/departments/$TEST_DEPT_SLUG" "{\"tg_channel_id\":$TEST_CHANNEL_ID}" yes
  assert 200; ok || { echo "FAIL set channel"; cat "$BODY"; exit 1; }
  echo "PASS: channel set"

  step "Verify departments returns channel_id"
  req GET "/api/departments"
  assert 200
  CID=$(jq -r --arg s "$TEST_DEPT_SLUG" '[.[] | select(.slug==$s)][0].tg_channel_id // empty' "$BODY")
  [[ "$CID" == "$TEST_CHANNEL_ID" ]] || { echo "FAIL: channel mismatch ($CID)"; exit 1; }
  echo "PASS: channel verified"
fi

# 7) Reports: create
step "Create report"
req POST "/api/reports" "{\"user_id\":$USER_ID,\"department_id\":$RET_DID,\"type\":\"file_report\",\"payload\":{\"smoke\":true},\"source_message_id\":0}"
assert 200; ok || { echo "FAIL create report"; cat "$BODY"; exit 1; }
RID=$(getv '.id')
echo "PASS: report id=$RID"

# 8) Admin: get user
step "Admin: get user $USER_ID"
req GET "/api/admin/users/$USER_ID" "" yes
assert 200
jq -e --argjson id "$USER_ID" '.id==$id' "$BODY" >/dev/null || { echo "FAIL admin get user"; cat "$BODY"; exit 1; }
echo "PASS: admin get user"

# 9) Admin: delete user by phone
step "Admin: delete user by phone"
req DELETE "/api/admin/users/by_phone?phone=$TEST_PHONE" "" yes
assert 200; ok || { echo "FAIL delete user"; cat "$BODY"; exit 1; }
echo "PASS: user deleted"

# 10) by_telegram -> 404
step "by_telegram after delete (expect 404)"
req GET "/api/users/by_telegram/$TEST_TG_ID"
[[ "$STATUS" == "404" ]] || { echo "FAIL: expected 404, got $STATUS"; cat "$BODY"; exit 1; }
echo "PASS: by_telegram 404 after delete"

echo
echo "All smoke tests passed ✅"