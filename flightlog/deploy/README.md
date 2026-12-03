# 회사 서버(그룹웨어) 설치 안내

비행기록 서비스를 그룹웨어가 도는 서버에 설치해 `https://www.skyed.net/groupware/flight-logs/` 에서
쓰게 하는 방법이다. 그룹웨어에 로그인한 사람만 쓸 수 있다.

```
브라우저 ─▶ Apache (www.skyed.net)
              ├─ /groupware/flight-logs/  ─▶ 비행기록 서비스 (127.0.0.1:8090)  ─▶ /var/lib/flightlog
              └─ /groupware/...           ─▶ 그룹웨어 (지금 그대로)
```

## 설치 전에 확인할 것

| 항목 | 필요한 것 |
| --- | --- |
| 운영체제 | 리눅스, systemd. 윈도우 서버에서는 돌지 않는다 |
| Python | 3.11 이상, `python3-venv` 패키지 |
| 인터넷 | 설치할 때 PyPI에서 패키지를 받는다 |
| Apache | `mod_proxy`, `mod_proxy_http` (그룹웨어를 넘기고 있다면 이미 켜져 있다) |
| 포트 | `127.0.0.1:8090` 이 비어 있을 것. 다르게 쓰려면 `flightlog.service` 와 `apache-flightlog.conf` 의 8090을 함께 바꾼다 |
| 디스크 | `/var/lib/flightlog` 에 원본이 쌓인다. 월 약 10 GB (하루 10회 × 15분 × 3 MB/분 × 22일) |
| 메모리 | 요약 프로세스 하나가 최대 768 MB, 동시에 CPU 코어 수만큼 |

## 1. 서비스 설치

먼저 프로그램을 서버로 가져온다. 둘 중 하나를 쓴다.

- **GitHub에서 받기** (서버에 `git` 이 있고 `github.com` 에 접속할 수 있을 때). 저장소 이름이 `-` 라서 끝에 폴더 이름을 꼭 적는다.

  ```bash
  git clone --depth 1 --branch claude/wizardly-pascal-o209vx https://github.com/kimtaegyu5194-afk/-.git flightlog-src
  ```

  ```bash
  cd flightlog-src
  ```

- **묶음 파일 옮기기**. `flightlog-server.zip` 을 서버에 복사해 풀고 `flightlog-server` 폴더로 들어간다.

그 폴더(`flightlog/` 와 `docs/` 가 보이는 곳)에서 실행한다.

```bash
sudo bash flightlog/deploy/install.sh
```

이 스크립트가 하는 일:

1. `flightlog` 계정과 폴더를 만든다: `/opt/flightlog` (프로그램), `/var/lib/flightlog` (기록), `/etc/flightlog` (설정).
2. `/opt/flightlog/.venv` 에 파이썬 패키지를 설치한다. 여기서 실패하면 돌고 있던 프로그램은 바뀌지 않는다.
3. 프로그램을 `/opt/flightlog/flightlog` 에 복사한다.
4. `/etc/flightlog/flightlog.env` 가 없으면 `flightlog.env.example` 로 만든다.
5. systemd 서비스 `flightlog` 를 등록하고 시작한다.

다시 실행하면 프로그램만 새 것으로 바뀐다. 설정 파일과 저장된 기록은 그대로다.
다만 2026-12-03 오전에 보낸 첫 묶음(`flightlog-phase1.zip`)으로 만든 DB 파일은 이 버전과 맞지 않는다
("올린 사람" 열이 늘었다). 그 DB를 쓰고 있었다면 `/var/lib/flightlog/flightlog.db` 를 지우고 다시 올린다.

설치 확인. 로그인 전이므로 `401` 이 나오면 정상이다.

```bash
curl -i http://127.0.0.1:8090/api/logs
```

## 2. 설정 확인

`/etc/flightlog/flightlog.env` 를 연다. 기본값은 `www.skyed.net` 에 맞춰져 있다.

| 변수 | 기본값 | 고쳐야 하는 경우 |
| --- | --- | --- |
| `FLIGHTLOG_AUTH_SESSION_URL` | `https://www.skyed.net/groupware/api/auth/session` | 서버가 자기 공개 주소로 접속하지 못하면 그룹웨어의 내부 주소로 바꾼다. 예: `http://127.0.0.1:3000/groupware/api/auth/session` |
| `FLIGHTLOG_LOGIN_URL` | `/groupware/login` | 그룹웨어 로그인 화면 주소가 다를 때 |
| `FLIGHTLOG_ALLOWED_ORIGIN` | `https://www.skyed.net` | 사용자가 다른 주소로 접속할 때 (브라우저 주소창의 `https://호스트`). 비우면 서비스가 시작하지 않는다 |
| `FLIGHTLOG_LOCAL_DIR` | `/var/lib/flightlog/ulog` | 원본을 다른 디스크에 둘 때. `flightlog` 계정이 쓸 수 있어야 한다 |

고친 뒤에는 다시 시작한다.

```bash
sudo systemctl restart flightlog
```

## 3. Apache 연결

`/opt/flightlog/flightlog/deploy/apache-flightlog.conf` 의 내용을 `www.skyed.net` 의 `<VirtualHost>` 안에 넣는다.
**그룹웨어의 `/groupware` 를 넘기는 `ProxyPass` 줄보다 위에 넣어야 한다.** 아래에 넣으면 요청이 그룹웨어로 간다.

```bash
sudo apachectl configtest
```

```bash
sudo systemctl reload apache2
```

## 4. 브라우저로 확인

