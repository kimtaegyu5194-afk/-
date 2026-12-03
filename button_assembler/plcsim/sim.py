"""PLC + 설비 + 작업자를 한 주기(10 ms)씩 묶어 돌리는 시뮬레이터와 고장 진단."""
from __future__ import annotations

from .plant import Operator, Params, Plant
from .plc import PLC
from .program import ALM_AIR, ALM_EMG, ALM_HOME, STEP_IO, STEP_NAMES, build

TRACE_SIGNALS = [
    "TWO_HAND", "SOL_CLAMP_FWD", "LS_CLAMP_FWD", "SOL_TRANS_FWD", "LS_TRANS_FWD",
    "SOL_PRESS_DN", "LS_PRESS_DN", "LS_PRESS_UP", "VIS_TRIG", "VIS_OK", "VIS_NG",
    "SOL_TRANS_BWD", "LS_TRANS_BWD", "SOL_CLAMP_BWD", "LS_CLAMP_BWD", "TL_RED",
]


def diagnose(program, code: int, snap: dict) -> list:
    """이상 코드와 이상 순간의 I/O 스냅샷으로 점검 순서를 만든다.

    순서: 멈춘 스텝 -> 신호(전기) -> 공압 -> 기구.
    """
    a = lambda s: f"{program.dev(s).addr} {s}"
    on = lambda s: "ON" if snap.get(s) else "OFF"
    if code == ALM_EMG:
        return [f"비상정지 입력 {a('EMG_OK')} OFF.", "비상정지 버튼 해제 -> 리셋 -> 원점복귀."]
    if code == ALM_AIR:
        return [f"압력 스위치 {a('PS_AIR')} OFF 가 0.5 s 이상 지속.",
                "공급 압력 P, 레귤레이터 설정, 에어 호스 누설을 확인."]
    if code == ALM_HOME:
        return ["원점복귀가 10 s 안에 끝나지 않음.",
                f"복귀단 센서: {a('LS_PRESS_UP')}={on('LS_PRESS_UP')}, "
                f"{a('LS_TRANS_BWD')}={on('LS_TRANS_BWD')}, {a('LS_CLAMP_BWD')}={on('LS_CLAMP_BWD')}",
                "OFF 인 센서의 실린더를 전기 -> 공압 -> 기구 순으로 점검."]
    if code == 6:
        return [f"S6 비전 판정: 트리거({a('VIS_TRIG')}) 후 2 s 안에 "
                f"OK({a('VIS_OK')})/NG({a('VIS_NG')}) 응답 없음.",
                "비전 컨트롤러 RUN 상태, 트리거 배선, 결과 출력 배선을 확인."]
    if code not in STEP_IO:
        return [f"알 수 없는 이상 코드 {code}"]
    out, arrive, leave = STEP_IO[code]
    lines = [f"[1 단계] {STEP_NAMES[code]} 에서 정지. 기다리던 입력: {a(arrive)} = {on(arrive)}"]
    if out:
        lines.append(f"[2 신호] 출력 {a(out)} = {on(out)}"
                     + ("" if snap.get(out) else "  <- 출력이 안 나감: 래더에서 인터록 조건 확인"
                        + (" (S3 는 양수 버튼을 누르고 있어야 출력됨)" if code == 3 else "")))
    else:
        lines.append(f"[2 신호] 출력 {a('SOL_PRESS_DN')} = {on('SOL_PRESS_DN')} (OFF 여야 상승)")
    if snap.get(leave):
        lines.append(f"[3 공압] 출발 센서 {a(leave)} 가 아직 ON -> 실린더가 출발하지 않음.")
        lines.append("         솔레노이드 코일 통전(램프), 밸브 수동 조작으로 전환 여부, 공급 압력 P 확인.")
    else:
        lines.append(f"[3 공압] 출발 센서 {a(leave)} OFF -> 실린더는 출발함. 밸브·압력은 정상으로 추정.")
        lines.append("[4 기구] 실린더가 끝까지 갔는지 눈으로 확인:")
        lines.append(f"         끝까지 갔다 -> 도착 센서 {a(arrive)} 의 위치 틀어짐·단선.")
        lines.append("         중간에 멈췄다 -> 기구 간섭, 가이드 마모, 스피드 컨트롤러 과조임, "
                     "추력 F = eta*P*pi*D^2/4 부족.")
    return lines


