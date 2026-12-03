"""시퀀스 · 인터록 · 니모닉 변환 검증.  실행: python -m pytest  (또는 python -m unittest)"""
import itertools
import random
import unittest

from plcsim import export
from plcsim.ladder import And, Contact
from plcsim.plant import Params
from plcsim.program import ALM_AIR, ALM_EMG, ALM_HOME, build
from plcsim.sim import Sim


def steps_of(sim):
    return [txt[:2] for _, kind, txt in sim.events if kind == "step" and txt.startswith("S")]


class NormalCycle(unittest.TestCase):
    def test_cycles_run_in_order(self):
        s = Sim().run(30)
        self.assertEqual(s.alarms, [])
        self.assertEqual(s.plant.crash, "")
        self.assertGreaterEqual(s.plc.cnt["C_OK"], 4)
        self.assertEqual(s.plc.cnt["C_NG"], 0)
        seq = steps_of(s)
        one = ["S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8", "S9"]
        self.assertEqual(seq[:18], one * 2)
        for ct in s.cycle_times:
            self.assertAlmostEqual(ct, 3.95, delta=0.05)

    def test_defective_part_is_judged_ng_and_needs_ack(self):
        s = Sim()
        s.op.defect_every = 2
        s.run(30)
        self.assertGreaterEqual(s.plc.cnt["C_NG"], 2)
        self.assertGreaterEqual(s.plc.cnt["C_OK"], 2)
        # 확인 버튼 없이는 다음 사이클로 넘어가지 않는다
        s = Sim()
        s.op.defect_every = 1
        s.op.T_ACK = 0
        s.run(20)
        self.assertEqual((s.plc.cnt["C_NG"], s.plc.word["D_STEP"]), (1, 9))
        self.assertTrue(s.y["PL_NG"] and s.y["BUZZER"])


class Faults(unittest.TestCase):
    def alarm(self, fault, seconds=20, **kw):
        s = Sim(faults=[fault], **kw).run(seconds)
        self.assertEqual(s.plant.crash, "")
        return s

    def test_step_timeouts_report_the_stalled_step(self):
        for fault, code in [("reed_press_dn_dead", 3), ("press_jam", 3),
                            ("sol_trans_fwd_dead", 2), ("trans_slow", 2), ("vis_dead", 6)]:
            with self.subTest(fault):
                s = self.alarm(fault)
                self.assertEqual([c for _, c, _ in s.alarms], [code])
                self.assertTrue(s.y["TL_RED"])
                self.assertFalse(s.plc.bit["CYCLE_ON"])
                self.assertEqual(s.plc.cnt["C_OK"], 0)

    def test_alarm_snapshot_separates_valve_from_sensor(self):
        # 밸브 불량: 출발 센서가 그대로 ON.  센서 불량/간섭: 출발 센서는 OFF.
        snap = self.alarm("sol_trans_fwd_dead").alarms[0][2]
        self.assertTrue(snap["SOL_TRANS_FWD"] and snap["LS_TRANS_BWD"])
        snap = self.alarm("reed_press_dn_dead").alarms[0][2]
        self.assertTrue(snap["SOL_PRESS_DN"] and not snap["LS_PRESS_UP"])

    def test_false_ng_counts_ng_only(self):
        s = self.alarm("vis_false_ng")
        self.assertEqual(s.alarms, [])
        self.assertEqual(s.plc.cnt["C_OK"], 0)
        self.assertGreaterEqual(s.plc.cnt["C_NG"], 2)

    def test_start_is_blocked_without_origin_or_parts(self):
        for fault in ("reed_clamp_fwd_stuck", "no_button"):
            with self.subTest(fault):
                s = self.alarm(fault)
                self.assertEqual(s.alarms, [])
                self.assertEqual(steps_of(s), [])
                self.assertEqual(s.plant.clamp.x, 0.0)

    def test_low_air_pressure(self):
        s = Sim(params=Params(P=0.2)).run(3)
        self.assertEqual([c for _, c, _ in s.alarms], [ALM_AIR])
        self.assertEqual(steps_of(s), [])

    def test_weak_thrust_cannot_finish_press_fit(self):
        # F = eta*P*pi*D^2/4 = 0.8*0.36*pi*40^2/4 = 362 N < F_req = 400 N
        s = Sim(params=Params(P=0.36, F_req=400.0)).run(12)
        self.assertEqual([c for _, c, _ in s.alarms], [3])
        self.assertAlmostEqual(s.alarms[0][2]["LS_PRESS_UP"], False)

    def test_emergency_stop_lifts_press_and_recovers_by_homing(self):
        s = Sim()
        s.at(2.6, lambda m: m.press("EMG_OK", False))  # S3 가압 하강 중
        s.run(4)
        self.assertEqual([c for _, c, _ in s.alarms], [ALM_EMG])
        self.assertEqual(s.plant.press.x, 0.0)  # 단동 밸브: 출력 OFF -> 상승
        self.assertEqual(s.plant.trans.x, 200.0)  # 복동 밸브: 위치 유지
        self.assertFalse(any(s.y[k] for k in s.y if k.startswith("SOL_")))
        # 버튼을 풀지 않으면 리셋되지 않는다
        s.pulse(4.2, "PB_RESET")
        s.run(1)
        self.assertTrue(s.plc.bit["ALM_ANY"])
        s.at(5.5, lambda m: m.press("EMG_OK", True))
        s.pulse(6.0, "PB_RESET")
        s.pulse(6.5, "PB_HOME")
        s.run(20)
        self.assertFalse(s.plc.bit["ALM_ANY"])
        self.assertEqual(s.plant.crash, "")
        self.assertGreaterEqual(s.plc.cnt["C_OK"], 2)

    def test_repair_then_reset_and_home(self):
        s = Sim(faults=["reed_press_dn_dead"]).run(9)
        self.assertEqual(s.alarms[0][1], 3)
        s.plant.faults.clear()
        s.pulse(9.5, "PB_RESET")
        s.pulse(10.0, "PB_HOME")
        s.run(15)
        self.assertEqual(len(s.alarms), 1)
        self.assertGreaterEqual(s.plc.cnt["C_OK"], 2)

    def test_homing_timeout(self):
        s = Sim()
        s.at(2.6, lambda m: m.press("EMG_OK", False))
        s.at(3.0, lambda m: (m.press("EMG_OK", True), setattr(m.plant.trans, "v_bwd", 5.0)))
        s.pulse(3.5, "PB_RESET")
        s.pulse(4.0, "PB_HOME")
        s.run(20)
        self.assertEqual([c for _, c, _ in s.alarms], [ALM_EMG, ALM_HOME])


