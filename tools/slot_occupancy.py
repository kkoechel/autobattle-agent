#!/usr/bin/env python3
"""Measure how the two serialise slots on subgames are actually used, and
model what a different set of timer phases would do.

WHY THIS EXISTS. The timer phases are a stagger, and a stagger is only as good
as the hold times it was computed against. The table behind the 2026-11-03
phases assumed abagent held a slot for 260s; by 2026-12-02 it held 733s
(median) and the ":06-:10 is full" line in that table was really ":06-:18".
vane sat at :15 the whole time and lost 24 of 72 cycles while six other units
lost none. So: re-measure, don't re-reason.

It also exists because getting this wrong is easy and silent. Two parse bugs
produced confident, wrong answers on the way here:

  - a sed that rewrote journal lines dropped 7 of combo's 16 slot
    acquisitions, which made combo look like a minor user of the box when it
    is the largest;
  - sorting events by (time, kind) put SLOT before START, because 'SL' < 'ST'
    and they land in the SAME second -- so every cycle was closed by its own
    Starting line as a ZERO-length hold. The model then predicted 1.8 skips
    against 45 real ones and would have endorsed any phases at all.

Hence --validate, which is not optional in spirit: a model that cannot
reproduce the skips that already happened cannot rank a new layout.

  tools/slot_occupancy.py                      measure + validate
  tools/slot_occupancy.py --candidate FILE     also score a phase map (json)
  tools/slot_occupancy.py --events FILE        reuse a saved journal dump
"""
from __future__ import annotations
import argparse, collections, json, random, re, statistics, subprocess, sys

UNITS = ['abagent', 'abagent-discover', 'abagent-explore', 'abagent-combo',
         'abagent-league-refine'] + \
        ['abagent-bot@' + a for a in ('ember', 'flint', 'pike', 'quill',
                                      'rook', 'sable', 'vane', 'wren')]
# TimeoutStartSec per unit; a run with no Finished line was killed at it.
TIMEOUT = {'abagent-combo': 3600}
DEFAULT_TIMEOUT = 1500
# START must sort before SLOT/SKIP, which must sort before FIN, within one second.
PRI = {'START': 0, 'SLOT': 1, 'SKIP': 1, 'FIN': 2}
HALF = {'abagent-explore', 'abagent-bot@quill', 'abagent-bot@vane',
        'abagent-bot@rook', 'abagent-bot@ember'}
# wait-seconds each unit passes to abagent-serialise (0 = skip if both busy)
WAIT = {'abagent': 120, 'abagent-league-refine': 600}


def fetch(host: str, hours: int) -> list[str]:
    out = []
    for u in UNITS:
        cmd = ['ssh', '-n', host,
               'journalctl -u %s --since "%d hours ago" -o short-unix --no-pager 2>/dev/null' % (u, hours)]
        for ln in subprocess.run(cmd, capture_output=True, text=True).stdout.splitlines():
            if not ln or not ln[0].isdigit():
                continue
            t = ln.split()[0].split('.')[0]
            if 'serialise: slot ' in ln:        k = 'SLOT'
            elif 'serialise: skipped' in ln:    k = 'SKIP'
            elif ' Starting ' in ln:            k = 'START'
            elif ' Finished ' in ln:            k = 'FIN'
            else:                               continue
            out.append('%s|%s|%s' % (u, t, k))
    return out


def parse(lines):
    rows = []
    for ln in lines:
        p = ln.strip().split('|')
        if len(p) == 3 and p[2] in PRI:
            rows.append((int(p[1]), PRI[p[2]], p[0], p[2]))
    rows.sort()
    holds = collections.defaultdict(list)
    skips, fires, killed = collections.Counter(), collections.Counter(), collections.Counter()
    pend = {}
    for t, _pri, u, k in rows:
        if k == 'START':
            if u in pend:                       # no Finished line: killed at the wall
                killed[u] += 1
                holds[u].append(min(t - pend.pop(u), TIMEOUT.get(u, DEFAULT_TIMEOUT)))
            fires[u] += 1
        elif k == 'SLOT': pend[u] = t
        elif k == 'SKIP': skips[u] += 1
        elif k == 'FIN' and u in pend: holds[u].append(t - pend.pop(u))
    span = (rows[-1][0] - rows[0][0]) / 3600.0 if rows else 0.0
    return holds, skips, fires, killed, span


def live_phases(host: str):
    """Read the phases OFF THE BOX, never from a copy in this file.

    A hardcoded map is the drift this script exists to catch: it would keep
    validating against phases the box no longer runs and say everything agrees.
    systemd prints them as
      { OnCalendar=*-*-* *:24/30:00 ; next_elapse=... }
    so the minute and any /step come out of the time field.
    """
    out = {}
    for u in UNITS:
        v = subprocess.run(['ssh', '-n', host,
                            'systemctl show -p TimersCalendar --value %s.timer' % u],
                           capture_output=True, text=True).stdout
        m = re.search(r'OnCalendar=(\S+) (\S+?):(\d\d)(?: ;|$)', v)
        if not m: continue
        datespec, minutes = m.group(1), m.group(2)
        hour, _, minute = minutes.partition(':')
        period = 1
        if '/' in hour:                       # e.g. 00/2:12 -> every 2 hours
            period = int(hour.split('/')[1])
        mins = []
        if '/' in minute:                     # e.g. *:24/30 -> :24 and :54
            base, step = (int(x) for x in minute.split('/'))
            m0 = base
            while m0 < 60:
                mins.append(m0); m0 += step
        else:
            mins.append(int(minute))
        if datespec != '*-*-*':               # a dated timer, not an hourly one
            continue
        out[u] = (mins, period)
    return out