class Sim:
    def __init__(self, params: Params | None = None, operator: bool = True, faults=()):
        self.program = build()
        self.plc = PLC(self.program)
        self.plant = Plant(params)
        self.plant.faults |= set(faults)
        self.op = Operator(operator)
        self.dt_ms = self.plant.pr.dt_ms
        self.t_ms = 0
        self.y = {d.sym: False for d in self.program.of_kind("Q")}
        self.x = {}
        self.events = []  # (t_ms, kind, text)
        self.alarms = []  # (t_ms, code, snapshot)
        self.trace = []  # (t_ms, D_STEP, {signal: bool})
        self.keep_trace = False
        self._sched = []
        self._prev = dict(step=0, alm=False, ok=0, ng=0, housing=False)
        self._t_start = None
        self.cycle_times = []

    def at(self, t_s: float, fn) -> None:
        """t_s 초 시점에 fn(sim) 을 실행한다."""
        self._sched.append((round(t_s * 1000), fn))
        self._sched.sort(key=lambda e: e[0])

    def tick(self) -> None:
        while self._sched and self._sched[0][0] <= self.t_ms:
            self._sched.pop(0)[1](self)
        self.op.step(self.plant, self.y, self.dt_ms)
        self.plant.step(self.y)
        self.x = {**self.plant.sensors(), **self.op.inputs}
        y_prev = self.y
        self.y = self.plc.scan(self.x)
        self.t_ms += self.dt_ms
        self._observe(y_prev)

    def run(self, seconds: float) -> "Sim":
        for _ in range(round(seconds * 1000 / self.dt_ms)):
            self.tick()
        return self

    def _observe(self, y_prev: dict) -> None:
        plc, pv, t = self.plc, self._prev, self.t_ms
        ev = lambda kind, text: self.events.append((t, kind, text))
        if self.plant.housing != pv["housing"]:
            ev("part", "부품 투입" + ("" if self.plant.button else " (버튼 없음)")
               if self.plant.housing else "제품 취출")
        step = plc.word["D_STEP"]
        alm = plc.bit["ALM_ANY"]
        if alm and not pv["alm"]:
            code = plc.word["D_ALM"]
            snap = {**self.x, **y_prev}  # 이상 직전 스캔의 출력 상태
            self.alarms.append((t, code, snap))
            ev("alarm", f"이상 발생 D_ALM={code}")
        if not alm and pv["alm"]:
            ev("alarm", "이상 리셋")
        if step != pv["step"] and not alm:
            ev("step", STEP_NAMES.get(step, str(step)))
            if step == 1:
                self._t_start = t
        for key, cnt, label in (("ok", "C_OK", "판정 OK"), ("ng", "C_NG", "판정 NG")):
            if plc.cnt[cnt] > pv[key]:
                ev("judge", f"{label}  (C_OK={plc.cnt['C_OK']}, C_NG={plc.cnt['C_NG']})")
        if step == 9 and pv["step"] == 8 and self._t_start is not None:
            self.cycle_times.append((t - self._t_start) / 1000)
            ev("cycle", f"사이클 타임 {self.cycle_times[-1]:.2f} s")
        if self.plant.crash and not pv.get("crash"):
            ev("crash", "충돌: " + self.plant.crash)
        pv.update(step=step, alm=alm, ok=plc.cnt["C_OK"], ng=plc.cnt["C_NG"],
                  housing=self.plant.housing, crash=self.plant.crash)
        if self.keep_trace:
            allb = {**self.x, **self.y, "TWO_HAND": plc.bit["TWO_HAND"]}
            self.trace.append((t, step, {s: bool(allb[s]) for s in TRACE_SIGNALS}))

    # ---- 조작 편의 ----
    def press(self, sym: str, on: bool = True) -> None:
        self.op.inputs[sym] = on

    def pulse(self, t_s: float, sym: str, width_s: float = 0.2) -> None:
        self.at(t_s, lambda s: s.press(sym, True))
        self.at(t_s + width_s, lambda s: s.press(sym, False))

    def signature(self) -> list:
        """JS 구현과의 대조용: 주기마다 (스텝, 이상코드, 출력 비트열, 실린더 위치)."""
        ys = "".join("1" if self.y[d.sym] else "0" for d in self.program.of_kind("Q"))
        return [self.plc.word["D_STEP"], self.plc.word["D_ALM"], ys,
                round(self.plant.clamp.x, 6), round(self.plant.trans.x, 6), round(self.plant.press.x, 6),
                self.plc.cnt["C_OK"], self.plc.cnt["C_NG"]]
