"""버튼 조립기 설비 모델: 공압 실린더 3축, 리드 스위치, 비전, 작업자.

web/sim_core.js 가 이 파일과 같은 연산을 같은 순서로 수행한다 (tests 에서 대조).
길이 [mm], 속도 [mm/s], 압력 [MPa], 힘 [N], 시간은 정수 [ms].
"""
from __future__ import annotations

import math
from dataclasses import dataclass

FAULTS = {
    "reed_press_dn_dead": "리드 스위치 LS_PRESS_DN 미감지 (가압 하강단, 단선·위치 틀어짐)",
    "reed_clamp_fwd_stuck": "리드 스위치 LS_CLAMP_FWD 고착 ON (클램프 전진단)",
    "sol_trans_fwd_dead": "솔레노이드 SOL_TRANS_FWD 코일 불량 (이송 전진 밸브 미전환)",
    "press_jam": "가압 실린더 기구 간섭 (스트로크 70 % 에서 정지)",
    "trans_slow": "이송 속도 저하 (스피드 컨트롤러 과조임, 1/8 배)",
    "vis_false_ng": "비전 오판정 (양품을 NG 로 판정)",
    "vis_dead": "비전 무응답",
    "no_button": "버튼 미공급 (작업자가 버튼을 올리지 않음)",
}


@dataclass
class Params:
    dt_ms: int = 10
    P: float = 0.5  # 공급 압력
    P_switch: float = 0.35  # 압력 스위치 설정
    P_min_move: float = 0.15  # 이 압력 미만이면 실린더 정지
    eta: float = 0.8  # 실린더 효율
    D_press: float = 40.0  # 가압 실린더 내경
    F_req: float = 300.0  # 버튼 압입에 필요한 힘
    fit_zone: float = 3.0  # 스트로크 끝 압입 구간
    reed_tol: float = 1.0
    vis_proc_ms: int = 300

    def press_thrust(self) -> float:
        """F = eta * P * pi * D^2 / 4"""
        return self.eta * self.P * math.pi * self.D_press * self.D_press / 4.0


class Cylinder:
    def __init__(self, stroke: float, v_fwd: float, v_bwd: float, double: bool):
        self.stroke, self.v_fwd, self.v_bwd, self.double = stroke, v_fwd, v_bwd, double
        self.x = 0.0
        self.dir = -1  # 밸브 스풀 위치: +1 전진, -1 후진

    def step(self, fwd: bool, bwd: bool, dt: float, air: bool, speed: float, limit: float) -> None:
        if self.double:
            if fwd and not bwd:
                self.dir = 1
            elif bwd and not fwd:
                self.dir = -1
        else:
            self.dir = 1 if fwd else -1
        if not air:
            return
        if self.dir > 0:
            if self.x < limit:
                self.x = min(self.x + self.v_fwd * speed * dt, limit)
        else:
            self.x = max(self.x - self.v_bwd * speed * dt, 0.0)


class Plant:
    def __init__(self, params: Params | None = None):
        self.pr = params or Params()
        self.clamp = Cylinder(20.0, 80.0, 80.0, True)
        self.trans = Cylinder(200.0, 250.0, 250.0, True)
        self.press = Cylinder(50.0, 100.0, 125.0, False)
        self.faults: set = set()
        self.housing = False
        self.button = False
        self.assembled = False
        self.defect = False
        self.vis_ok = False
        self.vis_ng = False
        self._vis_busy = False
        self._vis_ms = 0
        self._trig_prev = False
        self.crash = ""

    # ---- 부품 ----
    def load(self, with_button: bool = True, defect: bool = False) -> None:
        self.housing, self.button = True, with_button
        self.assembled, self.defect = False, defect

    def unload(self) -> None:
        self.housing = self.button = self.assembled = self.defect = False

    def at_origin(self) -> bool:
        t = self.pr.reed_tol
        return self.clamp.x <= t and self.trans.x <= t and self.press.x <= t

    # ---- 한 주기 ----
    def step(self, y: dict) -> None:
        pr, f = self.pr, self.faults
        dt = pr.dt_ms / 1000.0
        air = pr.P >= pr.P_min_move
        tol = pr.reed_tol

        self.clamp.step(y.get("SOL_CLAMP_FWD", False), y.get("SOL_CLAMP_BWD", False),
                        dt, air, 1.0, self.clamp.stroke)

        trans_x0 = self.trans.x
        self.trans.step(y.get("SOL_TRANS_FWD", False) and "sol_trans_fwd_dead" not in f,
                        y.get("SOL_TRANS_BWD", False),
                        dt, air, 0.125 if "trans_slow" in f else 1.0, self.trans.stroke)

        limit = self.press.stroke
        if self.button and pr.press_thrust() < pr.F_req:
            limit = self.press.stroke - pr.fit_zone  # 추력 부족: 압입 구간 직전에서 정지
        if "press_jam" in f:
            limit = min(limit, 0.7 * self.press.stroke)
        self.press.step(y.get("SOL_PRESS_DN", False), False, dt, air, 1.0, limit)

        if self.press.x > 5.0 and not self.crash:
            if self.trans.x != trans_x0:
                self.crash = "가압 하강 상태에서 이송 실린더 이동"
            elif self.trans.x < self.trans.stroke - tol:
                self.crash = "가압 위치가 아닌 곳에서 가압 하강"

        if (self.press.x >= self.press.stroke - 0.5 and self.housing and self.button
                and self.trans.x >= self.trans.stroke - tol):
            self.assembled = True

        trig = y.get("VIS_TRIG", False)
        if trig and not self._trig_prev:  # 새 트리거: 이전 결과 소거 후 촬상 시작
            self.vis_ok = self.vis_ng = False
            self._vis_busy, self._vis_ms = True, 0
        if self._vis_busy:
            if not trig:
                self._vis_busy = False
            else:
                self._vis_ms += pr.dt_ms
                if self._vis_ms >= pr.vis_proc_ms:
                    self._vis_busy = False
                    if "vis_dead" not in f:
                        good = self.assembled and not self.defect and "vis_false_ng" not in f
                        self.vis_ok, self.vis_ng = good, not good
        self._trig_prev = trig

    def sensors(self) -> dict:
        pr, f, tol = self.pr, self.faults, self.pr.reed_tol
        return {
            "PS_AIR": pr.P >= pr.P_switch,
            "PH_HOUSING": self.housing,
            "PH_BUTTON": self.button,
            "LS_CLAMP_FWD": self.clamp.x >= self.clamp.stroke - tol or "reed_clamp_fwd_stuck" in f,
            "LS_CLAMP_BWD": self.clamp.x <= tol,
            "LS_TRANS_FWD": self.trans.x >= self.trans.stroke - tol,
            "LS_TRANS_BWD": self.trans.x <= tol,
            "LS_PRESS_DN": self.press.x >= self.press.stroke - tol and "reed_press_dn_dead" not in f,
            "LS_PRESS_UP": self.press.x <= tol,
            "VIS_OK": self.vis_ok,
            "VIS_NG": self.vis_ng,
        }


