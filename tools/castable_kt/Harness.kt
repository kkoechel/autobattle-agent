package online.autobattle.agent.engine

import java.io.File
import org.json.JSONArray
import org.json.JSONObject

/**
 * Run engine/Castable.kt on a plain JVM, so the Kotlin port can be CHECKED.
 *
 * WHY THIS EXISTS. Castable.kt drifted from engine v4.58 to v4.74 without
 * anyone noticing, and the reason is structural rather than careless: it was
 * the one copy of the castability tables that could not be run. The Python
 * sibling has four checks against it; the Kotlin one had none, because
 * reaching it meant an Android build, and this laptop cannot run Gradle (it
 * died three times on 2026-11-27). So the port was written, reasoned about,
 * and never executed -- which is the same standing as not having written it.
 *
 * Castable.kt and Cards.kt import nothing but org.json, so neither needs
 * Android at all. Two source files, one json jar, kotlinc, done:
 *
 *   kotlinc -cp json.jar Cards.kt Castable.kt Harness.kt -include-runtime \
 *       -d harness.jar
 *   java -cp harness.jar:json.jar online.autobattle.agent.engine.HarnessKt \
 *       cases.json out.json
 *
 * tools/check_castable_kotlin.py drives both ends: it writes cases.json,
 * computes what abagent/castable.py says about the very same bytes, and
 * diffs. This file only answers; it judges nothing.
 *
 * cases.json: {"catalogues": {"<key>": [card, ...]},
 *              "cases": [{"name", "catalogue", "deck": [id...], "proven_only"}]}
 * out.json:   {"<case name>": {"<card id>": "<reason>"}}
 *
 * The catalogue arrives IN the cases file rather than being loaded from
 * var/cards.json on each side, because an opponent route is read
 * catalogue-wide: two sides reading two copies would be comparing two
 * questions. One set of bytes, both engines.
 */
fun main(args: Array<String>) {
    if (args.size < 2) {
        System.err.println("usage: Harness <cases.json> <out.json>")
        kotlin.system.exitProcess(2)
    }
    val spec = JSONObject(File(args[0]).readText())
    val raw = spec.getJSONObject("catalogues")
    val cats = HashMap<String, Catalogue>()
    for (k in raw.keys()) cats[k] = Catalogue(raw.getJSONArray(k))

    val out = JSONObject()
    val cases = spec.getJSONArray("cases")
    for (i in 0 until cases.length()) {
        val c = cases.getJSONObject(i)
        val cat = cats[c.getString("catalogue")]
            ?: error("no catalogue ${c.getString("catalogue")} for case ${c.getString("name")}")
        val deckArr = c.getJSONArray("deck")
        val deck = ArrayList<Int>(deckArr.length())
        for (j in 0 until deckArr.length()) deck.add(deckArr.getInt(j))
        val provenOnly = c.optBoolean("proven_only", true)

        // Distinct ids, in the order the list first names them, exactly as
        // the Python side iterates: a verdict is per CARD, and ten copies of
        // a dead card are one dead card.
        val verdicts = JSONObject()
        for (id in LinkedHashSet(deck)) {
            Castable.deadReason(id, deck, cat, provenOnly = provenOnly)?.let {
                verdicts.put(id.toString(), it)
            }
        }
        out.put(c.getString("name"), verdicts)
    }
    File(args[1]).writeText(out.toString(2))
    println("wrote ${args[1]}: ${cases.length()} case(s)")
}
