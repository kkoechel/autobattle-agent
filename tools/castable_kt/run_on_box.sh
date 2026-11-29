#!/usr/bin/env bash
# Compile and run engine/Castable.kt against abagent/castable.py, on a box
# that has a JDK. No Gradle, no Android SDK, no device: Castable.kt and
# Cards.kt import nothing but org.json.
#
# This exists because the laptop cannot run Gradle (it died three times on
# 2026-11-27), which is why the Kotlin port went from engine v4.58 to v4.74
# unchecked. A throwaway droplet runs this in about two minutes.
#
#   scp -r tools/castable_kt box:  &&  rsync the repo  &&  ssh box bash run_on_box.sh
#
# With $OLD_CASTABLE pointing at a previous copy of Castable.kt it builds that
# too and reports both, which is how the cost of the drift gets measured
# rather than asserted.
set -u
REPO=${REPO:-$HOME/autobattle-agent}
WORK=${WORK:-$HOME/ckt}
KT_VER=${KT_VER:-2.0.21}          # matches kotlin-gradle-plugin in android/build.gradle
JSON_VER=${JSON_VER:-20240303}
ENG=$REPO/android/app/src/main/java/online/autobattle/agent/engine

mkdir -p "$WORK/dl" || exit 1
cd "$WORK" || exit 1

echo "=== 1. toolchain ==="
java -version 2>&1 | head -1 || { echo "NO JDK"; exit 1; }
if [ ! -x "$WORK/kotlinc/bin/kotlinc" ]; then
  wget -qO dl/kotlin.zip "https://github.com/JetBrains/kotlin/releases/download/v${KT_VER}/kotlin-compiler-${KT_VER}.zip" \
    || { echo "KOTLIN DOWNLOAD FAILED"; exit 1; }
  # The zip's own top-level directory is "kotlinc".
  unzip -q dl/kotlin.zip -d "$WORK" || exit 1
fi
if [ ! -f "$WORK/dl/json.jar" ]; then
  wget -qO dl/json.jar "https://repo1.maven.org/maven2/org/json/json/${JSON_VER}/json-${JSON_VER}.jar" \
    || { echo "JSON DOWNLOAD FAILED"; exit 1; }
fi
# Named, not trusted: the run record should say which bytes answered.
sha256sum dl/json.jar dl/kotlin.zip
KOTLINC=$WORK/kotlinc/bin/kotlinc
STDLIB=$WORK/kotlinc/lib/kotlin-stdlib.jar
JSON=$WORK/dl/json.jar
[ -x "$KOTLINC" ] || { echo "NO KOTLINC at $KOTLINC"; exit 1; }

echo
echo "=== 2. the cases, from castable.py ==="
python3 -I "$REPO/tools/check_castable_kotlin.py" --emit "$WORK/base" || exit 1

echo
echo "=== 3. tables: Castable.kt vs castable.py ==="
python3 -I "$REPO/tools/check_castable_kotlin_parity.py"
TABLES=$?

build_and_run() {   # $1 = label, $2 = the Castable.kt to compile
  local label=$1 src=$2 d=$WORK/$1
  echo
  echo "=== $label: $src ==="
  sha256sum "$src"
  rm -rf "$d" && mkdir -p "$d/classes" || return 1
  "$KOTLINC" -nowarn -jvm-target 17 -cp "$JSON" \
      "$ENG/Cards.kt" "$src" "$REPO/tools/castable_kt/Harness.kt" \
      -d "$d/classes" 2>&1 | grep -v "^warning:" | head -30
  [ -d "$d/classes/online" ] || { echo "$label: COMPILE FAILED"; return 1; }
  cp "$WORK/base/cases.json" "$WORK/base/expected.json" "$WORK/base/controls.json" "$d/" || return 1
  echo "$label" > "$d/label.txt"
  /usr/bin/time -f "  harness: %es, %MkB peak" \
      java -cp "$d/classes:$JSON:$STDLIB" online.autobattle.agent.engine.HarnessKt \
      "$d/cases.json" "$d/out.json" || return 1
  python3 -I "$REPO/tools/check_castable_kotlin.py" --diff "$d"
  return $?
}

build_and_run new "$ENG/Castable.kt"
NEW=$?
OLD=-1
if [ -n "${OLD_CASTABLE:-}" ] && [ -f "${OLD_CASTABLE}" ]; then
  build_and_run old "${OLD_CASTABLE}"
  OLD=$?
fi

echo
echo "=== RESULT ==="
echo "table diff      rc=$TABLES"
echo "new Castable.kt rc=$NEW   (0 = every verdict agrees with castable.py)"
echo "old Castable.kt rc=$OLD   (-1 = not supplied; 1 = it disagreed, which is the point)"
[ "$TABLES" -eq 0 ] && [ "$NEW" -eq 0 ] && echo "PASS" || echo "FAIL"
