"""버튼 자동 조립기 래더 프로그램 (가정 사양).

설비 구성 (공압 3축 + 비전 판정):
  CY1 클램프 실린더  : 복동 솔레노이드 Y0/Y1, 리드 스위치 X11/X12
  CY2 이송 실린더    : 복동 솔레노이드 Y2/Y3, 리드 스위치 X13/X14
  CY3 가압 실린더    : 단동 솔레노이드 Y4 (OFF 시 상승), 리드 스위치 X15/X16
  비전 판정          : 트리거 Y5, 결과 X17(OK)/X20(NG)

자동 사이클:
  S1 클램프 전진 -> S2 이송 전진 -> S3 가압 하강 -> S4 가압 유지(0.5 s)
  -> S5 가압 상승 -> S6 비전 판정 -> S7 이송 후진 -> S8 클램프 후진 -> S9 취출 대기

타이머 설정값 K 는 100 ms 단위 (K5 = 0.5 s).
"""
from __future__ import annotations

from .ladder import AND, OR, Device, Out, Program, Rung

# (심볼, MELSEC 주소, 코멘트)
DEVICES = [
    # ---- 입력 ----
    ("PB_START_L", "X0", "양수 기동 버튼 (좌)"),
    ("PB_START_R", "X1", "양수 기동 버튼 (우)"),
    ("PB_RESET", "X2", "리셋 / NG 확인 버튼"),
    ("PB_HOME", "X3", "원점복귀 버튼"),
    ("EMG_OK", "X4", "비상정지 (b접점 배선, 정상 = ON)"),
    ("SS_AUTO", "X5", "자동/수동 셀렉터 (ON = 자동)"),
    ("PS_AIR", "X6", "공압 압력 스위치 (ON = 정상)"),
    ("PH_HOUSING", "X7", "하우징 유무 센서"),
    ("PH_BUTTON", "X10", "버튼 유무 센서"),
    ("LS_CLAMP_FWD", "X11", "클램프 전진단 리드 스위치"),
    ("LS_CLAMP_BWD", "X12", "클램프 후진단 리드 스위치"),
    ("LS_TRANS_FWD", "X13", "이송 전진단 (가압 위치) 리드 스위치"),
    ("LS_TRANS_BWD", "X14", "이송 후진단 (투입 위치) 리드 스위치"),
    ("LS_PRESS_DN", "X15", "가압 하강단 리드 스위치"),
    ("LS_PRESS_UP", "X16", "가압 상승단 리드 스위치"),
    ("VIS_OK", "X17", "비전 판정 OK"),
    ("VIS_NG", "X20", "비전 판정 NG"),
    ("PB_MAN_CLAMP_FWD", "X21", "수동: 클램프 전진"),
    ("PB_MAN_CLAMP_BWD", "X22", "수동: 클램프 후진"),
    ("PB_MAN_TRANS_FWD", "X23", "수동: 이송 전진"),
    ("PB_MAN_TRANS_BWD", "X24", "수동: 이송 후진"),
    # ---- 출력 ----
    ("SOL_CLAMP_FWD", "Y0", "클램프 전진 솔레노이드"),
    ("SOL_CLAMP_BWD", "Y1", "클램프 후진 솔레노이드"),
    ("SOL_TRANS_FWD", "Y2", "이송 전진 솔레노이드"),
    ("SOL_TRANS_BWD", "Y3", "이송 후진 솔레노이드"),
    ("SOL_PRESS_DN", "Y4", "가압 하강 솔레노이드 (단동)"),
    ("VIS_TRIG", "Y5", "비전 트리거"),
    ("TL_GREEN", "Y6", "타워램프 녹색 (운전 중)"),
    ("TL_YELLOW", "Y7", "타워램프 황색 (대기)"),
    ("TL_RED", "Y10", "타워램프 적색 (이상)"),
    ("BUZZER", "Y11", "부저"),
    ("PL_OK", "Y12", "판정 OK 램프"),
    ("PL_NG", "Y13", "판정 NG 램프"),
    # ---- 내부 릴레이 ----
    ("RUN_OK", "M0", "운전 가능 (비상정지/공압/이상 없음)"),
    ("ORIGIN", "M1", "원점 (전 실린더 복귀)"),
    ("TWO_HAND", "M2", "양수 조작 성립"),
    ("AUTO_MODE", "M3", "자동 모드"),
    ("MAN_MODE", "M4", "수동 모드"),
    ("CYCLE_ON", "M5", "사이클 진행 중"),
    ("HOMING", "M6", "원점복귀 중"),
    ("JUDGE_OK", "M7", "판정 OK 기억"),
    ("JUDGE_NG", "M8", "판정 NG 기억"),
    ("S1", "M10", "스텝1 클램프 전진"),
    ("S2", "M11", "스텝2 이송 전진"),
    ("S3", "M12", "스텝3 가압 하강"),
    ("S4", "M13", "스텝4 가압 유지"),
    ("S5", "M14", "스텝5 가압 상승"),
    ("S6", "M15", "스텝6 비전 판정"),
    ("S7", "M16", "스텝7 이송 후진"),
    ("S8", "M17", "스텝8 클램프 후진"),
    ("S9", "M18", "스텝9 취출 대기"),
    ("ALM_EMG", "M30", "이상: 비상정지"),
    ("ALM_AIR", "M31", "이상: 공압 저하"),
    ("ALM_STEP", "M32", "이상: 스텝 타임아웃"),
    ("ALM_ANY", "M34", "이상 종합"),
    # ---- 타이머 (100 ms) ----
    ("T_2H", "T0", "양수 동시성 감시 0.5 s"),
    ("T_DWELL", "T1", "가압 유지 0.5 s"),
    ("T_VIS", "T2", "비전 트리거 안정 지연 0.2 s"),
    ("T_AIR", "T3", "공압 저하 필터 0.5 s"),
    ("T_CLR", "T4", "카운터 클리어 길게 누름 3 s"),
    ("T_S1", "T10", "S1 감시 5 s"),
    ("T_S2", "T11", "S2 감시 5 s"),
    ("T_S3", "T12", "S3 감시 5 s"),
    ("T_S5", "T14", "S5 감시 5 s"),
    ("T_S6", "T15", "S6 비전 응답 감시 2 s"),
    ("T_S7", "T16", "S7 감시 5 s"),
    ("T_S8", "T17", "S8 감시 5 s"),
    ("T_HOME", "T19", "원점복귀 감시 10 s"),
    # ---- 카운터 / 데이터 ----
    ("C_OK", "C0", "양품 수량"),
    ("C_NG", "C1", "불량 수량"),
    ("D_STEP", "D0", "현재 스텝 번호 (0 대기, 1~9, 20 원점복귀)"),
    ("D_ALM", "D1", "이상 코드 (멈춘 스텝 번호 / 20 원점복귀 / 30 비상정지 / 31 공압)"),
]

