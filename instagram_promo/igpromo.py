#!/usr/bin/env python3
"""노래 추천 인스타 계정용 도구.

  plan   songs.csv 의 빈 date 칸에 게시 날짜를 채운다
  cards  스토리(1080x1920)·피드(1080x1350) 카드와 하이라이트 커버를 만든다
  post   오늘 날짜의 피드 카드를 Instagram 공식 API 로 게시한다
  check  토큰이 유효한지, 어느 계정인지 확인한다

자동 팔로우/좋아요/DM 기능은 없다. 음악이 들어가는 스토리는 앱에서 직접 올린다.
"""
import argparse
import csv
import datetime as dt
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
SONGS = HERE / "songs.csv"
CONFIG = HERE / "config.json"
CARDS = HERE / "cards"
FIELDS = ["date", "title", "artist", "mood", "comment"]
WEEKDAYS = "월화수목금토일"
KST = ZoneInfo("Asia/Seoul")
MAX_HASHTAGS = 5
STORY, FEED = (1080, 1920), (1080, 1350)

DEFAULT_CONFIG = {
    "handle": "",
    "post_weekdays": ["화", "목", "토"],
    "hashtags": ["노래추천", "플레이리스트", "팝송추천"],
}

# 분위기 -> (그라데이션 위, 아래, 글자색, 포인트색)
PALETTES = {
    "신나는": ("#6A1B9A", "#F4511E", "#FFFFFF", "#FFD54F"),
    "나른한": ("#FFE082", "#FFB300", "#2B2118", "#D84315"),
    "몽환": ("#4527A0", "#D46BB8", "#FFFFFF", "#B3E5FC"),
    "그리움": ("#1F3552", "#5E7FA3", "#FFFFFF", "#FFCC80"),
    "새벽": ("#0B1026", "#3A2A6B", "#FFFFFF", "#9FA8DA"),
    "설렘": ("#D81B60", "#F06A4F", "#FFFFFF", "#FFF59D"),
}

FONT_CANDIDATES = {
    "bold": [
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 1),
        ("/System/Library/Fonts/AppleSDGothicNeo.ttc", 6),
        ("C:/Windows/Fonts/malgunbd.ttf", 0),
    ],
    "regular": [
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 1),
        ("/System/Library/Fonts/AppleSDGothicNeo.ttc", 0),
        ("C:/Windows/Fonts/malgun.ttf", 0),
    ],
}


# ---------- 데이터 ----------

def load_config(path=CONFIG):
    cfg = dict(DEFAULT_CONFIG)
    if path.exists():
        cfg.update(json.loads(path.read_text(encoding="utf-8")))
    bad = [d for d in cfg["post_weekdays"] if d not in WEEKDAYS]
    if bad:
        raise SystemExit(f"config.json post_weekdays 에 잘못된 요일: {bad} (월~일 중에서)")
    return cfg


def load_songs(path=SONGS):
    if not path.exists():
        raise SystemExit(f"{path.name} 이 없습니다.")
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = [{k: (r.get(k) or "").strip() for k in FIELDS} for r in csv.DictReader(f)]
    rows = [r for r in rows if r["title"]]
    for i, r in enumerate(rows, 1):
        r["no"] = i
        if r["date"]:
            try:
                dt.date.fromisoformat(r["date"])
            except ValueError:
                raise SystemExit(f"{path.name} {i}번째 곡의 date 는 YYYY-MM-DD 형식이어야 합니다: {r['date']}")
    return rows


def save_songs(rows, path=SONGS):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def plan_dates(rows, start, weekdays):
    """date 가 빈 곡에 start 부터 지정 요일 순서대로 날짜를 채운다."""
    allowed = {WEEKDAYS.index(d) for d in weekdays}
    used = {r["date"] for r in rows if r["date"]}
    day = start
    for r in rows:
        if r["date"]:
            continue
        while day.weekday() not in allowed or day.isoformat() in used:
            day += dt.timedelta(days=1)
        r["date"] = day.isoformat()
        used.add(r["date"])
    return rows


def song_line(row):
    return f"{row['title']} — {row['artist']}"


def _tag(text):
    return re.sub(r"[^\w]", "", text)


def build_caption(row, cfg):
    tags = []
    for t in [*cfg["hashtags"], row["artist"], row["mood"]]:
        t = _tag(t)
        if t and t not in tags:
            tags.append(t)
    lines = ["🎧 오늘의 추천곡", song_line(row), ""]
    if row["comment"]:
        lines += [row["comment"], ""]
    lines += [
        "▶ 프로필 하이라이트에서 바로 들어보세요",
        "💬 요즘 반복 재생 중인 노래, 댓글로 알려주세요",
        "",
        " ".join("#" + t for t in tags[:MAX_HASHTAGS]),
    ]
    return "\n".join(lines)


