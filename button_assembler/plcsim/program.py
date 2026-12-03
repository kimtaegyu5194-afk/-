"""버튼 자동 조립기 래더 프로그램 (가정 사양, LS XGB 기준).

대상 PLC: LS ELECTRIC XGB XBC-H 타입 64점 본체 (XBC-DR64H / XBC-DN64H)
  입력 32점 P00000~P0001F, 출력 32점 P00020~P0003F  (이 프로그램은 입력 21점, 출력 12점 사용)
  S/SU/E 타입이나 증설 모듈을 쓰면 출력 시작 번지가 달라지므로 XG5000 의 I/O 파라미터와 대조할 것.

설비 구성 (공압 3축 + 비전 판정):
  CY1 클램프 실린더  : 복동 솔레노이드 P00020/P00021, 리드 스위치 P00013/P00014
  CY2 이송 실린더    : 복동 솔레노이드 P00022/P00023, 리드 스위치 P00015/P00016
  CY3 가압 실린더    : 단동 솔레노이드 P00024 (OFF 시 상승), 리드 스위치 P00017/P00018
  비전 판정          : 트리거 P00025, 결과 P00019(OK)/P0001A(NG)

자동 사이클:
  S1 클램프 전진 -> S2 이송 전진 -> S3 가압 하강 -> S4 가압 유지(0.5 s)
  -> S5 가압 상승 -> S6 비전 판정 -> S7 이송 후진 -> S8 클램프 후진 -> S9 취출 대기

타이머는 모두 TON, 100 ms 영역이므로 설정값 5 = 0.5 s.
"""
from __future__ import annotations

from .ladder import AND, OR, Device, Out, Program, Rung

