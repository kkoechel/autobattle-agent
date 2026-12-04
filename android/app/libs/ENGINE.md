# engine.aar

Gitignored, because it is a 2MB binary — so this file records what the
checked-out tree expects, and `tools/check_engine_parity.sh` verifies the
built artefact against the live league before a release.

| | |
|---|---|
| engine version | **4.85** |
| built from | `autobattle.online` commit `1ce0286`, `Engine v4.85: battle_plan.save_for` (engine subtree `51ee2c8e`) |
| built on | 2026-12-04 |
| built by | `shell/engine/build_aar.sh`, extracted with `git archive` so the main repo is never touched |

## The release checklist

Ordered; work down it. Every "why" is in the dated entries below, and each
step here cost something to learn.

1. **Target the LEAGUE, not HEAD.** `ssh subgames
   /opt/abagent/bin/validate_linux_amd64 --version` is the version to build.
   The shelf life of a build here is about a day.
2. **Build the AAR on the LAPTOP** -- `gomobile bind` is a Go build and only
   Gradle needs a droplet. See the section below.
3. **Update the SIX pinned sites.** The list in the 2026-11-23 entry says
   five and is one short; `androidTest/assets/reference.json` is the sixth,
   regenerated with `python3 tools/regen_reference.py`. Grep the tree for the
   OLD version string and the OLD shas, and expect more sites than any list
   names.
4. **Witness the digests before writing them down** -- `cmd/parity --hash`,
   `cmd/mobilecheck`, the league's own `validate_linux_amd64` (copy it off
   subgames rather than running fixtures there: the fleet is serialised with
   flock), and the served JS under `node`. Positive-control the comparison so
   "identical" is a result and not a constant.
5. **`tools/check_engine_parity.sh`** -- PARITY OK.
6. **Run the instrumented suite on the real phone, BEFORE the bundle.** This
   is the step that was skipped for years because "Gradle and the phone must
   be on one machine". They need not be:

   ```sh
   # on the laptop, phone on USB, leave it running
   ssh -N -R 5037:localhost:5037 -o ExitOnForwardFailure=yes root@<droplet>
   ```

   The droplet's `127.0.0.1:5037` is then the laptop's adb server and ddmlib
   finds the phone with no configuration. **Copy the laptop's `adb` binary
   over `/opt/android-sdk/platform-tools/adb` first**: a client/server version
   mismatch makes adb kill the server it reached, which through the tunnel is
   the laptop's, and the phone vanishes mid-run. Never `adb start-server` on
   the droplet. Then `./gradlew --no-daemon connectedAndroidTest` with **NO
   FLAGS** -- it uninstalls the applicationId it is pointed at, and with no
   flags that is the disposable `.debug` package. `-PdevId` would take
   ParityProbe's token and `-PprodId` Ryan's league account, both
   unrecoverable. Read `dumpsys` for both real packages before and after.
   About 5 minutes cold, 1m30s on a re-run.
7. **Build the bundle on a droplet** -- `bundleRelease`, no `-PdevId`.
8. **Verify the bundle**: no `agent.dev`/`Cardbattle (dev)` string; the
   `.so` byte-identical to the AAR's; versionCode decoded out of the protobuf
   manifest with `bundletool dump manifest`, not trusted from build.gradle.
9. **Sign locally with `jarsigner`** -- an AAB is a JAR, so not `apksigner`,
   and not `-verify -strict`: an upload key is self-signed and all three of
   its warnings are expected. Confirm `CN=AutoBattle`, SHA-256 `8F:98:FC:0C…`.
10. **`check_engine_parity.sh` again, immediately before handover.** It moves
    under you; this has caught it more than once.
11. **The upload is Ryan's.** A versionCode is spent the moment it is BUILT,
    whether or not it was signed, installed or uploaded.
12. Refresh `.dev` on the phone at the same code -- `assembleRelease -PdevId`
    then `adb install -r`; check `firstInstallTime` is unchanged afterwards.

## Build it from the engine source at the version the league scores with

```sh
cd /path/to/autobattle.online
git archive <commit> shell/engine | tar -x -C /tmp/eng
cd /tmp/eng/shell/engine && bash build_aar.sh engine.aar
```

**Do not build from HEAD without checking.** On 2026-10-18 HEAD was
`Engine v4.43 ... BUILT, NOT DEPLOYED` — shipping it would have put players
on an engine *ahead* of the one scoring them, which is the same fault as a
stale AAR in the other direction. The target is whatever
`validate_linux_amd64 --version` reports on subgames-nyc1.

**It moves under you.** Between the morning and the evening of 2026-10-18
the league went 4.42 → 4.44, and the only reason the release did not ship a
stale engine is that `tools/check_engine_parity.sh` runs before the bundle.
Run it every time; the gap opens silently.

It happened again on 2026-11-01: the AAR was rebuilt to 4.54 on 10-31 from
the two commits named at the time, and v4.55 (`9d2980e`) shipped the next
day, so the bundle built on 10-31 was already one version behind before it
was uploaded. The engine's own commit is what to record — not HEAD, which
by 11-02 was two unrelated commits further on with the same engine tree.

