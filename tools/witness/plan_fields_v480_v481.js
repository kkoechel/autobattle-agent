const fs = require('fs'), path = require('path');
// argv: engine.js payload.json -- both written to a temp dir by the Python
// driver, which refuses to run unless the engine's bytes hash to the sha
// GET /api/v1/engine declares. The log phrases below are main's, from
// shell/regression/check_v480.js and check_v481.js.
const E = require(path.resolve(process.argv[2]));
const out = E.runCohortWithLogs(JSON.parse(fs.readFileSync(path.resolve(process.argv[3]), 'utf8')));
const logs = out.logs, results = Array.isArray(out.results) ? out.results : Object.values(out.results);
const R = {}; for (const r of results) R[r.match_id] = r;
const SEEDS = [1, 2, 3, 42, 777, 91];
const m = (k, s) => `${k}-OPP_s${s}`;
const count = (id, re) => (logs[id] || []).filter(l => re.test(l)).length;
const sum = (k, re) => SEEDS.reduce((t, s) => t + count(m(k, s), re), 0);
const turns = k => SEEDS.map(s => R[m(k, s)].turns);
let fails = 0;
const ok = (n, c, d) => { if (!c) fails++; console.log(`  ${c ? 'PASS' : 'FAIL'}  ${n}` + (d !== undefined ? `  -- ${JSON.stringify(d)}` : '')); };

const HON = /not enough honor to pay 5/, RITE = /played V Rite/;
const SAC = /to sacrifice — effect skipped/, SQ = /played V Squire/;
const WT = /no damageable tagged "creature" permanents/;
const UL = /utilized V Line/, UW = /utilized V Worker/;

console.log('hold_until_payable (v4.80)');
ok('KOFF: some Knights land without 5 Honor (the control)', sum('KOFF', HON) > 0, { fizzles: sum('KOFF', HON) });
ok('KON: no Knight fizzles, and Knights are still played',
   sum('KON', HON) === 0 && sum('KON', /played V Knight/) > 0,
   { fizzles: sum('KON', HON), played: sum('KON', /played V Knight/) });
ok('KON wins in fewer total turns than KOFF',
   turns('KON').reduce((a, b) => a + b) < turns('KOFF').reduce((a, b) => a + b),
   { KON: turns('KON'), KOFF: turns('KOFF') });
ok('ROFF: Rites are cast and fizzle (the control)', sum('ROFF', RITE) > 0 && sum('ROFF', SAC) > 0,
   { cast: sum('ROFF', RITE), fizzled: sum('ROFF', SAC) });
ok('RON: a Rite is never cast with no creature to sacrifice', sum('RON', RITE) === 0,
   { cast: sum('RON', RITE) });

console.log('\nCONTROL -- a Squire pays with itself, so the flag must do nothing');
ok('SON plays exactly like SOFF',
   SEEDS.every(s => R[m('SON', s)].turns === R[m('SOFF', s)].turns
                 && count(m('SON', s), SQ) === count(m('SOFF', s), SQ)),
   { SON: SEEDS.map(s => count(m('SON', s), SQ)), SOFF: SEEDS.map(s => count(m('SOFF', s), SQ)) });

console.log('\nhold_effects_without_target (v4.81)');
ok('AOFF: some Axes enter with no enemy creature (the control)', sum('AOFF', WT) > 0, { whiffs: sum('AOFF', WT) });
ok('AON: no Axe whiffs, and Axes are still played',
   sum('AON', WT) === 0 && sum('AON', /played W Axe/) > 0,
   { whiffs: sum('AON', WT), played: sum('AON', /played W Axe/) });

console.log('\nCONTROL -- a self-stun is not an enemy target effect');
ok('DON plays exactly like DOFF',
   SEEDS.every(s => R[m('DON', s)].turns === R[m('DOFF', s)].turns
                 && count(m('DON', s), /played W Daze/) === count(m('DOFF', s), /played W Daze/)),
   { DON: turns('DON'), DOFF: turns('DOFF') });

console.log('\nutilize_rewarded_first (v4.80)');
for (const [off, on] of [['UOFF', 'UON'], ['UCOFF', 'UCON']]) {
  ok(`${off}: Workers are tapped more than Lines (the control)`, sum(off, UW) > sum(off, UL),
     { line: sum(off, UL), worker: sum(off, UW) });
  ok(`${on}: Lines tapped more than in ${off}, Workers less`,
     sum(on, UL) > sum(off, UL) && sum(on, UW) < sum(off, UW),
     { line: [sum(on, UL), sum(off, UL)], worker: [sum(on, UW), sum(off, UW)] });
}
console.log(fails ? `\n${fails} FAILED` : '\nALL PASS');
process.exit(fails ? 1 : 0);