def pick_due(rows, today, posted_captions, lookback=2):
    """오늘 또는 최근 lookback 일 안에 예정됐는데 아직 안 올라간 가장 오래된 곡."""
    first = today - dt.timedelta(days=lookback)
    due = sorted(
        (r for r in rows if r["date"] and first <= dt.date.fromisoformat(r["date"]) <= today),
        key=lambda r: r["date"],
    )
    for r in due:
        if not any(song_line(r) in c for c in posted_captions):
            return r
    return None


def feed_card_name(row):
    digest = hashlib.md5("|".join(row[k] for k in FIELDS).encode()).hexdigest()[:8]
    return f"{row['date']}-{digest}.jpg"


def story_card_name(row):
    slug = re.sub(r"[^a-z0-9가-힣]+", "-", row["title"].lower()).strip("-") or "song"
    return f"story-{row['no']:02d}-{slug}.jpg"


# ---------- 카드 이미지 ----------

def _font(kind, size):
    from PIL import ImageFont

    override = os.environ.get("IGPROMO_FONT")
    candidates = [(override, 0)] if override else FONT_CANDIDATES[kind]
    for path, index in candidates:
        if path and Path(path).exists():
            return ImageFont.truetype(path, size, index=index)
    raise SystemExit(
        "한글 글꼴을 찾지 못했습니다. `sudo apt-get install fonts-noto-cjk` 로 설치하거나 "
        "IGPROMO_FONT 환경변수에 .ttf/.otf 경로를 지정하세요."
    )


def _palette(mood):
    for key, pal in PALETTES.items():
        if key in mood:
            return pal
    keys = sorted(PALETTES)
    return PALETTES[keys[int(hashlib.md5(mood.encode()).hexdigest(), 16) % len(keys)]]


def _rgb(hex_color):
    return tuple(int(hex_color[i:i + 2], 16) for i in (1, 3, 5))


def _background(size, top, bottom, accent):
    from PIL import Image, ImageDraw, ImageFilter

    w, h = size
    grad = Image.new("RGB", (1, h))
    c1, c2 = _rgb(top), _rgb(bottom)
    for y in range(h):
        t = y / (h - 1)
        grad.putpixel((0, y), tuple(round(a + (b - a) * t) for a, b in zip(c1, c2)))
    img = grad.resize(size).convert("RGBA")
    glow = Image.new("RGBA", size, (0, 0, 0, 0))
    d = ImageDraw.Draw(glow)
    d.ellipse((-0.25 * w, -0.08 * h, 0.55 * w, 0.34 * h), fill=(255, 255, 255, 46))
    d.ellipse((0.5 * w, 0.62 * h, 1.3 * w, 1.05 * h), fill=(*_rgb(accent), 60))
    img.alpha_composite(glow.filter(ImageFilter.GaussianBlur(w // 6)))
    return img


def _vinyl(img, center, radius, accent):
    from PIL import Image, ImageDraw, ImageFilter

    cx, cy = center
    shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
    ImageDraw.Draw(shadow).ellipse(
        (cx - radius, cy - radius + 24, cx + radius, cy + radius + 24), fill=(0, 0, 0, 110))
    img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(30)))
    d = ImageDraw.Draw(img)
    d.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill="#121212")
    for k in range(6):
        r = radius * (0.92 - 0.085 * k)
        d.ellipse((cx - r, cy - r, cx + r, cy + r), outline="#2E2E2E", width=2)
    r = radius * 0.36
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=accent)
    r = radius * 0.05
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill="#121212")


def _spaced(draw, xy, text, font, fill, gap):
    x, y = xy
    for ch in text:
        draw.text((x, y), ch, font=font, fill=fill)
        x += draw.textlength(ch, font=font) + gap


def _fit(draw, text, kind, max_width, size, min_size):
    while size > min_size and draw.textlength(text, font=_font(kind, size)) > max_width:
        size -= 4
    return _font(kind, size)


def _wrap(draw, text, font, max_width):
    """줄 수는 그대로 두고 폭을 줄여, 마지막 줄에 한 단어만 남지 않게 한다."""
    lines = _wrap_greedy(draw, text, font, max_width)
    width = max_width
    while width > max_width * 0.5:
        width -= 20
        tighter = _wrap_greedy(draw, text, font, width)
        if len(tighter) != len(lines):
            break
        lines = tighter
    return lines


