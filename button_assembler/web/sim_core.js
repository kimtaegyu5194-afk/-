/* 버튼 자동 조립기 시뮬레이션 코어 (브라우저 · Node 공용).
 * plcsim/plc.py, plant.py, sim.py 와 같은 연산을 같은 순서로 수행한다.
 * tests/test_js_parity.py 가 두 구현의 주기별 결과를 대조한다.
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.SimCore = factory();
})(this, function () {
  "use strict";

  // ------------------------------------------------------------ PLC
  class PLC {
    constructor(prog, scanMs = 10) {
      this.p = prog;
      this.scanMs = scanMs;
      this.bit = {}; this.word = {}; this.acc = {}; this.cnt = {};
      this.inputs = []; this.outputs = [];
      for (const d of prog.devices) {
        if (d.kind === "D") this.word[d.sym] = 0;
        else this.bit[d.sym] = false;
        if (d.kind === "T") this.acc[d.sym] = 0;
        if (d.kind === "C") this.cnt[d.sym] = 0;
        if (d.kind === "I") this.inputs.push(d.sym);
        if (d.kind === "Q") this.outputs.push(d.sym);
      }
      this.edge = new Map();
      this.cprev = new Map();
      this.rungOn = prog.rungs.map(() => false);
    }

    scan(inputs) {
      for (const s of this.inputs) this.bit[s] = !!inputs[s];
      this.p.rungs.forEach((r, i) => {
        this.n = 0;
        const on = this.ev(r.expr, i);
        this.rungOn[i] = on;
        r.outs.forEach((o, j) => this.exec(o, on, i + ":" + j));
      });
      const y = {};
      for (const s of this.outputs) y[s] = this.bit[s];
      return y;
    }

    // 단락 평가 없이 모든 접점을 연산한다. 결과는 화면 표시용으로 노드에 남긴다.
    ev(e, i) {
      let r;
      if (e.t === "c") {
        const v = this.bit[e.s];
        if (e.m === "NO") r = v;
        else if (e.m === "NC") r = !v;
        else {
          const key = i + ":" + this.n++;
          r = v && !this.edge.get(key);
          this.edge.set(key, v);
        }
      } else {
        const vals = e.i.map((x) => this.ev(x, i));
        r = e.t === "and" ? vals.every(Boolean) : vals.some(Boolean);
      }
      e.v = r;
      return r;
    }

    exec(o, on, key) {
      const s = o.sym;
      switch (o.op) {
        case "OUT": this.bit[s] = on; break;
        case "SET": if (on) this.bit[s] = true; break;
        case "RST":
          if (on) {
            this.bit[s] = false;
            if (s in this.acc) this.acc[s] = 0;
            if (s in this.cnt) this.cnt[s] = 0;
          }
          break;
        case "TON":
          this.acc[s] = on ? Math.min(this.acc[s] + this.scanMs, o.k * 100) : 0;
          this.bit[s] = on && this.acc[s] >= o.k * 100;
          break;
        case "CTU":
          if (on && !this.cprev.get(key) && this.cnt[s] < o.k) this.cnt[s] += 1;
          this.cprev.set(key, on);
          this.bit[s] = this.cnt[s] >= o.k;
          break;
        case "MOV":
          if (on) this.word[s] = typeof o.k === "string" ? this.word[o.k] : o.k;
          break;
        default: throw new Error(o.op);
      }
    }
  }

  // ------------------------------------------------------------ 설비
  const defaultParams = () => ({
    dt_ms: 10, P: 0.5, P_switch: 0.35, P_min_move: 0.15, eta: 0.8,
    D_press: 40.0, F_req: 300.0, fit_zone: 3.0, reed_tol: 1.0, vis_proc_ms: 300,
  });

  // F = eta * P * pi * D^2 / 4
  const pressThrust = (pr) => (pr.eta * pr.P * Math.PI * pr.D_press * pr.D_press) / 4.0;

  class Cylinder {
    constructor(stroke, vFwd, vBwd, dbl) {
      this.stroke = stroke; this.vFwd = vFwd; this.vBwd = vBwd; this.dbl = dbl;
      this.x = 0.0;
      this.dir = -1;
    }
    step(fwd, bwd, dt, air, speed, limit) {
      if (this.dbl) {
        if (fwd && !bwd) this.dir = 1;
        else if (bwd && !fwd) this.dir = -1;
      } else {
        this.dir = fwd ? 1 : -1;
      }
      if (!air) return;
      if (this.dir > 0) {
        if (this.x < limit) this.x = Math.min(this.x + this.vFwd * speed * dt, limit);
      } else {
        this.x = Math.max(this.x - this.vBwd * speed * dt, 0.0);
      }
    }
  }

  class Plant {
    constructor(params) {
      this.pr = Object.assign(defaultParams(), params || {});
      this.clamp = new Cylinder(20.0, 80.0, 80.0, true);
      this.trans = new Cylinder(200.0, 250.0, 250.0, true);
      this.press = new Cylinder(50.0, 100.0, 125.0, false);
      this.faults = new Set();
      this.housing = false; this.button = false; this.assembled = false; this.defect = false;
      this.visOk = false; this.visNg = false;
      this.visBusy = false; this.visMs = 0; this.trigPrev = false;
      this.crash = "";
    }
    load(withButton = true, defect = false) {
      this.housing = true; this.button = withButton;
      this.assembled = false; this.defect = defect;
    }
    unload() { this.housing = this.button = this.assembled = this.defect = false; }
    atOrigin() {
      const t = this.pr.reed_tol;
      return this.clamp.x <= t && this.trans.x <= t && this.press.x <= t;
    }
    step(y) {
      const pr = this.pr, f = this.faults;
      const dt = pr.dt_ms / 1000.0;
      const air = pr.P >= pr.P_min_move;
      const tol = pr.reed_tol;

      this.clamp.step(!!y.SOL_CLAMP_FWD, !!y.SOL_CLAMP_BWD, dt, air, 1.0, this.clamp.stroke);

      const transX0 = this.trans.x;
      this.trans.step(!!y.SOL_TRANS_FWD && !f.has("sol_trans_fwd_dead"), !!y.SOL_TRANS_BWD,
        dt, air, f.has("trans_slow") ? 0.125 : 1.0, this.trans.stroke);

      let limit = this.press.stroke;
      if (this.button && pressThrust(pr) < pr.F_req) limit = this.press.stroke - pr.fit_zone;
      if (f.has("press_jam")) limit = Math.min(limit, 0.7 * this.press.stroke);
      this.press.step(!!y.SOL_PRESS_DN, false, dt, air, 1.0, limit);

      if (this.press.x > 5.0 && !this.crash) {
        if (this.trans.x !== transX0) this.crash = "가압 하강 상태에서 이송 실린더 이동";
        else if (this.trans.x < this.trans.stroke - tol) this.crash = "가압 위치가 아닌 곳에서 가압 하강";
      }

      if (this.press.x >= this.press.stroke - 0.5 && this.housing && this.button &&
          this.trans.x >= this.trans.stroke - tol) this.assembled = true;

      const trig = !!y.VIS_TRIG;
      if (trig && !this.trigPrev) {
        this.visOk = this.visNg = false;
        this.visBusy = true; this.visMs = 0;
      }
      if (this.visBusy) {
        if (!trig) this.visBusy = false;
        else {
          this.visMs += pr.dt_ms;
          if (this.visMs >= pr.vis_proc_ms) {
            this.visBusy = false;
            if (!f.has("vis_dead")) {
              const good = this.assembled && !this.defect && !f.has("vis_false_ng");
              this.visOk = good; this.visNg = !good;
            }
          }
        }
      }
      this.trigPrev = trig;
    }
    sensors() {
      const pr = this.pr, f = this.faults, tol = pr.reed_tol;
      return {
        PS_AIR: pr.P >= pr.P_switch,
        PH_HOUSING: this.housing,
        PH_BUTTON: this.button,
        LS_CLAMP_FWD: this.clamp.x >= this.clamp.stroke - tol || f.has("reed_clamp_fwd_stuck"),
        LS_CLAMP_BWD: this.clamp.x <= tol,
        LS_TRANS_FWD: this.trans.x >= this.trans.stroke - tol,
        LS_TRANS_BWD: this.trans.x <= tol,
        LS_PRESS_DN: this.press.x >= this.press.stroke - tol && !f.has("reed_press_dn_dead"),
        LS_PRESS_UP: this.press.x <= tol,
        VIS_OK: this.visOk,
        VIS_NG: this.visNg,
      };
    }
  }

  // ------------------------------------------------------------ 작업자
  class Operator {
    constructor(enabled = true) {
      this.enabled = enabled;
      this.state = "idle";
      this.ms = 0;
      this.sawDown = false;
      this.cycles = 0;
      this.defectEvery = 0;
      this.T = { LOAD: 1200, GAP: 100, HOLD_MAX: 8000, ACK: 300, UNLOAD: 800, RETRY: 2000 };
      this.inputs = {
        PB_START_L: false, PB_START_R: false, PB_RESET: false, PB_HOME: false,
        EMG_OK: true, SS_AUTO: true,
        PB_MAN_CLAMP_FWD: false, PB_MAN_CLAMP_BWD: false,
        PB_MAN_TRANS_FWD: false, PB_MAN_TRANS_BWD: false,
      };
    }
    to(state) { this.state = state; this.ms = 0; }
    step(plant, y, dtMs) {
      if (!this.enabled) return;
      const i = this.inputs, T = this.T;
      if (y.TL_RED) {
        if (this.state !== "alarm") {
          i.PB_START_L = i.PB_START_R = i.PB_RESET = false;
          this.to("alarm");
        }
        return;
      }
      this.ms += dtMs;
      switch (this.state) {
        case "alarm":
          if (plant.atOrigin()) this.to(plant.housing ? "press" : "idle");
          break;
        case "idle":
          if (!plant.atOrigin()) this.ms = 0;
          else if (plant.housing) this.to("press");
          else if (this.ms >= T.LOAD) {
            this.cycles += 1;
            const bad = this.defectEvery > 0 && this.cycles % this.defectEvery === 0;
            plant.load(!plant.faults.has("no_button"), bad);
            this.to("press");
          }
          break;
        case "press":
          i.PB_START_L = true;
          if (this.ms >= T.GAP) {
            i.PB_START_R = true;
            this.sawDown = false;
            this.to("hold");
          }
          break;
        case "hold": {
          const down = plant.press.x >= plant.press.stroke - plant.pr.reed_tol;
          this.sawDown = this.sawDown || down;
          if ((this.sawDown && !down) || this.ms >= T.HOLD_MAX) {
            i.PB_START_L = i.PB_START_R = false;
            this.to(this.sawDown ? "wait" : "blocked");
          }
          break;
        }
        case "wait":
          if (plant.atOrigin() && (y.PL_OK || y.PL_NG)) this.to(y.PL_NG ? "ack" : "unload");
          break;
        case "ack":
          i.PB_RESET = this.ms < T.ACK;
          if (!i.PB_RESET) this.to("unload");
          break;
        case "unload":
          if (this.ms >= T.UNLOAD) { plant.unload(); this.to("idle"); }
          break;
        case "blocked":
          if (this.ms >= T.RETRY) this.to("idle");
          break;
      }
    }
  }

  // ------------------------------------------------------------ 진단
  function diagnose(prog, code, snap) {
    const dev = {};
    for (const d of prog.devices) dev[d.sym] = d;
    const a = (s) => dev[s].addr + " " + s;
    const on = (s) => (snap[s] ? "ON" : "OFF");
    const M = prog.meta;
    if (code === M.ALM_EMG) return [`비상정지 입력 ${a("EMG_OK")} OFF.`, "비상정지 버튼 해제 → 리셋 → 원점복귀."];
    if (code === M.ALM_AIR) return [`압력 스위치 ${a("PS_AIR")} OFF 가 0.5 s 이상 지속.`,
      "공급 압력 P, 레귤레이터 설정, 에어 호스 누설을 확인."];
    if (code === M.ALM_HOME) return ["원점복귀가 10 s 안에 끝나지 않음.",
      `복귀단 센서: ${a("LS_PRESS_UP")}=${on("LS_PRESS_UP")}, ${a("LS_TRANS_BWD")}=${on("LS_TRANS_BWD")}, ${a("LS_CLAMP_BWD")}=${on("LS_CLAMP_BWD")}`,
      "OFF 인 센서의 실린더를 전기 → 공압 → 기구 순으로 점검."];
    if (code === 6) return [`S6 비전 판정: 트리거(${a("VIS_TRIG")}) 후 2 s 안에 OK(${a("VIS_OK")})/NG(${a("VIS_NG")}) 응답 없음.`,
      "비전 컨트롤러 RUN 상태, 트리거 배선, 결과 출력 배선을 확인."];
    const io = M.STEP_IO[code];
    if (!io) return ["알 수 없는 이상 코드 " + code];
    const [out, arrive, leave] = io;
    const lines = [`[1 단계] ${M.STEP_NAMES[code]} 에서 정지. 기다리던 입력: ${a(arrive)} = ${on(arrive)}`];
    if (out) {
      lines.push(`[2 신호] 출력 ${a(out)} = ${on(out)}` + (snap[out] ? "" :
        "  ← 출력이 안 나감: 래더에서 인터록 조건 확인" +
        (code === 3 ? " (S3 는 양수 버튼을 누르고 있어야 출력됨)" : "")));
    } else {
      lines.push(`[2 신호] 출력 ${a("SOL_PRESS_DN")} = ${on("SOL_PRESS_DN")} (OFF 여야 상승)`);
    }
    if (snap[leave]) {
      lines.push(`[3 공압] 출발 센서 ${a(leave)} 가 아직 ON → 실린더가 출발하지 않음.`);
      lines.push("솔레노이드 코일 통전(램프), 밸브 수동 조작으로 전환 여부, 공급 압력 P 확인.");
    } else {
      lines.push(`[3 공압] 출발 센서 ${a(leave)} OFF → 실린더는 출발함. 밸브·압력은 정상으로 추정.`);
      lines.push("[4 기구] 실린더가 끝까지 갔는지 눈으로 확인:");
      lines.push(`끝까지 갔다 → 도착 센서 ${a(arrive)} 의 위치 틀어짐·단선.`);
      lines.push("중간에 멈췄다 → 기구 간섭, 가이드 마모, 스피드 컨트롤러 과조임, 추력 F = η·P·π·D²/4 부족.");
    }
    return lines;
  }

  // ------------------------------------------------------------ 시뮬레이터
  class Sim {
    constructor(prog, opts = {}) {
      this.prog = prog;
      this.plc = new PLC(prog);
      this.plant = new Plant(opts.params);
      for (const f of opts.faults || []) this.plant.faults.add(f);
      this.op = new Operator(opts.operator !== false);
      this.dtMs = this.plant.pr.dt_ms;
      this.tMs = 0;
      this.y = {};
      for (const s of this.plc.outputs) this.y[s] = false;
      this.x = {};
      this.events = [];
      this.alarm = null; // {tMs, code, snap}
      this.cycleTimes = [];
      this.prev = { step: 0, alm: false, ok: 0, ng: 0, housing: false, crash: "" };
      this.tStart = null;
    }
    tick() {
      this.op.step(this.plant, this.y, this.dtMs);
      this.plant.step(this.y);
      this.x = Object.assign(this.plant.sensors(), this.op.inputs);
      const yPrev = this.y;
      this.y = this.plc.scan(this.x);
      this.tMs += this.dtMs;
      this.observe(yPrev);
    }
    observe(yPrev) {
      const plc = this.plc, pv = this.prev, t = this.tMs, M = this.prog.meta;
      const ev = (kind, text) => { this.events.push({ t, kind, text }); if (this.events.length > 200) this.events.shift(); };
      if (this.plant.housing !== pv.housing)
        ev("part", this.plant.housing ? "부품 투입" + (this.plant.button ? "" : " (버튼 없음)") : "제품 취출");
      const step = plc.word.D_STEP, alm = plc.bit.ALM_ANY;
      if (alm && !pv.alm) {
        const code = plc.word.D_ALM;
        this.alarm = { tMs: t, code, snap: Object.assign({}, this.x, yPrev) };
        ev("alarm", "이상 발생 D_ALM=" + code);
      }
      if (!alm && pv.alm) { ev("alarm", "이상 리셋"); this.alarm = null; }
      if (step !== pv.step && !alm) {
        ev("step", M.STEP_NAMES[step] || String(step));
        if (step === 1) this.tStart = t;
      }
      if (plc.cnt.C_OK > pv.ok) ev("judge", "판정 OK");
      if (plc.cnt.C_NG > pv.ng) ev("judge", "판정 NG");
      if (step === 9 && pv.step === 8 && this.tStart !== null) {
        this.cycleTimes.push((t - this.tStart) / 1000);
        ev("cycle", "사이클 타임 " + this.cycleTimes[this.cycleTimes.length - 1].toFixed(2) + " s");
      }
      if (this.plant.crash && !pv.crash) ev("crash", "충돌: " + this.plant.crash);
      pv.step = step; pv.alm = alm; pv.ok = plc.cnt.C_OK; pv.ng = plc.cnt.C_NG;
      pv.housing = this.plant.housing; pv.crash = this.plant.crash;
    }
    signature() {
      return [this.plc.word.D_STEP, this.plc.word.D_ALM,
        this.plc.outputs.map((s) => (this.y[s] ? "1" : "0")).join(""),
        this.plant.clamp.x, this.plant.trans.x, this.plant.press.x,
        this.plc.cnt.C_OK, this.plc.cnt.C_NG];
    }
  }

  return { PLC, Plant, Operator, Sim, diagnose, pressThrust, defaultParams };
});
