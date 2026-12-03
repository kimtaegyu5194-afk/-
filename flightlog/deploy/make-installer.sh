#!/bin/bash
# 설치 파일 하나(flightlog-setup.run)를 만든다:  bash flightlog/deploy/make-installer.sh [출력 파일]
# 프로그램과 문서를 묶어 installer-header.sh 뒤에 붙인다. 테스트와 샘플 기록은 넣지 않는다.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(dirname "$(dirname "$HERE")")   # flightlog/ 와 docs/ 가 있는 폴더
OUT=${1:-flightlog-setup.run}
VERSION=$(date +%Y-%m-%d)

PAYLOAD=$(mktemp)
trap 'rm -f "$PAYLOAD"' EXIT
tar -cz -C "$ROOT" --owner=0 --group=0 \
    --exclude=flightlog/tests --exclude=.venv --exclude=__pycache__ --exclude=.pytest_cache \
    --transform 's,^,flightlog-server/,' \
    flightlog docs/flightlog > "$PAYLOAD"
SHA256=$(sha256sum "$PAYLOAD" | cut -d' ' -f1)

sed -e "s/@SHA256@/$SHA256/" -e "s/@VERSION@/$VERSION/" "$HERE/installer-header.sh" > "$OUT"
cat "$PAYLOAD" >> "$OUT"
echo "만들었습니다: $OUT ($(stat -c %s "$OUT") 바이트)"
