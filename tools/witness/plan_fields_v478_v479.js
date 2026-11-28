const fs = require('fs'), path = require('path');
// argv: engine.js payload.json -- both are written to a temp dir by the
// Python driver, which refuses to run unless the engine's bytes hash to the
// sha GET /api/v1/engine declares.
const E = require(path.resolve(process.argv[2]));
const out = E.runCohortWithLogs(JSON.parse(fs.readFileSync(path.resolve(process.argv[3]), 'utf8')));
const logs = out.logs, results = Array.isArray(out.results) ? out.results : Object.values(out.results);
let fails = 0;
const ok = (n, c, d) => { if (!c) fails++; console.log(`  ${c ? 'PASS' : 'FAIL'}  ${n}` + (d ? `  -- ${d}` : '')); };

// aps_first: look ONLY at turns where player1 controls FEWER THAN 3 APS, which
// is the only window the rule claims anything about, and only where the hand
// actually held both kinds (else there was no choice to make).
function openings(prefix) {
  const res = [];
  for (const [m, ls] of Object.entries(logs)) {
    if (!m.startsWith(prefix + '-')) continue;
    let who = null, apsOnBoard = 0, turnPlays = null;
    const flush = () => {
      if (who === 'player1' && turnPlays && turnPlays.length) {
        const hadBoth = turnPlays.includes('V APS') && turnPlays.includes('V Real');
        if (apsOnBoard < 3 && hadBoth) res.push(turnPlays[0]);
        apsOnBoard += turnPlays.filter(x => x === 'V APS').length;
      }
    };
    for (const l of ls) {
      const t = String(l).match(/^(player[12]): turn \d+ begins/);
      if (t) { flush(); who = t[1]; turnPlays = []; continue; }
      const p = String(l).match(/^\s+played (V \w+) \[/);
      if (p && turnPlays) turnPlays.push(p[1]);
    }
    flush();
  }
  return res;
}
const on = openings('APSON'), off = openings('APSOFF');
const allAps = a => a.length > 0 && a.every(x => x === 'V APS');
const allReal = a => a.length > 0 && a.every(x => x === 'V Real');
console.log('--- aps_first, restricted to turns with <3 APS controlled and both kinds in hand ---');
console.log(`  ON : ${on.length} such turns, openings = ${JSON.stringify([...new Set(on)])}`);
console.log(`  OFF: ${off.length} such turns, openings = ${JSON.stringify([...new Set(off)])}`);
ok('aps_first=true  ALWAYS leads with the APS in that window', allAps(on), on.length ? `${on.filter(x=>x!=='V APS').length} exceptions of ${on.length}` : 'no such turns -- proves nothing');
ok('aps_first=false NEVER leads with it (card_order stands)', allReal(off), off.length ? `${off.filter(x=>x!=='V Real').length} exceptions of ${off.length}` : 'no such turns -- proves nothing');
ok('the window was actually exercised', on.length >= 6 && off.length >= 6, `on=${on.length} off=${off.length}`);

// discard_order: turns-to-win per match, plan by plan.
const turnsBy = {};
for (const r of results) {
  const k = String(r.match_id).split('-')[0];
  (turnsBy[k] = turnsBy[k] || []).push(r.turns);
}
console.log('\n--- discard_order, turns to win (same deck, same seeds) ---');
for (const k of ['SEEDED', 'UNSEEDED', 'CHEAPEST']) console.log(`  ${k.padEnd(9)} ${JSON.stringify(turnsBy[k])}`);
const eq = (a, b) => JSON.stringify(a) === JSON.stringify(b);
ok('my seeded discard_order CHANGES play (engine reads it)', !eq(turnsBy.SEEDED, turnsBy.UNSEEDED),
   `seeded=${turnsBy.SEEDED} unseeded=${turnsBy.UNSEEDED}`);
// Never SLOWER, and faster on some: a tie is expected wherever the draw order
// made the pick irrelevant, so "strictly faster on every seed" would be a
// claim about luck rather than about the field.
ok('never slower than unseeded, and faster on at least one seed',
   turnsBy.SEEDED.every((t, i) => t <= turnsBy.UNSEEDED[i])
   && turnsBy.SEEDED.some((t, i) => t < turnsBy.UNSEEDED[i]),
   `faster on ${turnsBy.SEEDED.filter((t,i)=>t<turnsBy.UNSEEDED[i]).length} of ${turnsBy.SEEDED.length}`);
ok('an UNSEEDED custom_order is byte-identical to "cheapest" -- so offering it '
   + 'unseeded would measure cheapest under another name',
   eq(turnsBy.UNSEEDED, turnsBy.CHEAPEST), `${turnsBy.UNSEEDED} vs ${turnsBy.CHEAPEST}`);
console.log(fails ? `\n${fails} FAILED` : '\nall passed');
process.exit(fails ? 1 : 0);