# D_ALM 이상 코드
ALM_HOME, ALM_EMG, ALM_AIR = 20, 30, 31

STEPS = ["S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9"]
STEP_NAMES = {
    0: "대기",
    1: "S1 클램프 전진",
    2: "S2 이송 전진",
    3: "S3 가압 하강",
    4: "S4 가압 유지",
    5: "S5 가압 상승",
    6: "S6 비전 판정",
    7: "S7 이송 후진",
    8: "S8 클램프 후진",
    9: "S9 취출 대기",
    20: "원점복귀",
}

# 스텝 번호 -> (구동 출력, 도착 센서, 출발 센서): 고장 진단에 쓴다
STEP_IO = {
    1: ("SOL_CLAMP_FWD", "LS_CLAMP_FWD", "LS_CLAMP_BWD"),
    2: ("SOL_TRANS_FWD", "LS_TRANS_FWD", "LS_TRANS_BWD"),
    3: ("SOL_PRESS_DN", "LS_PRESS_DN", "LS_PRESS_UP"),
    5: (None, "LS_PRESS_UP", "LS_PRESS_DN"),
    7: ("SOL_TRANS_BWD", "LS_TRANS_BWD", "LS_TRANS_FWD"),
    8: ("SOL_CLAMP_BWD", "LS_CLAMP_BWD", "LS_CLAMP_FWD"),
}


