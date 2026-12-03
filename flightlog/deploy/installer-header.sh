#!/bin/bash
# 비행기록 서비스 설치 파일 (@VERSION@). 프로그램이 이 파일 뒤쪽에 들어 있다.
#   설치:        sudo bash flightlog-setup.run
#   풀기만 하기:  bash flightlog-setup.run --extract <폴더>
set -euo pipefail
export LC_ALL=C

SHA256=@SHA256@

case "${1:-}" in
    "")
        MODE=install
        ;;
    --extract)
        MODE=extract
        DEST=${2:-}
        if [ -z "$DEST" ]; then
            echo "풀 폴더를 적어야 합니다: bash $0 --extract <폴더>" >&2
            exit 1
        fi
        ;;
    *)
        echo "비행기록 서비스 설치 파일 (@VERSION@)"
        echo "  설치:        sudo bash $0"
        echo "  풀기만 하기:  bash $0 --extract <폴더>"
        [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]
        exit
        ;;
esac

if [ "$MODE" = install ] && [ "$(id -u)" != 0 ]; then
    echo "root로 실행해야 합니다: sudo bash $0" >&2
    exit 1
fi

START=$(awk '/^__PAYLOAD__$/ { print NR + 1; exit }' "$0")
if [ "$(tail -n +"$START" "$0" | sha256sum | cut -d' ' -f1)" != "$SHA256" ]; then
    echo "설치 파일이 손상되었습니다. 다시 받아야 합니다 (FTP로 옮겼다면 binary 모드로)." >&2
    exit 1
fi

if [ "$MODE" = extract ]; then
    mkdir -p "$DEST"
    tail -n +"$START" "$0" | tar -xz --no-same-owner -C "$DEST"
    echo "풀었습니다: $DEST/flightlog-server"
    exit 0
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
tail -n +"$START" "$0" | tar -xz --no-same-owner -C "$WORK"
bash "$WORK/flightlog-server/flightlog/deploy/install.sh"
exit 0
__PAYLOAD__