1. 로그인하지 않은 채 `https://www.skyed.net/groupware/flight-logs/` 를 연다. 그룹웨어 로그인 화면으로 가야 한다.
2. 그룹웨어에 로그인하고 같은 주소를 다시 연다. 오른쪽 위에 이름이 보여야 한다.
3. `.ulg` 파일을 올린다. "저장했습니다."가 나오고 목록에 한 줄이 생긴다.
4. 그 줄을 눌러 요약을 보고 "원본 파일 내려받기"를 누른다.

그룹웨어 메뉴에 "비행기록" 링크(`/groupware/flight-logs/`)를 넣는 것은 그룹웨어 쪽 작업이다.

## 문제가 생기면

| 증상 | 볼 곳 |
| --- | --- |
| 서비스가 뜨지 않는다 | `sudo journalctl -u flightlog -n 50`. 설정값이 잘못되면 마지막 줄에 이유가 나온다 |
| 설정은 맞는데도 뜨지 않는다 | `/etc/systemd/system/flightlog.service` 의 "권한 줄이기" 아래 줄들을 지우고 `sudo systemctl daemon-reload && sudo systemctl restart flightlog`. 이 줄들은 실제 systemd에서 시험하지 못했다 |
| 로그인했는데도 로그인 화면으로 간다 | `FLIGHTLOG_AUTH_SESSION_URL` 이 맞는지 본다. 서버에서 `curl -i <그 주소>` 가 `{}` 를 돌려줘야 한다 |
| 화면에 "그룹웨어 로그인 확인에 실패했다" (503) | 서비스가 그 주소에 닿지 못한다. 위 표의 내부 주소로 바꾼다 |
| 화면이 그룹웨어의 404로 나온다 | Apache 설정을 그룹웨어 `ProxyPass` 줄보다 위에 넣었는지 본다 |
| 올리기가 "다른 사이트에서 보낸 요청은 받지 않는다" (403) | `FLIGHTLOG_ALLOWED_ORIGIN` 을 브라우저 주소창의 `https://호스트` 와 똑같이 맞춘다 |
| 큰 파일이 중간에 끊긴다 | Apache 앞에 다른 장비(방화벽, 로드밸런서)의 본문 크기·시간 제한이 있는지 본다 |

## 지우는 방법

기록(`/var/lib/flightlog`)까지 지우므로 필요한 원본은 먼저 옮겨 둔다.

```bash
sudo systemctl disable --now flightlog
```

```bash
sudo rm -rf /etc/systemd/system/flightlog.service /opt/flightlog /etc/flightlog /var/lib/flightlog
```

Apache 설정에서 넣었던 줄을 빼고 다시 읽힌다.

## 확인한 것과 확인하지 못한 것

확인한 것 (Ubuntu 24.04, Python 3.13, Apache 2.4.58, 그룹웨어 대신 NextAuth 세션 주소를 흉내 낸 서버):

- `install.sh` 실행 (root의 umask가 077일 때 포함), `flightlog` 계정으로 서비스 실행, 파일 권한.
- `apache-flightlog.conf` 를 그룹웨어 `ProxyPass` 앞에 넣었을 때의 경로 나눔.
- 브라우저(Chromium)로 로그인 전 차단, 로그인 후 올리기·목록·상세·내려받기, 300 MB 초과 거절,
  파일 이름에 넣은 HTML이 실행되지 않는 것, 로그아웃 뒤 차단.
- 290 MB 파일이 Apache를 거쳐 올라가는 것 (31.5초).
- `flightlog.service` 문법 (`systemd-analyze verify`) 과 노출 점수 (`systemd-analyze security`: 4.3, OK).
- 별도 에이전트의 보안 검토 1회. 높음 등급은 없었다. 중간 1건과 낮음 12건을 고쳤고, 패키지 버전 잠금 파일 한 가지만 남겼다.
  고친 뒤의 코드는 다시 검토받지 않았다.

확인하지 못한 것:

- **실제 그룹웨어 로그인.** 그룹웨어의 세션 확인 주소가 열려 있고 로그인 전에 `{}` 를 주는 것까지만 공개 주소로 확인했다.
  로그인한 쿠키로 사용자 정보가 오는지는 계정이 없어 보지 못했다.
- **systemd 로 띄우는 것.** 시험 환경에 systemd가 돌지 않아 유닛 문법만 검사했다.
  유닛의 "권한 줄이기" 설정 아래에서 요약 프로세스가 도는지도 보지 못했다.
- **회사 서버의 실제 Apache 설정.** 그룹웨어를 어떻게 넘기고 있는지 모른다.
- 회사 기체의 실제 비행기록, PostgreSQL, 회사 클라우드(`cloud.skyed.net`) 저장.

## 알아 둘 것

- 로그인한 사람은 모든 기록을 보고 내려받을 수 있다. 사람이나 부서별로 가리지 않는다.
- 누가 올렸는지는 그룹웨어가 알려 준 이메일(없으면 이름)로 기록된다. 화면의 "조종자" 칸은 고칠 수 있는 글자다.
- 파이썬 패키지는 버전 범위로 받는다 (`requirements.txt`). 서버에는 시험한 것보다 새 버전이 깔릴 수 있다.
- 그룹웨어에서 로그아웃한 뒤에도 최대 30초는 통한다 (로그인 확인 결과를 30초 기억한다).
- 그룹웨어가 내려가 있으면 비행기록도 열리지 않는다 (503). 로그인 여부를 알 수 없기 때문이다.
- 상세 그래프 화면(Flight Review)은 아직 붙어 있지 않다.
- `curl` 로 Apache를 거쳐 올릴 때는 `-H "Expect:"` 를 붙인다. 붙이지 않으면 거절되는 요청(401, 413)이 500으로 보인다.
  브라우저는 해당 없다.
