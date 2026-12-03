"""스캔 방식 PLC 엔진.

한 스캔 = 입력 리프레시 -> 렁을 위에서 아래로 순차 연산 -> 출력 리프레시.
렁 연산 결과는 즉시 디바이스 메모리에 반영되므로, 같은 스캔 안에서 아래쪽 렁은
위쪽 렁의 결과를 본다 (실제 PLC 와 동일).
"""
from __future__ import annotations

from .ladder import And, Contact, Or, Program


class PLC:
    def __init__(self, program: Program, scan_ms: int = 10):
        self.p = program
        self.scan_ms = scan_ms
        self.bit = {d.sym: False for d in program.devices.values() if d.kind in "XYMTC"}
        self.word = {d.sym: 0 for d in program.of_kind("D")}
        self.acc = {d.sym: 0 for d in program.of_kind("T")}  # 타이머 현재값 [ms]
        self.cnt = {d.sym: 0 for d in program.of_kind("C")}  # 카운터 현재값
        self._edge = {}  # 상승펄스 접점의 직전 스캔 상태
        self._cprev = {}  # 카운터 코일의 직전 스캔 렁 상태
        self.rung_on = [False] * len(program.rungs)
        self._inputs = [d.sym for d in program.of_kind("X")]
        self._outputs = [d.sym for d in program.of_kind("Y")]

    def scan(self, inputs: dict) -> dict:
        for s in self._inputs:
            self.bit[s] = bool(inputs.get(s, False))
        for i, r in enumerate(self.p.rungs):
            self._n = 0
            on = self._ev(r.expr, i)
            self.rung_on[i] = on
            for j, o in enumerate(r.outs):
                self._do(o, on, (i, j))
        return {s: self.bit[s] for s in self._outputs}

    # 단락 평가를 하지 않는다: 상승펄스 접점은 매 스캔 상태를 갱신해야 한다.
    def _ev(self, e, i) -> bool:
        if isinstance(e, Contact):
            v = self.bit[e.sym]
            if e.mode == "NO":
                return v
            if e.mode == "NC":
                return not v
            key = (i, self._n)
            self._n += 1
            prev = self._edge.get(key, False)
            self._edge[key] = v
            return v and not prev
        vals = [self._ev(x, i) for x in e.items]
        return all(vals) if isinstance(e, And) else any(vals)

    def _do(self, o, on: bool, key) -> None:
        s = o.sym
        if o.op == "OUT":
            self.bit[s] = on
        elif o.op == "SET":
            if on:
                self.bit[s] = True
        elif o.op == "RST":
            if on:
                self.bit[s] = False
                if s in self.acc:
                    self.acc[s] = 0
                if s in self.cnt:
                    self.cnt[s] = 0
        elif o.op == "TON":
            if on:
                self.acc[s] = min(self.acc[s] + self.scan_ms, o.k * 100)
            else:
                self.acc[s] = 0
            self.bit[s] = on and self.acc[s] >= o.k * 100
        elif o.op == "CTU":
            if on and not self._cprev.get(key, False) and self.cnt[s] < o.k:
                self.cnt[s] += 1
            self._cprev[key] = on
            self.bit[s] = self.cnt[s] >= o.k
        elif o.op == "MOV":
            if on:
                self.word[s] = self.word[o.k] if isinstance(o.k, str) else o.k
        else:
            raise ValueError(o.op)
