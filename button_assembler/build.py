#!/usr/bin/env python3
"""래더 문서와 웹 시뮬레이터를 생성한다.

  python build.py                  # ladder/*, dist/simulator.html
  python build.py --fragment PATH  # <html>/<body> 래퍼가 없는 본문만 추가로 출력
"""
import argparse
import json
import pathlib

from plcsim import export
from plcsim.program import build

ROOT = pathlib.Path(__file__).parent


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fragment", type=pathlib.Path)
    args = ap.parse_args()

    p = build()
    out = ROOT / "ladder"
    out.mkdir(exist_ok=True)
    data = export.to_json(p)
    (out / "ladder_diagram.txt").write_text(export.ascii_ladder(p), encoding="utf-8")
    (out / "mnemonic_melsec_fx.txt").write_text(export.il(p, "melsec"), encoding="utf-8")
    (out / "mnemonic_ls_xgb.txt").write_text(export.il(p, "ls"), encoding="utf-8")
    (out / "io_map.md").write_text(export.io_map_md(p), encoding="utf-8")
    (out / "program.json").write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")

    data["il_melsec"] = export.il(p, "melsec")
    data["il_ls"] = export.il(p, "ls")
    blob = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    core = (ROOT / "web" / "sim_core.js").read_text(encoding="utf-8")
    body = (ROOT / "web" / "app.html").read_text(encoding="utf-8")
    body = body.replace("/*__CORE__*/", core).replace("/*__PROGRAM__*/null", blob)
    assert "__CORE__" not in body and "__PROGRAM__" not in body

    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    page = ('<!doctype html>\n<html lang="ko">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n</head>\n<body>\n'
            + body + "</body>\n</html>\n")
    (dist / "simulator.html").write_text(page, encoding="utf-8")
    if args.fragment:
        args.fragment.write_text(body, encoding="utf-8")
    print(f"렁 {len(p.rungs)}개, 디바이스 {len(p.devices)}개 -> ladder/, dist/simulator.html")


if __name__ == "__main__":
    main()