class TwoHand(unittest.TestCase):
    def manual_sim(self):
        s = Sim(operator=False)
        s.plant.load()
        return s

    def test_must_be_pressed_within_half_second(self):
        s = self.manual_sim()
        s.at(0.5, lambda m: m.press("PB_START_L"))
        s.at(1.2, lambda m: m.press("PB_START_R"))
        s.run(3)
        self.assertEqual(steps_of(s), [])
        # 둘 다 놓았다가 다시 동시에 누르면 기동
        s.at(3.2, lambda m: (m.press("PB_START_L", False), m.press("PB_START_R", False)))
        s.at(3.6, lambda m: (m.press("PB_START_L"), m.press("PB_START_R")))
        s.run(1)
        self.assertEqual(steps_of(s)[:1], ["S1"])

    def test_tied_down_button_cannot_start(self):
        s = self.manual_sim()
        s.at(0.2, lambda m: m.press("PB_START_L"))  # 한쪽을 테이프로 고정한 상황
        for t in (1.0, 2.0, 3.0):
            s.pulse(t, "PB_START_R", 0.5)
        s.run(4)
        self.assertEqual(steps_of(s), [])

    def test_release_during_press_lifts_and_repress_resumes(self):
        s = self.manual_sim()
        both = lambda on: (lambda m: (m.press("PB_START_L", on), m.press("PB_START_R", on)))
        s.at(0.2, both(True))
        s.at(1.45, both(False))  # S3 하강 도중
        s.run(1.6)
        self.assertEqual(s.plc.word["D_STEP"], 3)
        self.assertFalse(s.y["SOL_PRESS_DN"])
        s.at(1.9, both(True))
        s.run(6)
        self.assertEqual(s.plc.cnt["C_OK"], 1)
        self.assertEqual(s.alarms, [])


