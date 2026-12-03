// 시나리오(JSON, stdin)를 web/sim_core.js 로 실행해 주기별 signature 를 출력한다.
const fs = require("fs");
const path = require("path");
const { Sim } = require(path.join(__dirname, "..", "web", "sim_core.js"));

const prog = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const scenarios = JSON.parse(fs.readFileSync(0, "utf8"));
const out = scenarios.map((sc) => {
  const sim = new Sim(JSON.parse(JSON.stringify(prog)), {
    params: sc.params, faults: sc.faults, operator: sc.operator,
  });
  sim.op.defectEvery = sc.defect_every || 0;
  if (sc.load) sim.plant.load();
  const events = (sc.events || []).slice();
  const sig = [];
  for (let n = 0; n < sc.ticks; n++) {
    while (events.length && events[0].t_ms <= sim.tMs) {
      const e = events.shift();
      if (e.set) Object.assign(sim.op.inputs, e.set);
      if (e.faults) sim.plant.faults = new Set(e.faults);
      if (e.P !== undefined) sim.plant.pr.P = e.P;
    }
    sim.tick();
    sig.push(sim.signature());
  }
  return sig;
});
process.stdout.write(JSON.stringify(out));
