"""래더 프로그램을 문서/타 도구용 형식으로 내보낸다 (LS XGB, XG5000 표기).

- ascii_ladder  : 텍스트 래더 다이어그램
- il            : XGK/XGB 니모닉 리스트 (LOAD / AND LOAD / TON ...)
- io_map_md     : 디바이스 할당표
- variables_csv : XG5000 변수/설명 입력용 목록
- to_json       : 웹 시뮬레이터가 읽는 프로그램 데이터
"""
from __future__ import annotations

import csv
import io

from . import program as _prog
from .ladder import And, Contact, Or, Program
from .plant import FAULTS

PLC_MODEL = "LS XGB XBC-H 64점 본체 (XBC-DR64H / XBC-DN64H): 입력 P00000~P0001F, 출력 P00020~P0003F"

# ---------------------------------------------------------------- 니모닉
MNEMONIC = {
    ("LD", "NO"): "LOAD", ("LD", "NC"): "LOAD NOT", ("LD", "RE"): "LOADP",
    ("AND", "NO"): "AND", ("AND", "NC"): "AND NOT", ("AND", "RE"): "ANDP",
    ("OR", "NO"): "OR", ("OR", "NC"): "OR NOT", ("OR", "RE"): "ORP",
    "ANB": "AND LOAD", "ORB": "OR LOAD",
}


def il_ops(e) -> list:
    """접점 트리를 스택 머신 명령 [(종류, 모드, 심볼)] 으로 푼다.

    블록은 항상 LOAD 로 시작한다. 직렬 묶음 뒤의 단일 접점은 AND, 병렬 묶음의
    단일 접점은 OR, 블록끼리의 결합은 AND LOAD / OR LOAD 를 쓴다.
    """
    if isinstance(e, Contact):
        return [("LD", e.mode, e.sym)]
    joiner, block = ("AND", "ANB") if isinstance(e, And) else ("OR", "ORB")
    ops = il_ops(e.items[0])
    for it in e.items[1:]:
        if isinstance(it, Contact):
            ops.append((joiner, it.mode, it.sym))
        else:
            ops += il_ops(it) + [(block, None, None)]
    return ops


def out_operands(p: Program, o) -> tuple:
    """출력 명령 -> (명령어, 오퍼랜드). 예: ("TON", "T0011 50"), ("MOV", "30 D00001")."""
    a = p.dev(o.sym).addr
    if o.op in ("OUT", "SET", "RST"):
        return o.op, a
    if o.op in ("TON", "CTU"):
        return o.op, f"{a} {o.k}"
    src = p.dev(o.k).addr if isinstance(o.k, str) else str(o.k)
    return "MOV", f"{src} {a}"


def il(p: Program) -> str:
    out = [f"; {p.name}", f"; {PLC_MODEL}",
           "; XGK/XGB 니모닉. 타이머는 100 ms 영역(기본 파라미터 T0000~T0191) 기준: 설정값 5 = 0.5 s",
           "; 왼쪽 숫자는 줄 번호 (XG5000 의 스텝 번호와 다름)", ""]
    line, sec = 0, None
    for n, r in enumerate(p.rungs, 1):
        if r.section != sec:
            sec = r.section
            out += [f"; ===== {sec} =====", ""]
        out.append(f"; N{n:02d} {r.comment}")
        rows = []
        for kind, mode, sym in il_ops(r.expr):
            rows.append((MNEMONIC[kind], "", "") if sym is None
                        else (MNEMONIC[(kind, mode)], p.dev(sym).addr, sym))
        for o in r.outs:
            op, operand = out_operands(p, o)
            note = o.sym + (f" {o.k / 10:g} s" if o.op == "TON" else "")
            if o.op == "MOV":
                note = f"{o.k} -> {o.sym}"
            rows.append((op, operand, note))
        for op, operand, note in rows:
            out.append(f"{line:4d}  {op:<10s}{operand:<16s}" + (f"; {note}" if note else ""))
            line += 1
        out.append("")
    out.append(f"{line:4d}  END")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- 텍스트 래더
_GLYPH = {"NO": "-| |-", "NC": "-|/|-", "RE": "-|P|-"}
_WIRE = 2  # 블록 안에서 주 배선이 지나는 행


def _block(p: Program, e) -> list:
    if isinstance(e, Contact):
        a = p.dev(e.sym).addr
        w = max(len(e.sym), len(a), 5) + 2
        return [e.sym.center(w), a.center(w), _GLYPH[e.mode].center(w, "-")]
    blocks = [_block(p, i) for i in e.items]
    if isinstance(e, And):
        h = max(len(b) for b in blocks)
        return ["".join(b[r] if r < len(b) else " " * len(b[0]) for b in blocks) for r in range(h)]
    w = max(len(b[0]) for b in blocks)
    rows, wires = [], []
    for b in blocks:
        wires.append(len(rows) + _WIRE)
        for r, line in enumerate(b):
            rows.append(line + ("-" if r == _WIRE else " ") * (w - len(line)))
    edge = lambda r: "+" if r in wires else ("|" if wires[0] < r < wires[-1] else " ")
    return [edge(r) + line + edge(r) for r, line in enumerate(rows)]


