"""web/sim_core.js 가 Python 구현과 주기 단위로 같은 결과를 내는지 대조한다 (Node 필요)."""
import json
import pathlib
import random
import shutil
import subprocess
import tempfile
import unittest

from plcsim import export
from plcsim.plant import FAULTS, Params
from plcsim.program import build
from plcsim.sim import Sim

HERE = pathlib.Path(__file__).parent
BUTTONS = ["PB_START_L", "PB_START_R", "PB_RESET", "PB_HOME", "EMG_OK", "SS_AUTO",
           "PB_MAN_CLAMP_FWD", "PB_MAN_CLAMP_BWD", "PB_MAN_TRANS_FWD", "PB_MAN_TRANS_BWD"]


def scenarios():
    out = [dict(ticks=2500, operator=True, defect_every=3)]
    for f in FAULTS:
        out.append(dict(ticks=1600, operator=True, faults=[f], events=[
            dict(t_ms=9000, faults=[]),
            dict(t_ms=9500, set={"PB_RESET": True}), dict(t_ms=9700, set={"PB_RESET": False}),
            dict(t_ms=10000, set={"PB_HOME": True}), dict(t_ms=10200, set={"PB_HOME": False})]))
    out.append(dict(ticks=1200, operator=True, params={"P": 0.36, "F_req": 400.0}))
    for seed in range(6):  # 무작위 버튼 조작
        rng, state, ev = random.Random(seed), {b: b in ("EMG_OK", "SS_AUTO") for b in BUTTONS}, []
        for t in range(0, 30000, 10):
            if rng.random() < 0.03:
                b = rng.choice(BUTTONS)
                state[b] = not state[b]
                ev.append(dict(t_ms=t, set={b: state[b]}))
            if rng.random() < 0.002:
                ev.append(dict(t_ms=t, P=rng.choice([0.5, 0.5, 0.3, 0.1])))
        out.append(dict(ticks=3000, operator=False, load=True, events=ev))
    return out


def run_python(sc):
    sim = Sim(params=Params(**sc.get("params", {})), operator=sc["operator"], faults=sc.get("faults", ()))
    sim.op.defect_every = sc.get("defect_every", 0)
    if sc.get("load"):
        sim.plant.load()
    events, sig = list(sc.get("events", [])), []
    for _ in range(sc["ticks"]):
        while events and events[0]["t_ms"] <= sim.t_ms:
            e = events.pop(0)
            sim.op.inputs.update(e.get("set", {}))
            if "faults" in e:
                sim.plant.faults = set(e["faults"])
            if "P" in e:
                sim.plant.pr.P = e["P"]
        sim.tick()
        sig.append(sim.signature())
    return sig


@unittest.skipUnless(shutil.which("node"), "node 가 없어 건너뜀")
class JsParity(unittest.TestCase):
    def test_same_trace_as_python(self):
        scs = scenarios()
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(export.to_json(build()), f)
        res = subprocess.run(["node", str(HERE / "js_runner.js"), f.name], input=json.dumps(scs),
                             capture_output=True, text=True, check=True)
        for n, (sc, js) in enumerate(zip(scs, json.loads(res.stdout))):
            py = run_python(sc)
            self.assertEqual(len(py), len(js))
            for k, (a, b) in enumerate(zip(py, js)):
                same = a[:3] == b[:3] and a[6:] == b[6:] and all(abs(p - q) < 1e-6 for p, q in zip(a[3:6], b[3:6]))
                self.assertTrue(same, f"시나리오 {n} 주기 {k}: py={a} js={b}")


if __name__ == "__main__":
    unittest.main()