**And again on 2026-11-03 — three builds, three staleness events, in four
days.** 4.54 built 10-31, stale 11-01. 4.55 built 11-02, stale 11-03 at
15:33 when v4.56 (`cf16f98`) shipped. 4.56 built 11-03. The lesson is now
quantified: **the expected shelf life of a build here is about one day.**
Treat `check_engine_parity.sh` as a pre-upload step, not a post-build one.

## 2026-11-06: the gap reached testers — CORRECTED 2026-11-11, see below

The paragraph above used to end "not one of the three was ever uploaded, so
the gap has never actually reached a player". That is no longer true. The
11-03 bundle — versionCode 41, engine **4.56** — was uploaded to Play, and by
11-06 the league scored with **4.59**. So the thing every note in this file
was written to prevent happened anyway: players ran an engine three versions
behind the one deciding their results, for three days.

It was not only a parity gap. v4.59 (`a99ddd3`) fixed a **panic**: both Go
engines sent a hand card to the discard pile and only then cut it out of the
hand by its remembered index, so a card whose `on_discard` discards again left
that index past the end of the hand. That recursion only became reachable in
4.56 itself (`engine.go:1108` — "every other effect resolves like any
trigger's; they were dropped silently before"), so **4.56, 4.57 and 4.58 all
carry it** and 4.56 is the version that opened it. On the server it failed
every Standard Arena Phase 1 shard holding deck 144280 from 03:04 UTC. On the
phone it is worse: `engine.go` has no `recover()` and Kotlin calls
`Mobile.run()` unwrapped, so the panic aborts the process instead of raising
an exception.

Reproduced rather than inferred, with a synthetic payload (a forced hand
discard of a card whose `on_discard` discards again):
`4.56 -> panic: slice bounds out of range [10:9]` at `engine.go:7758`;
`4.59 -> exit 0`. Note that the committed test payload in
`androidTest/assets/` is from 2026-09-24 and hashes **identically** under 4.56
and 4.59 — it contains nothing that exercises 4.57, 4.58 or 4.59, so passing
it proves no collateral change but says nothing about the fix. A regression
suite that only runs old fixtures cannot see a new bug.

The practical consequence for `versionCode`: 41 is **spent**. It stayed 41
across three builds on the reasoning that the rule against reuse is about
binaries *in circulation* — correct reasoning, but the note asserting "not in
circulation" aged into a false one while the next build was still reading it.
From here: assume a built code is spent unless the Play console says
otherwise. 42 is engine 4.59, versionName 1.31.

## 2026-11-11: v4.60, and a bundle that went stale without being uploaded

Built from `6c7a6c2` (engine subtree `6dae313`) on the day it landed, on the
main session's request in `~/Documents/agent-handoff/to-agent.md`. versionCode
**43**, versionName **1.32**.

What 4.60 changes: `gain_restricted_energy` takes `exclude_supertypes`, so
energy can pay for anything that is *none* of the listed supertypes; and
matching restricted entries are now spent narrowest first, ephemeral before
persistent, then in gain order. No live card uses `exclude_supertypes` yet, so
that half changes no current result. The spend order does: 27 of 16,660 matches
in the main repo's whole-catalogue sweep, 8 of them changing the winner.

**versionCode 42 was never uploaded, and is now unuploadable.** It was built
11-06 with engine 4.59 and `cardbattle-agent-1.31-42.aab` is still in
`~/Downloads`; on 11-11 the league moved to 4.60, so sending 42 to Play would
put players one version behind again — the exact fault this file exists to
prevent, arriving this time through a bundle that simply *waited*. That is the
fourth staleness event in eleven days and the first caused by delay rather than
by building from the wrong commit. The shelf life noted above (about a day) is
not a rule of thumb about building; it is a rule about *uploading*.

### How this build was verified without a phone

`adb devices` was empty, so the on-device step did not run. What did run proves
the engine rather than the packaging: `cmd/mobilecheck` calls `mobile.Run`, the
same bind surface the AAR exposes, so comparing its results array against
`validate --local-payload` tests the library the app will actually call.

| fixture | v4.60 CLI | engine lib 4.60 | bind surface 4.60 | bind surface 4.59 |
|---|---|---|---|---|
| `build_v460_payload.py` | `8116798d…` | `8116798d…` | `8116798d…` | `02cfcfb1…` |
| `androidTest/assets/payload.json` | `e6ebcfa4…` | `e6ebcfa4…` | `e6ebcfa4…` | `e6ebcfa4…` |

Read both rows. The first says the v4.60 behaviour is in this binary *and* that
the fixture can tell 4.59 from 4.60 — a fixture that cannot is not evidence.
The second says nothing changed that should not have, and is identical under
both engines, so on its own it would have accepted a 4.59 AAR as a 4.60 one.
The main repo's `check_v460.js` passes all eight behaviour assertions on the
same payload.

Still unproven here, and only a phone can prove it: that the arm64 `.so` inside
the bundle is the one just built (checked by byte-comparison against the AAR,
below), and that the app runs a rehearsal end to end on the device.

## 2026-11-11, later the same evening: v4.61, versionCode 44

Built from `05e7256` (engine subtree `857be5f`). versionCode **44**,
versionName **1.33**. `PARITY OK` against a league already on v4.61 — the
droplet's validator was replaced at 00:56 UTC, about three hours after the
4.60 AAR was built. **versionCode 43 was therefore stale before it was
uploaded, exactly as 42 was.** Three bundles now sit in `~/Downloads` and only
`cardbattle-agent-1.33-44.aab` is uploadable.

v4.61 came from this side of the handoff: `Plan.kt` quoted the old supplement
reserve formula, checking the quotation against `can_pay_supplement` showed the
engine counted only ordinary energy where `can_afford` counts restricted energy
too, and the main session fixed it the same evening. The comment in `Plan.kt` is
still a quotation and not a second implementation — it is worth keeping true
for exactly this reason.

### What the parity fixtures can witness

`androidTest/assets/` now holds `payload_v460.json` and `payload_v461.json`
beside the 2026-09-24 `payload.json`, and `EngineParityTest` asserts a
CLI-derived digest for each. Measured across 4.59, 4.60 and 4.61:

| fixture | 4.59 | 4.60 | 4.61 |
|---|---|---|---|
| `payload.json` (1491) | `1b5e48ac…` | `1b5e48ac…` | `1b5e48ac…` |
| `payload_v460.json` (120) | `02cfcfb1…` | `b303ea88…` | `b303ea88…` |
| `payload_v461.json` (80) | `7a547e44…` | `7a547e44…` | `7a547e44…` |

Only the middle row separates anything, and only 4.59 from 4.60. **No digest
here can catch a 4.60 AAR**, because v4.61 changes which pool pays a supplement
and only changes *whether* it is paid when ordinary energy is short — in that
fixture ordinary energy accrues +1 a turn across 138 turns, so the payment
happens under both engines and only the per-play log differs. `check_v461.js`
reads that log and fails 2 of its 6 checks on a 4.60 engine; a result digest
cannot. Verified three independent ways: `cmd/mobilecheck` built from all three
trees, `cmd/parity` arrays compared with `cmp`, and the committed v4.60
validator binary (`git show 6c7a6c2:shell/validate_linux_amd64`) against the
v4.61 one. `run_sweep.py` reports Go, Python and JS agreeing 80/80 at 4.61, so
this is a fixture limitation and not a parity break.

The assertion that actually catches a stale AAR is therefore
`Mobile.version()`. It read **"3.94"** until today — seven weeks and nine
releases out of date, so the test had been failing for anyone who ran it and
witnessing nothing for anyone who did not. Both it and the digests must be
re-derived whenever the engine moves.

## 2026-11-11, from the Play Console: most of the section above is wrong

Ryan checked. One release exists: **41 (1.30), available to internal testers,
released Oct 31 3:27 PM, not reviewed**, and the release history is empty.

| the record said | the console says |
|---|---|
| uploaded 11-03 | released 10-31 |
| carries engine 4.56 | `engine.aar.json` was at **4.54** that day (`5ad94f8`, 15:24 — three minutes before the release) |
| "players" | internal testers; **no production release has ever existed** |

The consequence worth stating loudly: **no uploaded build has ever carried the
discard panic.** It was first reachable in 4.56 (`engine.go:1108`), and every
4.56 bundle stayed on this laptop. "Players on 41 can crash" was true of the
binary that note was written about and false of the binary that was actually
distributed — a conclusion drawn from the local build log rather than from the
console, which is the one source that knows.

What remains true, and is the reason to keep bumping: internal testers on 41
run **4.54** against a league scoring **4.61**, seven versions apart. And 41 was
consumed on 10-31, so the 11-02 and 11-03 rebuilds that reused that code were
never uploadable at all — Play rejects a duplicate version code. Four dead
bundles sit in `~/Downloads` (1.30-40, 1.30-41, 1.31-42, 1.32-43); only
`cardbattle-agent-1.33-44.aab` can be uploaded.

## 2026-11-16: seven releases in four days, one build

4.62 → 4.69 landed between 11-13 and 11-16 and the handoff filed each as its
own build ask, each superseding the last. Built from `7ceb6e6` (subtree
`d34bf0d`) only, versionCode **45** / **1.34**, `PARITY OK` against a league
whose validator was replaced at 23:00 UTC the same evening.

Building any intermediate version would have been wrong, not merely wasteful:
**4.63 renames the keyword 4.62 introduced** (`piercing` → `shieldbreaker`,
because "Piercing" already meant Piercing damage), so a 4.62 AAR reads card
1431 Glass Air Nautoid as a plain creature. Versions 4.62 through 4.68 were
each obsolete before a bundle could be made.

### Six of ten fixtures can now witness a stale engine

`androidTest/assets/` holds ten payloads. Measured by running each through
engine 4.69 and engine 4.61 — the version this AAR replaced:

| fixture | matches | catches a 4.61 AAR? |
|---|---|---|
| `payload.json` (2026-09-24) | 1491 | no — unchanged since 4.59 |
| `payload_v460.json` | 120 | no |
| `payload_v461.json` | 80 | no |
| `payload_v462.json` Flying/Shieldbreaker | 240 | **yes** |
| `payload_v464.json` Patient | 60 | **yes** |
| `payload_v465.json` self-sac cap | 40 | **yes** |
| `payload_v466.json` Reach | 120 | **yes** |
| `payload_v467.json` anthem supertype | 30 | **yes** |
| `payload_v468.json` granted keywords | 30 | **yes** |
| `payload_v469.json` plan flags | 30 | no |

That is a real improvement on 11-11, when exactly one fixture separated
anything. The four that cannot are kept on purpose and for two different
reasons: `payload.json` is the only broad one (1491 matches over real cards,
the collateral check), while `v460`, `v461` and `v469` each target a change
that moves the per-play LOG without moving the match RESULT — which pool pays a
supplement, what order cards are played in — and a result digest cannot see
that. Their `check_v*.js` scripts can, and all nine pass against the live JS
engine.

Every fixture was confirmed `CLI == cmd/parity == mobile.Run` byte for byte
before its digest was recorded.

## 2026-11-20: v4.72, and the first build where waiting was the decision

versionCode **46**, versionName **1.35**, from `b863852` (engine subtree
`361b8fb`). It collapses three build asks into one bundle: 4.70 and 4.71 were
both filed as their own ask and both superseded unbuilt.

**This is the first entry in this file where the gap was deliberate.** Every
note above is about a bundle going stale by accident. On 11-19 the AAR was at
4.69 and the league was already on 4.71, and Ryan said "Im not uploading the
aab now, there will be a new engine version soon" -- so the ask was held, the
mismatch was left knowingly red, and the reason was written into the 4.71
handoff entry so a later session would not build it by reflex. 4.72 landed
that evening. Three asks, one build, no wasted versionCode.

**And 4.72 is the first of this run whose features reach live cards.** The
handoff recorded "0 of 17,640 catalogue games differ from 4.71 (no live card
uses the new field yet)", which was true when written and false by the next
afternoon: by 11-20 the pool had grown 1444 -> 1457 and **8 cards carry an
`only_if` key** (Mox Lich, Mox Zombie, Engineering Corps, Troll Smash, Weird
Researcher, Cave Pig, Troll Ingenuity, Brindeloid Watch) with **4 using the
`card_count` gate**. So unlike 4.60/4.61/4.69, a stale AAR here would resolve
real cards wrongly rather than differ on a log line. A "no card uses it yet"
fact has the shelf life of a card batch.