def _out_text(p: Program, o) -> str:
    op, operand = out_operands(p, o)
    if op == "OUT":
        return f"-( )- {operand}  {o.sym}"
    if op in ("SET", "RST"):
        return f"-({op[0]})- {operand}  {o.sym}"
    return f"[{op} {operand}]  {o.sym}"


def ascii_ladder(p: Program) -> str:
    blocks = [_block(p, r.expr) for r in p.rungs]
    width = max(len(b[0]) for b in blocks) + 2
    out = [p.name + " - 래더 다이어그램", PLC_MODEL,
           "-| |- 평상시 열린 접점   -|/|- 평상시 닫힌 접점   -|P|- 양변환 검출 접점",
           "-( )- 코일   -(S)- 셋 코일   -(R)- 리셋 코일   [TON T 설정값] 설정값 x 100 ms", ""]
    sec = None
    for n, (r, b) in enumerate(zip(p.rungs, blocks), 1):
        if r.section != sec:
            sec = r.section
            out += ["=" * 100, sec, "=" * 100, ""]
        out.append(f"N{n:02d}  {r.comment}")
        rows = b + [" " * len(b[0])] * max(0, _WIRE + len(r.outs) - len(b))
        for i, row in enumerate(rows):
            j = i - _WIRE
            if j == 0:
                line = "|-" + row + "-" * (width - len(row)) + "+" + _out_text(p, r.outs[0])
            elif 0 < j < len(r.outs):
                line = "| " + row + " " * (width - len(row)) + "+" + _out_text(p, r.outs[j])
            else:
                line = "| " + row
            out.append(line.rstrip())
        out.append("|")
    out.append("|-[END]")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- 표 / CSV / JSON
_TITLES = {"I": "입력 (P0000~P0001 워드)", "Q": "출력 (P0002~P0003 워드)", "M": "내부 릴레이",
           "T": "타이머 (TON, 100 ms)", "C": "카운터 (CTU)", "D": "데이터 레지스터"}


def io_map_md(p: Program) -> str:
    presets = {o.sym: o.k for r in p.rungs for o in r.outs if o.op in ("TON", "CTU")}
    out = [f"# {p.name} - 디바이스 할당표", "", PLC_MODEL, ""]
    for kind, title in _TITLES.items():
        out += [f"## {title}", "", "| 디바이스 | 변수 | 설정값 | 설명 |", "|---|---|---|---|"]
        for d in p.of_kind(kind):
            k = presets.get(d.sym)
            pre = "" if k is None else (f"{k} ({k / 10:g} s)" if kind == "T" else str(k))
            out.append(f"| {d.addr} | `{d.sym}` | {pre} | {d.comment} |")
        out.append("")
    return "\n".join(out)


def variables_csv(p: Program) -> str:
    """XG5000 변수/설명 창에 옮겨 적기 위한 목록 (변수, 타입, 디바이스, 설명문)."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["변수", "타입", "디바이스", "설명문"])
    for d in p.devices.values():
        w.writerow([d.sym, "WORD" if d.kind == "D" else "BIT", d.addr, d.comment])
    return buf.getvalue()


def _expr_json(e):
    if isinstance(e, Contact):
        return {"t": "c", "s": e.sym, "m": e.mode}
    return {"t": "and" if isinstance(e, And) else "or", "i": [_expr_json(i) for i in e.items]}


def to_json(p: Program) -> dict:
    return {
        "name": p.name,
        "model": PLC_MODEL,
        "meta": {"STEP_NAMES": _prog.STEP_NAMES, "STEP_IO": _prog.STEP_IO, "FAULTS": FAULTS,
                 "ALM_HOME": _prog.ALM_HOME, "ALM_EMG": _prog.ALM_EMG, "ALM_AIR": _prog.ALM_AIR},
        "devices": [{"sym": d.sym, "addr": d.addr, "short": d.short, "kind": d.kind,
                     "comment": d.comment} for d in p.devices.values()],
        "rungs": [{"section": r.section, "comment": r.comment, "expr": _expr_json(r.expr),
                   "outs": [{"op": o.op, "sym": o.sym, "k": o.k, "text": " ".join(out_operands(p, o))}
                            for o in r.outs]}
                  for r in p.rungs],
    }
