#!/usr/bin/env python3
"""Did a change to the timers actually reduce skipped cycles?

Compares two windows of the journal either side of a change and reports the
skip rate per unit, normalised, because the windows are never the same length
and the units do not all fire at the same cadence. A raw count answers
nothing: vane fires 48 times a day and sable 24.

WHY NORMALISED AND WHY TWO WINDOWS. On 2026-12-02 the phases changed at 22:01
UTC and the serialise wait went 0 -> 120 at 22:31:39. "Skips are down" is not
a finding if the window after the change is shorter, or if it happens to miss
the every-2-hours combo run that causes much of the contention. So: equal
treatment, rates per 36h to match the 45-skips-in-36h baseline this is
measuring against, and the 30 minutes between the two changes excluded from
both sides rather than silently assigned to one.

The journal on subgames holds months (1.1G, back to August), so this is
retrospective -- it can be run any time after the fact and the answer does
not change.

  tools/skip_rate.py                       # the 2026-12-02 stagger + wait
  tools/skip_rate.py --change "..." --before-hours 48
"""
from __future__ import annotations
import argparse, collections, datetime, subprocess, sys

UNITS = ['abagent', 'abagent-discover', 'abagent-explore', 'abagent-combo'] + \
        ['abagent-bot@' + a for a in ('ember', 'flint', 'pike', 'quill',
                                      'rook', 'sable', 'vane', 'wren')]
SHORT = lambda u: u.replace('abagent-bot@', '').replace('abagent-', '') or 'abagent'


def counts(host, unit, since, until=None):
    """fires, slots, skips, waited-seconds, and Starting->slot gaps."""
    cmd = 'journalctl -u %s --since "%s" %s -o short-unix --no-pager 2>/dev/null' % (
        unit, since, ('--until "%s"' % until) if until else '')
    out = subprocess.run(['ssh', '-n', host, cmd], capture_output=True, text=True).stdout
    fires = slots = skips = 0
    waits, gaps, start = [], [], None
    for ln in out.splitlines():
        if not ln or not ln[0].isdigit():
            continue
        t = int(ln.split()[0].split('.')[0])
        if ' Starting ' in ln:
            fires += 1; start = t
        elif 'serialise: slot' in ln:
            slots += 1
            # > 5s, not > 1s: the wrapper polls every 5 seconds, so no real
            # wait can be shorter than that, while a 1-2s gap between Starting
            # and the slot line is just process startup. At > 1s this reported
            # "10 waits, median 2s" for a period when the wait was 0 -- an
            # inference that found what it was looking for.
            if start is not None and t - start > 5:
                gaps.append(t - start)
            start = None
        elif 'serialise: skipped' in ln:
            skips += 1; start = None
        elif 'serialise: waited' in ln:
            try: waits.append(int(ln.split('waited')[1].split('s')[0]))
            except (IndexError, ValueError): pass
    return fires, slots, skips, waits, gaps


def hours_between(a, b):
    f = '%Y-%m-%d %H:%M:%S'
    return (datetime.datetime.strptime(b, f) - datetime.datetime.strptime(a, f)).total_seconds() / 3600


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--host', default='subgames')
    ap.add_argument('--change', default='2026-12-02 22:31:39',
                    help='UTC timestamp the change went live')
    ap.add_argument('--settle', type=int, default=1800,
                    help='seconds before --change to exclude from the BEFORE window '
                         '(the gap between two related changes)')
    ap.add_argument('--before-hours', type=float, default=48.0)
    ap.add_argument('--baseline', type=float, default=45.0,
                    help='the skips-per-36h the change is measured against')
    args = ap.parse_args()

    f = '%Y-%m-%d %H:%M:%S'
    change = datetime.datetime.strptime(args.change, f)
    b_end = change - datetime.timedelta(seconds=args.settle)
    b_start = b_end - datetime.timedelta(hours=args.before_hours)
    now = datetime.datetime.strptime(
        subprocess.run(['ssh', '-n', args.host, 'date -u +"%Y-%m-%d %H:%M:%S"'],
                       capture_output=True, text=True).stdout.strip(), f)
    b_h = hours_between(b_start.strftime(f), b_end.strftime(f))
    a_h = hours_between(change.strftime(f), now.strftime(f))
    if a_h < 1:
        print('only %.1fh since the change -- too early to say anything' % a_h)
        return 1
    print('BEFORE  %s -> %s  (%.1fh)' % (b_start, b_end, b_h))
    print('AFTER   %s -> %s  (%.1fh)' % (change, now, a_h))
    print('the %.1f minutes between the two changes are in neither window\n'
          % (args.settle / 60.0))

    print('%-10s %17s %17s   %s' % ('unit', 'before (per 36h)', 'after (per 36h)', 'waits seen'))
    tb = ta = 0
    allw, allg, rows = [], [], []
    for u in UNITS:
        bf, bs_, bk, _, _ = counts(args.host, u, b_start.strftime(f), b_end.strftime(f))
        af, as_, ak, w, g = counts(args.host, u, change.strftime(f))
        tb += bk; ta += ak; allw += w; allg += g
        rows.append((SHORT(u), bk, bf, bk * 36 / b_h, ak, af, ak * 36 / a_h, w, g))
    for n, bk, bf, br, ak, af, ar, w, g in sorted(rows, key=lambda r: -r[3]):
        print('%-10s %5d/%-4d %6.1f %5d/%-4d %6.1f   %s' %
              (n, bk, bf, br, ak, af, ar,
               ('%dx, max %ds' % (len(w), max(w))) if w else
               ('%dx by gap' % len(g) if g else '-')))
    print('%-10s %5d      %6.1f %5d      %6.1f' %
          ('TOTAL', tb, tb * 36 / b_h, ta, ta * 36 / a_h))
    print('\nbaseline before the 12-02 work: %.1f skips/36h' % args.baseline)
    print('measured now                  : %.1f skips/36h  (%.0f%% of it)'
          % (ta * 36 / a_h, 100 * (ta * 36 / a_h) / args.baseline if args.baseline else 0))
    if allw or allg:
        s = sorted(allw or allg)
        print('\nwaits actually used: %d, median %ds, max %ds%s'
              % (len(s), s[len(s) // 2], s[-1],
                 '' if allw else ' (inferred from Starting->slot gaps)'))
    else:
        print('\nno waits recorded -- either nothing collided, or the wait is not live')
    kills = subprocess.run(['ssh', '-n', args.host,
        'journalctl --since "%s" -o cat --no-pager 2>/dev/null | grep -icE '
        '"result .timeout|Timed out starting" || true' % change.strftime(f)],
        capture_output=True, text=True).stdout.strip()
    print('runs killed at a wall since the change: %s' % (kills or '0'))
    return 0


if __name__ == '__main__':
    sys.exit(main())
