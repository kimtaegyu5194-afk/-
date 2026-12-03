"""래더 프로그램을 데이터로 표현하기 위한 최소 모델.

접점(Contact)을 직렬(And)/병렬(Or)로 묶은 트리 하나와 출력 명령(Out) 목록이
한 개의 렁(Rung)이다. 같은 데이터를 스캔 엔진(plc.py), 니모닉 변환(export.py),
웹 시뮬레이터(web/sim_core.js)가 공통으로 읽는다.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Union


@dataclass(frozen=True)
class Contact:
    sym: str
    mode: str = "NO"  # NO: a접점, NC: b접점, RE: 상승펄스 접점


@dataclass(frozen=True)
class And:
    items: tuple


@dataclass(frozen=True)
class Or:
    items: tuple


Expr = Union[Contact, And, Or]


def _c(x) -> Expr:
    """문자열 표기: "SYM" = a접점, "!SYM" = b접점, "^SYM" = 상승펄스."""
    if isinstance(x, str):
        if x[0] == "!":
            return Contact(x[1:], "NC")
        if x[0] == "^":
            return Contact(x[1:], "RE")
        return Contact(x)
    return x


def AND(*xs) -> Expr:
    items = tuple(_c(x) for x in xs)
    return items[0] if len(items) == 1 else And(items)


def OR(*xs) -> Expr:
    items = tuple(_c(x) for x in xs)
    return items[0] if len(items) == 1 else Or(items)


@dataclass(frozen=True)
class Out:
    """출력 명령.

    OUT/SET/RST : 비트 디바이스
    TON         : 온 딜레이 타이머, k = 설정값 [x100 ms]
    CTU         : 업 카운터, k = 설정값 (리셋은 RST)
    MOV         : k(정수 상수 또는 D 디바이스 심볼) -> sym(D 디바이스)
    """

    op: str
    sym: str
    k: Union[int, str, None] = None


# XBC-H 타입 본체: 입력 P0000~P0001 워드, 출력 P0002~P0003 워드 (증설은 P0004~)
OUTPUT_FIRST_WORD = 2
_ADDR = re.compile(r"^(P\d{4}[0-9A-F]|M\d{4}[0-9A-F]|T\d{4}|C\d{4}|D\d{5})$")


@dataclass(frozen=True)
class Device:
    sym: str
    addr: str  # LS XGB 주소. 비트: 워드 4자리(10진) + 비트 1자리(16진), 예 P0001A
    comment: str

    @property
    def kind(self) -> str:
        """I 입력, Q 출력, M 내부 릴레이, T 타이머, C 카운터, D 데이터."""
        if self.addr[0] == "P":
            return "I" if int(self.addr[1:5]) < OUTPUT_FIRST_WORD else "Q"
        return self.addr[0]

    @property
    def short(self) -> str:
        """단자대 표기 (P00013 -> P13). P 이외는 그대로."""
        return "P" + self.addr[4:] if self.addr[0] == "P" else self.addr


@dataclass
class Rung:
    section: str
    comment: str
    expr: Expr
    outs: list


@dataclass
class Program:
    name: str
    devices: dict = field(default_factory=dict)
    rungs: list = field(default_factory=list)

    def dev(self, sym: str) -> Device:
        return self.devices[sym]

    def of_kind(self, kind: str) -> list:
        return [d for d in self.devices.values() if d.kind == kind]

    def validate(self) -> None:
        """미정의 심볼, 주소 중복, 이중 코일을 검사한다."""
        addrs = [d.addr for d in self.devices.values()]
        for a in addrs:
            assert _ADDR.match(a), f"주소 형식 오류: {a}"
        assert all(int(d.addr[1:5]) < 2 * OUTPUT_FIRST_WORD for d in self.devices.values()
                   if d.addr[0] == "P"), "본체 I/O 범위(P0000~P0003)를 벗어남"
        assert all(int(d.addr[1:]) <= 191 for d in self.of_kind("T")), "100 ms 타이머 영역(T0000~T0191) 밖"
        dup = {a for a in addrs if addrs.count(a) > 1}
        assert not dup, f"주소 중복: {dup}"

        def walk(e):
            if isinstance(e, Contact):
                yield e
            else:
                for i in e.items:
                    yield from walk(i)

        coils = []
        for r in self.rungs:
            for c in walk(r.expr):
                assert c.sym in self.devices, f"미정의 접점: {c.sym}"
                assert self.dev(c.sym).kind in "IQMTC", f"비트가 아닌 접점: {c.sym}"
            for o in r.outs:
                assert o.sym in self.devices, f"미정의 출력: {o.sym}"
                k = self.dev(o.sym).kind
                assert k != "I", f"입력에 출력 명령: {o.sym}"
                assert (o.op == "TON") == (k == "T" and o.op != "RST"), o
                assert (o.op == "CTU") == (k == "C" and o.op != "RST"), o
                assert (o.op == "MOV") == (k == "D"), o
                if o.op == "MOV" and isinstance(o.k, str):
                    assert self.dev(o.k).kind == "D", o
                if o.op in ("OUT", "TON", "CTU"):
                    coils.append(o.sym)
        dbl = {s for s in coils if coils.count(s) > 1}
        assert not dbl, f"이중 코일: {dbl}"