class Operator:
    """작업자 모델: 부품 투입 -> 양수 기동 -> (NG 확인) -> 취출 을 반복한다."""

    T_LOAD, T_GAP, T_HOLD_MAX, T_ACK, T_UNLOAD, T_RETRY = 1200, 100, 8000, 300, 800, 2000

    def __init__(self, enabled: bool = True):
        self.enabled = enabled
        self.state = "idle"
        self.ms = 0
        self.saw_down = False
        self.cycles = 0
        self.defect_every = 0  # n 번째 제품마다 불량품 투입 (0 = 없음)
        self.inputs = {
            "PB_START_L": False, "PB_START_R": False, "PB_RESET": False, "PB_HOME": False,
            "EMG_OK": True, "SS_AUTO": True,
            "PB_MAN_CLAMP_FWD": False, "PB_MAN_CLAMP_BWD": False,
            "PB_MAN_TRANS_FWD": False, "PB_MAN_TRANS_BWD": False,
        }

    def _to(self, state: str) -> None:
        self.state, self.ms = state, 0

    def step(self, plant: Plant, y: dict, dt_ms: int) -> None:
        if not self.enabled:
            return
        i = self.inputs
        if y.get("TL_RED", False):  # 이상: 손을 떼고 기다린다 (리셋·원점복귀는 별도 조작)
            if self.state != "alarm":
                i["PB_START_L"] = i["PB_START_R"] = i["PB_RESET"] = False
                self._to("alarm")
            return
        self.ms += dt_ms
        s = self.state
        if s == "alarm":  # 이상이 해제되면 원점에서 재개
            if plant.at_origin():
                self._to("press" if plant.housing else "idle")
        elif s == "idle":
            if not plant.at_origin():
                self.ms = 0
            elif plant.housing:
                self._to("press")
            elif self.ms >= self.T_LOAD:
                self.cycles += 1
                bad = self.defect_every > 0 and self.cycles % self.defect_every == 0
                plant.load("no_button" not in plant.faults, bad)
                self._to("press")
        elif s == "press":
            i["PB_START_L"] = True
            if self.ms >= self.T_GAP:
                i["PB_START_R"] = True
                self.saw_down = False
                self._to("hold")
        elif s == "hold":
            # 가압이 내려갔다가 다시 올라오기 시작하는 것을 보고 손을 뗀다.
            down = plant.press.x >= plant.press.stroke - plant.pr.reed_tol
            self.saw_down = self.saw_down or down
            if (self.saw_down and not down) or self.ms >= self.T_HOLD_MAX:
                i["PB_START_L"] = i["PB_START_R"] = False
                self._to("wait" if self.saw_down else "blocked")
        elif s == "wait":
            if plant.at_origin() and (y.get("PL_OK", False) or y.get("PL_NG", False)):
                self._to("ack" if y.get("PL_NG", False) else "unload")
        elif s == "ack":
            i["PB_RESET"] = self.ms < self.T_ACK
            if not i["PB_RESET"]:
                self._to("unload")
        elif s == "unload":
            if self.ms >= self.T_UNLOAD:
                plant.unload()
                self._to("idle")
        elif s == "blocked":  # 기동 조건이 안 맞아 기계가 움직이지 않음 -> 잠시 뒤 재시도
            if self.ms >= self.T_RETRY:
                self._to("idle")
