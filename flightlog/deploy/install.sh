#!/bin/bash
# 비행기록 서비스를 리눅스 서버에 설치하거나 새 버전으로 바꾼다.
# 묶음을 푼 폴더에서 root로 실행한다:  sudo bash flightlog/deploy/install.sh
# 다시 실행해도 된다. 설정 파일(/etc/flightlog/flightlog.env)과 저장된 기록은 건드리지 않는다.
set -euo pipefail
umask 022   # root의 umask가 좁아도 flightlog 계정이 프로그램을 읽을 수 있게 한다

APP=/opt/flightlog
DATA=/var/lib/flightlog
CONF=/etc/flightlog
HERE=$(cd "$(dirname "$0")" && pwd)
SOURCE=$(dirname "$HERE")   # 묶음 안의 flightlog 폴더

if [ "$(id -u)" != 0 ]; then
    echo "root로 실행해야 합니다: sudo bash $0" >&2
    exit 1
fi
if [ ! -f "$SOURCE/app.py" ] || [ ! -f "$SOURCE/requirements.txt" ]; then
    echo "묶음 안의 flightlog 폴더를 찾지 못했습니다: $SOURCE" >&2
    echo "묶음을 푼 그대로 두고 실행해야 합니다: sudo bash flightlog/deploy/install.sh" >&2
    exit 1
fi
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
    echo "Python 3.11 이상이 필요합니다. 지금: $(python3 --version 2>&1)" >&2
    exit 1
fi
if ! python3 -c 'import venv, ensurepip' 2>/dev/null; then
    echo "python3-venv 패키지가 필요합니다 (Ubuntu/Debian: apt install python3-venv)" >&2
    exit 1
fi

echo "1/5 계정과 폴더"
id flightlog >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin flightlog
install -d -o root -g root -m 755 "$APP"
install -d -o root -g flightlog -m 750 "$CONF"
install -d -o flightlog -g flightlog -m 750 "$DATA" "$DATA/ulog" "$DATA/tmp"

echo "2/5 파이썬 패키지 설치 (인터넷 연결이 필요합니다)"
# 패키지 설치가 실패하면 여기서 멈춘다. 돌고 있는 프로그램은 아직 바꾸지 않았다.
[ -x "$APP/.venv/bin/python" ] || python3 -m venv "$APP/.venv"
"$APP/.venv/bin/pip" install --quiet --disable-pip-version-check -r "$SOURCE/requirements.txt"

echo "3/5 프로그램 복사 ($APP/flightlog)"
rm -rf "$APP/flightlog.new"
cp -r "$SOURCE" "$APP/flightlog.new"
rm -rf "$APP/flightlog.new/tests" "$APP/flightlog.new/.venv" "$APP/flightlog.new/__pycache__"
rm -rf "$APP/flightlog"
mv "$APP/flightlog.new" "$APP/flightlog"

echo "4/5 설정 파일"
if [ -f "$CONF/flightlog.env" ]; then
    echo "    $CONF/flightlog.env 가 이미 있어 그대로 둡니다"
else
    install -o root -g flightlog -m 640 "$HERE/flightlog.env.example" "$CONF/flightlog.env"
    echo "    $CONF/flightlog.env 를 만들었습니다"
fi

echo "5/5 서비스 등록"
if [ -d /run/systemd/system ]; then
    install -o root -g root -m 644 "$HERE/flightlog.service" /etc/systemd/system/flightlog.service
    systemctl daemon-reload
    systemctl enable flightlog >/dev/null
    systemctl restart flightlog
    sleep 2
    systemctl --no-pager --lines=5 status flightlog || true
else
    echo "    systemd 가 돌고 있지 않아 서비스를 등록하지 못했습니다."
    echo "    $APP/flightlog/deploy/flightlog.service 의 ExecStart 명령을 flightlog 계정으로 직접 띄워야 합니다."
fi

cat <<DONE

설치를 마쳤습니다. 남은 일:
  1. 서버 안에서 확인:  curl -i http://127.0.0.1:8090/api/logs   (로그인 전이므로 401 이 정상)
  2. Apache 설정에 $APP/flightlog/deploy/apache-flightlog.conf 의 내용을 넣고 다시 읽힙니다.
     (설치 안내: $APP/flightlog/deploy/README.md)
  3. 브라우저로 그룹웨어에 로그인한 뒤 /groupware/flight-logs/ 를 엽니다.
DONE