def simulate(phases, holds, hours, rng, nslots=2):
    fires = []
    for u, (mins, period) in phases.items():
        for h in range(hours):
            if h % period: continue
            for m in mins: fires.append((h * 3600 + m * 60, u, WAIT.get(u, 0)))
    fires.sort()
    slots = [0.0] * nslots
    out = collections.defaultdict(lambda: [0, 0])
    for t, u, wait in fires:
        out[u][0] += 1
        hs = holds.get(u) or [60.0]
        now, got = t, None
        while True:
            for i in range(nslots):
                if slots[i] <= now: got = i; break
            if got is not None or wait == 0 or now - t >= wait: break
            now += 5                            # the wrapper polls every 5s
        if got is None: out[u][1] += 1
        else: slots[got] = now + rng.choice(hs)
    return out


def score(phases, holds, reps=800, hours=36, seed=99):
    rng = random.Random(seed)
    acc = collections.defaultdict(lambda: [0, 0])
    for _ in range(reps):
        for u, (f, s) in simulate(phases, holds, hours, rng).items():
            acc[u][0] += f; acc[u][1] += s
    per = {u: (acc[u][1] / reps, acc[u][0] / reps) for u in acc}
    return sum(v[0] for v in per.values()), max(v[0] / v[1] for v in per.values()), per


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='subgames')
    ap.add_argument('--hours', type=int, default=36)
    ap.add_argument('--events'); ap.add_argument('--save-events')
    ap.add_argument('--candidate'); ap.add_argument('--reps', type=int, default=800)
    args = ap.parse_args()

    lines = open(args.events).read().splitlines() if args.events else fetch(args.host, args.hours)
    if args.save_events: open(args.save_events, 'w').write('\n'.join(lines) + '\n')
    holds, skips, fires, killed, span = parse(lines)
    if not holds:
        print('no events parsed -- check the host, the window, and that the '
              'unit names still match', file=sys.stderr)
        return 1

    print('window %.1fh   killed at the wall: %s\n' % (span, dict(killed) or 'none'))
    print('%-24s %5s %5s %5s %7s %7s %7s %9s' %
          ('unit', 'fires', 'runs', 'skips', 'med_s', 'p90_s', 'max_s', 'slot_s/h'))
    tot = 0
    for u in sorted(holds, key=lambda u: -sum(holds[u])):
        hs = sorted(holds[u]); s = sum(hs); tot += s
        print('%-24s %5d %5d %5d %7.0f %7.0f %7.0f %9.0f' %
              (u, fires[u], len(hs), skips[u], statistics.median(hs),
               hs[int(.9 * (len(hs) - 1))], max(hs), s / span))
    print('%-24s %5s %5s %5d %23s %9.0f' %
          ('TOTAL', '', '', sum(skips.values()), '', tot / span))
    print('\ndemand %.0f slot-s/h of %d available (2 slots) = %.0f%% of capacity'
          % (tot / span, 7200, 100 * tot / span / 7200))

    live = live_phases(args.host)
    missing = [u for u in holds if u not in live]
    if missing:
        print('\nnot validating: no hourly calendar read for %s' % ', '.join(missing))
    tot_s, worst, per = score(live, holds, reps=args.reps, hours=int(span) or 36)
    print('\nphases read from %s: %s' % (args.host, ', '.join(
        '%s=%s' % (u.replace('abagent-bot@', '').replace('abagent-', '') or 'abagent',
                   '/'.join(':%02d' % m for m in ms)) for u, (ms, p) in sorted(live.items()))))
    print('\nVALIDATION -- modelled vs what actually ran (a model that cannot')
    print('reproduce these numbers cannot rank a new layout)')
    print('%-24s %10s %10s' % ('unit', 'observed', 'modelled'))
    for u in sorted(per, key=lambda u: -skips[u]):
        print('%-24s %5d/%-4d %7.1f/%-4.0f' % (u, skips[u], fires[u], per[u][0], per[u][1]))
    print('%-24s %5d      %7.1f  (worst unit %.0f%%)' %
          ('TOTAL', sum(skips.values()), tot_s, 100 * worst))

    if args.candidate:
        cand = json.load(open(args.candidate))
        ph = {'abagent': ([6], 1), 'abagent-combo': ([12], 2)}
        for u, p in cand.items():
            ph[u] = ([p, (p + 30) % 60] if u in HALF else [p], 1)
        t2, w2, p2 = score(ph, holds, reps=args.reps, hours=int(span) or 36)
        print('\ncandidate: %.1f skips/%dh, worst unit %.0f%%, abagent %.2f, combo %.2f'
              % (t2, int(span) or 36, 100 * w2, p2['abagent'][0], p2['abagent-combo'][0]))
    return 0


if __name__ == '__main__':
    sys.exit(main())