def build() -> Program:
    p = Program("버튼 자동 조립기")
    for sym, addr, cmt in DEVICES:
        p.devices[sym] = Device(sym, addr, cmt)

    sec = ""

    def rung(comment, expr, *outs):
        p.rungs.append(Rung(sec, comment, AND(expr), list(outs)))

    OUT = lambda s: Out("OUT", s)
    SET = lambda s: Out("SET", s)
    RST = lambda s: Out("RST", s)
    TON = lambda s, k: Out("TON", s, k)
    CTU = lambda s, k: Out("CTU", s, k)
    MOV = lambda k, d: Out("MOV", d, k)

    # ------------------------------------------------------------------
    sec = "1. 이상 감지 · 인터록"
    rung("이상 리셋 (원인이 남아 있으면 아래 렁에서 다시 SET)",
         AND("^PB_RESET", "EMG_OK", "PS_AIR"),
         RST("ALM_EMG"), RST("ALM_AIR"), RST("ALM_STEP"), MOV(0, "D_ALM"))
    rung("비상정지", "!EMG_OK", SET("ALM_EMG"), MOV(ALM_EMG, "D_ALM"))
    rung("공압 저하 필터", "!PS_AIR", TON("T_AIR", 5))
    rung("공압 저하", "T_AIR", SET("ALM_AIR"), MOV(ALM_AIR, "D_ALM"))
    for s, k in (("S1", 50), ("S2", 50), ("S3", 50), ("S5", 50), ("S6", 20), ("S7", 50), ("S8", 50)):
        rung(f"{s} 감시 타이머: 스텝이 {k / 10:g} s 안에 끝나지 않으면 이상", s, TON("T_" + s, k))
    rung("원점복귀 감시 타이머", "HOMING", TON("T_HOME", 100))
    rung("스텝 타임아웃: 멈춘 스텝 번호 D_STEP 을 이상 코드 D_ALM 에 기록",
         OR("T_S1", "T_S2", "T_S3", "T_S5", "T_S6", "T_S7", "T_S8", "T_HOME"),
         SET("ALM_STEP"), MOV("D_STEP", "D_ALM"))
    rung("이상 종합", OR("ALM_EMG", "ALM_AIR", "ALM_STEP"), OUT("ALM_ANY"))
    rung("이상 발생 시 진행 스텝 해제 (S9 취출 대기는 유지)", "ALM_ANY",
         *[RST(s) for s in STEPS[:8]], RST("HOMING"))
    rung("운전 가능", AND("EMG_OK", "PS_AIR", "!ALM_ANY"), OUT("RUN_OK"))

    # ------------------------------------------------------------------
    sec = "2. 운전 모드 · 기동 조건"
    rung("원점: 3개 실린더 모두 복귀단 ON, 전진단 OFF",
         AND("LS_CLAMP_BWD", "!LS_CLAMP_FWD", "LS_TRANS_BWD", "!LS_TRANS_FWD",
             "LS_PRESS_UP", "!LS_PRESS_DN"),
         OUT("ORIGIN"))
    rung("사이클 진행 중", OR(*STEPS), OUT("CYCLE_ON"))
    rung("대기 중이면 스텝 번호 0 (이상 중에는 멈춘 스텝 번호를 유지)",
         AND("!CYCLE_ON", "!HOMING", "!ALM_ANY"), MOV(0, "D_STEP"))
    rung("자동 모드", AND("SS_AUTO", "RUN_OK"), OUT("AUTO_MODE"))
    rung("수동 모드", AND("!SS_AUTO", "RUN_OK", "!CYCLE_ON", "!HOMING"), OUT("MAN_MODE"))
    rung("양수 동시성 타이머: 첫 버튼부터 0.5 s", OR("PB_START_L", "PB_START_R"), TON("T_2H", 5))
    rung("양수 조작 성립: 0.5 s 안에 둘 다 누름, 둘 다 누르는 동안 자기유지",
         AND("PB_START_L", "PB_START_R", OR("!T_2H", "TWO_HAND")),
         OUT("TWO_HAND"))

    # ------------------------------------------------------------------
    sec = "3. 원점복귀"
    rung("원점복귀 시작", AND("^PB_HOME", "RUN_OK", "!CYCLE_ON", "!ORIGIN"),
         SET("HOMING"), MOV(20, "D_STEP"))
    rung("원점복귀 완료", AND("HOMING", "ORIGIN"), RST("HOMING"))

    # ------------------------------------------------------------------
    sec = "4. 자동 시퀀스 (스텝 릴레이 SET/RST)"
    rung("기동: 자동 + 원점 + 부품 2종 있음 + 양수 조작 -> S1",
         AND("^TWO_HAND", "AUTO_MODE", "ORIGIN", "PH_HOUSING", "PH_BUTTON",
             "!CYCLE_ON", "!HOMING"),
         SET("S1"), RST("JUDGE_OK"), RST("JUDGE_NG"), MOV(1, "D_STEP"))
    rung("S1 -> S2: 클램프 전진단", AND("S1", "LS_CLAMP_FWD"), SET("S2"), RST("S1"), MOV(2, "D_STEP"))
    rung("S2 -> S3: 이송 전진단", AND("S2", "LS_TRANS_FWD"), SET("S3"), RST("S2"), MOV(3, "D_STEP"))
    rung("S3 -> S4: 가압 하강단", AND("S3", "LS_PRESS_DN"), SET("S4"), RST("S3"), MOV(4, "D_STEP"))
    rung("가압 유지 시간", "S4", TON("T_DWELL", 5))
    rung("S4 -> S5: 유지 완료", AND("S4", "T_DWELL"), SET("S5"), RST("S4"), MOV(5, "D_STEP"))
    rung("S5 -> S6: 가압 상승단", AND("S5", "LS_PRESS_UP"), SET("S6"), RST("S5"), MOV(6, "D_STEP"))
    rung("비전 트리거 전 안정 지연", "S6", TON("T_VIS", 2))
    rung("판정 OK 기억 (트리거 출력 이후의 결과만 채택)",
         AND("S6", "VIS_TRIG", "VIS_OK", "!VIS_NG"), SET("JUDGE_OK"))
    rung("판정 NG 기억", AND("S6", "VIS_TRIG", "VIS_NG"), SET("JUDGE_NG"))
    rung("S6 -> S7: 판정 완료", AND("S6", OR("JUDGE_OK", "JUDGE_NG")),
         SET("S7"), RST("S6"), MOV(7, "D_STEP"))
    rung("S7 -> S8: 이송 후진단", AND("S7", "LS_TRANS_BWD"), SET("S8"), RST("S7"), MOV(8, "D_STEP"))
    rung("S8 -> S9: 클램프 후진단", AND("S8", "LS_CLAMP_BWD"), SET("S9"), RST("S8"), MOV(9, "D_STEP"))
    rung("NG 확인: 리셋 버튼을 눌러야 취출 완료로 인정", AND("S9", "^PB_RESET"), RST("JUDGE_NG"))
    rung("사이클 종료: 제품 취출 확인", AND("S9", "!PH_HOUSING", "!JUDGE_NG"),
         RST("S9"))

    # ------------------------------------------------------------------
    sec = "5. 출력"
    rung("클램프 전진",
         AND(OR("S1", AND("MAN_MODE", "PB_MAN_CLAMP_FWD")), "!SOL_CLAMP_BWD"),
         OUT("SOL_CLAMP_FWD"))
    rung("클램프 후진: 이송 후진단 + 가압 상승단에서만",
         AND(OR("S8", "HOMING", AND("MAN_MODE", "PB_MAN_CLAMP_BWD")),
             "LS_TRANS_BWD", "LS_PRESS_UP", "!SOL_CLAMP_FWD"),
         OUT("SOL_CLAMP_BWD"))
    rung("이송 전진: 가압 상승단에서만",
         AND(OR("S2", AND("MAN_MODE", "PB_MAN_TRANS_FWD")), "LS_PRESS_UP", "!SOL_TRANS_BWD"),
         OUT("SOL_TRANS_FWD"))
    rung("이송 후진: 가압 상승단에서만",
         AND(OR("S7", "HOMING", AND("MAN_MODE", "PB_MAN_TRANS_BWD")),
             "LS_PRESS_UP", "!SOL_TRANS_FWD"),
         OUT("SOL_TRANS_BWD"))
    rung("가압 하강: 클램프 전진단 + 이송 전진단. S3 는 양수 버튼을 누르는 동안만 하강 (놓으면 상승)",
         AND(OR(AND(OR("S3", "MAN_MODE"), "TWO_HAND"), "S4"),
             "LS_CLAMP_FWD", "LS_TRANS_FWD", "RUN_OK"),
         OUT("SOL_PRESS_DN"))
    rung("비전 트리거", AND("S6", "T_VIS"), OUT("VIS_TRIG"))
    rung("타워램프 녹색: 운전 중", OR(AND("CYCLE_ON", "!S9"), "HOMING"), OUT("TL_GREEN"))
    rung("타워램프 황색: 대기", AND("RUN_OK", "!TL_GREEN"), OUT("TL_YELLOW"))
    rung("타워램프 적색: 이상", "ALM_ANY", OUT("TL_RED"))
    rung("부저: 이상 또는 NG", OR("ALM_ANY", "JUDGE_NG"), OUT("BUZZER"))
    rung("판정 OK 램프", "JUDGE_OK", OUT("PL_OK"))
    rung("판정 NG 램프", "JUDGE_NG", OUT("PL_NG"))

    # ------------------------------------------------------------------
    sec = "6. 생산 카운터"
    rung("양품 카운트", "JUDGE_OK", CTU("C_OK", 9999))
    rung("불량 카운트", "JUDGE_NG", CTU("C_NG", 9999))
    rung("수동 모드에서 리셋 3 s 길게 누름", AND("MAN_MODE", "PB_RESET"), TON("T_CLR", 30))
    rung("카운터 클리어", "T_CLR", RST("C_OK"), RST("C_NG"))

    p.validate()
    return p