def _wrap_greedy(draw, text, font, max_width):
    lines, line = [], ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if draw.textlength(trial, font=font) <= max_width:
            line = trial
        else:
            if line:
                lines.append(line)
            line = word
    return lines + [line] if line else lines


def render_card(row, cfg, size, out):
    """size 가 STORY 면 아래쪽을 음악 스티커 자리로 비워 둔다."""
    from PIL import ImageDraw

    w, h = size
    story = size == STORY
    top, bottom, ink, accent = _palette(row["mood"])
    img = _background(size, top, bottom, accent)
    d = ImageDraw.Draw(img)
    m = 96
    y = 250 if story else 96  # 스토리 위쪽 250px 은 프로필/닫기 버튼 영역

    _spaced(d, (m, y), "TODAY'S PICK", _font("bold", 34), ink, 8)
    no = f"No.{row['no']:02d}"
    f_no = _font("bold", 34)
    d.text((w - m - d.textlength(no, font=f_no), y), no, font=f_no, fill=ink)

    radius = 270 if story else 215
    cy = y + 110 + radius
    _vinyl(img, (w // 2, cy), radius, accent)
    d = ImageDraw.Draw(img)

    y = cy + radius + (90 if story else 60)
    f_title = _fit(d, row["title"], "bold", w - 2 * m, 124 if story else 104, 60)
    d.text((m, y), row["title"], font=f_title, fill=ink)
    y += f_title.size + 34
    f_artist = _fit(d, row["artist"], "regular", w - 2 * m, 58, 40)
    d.text((m, y), row["artist"], font=f_artist, fill=ink)
    y += f_artist.size + 48
    d.rectangle((m, y, m + 96, y + 6), fill=accent)
    y += 46

    f_body = _font("regular", 44)
    for line in _wrap(d, row["comment"], f_body, w - 2 * m)[:3]:
        d.text((m, y), line, font=f_body, fill=ink)
        y += 64

    if not story:  # 스토리는 이 아래를 음악 스티커·답장창 자리로 남긴다
        foot = " · ".join(x for x in ["#" + _tag(row["mood"]) if row["mood"] else "",
                                      "@" + cfg["handle"].lstrip("@") if cfg["handle"] else ""] if x)
        d.text((m, h - 96 - 40), foot, font=_font("bold", 36), fill=ink)

    out.parent.mkdir(parents=True, exist_ok=True)
    img.convert("RGB").save(out, "JPEG", quality=92)


def render_cover(out):
    """하이라이트 커버. 원형으로 잘리므로 가운데에만 그린다."""
    from PIL import ImageDraw

    top, bottom, ink, accent = PALETTES["새벽"]
    img = _background(STORY, top, bottom, accent)
    _vinyl(img, (540, 960), 230, accent)
    d = ImageDraw.Draw(img)
    f = _font("bold", 60)
    text = "PLAYLIST"
    width = d.textlength(text, font=f) + 10 * (len(text) - 1)
    _spaced(d, ((1080 - width) / 2, 1250), text, f, ink, 10)
    out.parent.mkdir(parents=True, exist_ok=True)
    img.convert("RGB").save(out, "JPEG", quality=92)


# ---------- Instagram API ----------

def api_base():
    version = os.environ.get("IG_API_VERSION", "").strip("/")
    return "https://graph.instagram.com" + (f"/{version}" if version else "")


def api(method, path, token, **params):
    params["access_token"] = token
    data = urllib.parse.urlencode(params)
    url = f"{api_base()}/{path}"
    req = urllib.request.Request(url + ("?" + data if method == "GET" else ""),
                                 data=data.encode() if method == "POST" else None, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            return json.load(res)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace").replace(token, "***")
        raise SystemExit(f"Instagram API 오류 ({method} /{path}, HTTP {e.code}): {body}")
    except urllib.error.URLError as e:
        raise SystemExit(f"Instagram API 연결 실패 ({method} /{path}): {e.reason}")


def account(token):
    me = api("GET", "me", token, fields="user_id,username")
    me = (me.get("data") or [me])[0]
    return os.environ.get("IG_USER_ID") or me.get("user_id") or me["id"], me.get("username", "?")


def recent_captions(token, user_id):
    media = api("GET", f"{user_id}/media", token, fields="caption,timestamp", limit=25)
    return [m.get("caption", "") for m in media.get("data", [])]


def publish_image(token, user_id, image_url, caption):
    container = api("POST", f"{user_id}/media", token, image_url=image_url, caption=caption)["id"]
    for _ in range(20):
        status = api("GET", container, token, fields="status_code").get("status_code")
        if status == "FINISHED":
            break
        if status in ("ERROR", "EXPIRED"):
            raise SystemExit(f"이미지 처리 실패 (status_code={status}). 이미지 URL 이 공개돼 있는지 확인하세요.")
        time.sleep(3)
    else:
        raise SystemExit("이미지 처리가 1분 안에 끝나지 않아 게시를 중단했습니다.")
    media_id = api("POST", f"{user_id}/media_publish", token, creation_id=container)["id"]
    return api("GET", media_id, token, fields="permalink").get("permalink", media_id)


# ---------- 명령 ----------

def today_kst():
    return dt.datetime.now(KST).date()


def cmd_plan(args):
    cfg, rows = load_config(), load_songs()
    start = dt.date.fromisoformat(args.start) if args.start else today_kst() + dt.timedelta(days=1)
    plan_dates(rows, start, cfg["post_weekdays"])
    save_songs(rows)
    for r in rows:
        print(f"{r['date']} ({WEEKDAYS[dt.date.fromisoformat(r['date']).weekday()]})  {song_line(r)}")


def cmd_cards(args):
    cfg, rows = load_config(), load_songs()
    made = 0
    targets = [(CARDS / "highlight-cover.jpg", lambda out: render_cover(out))]
    for r in rows:
        targets.append((CARDS / "story" / story_card_name(r),
                        lambda out, r=r: render_card(r, cfg, STORY, out)))
        if r["date"]:
            targets.append((CARDS / "feed" / feed_card_name(r),
                            lambda out, r=r: render_card(r, cfg, FEED, out)))
    for out, render in targets:
        if args.force or not out.exists():
            render(out)
            made += 1
            print("생성:", out.relative_to(HERE))
    print(f"{made}장 생성, {len(targets) - made}장은 이미 있음")


def cmd_post(args):
    cfg, rows = load_config(), load_songs()
    today = dt.date.fromisoformat(args.date) if args.date else today_kst()
    token = os.environ.get("IG_ACCESS_TOKEN", "")
    if not token and not args.dry_run:
        raise SystemExit("IG_ACCESS_TOKEN 환경변수가 없습니다. (--dry-run 은 토큰 없이도 됩니다)")

    if token:
        user_id, username = account(token)
        row = pick_due(rows, today, recent_captions(token, user_id))
    else:
        username, row = "(토큰 없음)", pick_due(rows, today, [], lookback=0)
    if row is None:
        print(f"{today}: 올릴 게시물이 없습니다.")
        return

    card = CARDS / "feed" / feed_card_name(row)
    if not card.exists():
        raise SystemExit(f"{card.relative_to(HERE)} 이 없습니다. 먼저 `igpromo.py cards` 를 실행하세요.")
    base = (args.image_base_url or os.environ.get("IMAGE_BASE_URL", "")).rstrip("/")
    if not base and not args.dry_run:
        raise SystemExit("IMAGE_BASE_URL 이 없습니다. 카드가 공개된 주소(예: raw.githubusercontent.com/...)를 지정하세요.")
    image_url = f"{base}/{card.name}"
    caption = build_caption(row, cfg)

    print(f"계정: @{username}\n곡: {song_line(row)} (예정일 {row['date']})\n이미지: {image_url}\n--- 캡션 ---\n{caption}\n-----------")
    if args.dry_run:
        print("dry-run 이라 게시하지 않았습니다.")
        return
    print("게시 완료:", publish_image(token, user_id, image_url, caption))


def cmd_check(_args):
    token = os.environ.get("IG_ACCESS_TOKEN", "")
    if not token:
        raise SystemExit("IG_ACCESS_TOKEN 환경변수가 없습니다.")
    user_id, username = account(token)
    print(f"토큰 정상: @{username} (id {user_id})")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("plan", help="빈 date 칸에 게시 날짜 채우기")
    s.add_argument("--start", help="시작 날짜 YYYY-MM-DD (기본: 내일)")
    s.set_defaults(func=cmd_plan)
    s = sub.add_parser("cards", help="스토리/피드 카드 만들기")
    s.add_argument("--force", action="store_true", help="이미 있는 카드도 다시 만들기")
    s.set_defaults(func=cmd_cards)
    s = sub.add_parser("post", help="오늘 예정된 피드 카드 게시")
    s.add_argument("--dry-run", action="store_true", help="게시하지 않고 내용만 출력")
    s.add_argument("--date", help="오늘 대신 쓸 날짜 YYYY-MM-DD")
    s.add_argument("--image-base-url", help="카드가 공개된 폴더 주소")
    s.set_defaults(func=cmd_post)
    s = sub.add_parser("check", help="토큰 확인")
    s.set_defaults(func=cmd_check)
    args = p.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())