### Verification

| | |
|---|---|
| `go test ./...` on the extracted tree | ok, and `TestV472_OnlyIfCardCount` proven to run under `-run TestV472 -v` rather than assumed from a green package |
| `check_v472.js` on the 4.72 JS engine | 3/3 PASS (Hive caps Queens at 1 over 343 made, Nest caps Bees at 3, Keeper's unmet cost-then pays nothing) |
| CLI digest agrees with the bind surface | `cmd/parity --hash` and `cmd/mobilecheck` both `abd82c68...`, mobilecheck also reporting `4.72` |
| the fixture can witness the change | same asset digests `e38abba2...` under a separately extracted 4.71 tree -- so `payload_v472` catches a 4.71 AAR, unlike the blind v469 |
| `check_engine_parity.sh` | PARITY OK, run again immediately before handing the bundle over |
| **the `.so` in the bundle is the one in the AAR** | both `da68af98...`, 3,928,096 bytes -- no gradle cache served the old library, and the size moved off 4.56's 3,876,784 |
| versionCode read from the bundle | `versionCode\x1a\x02` + ASCII `46`, `versionName\x1a\x04` + `1.35`, decoded out of the protobuf manifest rather than trusted from build.gradle |
| engine version inside the bundle's library | `4.72`, and no other 4.5x/4.6x/4.7x string |

### The on-device leg, done 2026-11-21 — and the phone needs no cable

`adb devices` was empty when the bundle was built, but **the S22 is reachable
over the network** at `192.168.88.39:5555` and was already authorised, so the
on-device leg needs no USB. Check `adb devices -l` before assuming otherwise.

**39/39 instrumented tests pass**, `EngineParityTest` among them across all
eleven fixtures -- the JNI proof the host harnesses cannot give. Note for the
record that the "4/4" in earlier entries was EngineParityTest alone; the device
runs 39 tests in six classes.

It did not start green. `HarnessParityTest`'s two numeric legs failed, and the
cause was a fixture committed on 2026-09-24 against engine **v3.95** and never
regenerated -- not this build, and not a port bug. See that test's own comment
for the three measurements that separate drift from a regression; the
load-bearing one is that the September binary still in `bin/` reproduces the
old reference exactly, which a harness that had itself regressed could not do.
`tools/regen_reference.py` now stamps the engine version into the fixture.

**The chain is verified end to end.** The `libgojni.so` pulled back off the
phone is byte-identical to the one in the AAR and in the bundle
(`da68af98`, 3,928,096 bytes) and carries `4.72`: engine source at `b863852`
-> AAR -> bundle -> installed APK, all the same bytes.

**Nothing on the device was harmed, checked rather than hoped.**
`online.autobattle.agent` (`blind wizard`) is still versionCode 40 with its
2026-10-28 `lastUpdateTime`, and `.dev` (`ParityProbe`) upgraded in place to
46 / 1.35-dev with `firstInstallTime` still 2026-11-11 -- an upgrade, not a
reinstall, so its token survived. `connectedAndroidTest` with **no flags** is
the safe form: debug builds carry the `.debug` suffix, so the package it
installs and then uninstalls is disposable. Never `-PdevId` on that task.

`.dev` is current per the standing instruction (`assembleRelease -PdevId` plus
`adb install -r`), and the shipped bundle is confirmed NOT the dev variant --
no `agent.dev` or `Cardbattle (dev)` string in its manifest.

## 2026-11-23: the AAR stops being the only engine

Every section above is a variation on one problem: the Go engine is compiled
into this AAR, the AAR can only change in a Play release, and so a shipped app
measures with one engine while the league scores with another. It happened
again on 2026-11-23 — AAR 4.72, league 4.73 — and Ryan chose to hold the
release, which left `tools/check_engine_parity.sh` red by choice.

**The app now carries both engines and picks.** `engine/Engines.kt` hashes the
live `js/battle-engine.js` and compares it with `BuildConfig.ENGINE_JS_SHA256`,
which gradle reads from `engine.aar.json`'s new `js_sha256` field — the sha of
that file at the AAR's own `source_commit`:

| live vs AAR's JS | engine used | why |
|---|---|---|
| same bytes | Go (this AAR) | it is current, and ~2.5x faster |
| different | the server's JS | the engine moved; that IS what the league scores with |
| cannot reach the server | Go, **labelled** | Ryan 2026-11-23: measure anyway, say so |

Google's self-update policy is what makes this legal: downloading native code
is forbidden, interpreted code in a WebView is carved out. The JS engine is the
only one of the two that is *allowed* to stay current without a release.

### Why a sha and not a version, and not a canary

`battle-engine.js` exposes **no version constant** — its UMD exports are only
`{runCohort, simulateMatch, recordBattle, hashResults}`. The first design used
a pinned canary payload run through both engines instead; measuring killed it:

**all eleven parity fixtures give identical digests under 4.72 and 4.73.** They
predate Brindeloid Warrior joining the filler set, so a canary built from them
would have been blind to precisely the drift that prompted the work. A fixed
canary only ever detects the change it was built for. A sha has no such blind
spot, and a false positive (a comment-only JS change) costs speed, never
correctness.

### What was measured, before any of it was written

| claim | how |
|---|---|
| JS == Go, exactly | the served engine reproduces **all eleven** CLI-derived fixture digests, `payload.json`'s `1b5e48ac…` included |
| sharding is safe | `hashResults()` sorts by `match_id`; 1, 2, 4 and 6 shards all give the same digest |
| Workers run headless | a WebView on a synthetic origin spawns them and returns the exact digest, on the S22 |
| the cost | **~603 matches/s at 4 workers** on the S22, vs the README's ~1,491/s for Go — a ~2.5x tax, matching 2.2x on the laptop |

`JsEngineParityTest` is the first row kept running; `EnginesRoutingTest` proves
the decision rule against whatever the server serves that day, so it keeps
meaning something after the AAR is rebuilt. 47/47 on the S22.

### What this does NOT change

`check_engine_parity.sh` still compares this AAR against the league and is still
worth reading — a stale AAR now costs speed instead of correctness, but it is
still stale. **Rebuild the AAR as usual; you just no longer have to hurry.**

There are **five** pinned things to update, not three, and this list was
missing two of them until 2026-11-24, when the device suite failed on both:

1. `engine.aar.json` -- `version`, `sha256`, `source_commit`, `source_tree`,
   `built` and `js_sha256`
2. `androidTest/assets/battle-engine.js` -- re-pin it
3. the `Fixture` digest tables in **both** `EngineParityTest.kt` and
   `JsEngineParityTest.kt`, re-derived from the Go CLI
   (`cmd/parity <asset> --hash`), never from what the app returns
4. `EngineParityTest.engineVersion` -- the assertion on `Mobile.version()`,
   which is the only check that catches a stale AAR when no fixture can
5. `JsEngineParityTest.pinnedEngineSha` -- asserts the pinned asset is the
   file its own comment claims

Grep the tree for the OLD version string and the OLD sha before building, and
expect to find more sites than this list names.

**And there were.** This list is SIX: `androidTest/assets/reference.json` is
the sixth, found on 2026-12-04 when it failed at 4.85 still stamped `v4.72`.
Its own closing sentence predicted it. See the checklist at the top.

### Known cost, not yet paid down

Each `run()` reloads the page, so every call re-parses the 423KB engine in
fresh workers: ~0.67s, and `Compete.train` makes up to fourteen calls. Reusing
the WebView object (done) did **not** fix this — measured, it saved ~0.5s
across eleven runs, because the cost is the re-parse and not the WebView.
Fixing it properly means keeping one page and one worker pool alive across
runs; `cohort-worker.js` already has the `loaded !== engineUrl` guard for it.

## 2026-11-24: one page and one worker pool, and a timeout that does not fall back

Two changes to the JS path, both Ryan's call.

**The pool.** `JsRunner` used to reload its page on every call, which gave each
run fresh workers that had to parse the 437KB engine before playing a match.
The page is now loaded once and its workers are kept; `cohort-worker.js` already
refused to re-import an engine it held, so that guard finally does something.

Measured on the S22 with `JsEngineParityTest`'s eleven fixtures, before and
after: **10.86s -> 8.85s**, about **0.18s a call**. That is a quarter of the
~0.67s fixed per-call cost, so spawning workers and parsing the engine was
never the bulk of it. What remains is the payload round trip -- every call
still fetches `/payload.json` and `JSON.parse`s it, and that reaches ~3.4MB on
a training sweep. Start there, not at the pool, if the cost matters again.

Estimates of this overhead have now been too high twice (reusing the WebView
alone: predicted ~7s, returned ~0.5s). Measure before believing either number.

The pool is torn down, never reused, on a failure, a timeout, a change of
engine bytes or a change of worker count: a stale engine living on inside a
worker would measure with the wrong one and say nothing about it.

**The timeout.** A JS run that hits the 30-minute cap now throws `CohortTimeout`
and does NOT fall back to Go. Every other JS failure still falls back. The
reason is that a timeout implicates the payload rather than the engine, and
`Mobile.run` is a blocking JNI call with no cancellation -- so handing Go the
same payload turns a bounded failure into a thread that never comes back.
Draft #2424 was what that looks like: one match whose board doubled every turn,
120 permanents at t24 and 6,167 at t36. Ryan fixed the card (Clockwork Castle,
"Structure Relic" -> "Structure") on 2026-11-24, so the known trigger is gone;
this guards the next one.

47/47 instrumented tests on the S22 with both changes in.

## 2026-11-24: the server declares its engine, and 4.75 proves the design

Main built `GET /api/v1/engine` the same day it was asked for. It answers
`{engine_version, engine_sha256, engine_url}`, and `engine_url` is
sha-versioned.

`EngineSource.describe()` is now the normal path and the old bare-URL download
is the fallback. Three things change:

- **Staleness costs a few hundred bytes**, not a 437KB download every 6 hours.
- **The download is CHECKED**, not sniffed. It must hash to the sha the server
  declared or it is discarded. The old path could only ask "is it big enough
  and does it contain the right two symbols", because nothing stated what the
  bytes should be.
- **The label says a version**: "js 4.75 (server)" rather than "js 47c575c6".

`engine_url` comes out of a response body, so its host is checked against
autobattle.online before anything is fetched from it.

### 4.75 is the first bump that changed an answer

Ten of the eleven parity fixtures are byte-identical from 4.72 through 4.75.
`payload.json`, the 1,491-match one, is not: `1b5e48ac...` -> `6ac148d4...`
under 4.75 (xN link keywords now use the whole multiplier; `create_token_copy`
takes `max_tokens`).

This is worth recording because it settles the canary argument for good. The
fixture a canary would have been built from, `payload_v472.json`, is one of the
TEN THAT DID NOT CHANGE — so a canary would have reported "no drift" across
4.73, 4.74 and 4.75, including the one bump that genuinely alters results on a
real cohort. Comparing shas caught all three without knowing anything about
what the engine does.

It also means a stale AAR is no longer only slower. On 4.72 against a league
scoring 4.75, a 1,491-match cohort now measures differently.

49/49 instrumented tests on the S22.

## 2026-11-24: v4.76, versionCode 47 — and the fixture that witnessed it was the one nobody designed to

Built from `dd1b394` (engine subtree `f0a3efe`) on Ryan's go. versionCode
**47**, versionName **1.36**. `engine.aar` is 2,190,480 bytes, sha256
`d87a3728…`; the handover bundle is `~/Downloads/cardbattle-agent-1.36-47.aab`.

Four asks in one bundle — 4.73, 4.74, 4.75, 4.76 — continuing the pattern the
11-16 and 11-20 entries describe.

### Only ONE of eleven fixtures can tell this from 4.72

| | |
|---|---|
| `payload.json` (1491, from 2026-09-24) | `1b5e48ac…` → **`6ac148d4…`** |
| the other ten | byte-identical 4.72 → 4.76 |

The one that moved is the broad collateral fixture — the only one here that
was **never built to witness anything**. Every fixture built FOR a specific
engine change reports "no drift" across four versions. The 11-16 entry
celebrated that six of ten could witness their own change; the inverse is
true here, and the lesson is to keep the broad fixture no matter how little
it looks like a regression test. The digest moved on v4.75 (xN link keywords
use the whole multiplier, `create_token_copy` takes `max_tokens`); 4.76 is
speed only and alters no result, exactly as the handoff said.

### This is the first bundle that carries BOTH engines

The sha-based router landed in `5338e8f`…`016e8e2`, all dated **2026-11-23** —
three days AFTER the 46 bundle was built on 11-20. So **46 has no fallback at
all**: every internal tester on it ran its baked-in 4.72 against a league
scoring 4.76, and since 4.75 moved results on a real 1,491-match cohort that
was a correctness gap, not merely a slow one. The design that makes staleness
cost speed instead of correctness existed only in this working tree until now.

With `js_sha256` equal to the live `engine_sha256`, the router picks **Go**
again, so the app also gets its ~2.5x back.

### Verification

| | |
|---|---|
| `go test ./...` on the extracted tree | ok |
| three witnesses agree on all eleven digests | `cmd/parity --hash`, `cmd/mobilecheck` (reporting `4.76`) and `validate --local-payload` piped through sha256, byte for byte |
| the live server serves the JS this AAR records | `GET /api/v1/engine` declares `9d768f30…`; `git show dd1b394:js/battle-engine.js` hashes the same |
| `check_engine_parity.sh` | **PARITY OK**, run again immediately before handover — red by Ryan's choice since 11-23 |
| the `.so` in the bundle is the one in the AAR | both `508e0b1b…`, 3,957,832 bytes |
| engine strings inside the shipped library | `4.76`, and no other 4.5x/4.6x/4.7x |
| versionCode read from the bundle | `47` / `1.36`, decoded out of the protobuf manifest rather than trusted from build.gradle |
| not the dev variant | no `agent.dev` or `Cardbattle (dev)` string |
| **on-device** | **49/49 on the S22**, gradle's own exit status read directly rather than through a pipe |

It did not pass first time, and the failure was mine: the `Fixture` tables were
updated and `EngineParityTest.engineVersion` (`4.72`) and
`JsEngineParityTest.pinnedEngineSha` were not, so two tests failed with the new
values in the "was" position. The suite was right. The checklist above now
names all five sites; it named three.

Two other things were stale and are fixed. `androidTest/assets/battle-engine.js`
was 423,760 bytes against a live 442,610 — pinned at v4.73 while the file above
claimed to re-pin every time. And **the phone is at `192.168.88.38`**, not the
`.39` recorded on 11-21; `adb devices -l` before assuming either.

### `.dev` refreshed on the phone, 2026-11-24

`assembleRelease -PdevId` + `adb install -r`, on Ryan's ask. `.dev` went
**46 / 1.35-dev -> 47 / 1.36-dev** and its `firstInstallTime` is still
`2026-11-11 17:29:33`, so it upgraded in place and the `ParityProbe` token
survived; only `lastUpdateTime` moved.

`online.autobattle.agent` (`blind wizard`) is **untouched** -- versionCode 40,
1.30, `firstInstallTime` 2026-10-17, `lastUpdateTime` 2026-10-28, all four
identical before and after. Checked rather than assumed, and no `uninstall`
was in the command at all: an install conflict would have been reported, not
cleared, because that token is unrecoverable.

The APK badging confirmed the variant before anything was installed
(`online.autobattle.agent.dev`, `Cardbattle (dev)`), and the `libgojni.so`
pulled back off the phone is byte-identical to the one in the AAR
(`508e0b1b...`, 3,957,832 bytes) carrying `4.76`: **dd1b394 -> AAR -> APK ->
phone, the same bytes at every hop.**

The upload stays Ryan's.

## 2026-12-04: v4.85, versionCode 51 / 1.40 — and the router flips back to Go

Built from `1ce0286` (engine subtree `51ee2c8e`) on Ryan's ask, before the
Play upload rather than after it. `engine.aar` is 2,211,569 bytes, sha256
`2cba288f…`; `libgojni.so` inside it is 3,995,688 bytes, sha256 `11a1333b…`.
Built on the LAPTOP with the same toolchain as 4.76 — go1.26.0 from the module
cache, NDK r27c — because `gomobile bind` is a Go build and only Gradle is
beyond this machine.

### The point of this one: the shas AGREE, so the app runs Go again

`js/battle-engine.js` has not changed since `1ce0286`, so the file the live
site serves hashes `b1c1a7d7…` and that is exactly this AAR's recorded
`js_sha256`. The router therefore picks **Go**, where 47–50 would have fallen
back to the server's JS at about 2.2x the cost. A stale AAR costing only speed
is the design; not being stale is better.

### Nine engine versions, and the same single fixture notices

| | |
|---|---|
| `payload.json` (1491) | `6ac148d4…` → **`69a21760…`** |
| the other ten | byte-identical 4.76 → 4.85 |

4.77–4.85 is eight behavioural changes (4.79 custom discard order, 4.80
`hold_until_payable`, 4.81 `hold_effects_without_target`, 4.82 hold switches,
4.83 the 500-permanent board ceiling, 4.84 board triggers passing the
opponent's plan, 4.85 `save_for`) and the only fixture that moves is the broad
collateral one. That is now three bumps in a row saying the same thing: keep
the fixture nobody designed to witness anything.

### Verification

| | |
|---|---|
| `go test ./...` on the extracted tree | ok |
| **four** witnesses agree on all eleven digests | `cmd/parity --hash`; `cmd/mobilecheck` (the bind surface, reporting `4.85`); the league's own `validate_linux_amd64 v4.85` copied off subgames (sha `18f11b3f…`, identical both ends) compared byte for byte against `parity`'s full output; and the served JS run under node |
| the comparison can actually fail | positive control: a truncated payload gives a different digest, so "identical" is a result and not a constant |
| engine version inside the shipped library | the bytes contain `4.85` and no other 4.5x/4.6x/4.7x/4.8x; the 4.76 `.so` contains `4.76` and not `4.85`. NOTE: `strings | grep '\b4\.[0-9]{2}\b'` finds NOTHING — Go concatenates short strings, so there is no word boundary. Grep the raw bytes. |
| `check_engine_parity.sh` | **PARITY OK**, league v4.85 against AAR v4.85 |
| the five sites that must move together | `engine.aar.json`, `EngineParityTest.engineVersion`, both `Fixture` tables, `JsEngineParityTest.pinnedEngineSha`, and `androidTest/assets/battle-engine.js` re-pinned to 463,032 bytes / `b1c1a7d7…` |

### NOT verified this time, and why

**The instrumented suite did not run.** It needs Gradle plus the phone on the
same machine, and this laptop cannot run Gradle while a droplet cannot see the
phone. The 11-24 entry's "49/49 on the S22" has no counterpart here. What
stands in for it: the eleven digests are CLI-derived and four independent
witnesses agree, which is the property those tests assert — but the assertion
itself is unrun, and the on-device leg (that the arm64 `.so` in the bundle is
the one just built) is unproven for this build.

The upload stays Ryan's.

### 2026-12-04, later: the suite DID run — 49/49, over a reverse SSH tunnel

The "needs Gradle and the phone on one machine" limit above is not real. A
reverse tunnel puts the laptop's adb server on the droplet's own `:5037`:

```sh
ssh -N -R 5037:localhost:5037 -o ExitOnForwardFailure=yes root@<droplet>
```

ddmlib and `adb` on the droplet then connect to `127.0.0.1:5037` as usual and
drive the phone plugged into the laptop. Copy the LAPTOP's `adb` binary over
`/opt/android-sdk/platform-tools/adb` first: a client/server version mismatch
makes adb kill the server it reached — through the tunnel, that is the
laptop's server, and the phone vanishes mid-run. Never run `adb start-server`
on the droplet. **`connectedAndroidTest` with NO FLAGS**, as always.

**First run: 47/49.** Both failures in `HarnessParityTest` —
`perSeedWinsMatchTheReference` (seed 424242 expected 65, was 64) and
`reproducesThePythonHarnessExactly` (expected 63.666…, was 63.285…).

**They were a stale golden, and that is a SIXTH site this file's checklist
does not name.** `androidTest/assets/reference.json` was stamped `v4.72`;
15 of its 21 seeds moved by 4.85. 11-24's 49/49 did not catch it because
4.73–4.76 happen not to move these numbers, so the fixture stayed
*accidentally* correct — a golden can be stale and green at the same time.

Regenerated per the test's own instruction (`tools/regen_reference.py`,
which drives abagent's harness through `validate_linux_amd64` — byte-identical
to the league's binary, sha `18f11b3f…`). The bar that file sets for
regenerating a golden was met before accepting it: **the Python harness at
4.85 reproduces the device's numbers to the last digit** — mean
`63.285714285714285` and seed 424242 = 64, exactly what the phone reported as
"was". A harness whose payload building or folding had regressed could not do
that, so this is drift and not a port bug.

**Second run: 49/49, `GRADLE_EXIT=0`.** Before and after, `dumpsys` says
`online.autobattle.agent` is versionCode 40 / `firstInstallTime` 2026-10-17
and `online.autobattle.agent.dev` is 51 / 2026-11-11 — untouched — and
`online.autobattle.agent.debug` is gone, uninstalled by the task as designed.

**The six sites that move on an engine bump**: `engine.aar.json`, both
`Fixture` tables, `EngineParityTest.engineVersion`,
`JsEngineParityTest.pinnedEngineSha`, `androidTest/assets/battle-engine.js`,
and **`androidTest/assets/reference.json`**.

Note on order: versionCode 51 went to Play BEFORE this run finished. The
tests passing after an upload is better than not running them, and worse than
running them first.