class ManualMode(unittest.TestCase):
    def test_jog_and_interlocks(self):
        s = Sim(operator=False)
        s.press("SS_AUTO", False)
        s.plant.load()
        s.at(0.2, lambda m: m.press("PB_MAN_TRANS_FWD"))
        s.at(1.5, lambda m: (m.press("PB_MAN_TRANS_FWD", False), m.press("PB_START_L"), m.press("PB_START_R")))
        s.run(2.5)
        self.assertEqual(s.plant.trans.x, 200.0)
        self.assertEqual(s.plant.press.x, 0.0)  # 클램프 전진단이 아니므로 가압 불가
        s.at(2.6, lambda m: (m.press("PB_START_L", False), m.press("PB_START_R", False), m.press("PB_MAN_CLAMP_FWD")))
        s.at(3.2, lambda m: (m.press("PB_MAN_CLAMP_FWD", False), m.press("PB_START_L"), m.press("PB_START_R")))
        s.at(4.0, lambda m: m.press("PB_MAN_TRANS_BWD"))  # 가압 하강 중 이송 후진 시도
        s.run(2.5)
        self.assertEqual(s.plant.press.x, 50.0)
        self.assertEqual(s.plant.trans.x, 200.0)
        self.assertEqual(s.plant.crash, "")

    def test_random_button_mashing_never_crashes(self):
        buttons = ["PB_START_L", "PB_START_R", "PB_RESET", "PB_HOME", "EMG_OK", "SS_AUTO",
                   "PB_MAN_CLAMP_FWD", "PB_MAN_CLAMP_BWD", "PB_MAN_TRANS_FWD", "PB_MAN_TRANS_BWD"]
        for seed in range(40):
            rng = random.Random(seed)
            s = Sim(operator=False)
            s.plant.load()
            for _ in range(3000):
                if rng.random() < 0.03:
                    b = rng.choice(buttons)
                    s.press(b, not s.op.inputs[b])
                if rng.random() < 0.002:
                    s.plant.pr.P = rng.choice([0.5, 0.5, 0.3, 0.1])
                if rng.random() < 0.002:
                    s.plant.unload() if s.plant.housing else s.plant.load()
                s.tick()
                self.assertEqual(s.plant.crash, "", f"seed {seed} t={s.t_ms}")


class Export(unittest.TestCase):
    def setUp(self):
        self.p = build()

    @staticmethod
    def tree(e, st):
        if isinstance(e, Contact):
            return st[e.sym] != (e.mode == "NC")
        vals = [Export.tree(i, st) for i in e.items]
        return all(vals) if isinstance(e, And) else any(vals)

    @staticmethod
    def stack(ops, st):
        stk = []
        for kind, mode, sym in ops:
            v = None if sym is None else st[sym] != (mode == "NC")
            if kind == "LD":
                stk.append(v)
            elif kind == "AND":
                stk[-1] = stk[-1] and v
            elif kind == "OR":
                stk[-1] = stk[-1] or v
            else:
                b, a = stk.pop(), stk.pop()
                stk.append((a and b) if kind == "ANB" else (a or b))
        assert len(stk) == 1
        return stk[0]

    def test_mnemonic_list_equals_ladder_for_every_rung(self):
        """니모닉을 스택 머신으로 풀어 래더 트리와 진리표 전수 비교."""
        for n, r in enumerate(self.p.rungs, 1):
            ops = export.il_ops(r.expr)
            syms = sorted({s for _, _, s in ops if s})
            for bits in itertools.product([False, True], repeat=len(syms)):
                st = dict(zip(syms, bits))
                self.assertEqual(self.stack(ops, st), self.tree(r.expr, st), f"N{n:02d} {st}")

    def test_no_double_coil_and_exports_render(self):
        self.p.validate()
        for text in (export.il(self.p), export.ascii_ladder(self.p), export.io_map_md(self.p),
                     export.variables_csv(self.p)):
            self.assertGreater(len(text), 1000)

    def test_ls_xgb_addressing_and_mnemonics(self):
        p = self.p
        # XBC-H 64점 본체: 입력은 P0000~P0001 워드, 출력은 P0002~P0003 워드
        self.assertEqual(len(p.of_kind("I")), 21)
        self.assertEqual(len(p.of_kind("Q")), 12)
        self.assertTrue(all(d.addr[:4] in ("P000", ) and d.addr[4] in "01" for d in p.of_kind("I")))
        self.assertTrue(all(d.addr[4] in "23" for d in p.of_kind("Q")))
        self.assertEqual(p.dev("VIS_NG").addr, "P0001A")
        self.assertEqual(p.dev("VIS_NG").short, "P1A")
        for n in range(1, 10):  # 스텝 릴레이의 비트 번호 = 스텝 번호
            self.assertEqual(p.dev(f"S{n}").addr, f"M0001{n}")
        text = " ".join(export.il(p).split())
        for token in ("LOAD NOT P00004", "LOADP P00002", "AND LOAD", "OR LOAD", "TON T0011 50",
                      "CTU C0000 9999", "MOV D00000 D00001", "RST C0000", "END"):
            self.assertIn(token, text)
        code = [l for l in export.il(p).splitlines() if l and not l.startswith(";")]
        self.assertFalse([l for l in code if " K" in l.split(";")[0] or "LDI" in l or "ANB" in l])
        ladder = export.ascii_ladder(p)
        self.assertIn("-|P|-", ladder)
        self.assertIn("[TON T0013 50]", ladder)
        self.assertIn("-(S)- M00012", ladder)


if __name__ == "__main__":
    unittest.main()