# (심볼, LS XGB 주소, 설명)
DEVICES = [
    # ---- 입력: 조작반 (P0000 워드) ----
    ("PB_START_L", "P00000", "양수 기동 버튼 (좌)"),
    ("PB_START_R", "P00001", "양수 기동 버튼 (우)"),
    ("PB_RESET", "P00002", "리셋 / NG 확인 버튼"),
    ("PB_HOME", "P00003", "원점복귀 버튼"),
    ("EMG_OK", "P00004", "비상정지 (b접점 배선, 정상 = ON)"),
    ("SS_AUTO", "P00005", "자동/수동 셀렉터 (ON = 자동)"),
    ("PB_MAN_CLAMP_FWD", "P00006", "수동: 클램프 전진"),
    ("PB_MAN_CLAMP_BWD", "P00007", "수동: 클램프 후진"),
    ("PB_MAN_TRANS_FWD", "P00008", "수동: 이송 전진"),
    ("PB_MAN_TRANS_BWD", "P00009", "수동: 이송 후진"),
    # ---- 입력: 센서 (P0001 워드) ----
    ("PS_AIR", "P00010", "공압 압력 스위치 (ON = 정상)"),
    ("PH_HOUSING", "P00011", "하우징 유무 센서"),
    ("PH_BUTTON", "P00012", "버튼 유무 센서"),
    ("LS_CLAMP_FWD", "P00013", "클램프 전진단 리드 스위치"),
    ("LS_CLAMP_BWD", "P00014", "클램프 후진단 리드 스위치"),
    ("LS_TRANS_FWD", "P00015", "이송 전진단 (가압 위치) 리드 스위치"),
    ("LS_TRANS_BWD", "P00016", "이송 후진단 (투입 위치) 리드 스위치"),
    ("LS_PRESS_DN", "P00017", "가압 하강단 리드 스위치"),
    ("LS_PRESS_UP", "P00018", "가압 상승단 리드 스위치"),
    ("VIS_OK", "P00019", "비전 판정 OK"),
    ("VIS_NG", "P0001A", "비전 판정 NG"),
    # ---- 출력: 솔레노이드 · 비전 (P0002 워드 하위) ----
    ("SOL_CLAMP_FWD", "P00020", "클램프 전진 솔레노이드"),
    ("SOL_CLAMP_BWD", "P00021", "클램프 후진 솔레노이드"),
    ("SOL_TRANS_FWD", "P00022", "이송 전진 솔레노이드"),
    ("SOL_TRANS_BWD", "P00023", "이송 후진 솔레노이드"),
    ("SOL_PRESS_DN", "P00024", "가압 하강 솔레노이드 (단동)"),
    ("VIS_TRIG", "P00025", "비전 트리거"),
    # ---- 출력: 표시 (P0002 워드 상위) ----
    ("TL_GREEN", "P00028", "타워램프 녹색 (운전 중)"),
    ("TL_YELLOW", "P00029", "타워램프 황색 (대기)"),
    ("TL_RED", "P0002A", "타워램프 적색 (이상)"),
    ("BUZZER", "P0002B", "부저"),
    ("PL_OK", "P0002C", "판정 OK 램프"),
    ("PL_NG", "P0002D", "판정 NG 램프"),
    # ---- 내부 릴레이: 상태 ----
    ("RUN_OK", "M00000", "운전 가능 (비상정지/공압/이상 없음)"),
    ("ORIGIN", "M00001", "원점 (전 실린더 복귀)"),
    ("TWO_HAND", "M00002", "양수 조작 성립"),
    ("AUTO_MODE", "M00003", "자동 모드"),
    ("MAN_MODE", "M00004", "수동 모드"),
    ("CYCLE_ON", "M00005", "사이클 진행 중"),
    ("HOMING", "M00006", "원점복귀 중"),
    ("JUDGE_OK", "M00007", "판정 OK 기억"),
    ("JUDGE_NG", "M00008", "판정 NG 기억"),
    # ---- 내부 릴레이: 스텝 (비트 번호 = 스텝 번호) ----
    ("S1", "M00011", "스텝1 클램프 전진"),
    ("S2", "M00012", "스텝2 이송 전진"),
    ("S3", "M00013", "스텝3 가압 하강"),
    ("S4", "M00014", "스텝4 가압 유지"),
    ("S5", "M00015", "스텝5 가압 상승"),
    ("S6", "M00016", "스텝6 비전 판정"),
    ("S7", "M00017", "스텝7 이송 후진"),
    ("S8", "M00018", "스텝8 클램프 후진"),
    ("S9", "M00019", "스텝9 취출 대기"),
    # ---- 내부 릴레이: 이상 ----
    ("ALM_EMG", "M00020", "이상: 비상정지"),
    ("ALM_AIR", "M00021", "이상: 공압 저하"),
    ("ALM_STEP", "M00022", "이상: 스텝 타임아웃"),
    ("ALM_ANY", "M00023", "이상 종합"),
    # ---- 타이머 (100 ms 영역 T0000~T0191) ----
    ("T_2H", "T0000", "양수 동시성 감시 0.5 s"),
    ("T_DWELL", "T0001", "가압 유지 0.5 s"),
    ("T_VIS", "T0002", "비전 트리거 안정 지연 0.2 s"),
    ("T_AIR", "T0003", "공압 저하 필터 0.5 s"),
    ("T_CLR", "T0004", "카운터 클리어 길게 누름 3 s"),
    # ---- 스텝 감시 타이머 (번호 끝자리 = 스텝 번호) ----
    ("T_S1", "T0011", "S1 감시 5 s"),
    ("T_S2", "T0012", "S2 감시 5 s"),
    ("T_S3", "T0013", "S3 감시 5 s"),
    ("T_S5", "T0015", "S5 감시 5 s"),
    ("T_S6", "T0016", "S6 비전 응답 감시 2 s"),
    ("T_S7", "T0017", "S7 감시 5 s"),
    ("T_S8", "T0018", "S8 감시 5 s"),
    ("T_HOME", "T0020", "원점복귀 감시 10 s"),
    # ---- 카운터 / 데이터 ----
    ("C_OK", "C0000", "양품 수량"),
    ("C_NG", "C0001", "불량 수량"),
    ("D_STEP", "D00000", "현재 스텝 번호 (0 대기, 1~9, 20 원점복귀)"),
    ("D_ALM", "D00001", "이상 코드 (멈춘 스텝 번호 / 20 원점복귀 / 30 비상정지 / 31 공압)"),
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
