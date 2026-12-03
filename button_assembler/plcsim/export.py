"""래더 프로그램을 문서/타 도구용 형식으로 내보낸다.

- ascii_ladder : 텍스트 래더 다이어그램
- il           : 니모닉 리스트 (MELSEC-FX / LS XGB)
- io_map_md    : I/O 및 내부 디바이스 표
- to_json      : 웹 시뮬레이터가 읽는 프로그램 데이터
"""
from __future__ import annotations

from . import program as _prog
from .ladder import And, Contact, Or, Program
from .plant import FAULTS

# ---------------------------------------------------------------- 니모닉
MNEMONIC = {
    "melsec": {
        ("LD", "NO"): "LD", ("LD", "NC"): "LDI", ("LD", "RE"): "LDP",
        ("AND", "NO"): "AND", ("AND", "NC"): "ANI", ("AND", "RE"): "ANDP",
        ("OR", "NO"): "OR", ("OR", "NC"): "ORI", ("OR", "RE"): "ORP",
        "ANB": "ANB", "ORB": "ORB",
    },
    "ls": {
        ("LD", "NO"): "LOAD", ("LD", "NC"): "LOAD NOT", ("LD", "RE"): "LOADP",
        ("AND", "NO"): "AND", ("AND", "NC"): "AND NOT", ("AND", "RE"): "ANDP",
        ("OR", "NO"): "OR", ("OR", "NC"): "OR NOT", ("OR", "RE"): "ORP",
        "ANB": "AND LOAD", "ORB": "OR LOAD",
    },
}


def il_ops(e) -> list:
    """접점 트리를 스택 머신 명령 [(종류, 모드, 심볼)] 으로 푼다.

    블록은 항상 LD 로 시작한다. 직렬 묶음 뒤의 단일 접점은 AND, 병렬 묶음의
    단일 접점은 OR, 블록끼리의 결합은 ANB/ORB 를 쓴다.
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


def il(p: Program, dialect: str = "melsec") -> str:
    m = MNEMONIC[dialect]
    ls = dialect == "ls"
    addr = lambda s: p.dev(s).ls_addr if ls else p.dev(s).addr
    const = lambda k: str(k) if ls else f"K{k}"
    head = ("LS XGB (XG5000) 니모닉. 입력 P0000~, 출력 P0002~ 배정 가정. T0000~T0499 = 100 ms 타이머."
            if ls else
            "MELSEC-FX (GX Works2) 니모닉. X/Y 는 8진 번호. T0~T199 = 100 ms 타이머.")
    out = [f"; {p.name}", f"; {head}", ""]
    step, sec = 0, None
    for n, r in enumerate(p.rungs, 1):
        if r.section != sec:
            sec = r.section
            out += [f"; ===== {sec} =====", ""]
        out.append(f"; N{n:02d} {r.comment}")
        lines = []
        for kind, mode, sym in il_ops(r.expr):
            if sym is None:
                lines.append((m[kind], "", ""))
            else:
                lines.append((m[(kind, mode)], addr(sym), sym))
        for o in r.outs:
            a = addr(o.sym)
            if o.op in ("OUT", "SET", "RST"):
                lines.append((o.op, a, o.sym))
            elif o.op == "TON":
                lines.append(("TON", f"{a} {o.k}", f"{o.sym} {o.k / 10:g} s") if ls
                             else ("OUT", f"{a} K{o.k}", f"{o.sym} {o.k / 10:g} s"))
            elif o.op == "CTU":
                lines.append(("CTU" if ls else "OUT", f"{a} {const(o.k)}", o.sym))
            elif o.op == "MOV":
                src = addr(o.k) if isinstance(o.k, str) else const(o.k)
                lines.append(("MOV", f"{src} {a}", f"{o.k} -> {o.sym}"))
        for op, operand, cmt in lines:
            out.append(f"{step:4d}  {op:<9s}{operand:<14s}" + (f"; {cmt}" if cmt else ""))
            step += 1
        out.append("")
    out.append(f"{step:4d}  END")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- 텍스트 래더
_GLYPH = {"NO": "-| |-", "NC": "-|/|-", "RE": "-|^|-"}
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
    a = p.dev(o.sym).addr
    if o.op == "OUT":
        return f"( {a} )  {o.sym}"
    if o.op in ("SET", "RST"):
        return f"[{o.op} {a}]  {o.sym}"
    if o.op in ("TON", "CTU"):
        return f"( {a} K{o.k} )  {o.sym}"
    src = p.dev(o.k).addr if isinstance(o.k, str) else f"K{o.k}"
    return f"[MOV {src} {a}]  {o.sym}"


def ascii_ladder(p: Program) -> str:
    blocks = [_block(p, r.expr) for r in p.rungs]
    width = max(len(b[0]) for b in blocks) + 2
    out = [p.name + " - 래더 다이어그램",
           "-| |- a접점   -|/|- b접점   -|^|- 상승펄스 접점   ( ) 코일/타이머/카운터   [ ] 명령",
           "타이머 K 는 100 ms 단위", ""]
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
                line = "|-" + row + "-" * (width - len(row)) + "+-" + _out_text(p, r.outs[0])
            elif 0 < j < len(r.outs):
                line = "| " + row + " " * (width - len(row)) + "+-" + _out_text(p, r.outs[j])
            else:
                line = "| " + row
            out.append(line.rstrip())
        out.append("|")
    out.append("|-[ END ]")
    return "\n".join(out) + "\n"


# ---------------------------------------------------------------- 표 / JSON
def io_map_md(p: Program) -> str:
    titles = {"X": "입력", "Y": "출력", "M": "내부 릴레이", "T": "타이머 (100 ms)",
              "C": "카운터", "D": "데이터 레지스터"}
    presets = {o.sym: o.k for r in p.rungs for o in r.outs if o.op in ("TON", "CTU")}
    out = [f"# {p.name} - 디바이스 할당표", ""]
    for kind, title in titles.items():
        out += [f"## {title}", "", "| MELSEC-FX | LS XGB | 심볼 | 설정값 | 설명 |", "|---|---|---|---|---|"]
        for d in p.of_kind(kind):
            k = presets.get(d.sym)
            pre = "" if k is None else (f"K{k} ({k / 10:g} s)" if kind == "T" else f"K{k}")
            out.append(f"| {d.addr} | {d.ls_addr} | `{d.sym}` | {pre} | {d.comment} |")
        out.append("")
    return "\n".join(out)


def _expr_json(e):
    if isinstance(e, Contact):
        return {"t": "c", "s": e.sym, "m": e.mode}
    return {"t": "and" if isinstance(e, And) else "or", "i": [_expr_json(i) for i in e.items]}


def to_json(p: Program) -> dict:
    return {
        "name": p.name,
        "meta": {"STEP_NAMES": _prog.STEP_NAMES, "STEP_IO": _prog.STEP_IO, "FAULTS": FAULTS,
                 "ALM_HOME": _prog.ALM_HOME, "ALM_EMG": _prog.ALM_EMG, "ALM_AIR": _prog.ALM_AIR},
        "devices": [{"sym": d.sym, "addr": d.addr, "ls": d.ls_addr, "kind": d.kind,
                     "comment": d.comment} for d in p.devices.values()],
        "rungs": [{"section": r.section, "comment": r.comment, "expr": _expr_json(r.expr),
                   "outs": [{"op": o.op, "sym": o.sym, "k": o.k} for o in r.outs]}
                  for r in p.rungs],
    }
