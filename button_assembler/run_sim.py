#!/usr/bin/env python3
"""버튼 조립기 시뮬레이션을 터미널에서 실행한다.

  python run_sim.py                                   # 정상 운전 20 s
  python run_sim.py --fault reed_press_dn_dead        # 고장 주입 -> 이상 코드와 점검 순서 출력
  python run_sim.py --fault press_jam --repair 10     # 10 s 에 수리 -> 리셋 -> 원점복귀 -> 재가동
  python run_sim.py --time 8 --chart                  # 타이밍 차트
  python run_sim.py --pressure 0.2                    # 공급 압력 P [MPa]
"""
import argparse

from plcsim.plant import FAULTS, Params
from plcsim.sim import TRACE_SIGNALS, Sim, diagnose


def chart(sim: Sim, col_ms: int = 100) -> str:
    step = col_ms // sim.dt_ms
    rows = sim.trace[::step]
    out = []
    for s in TRACE_SIGNALS:
        d = sim.program.devices.get(s)
        line = "".join("█" if r[2][s] else "▁" for r in rows)
        out.append(f"{d.addr:>6} {s:<14} {line}")
    ticks = "".join(str(int(r[0] / 1000) % 10) if r[0] % 1000 < col_ms else " " for r in rows)
    out.append(f"{'':>6} {'t [s]':<14} {ticks}")
    out.append(f"{'D00000':>6} {'D_STEP':<14} " + "".join(str(r[1] % 10) for r in rows))
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--time", type=float, default=20.0, help="시뮬레이션 시간 [s]")
    ap.add_argument("--fault", action="append", default=[], choices=sorted(FAULTS), help="주입할 고장")
    ap.add_argument("--repair", type=float, help="이 시각 [s] 에 고장 해제 후 리셋 -> 원점복귀")
    ap.add_argument("--pressure", type=float, default=0.5, help="공급 압력 P [MPa]")
    ap.add_argument("--defect-every", type=int, default=0, help="n 번째 제품마다 불량품 투입")
    ap.add_argument("--chart", action="store_true", help="타이밍 차트 출력 (1칸 = 100 ms)")
    a = ap.parse_args()

    sim = Sim(params=Params(P=a.pressure), faults=a.fault)
    sim.op.defect_every = a.defect_every
    sim.keep_trace = a.chart
    if a.repair is not None:
        sim.at(a.repair, lambda s: s.plant.faults.clear())
        sim.pulse(a.repair + 0.5, "PB_RESET")
        sim.pulse(a.repair + 1.0, "PB_HOME")
    sim.run(a.time)

    shown = 0
    for t, kind, text in sim.events:
        print(f"[{t / 1000:7.2f} s] {text}")
        if kind == "alarm" and "발생" in text:
            _, code, snap = sim.alarms[shown]
            shown += 1
            for line in diagnose(sim.program, code, snap):
                print(" " * 13 + line)
    pr = sim.plant.pr
    print(f"\n양품 C0000 = {sim.plc.cnt['C_OK']}, 불량 C0001 = {sim.plc.cnt['C_NG']}, "
          f"이상 {len(sim.alarms)}회, 충돌 {'있음: ' + sim.plant.crash if sim.plant.crash else '없음'}")
    if sim.cycle_times:
        print(f"사이클 타임 평균 {sum(sim.cycle_times) / len(sim.cycle_times):.2f} s (기동 -> 클램프 후진 완료)")
    print(f"가압 추력 F = eta*P*pi*D^2/4 = {pr.eta}*{pr.P}*pi*{pr.D_press:g}^2/4 = {pr.press_thrust():.0f} N "
          f"(필요 F_req = {pr.F_req:g} N)")
    if a.chart:
        print("\n" + chart(sim))


if __name__ == "__main__":
    main()
