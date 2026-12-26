import QtQuick
import QtTest
import "../Attention.js" as Attention

TestCase {
  name: "AttentionTransitions"

  // The helper emits six states, the widget adds unreachable, unknown and
  // the empty initial state. Columns: active job, intrinsic fault, control.
  readonly property var statusDomain: ({
    "":           [false, false, ""],
    unknown:      [false, false, ""],
    offline:      [false, false, ""],
    idle:         [false, false, ""],
    printing:     [true,  false, "pause"],
    paused:       [true,  false, "resume"],
    cancelling:   [true,  false, ""],
    error:        [false, true,  ""],
    unreachable:  [false, true,  ""]
  })
  readonly property var bits: [false, true]

  function words(alphabet, depth, visit, prefix) {
    visit(prefix)
    if (prefix.length === depth) return
    for (const symbol of alphabet)
      words(alphabet, depth, visit, prefix.concat([symbol]))
  }

  function test_transitionRelation() {
    // These observations contain every field used by notification. Every
    // adjacent pair is checked, including conflicting state and fault flags.
    const domain = [{ value: null, state: "", active: false, fault: false }]
    for (const state of Object.keys(statusDomain)) {
      for (const flag of bits) {
        domain.push({ value: { state: state, faulted: flag }, state: state,
                      active: statusDomain[state][0], fault: flag || statusDomain[state][1] })
      }
    }
    let checked = 0
    for (const before of domain) {
      compare(Attention.isActive(before.value), before.active)
      compare(Attention.isFault(before.value), before.fault)
      for (const after of domain) {
        for (const cancel of bits) {
          // Candidate events are independent. A completion or pause takes
          // precedence over a simultaneous fault. No event on initialization.
          const edge = before.state + "/" + after.state
          const loss = before.active && after.state === "offline"
          const fault = loss || (after.fault && !before.fault)
          const paused = after.state === "paused" && edge !== "paused/paused"
          const done = edge === "printing/idle" && !cancel
          const priority = Math.max(Number(fault), 2 * Number(paused), 3 * Number(done))
          const event = before.state && after.state ? ["", "error", "paused", "finished"][priority] : ""
          compare(Attention.notification(before.value, after.value, cancel), event, edge)
          checked++
        }
      }
    }
    compare(checked, 19 * 19 * 2)
  }

  function test_statusOwnership() {
    // Distinct identities with identical fields, including repeated members,
    // absent candidates and a not-yet-created instance list.
    const instances = [{}, {}, {}]
    let checked = 0
    function check(list) {
      const owners = list && list.length ? list.slice(0, 1) : instances
      for (const instance of instances) {
        compare(Attention.ownsStatus(instance, list), owners.indexOf(instance) !== -1)
        checked++
      }
    }
    check(null)
    words(instances, 3, check, [])
    compare(checked, 3 * (1 + 1 + 3 + 9 + 27))
  }

  function test_barProjection() {
    const observations = [null]
    for (const state of Object.keys(statusDomain))
      for (const connected of bits)
        for (const flag of bits)
          observations.push({ state: state, connected: connected, faulted: flag })
    for (const item of observations) {
      const connected = Boolean(item && item.connected)
      const urgent = connected && (item.faulted || item.state === "error")
      for (const visible of bits)
        compare(Boolean(Attention.barAlarm(item, visible)), visible ? false : urgent)
      for (const initialized of bits)
        compare(Attention.barDimmed(item, initialized), !(initialized && connected))
    }
    compare(observations.length, 37)
  }

  function test_controlProjection() {
    // Starting, pausing and resuming are reversible. Finishing overrides
    // every control, even when the reported state and text disagree.
    const labels = { "": "Working…", pause: "Pause", resume: "Resume" }
    const text = ["", "Printing", "Paused", "Pausing", "Resuming", "Starting",
                  "Finishing", "FINISHING", "finishing", "Cancelling", "<other>"]
    const observations = [null]
    for (const state of Object.keys(statusDomain))
      for (const value of text)
        observations.push({ state: state, stateText: value })
    for (const item of observations) {
      const finishing = item && ["Finishing", "FINISHING", "finishing"].indexOf(item.stateText) >= 0
      const action = item && !finishing ? statusDomain[item.state][2] : ""
      compare(Attention.pauseAction(item), action)
      compare(Attention.pauseLabel(item), finishing ? "Finishing…" : labels[action])
    }
    compare(observations.length, 100)
  }

  function test_notificationText() {
    // Pure formatting only. Build the expected argument vector one glyph at
    // a time, including repeated delimiters and a leading versus inner dash.
    const glyphs = { "A": "A", " ": " ", "<": "&lt;", ">": "&gt;", "&": "&amp;", "-": "-", "'": "'" }
    const fragments = Object.keys(glyphs).concat([
      "--", "exec", "part-42.gcode", "<img src='file:///tmp/x'>", " & fault"
    ])
    const titles = ["Print finished", "Print paused", "Printer error"]
    let checked = 0
    words(fragments, 3, function(body) {
      const plain = body.join("")
      const rendered = plain.split("").map(function(c, i) {
        return i === 0 && c === "-" ? "&#45;" : (glyphs[c] || c)
      }).join("")
      for (const title of titles) {
        for (const urgency of [undefined, "normal", "critical"]) {
          compare(Attention.notificationCommand(title, plain, urgency),
                  ["omarchy-notification-send", "--app-name", "OctoPrint", "-u",
                   urgency === undefined ? "normal" : urgency, title, rendered])
          checked++
        }
      }
    }, [])
    compare(checked, (1 + 12 + 144 + 1728) * 3 * 3)
  }

  function test_unavailableProjection() {
    // Input consists solely of display strings. Pair every category in both
    // orders, checking priority and that no previous job or readings survive.
    const fragments = ["Network down", "OctoPrint helper is missing. Reinstall the plugin.",
                       "HELPER IS MISSING", "Authorize", "OctoPrint authorization is required",
                       "AUTHORIZATION"]
    const categories = [0, 1, 1, 2, 2, 2]
    const labels = ["OctoPrint unreachable", "Helper unavailable", "Authorization required"]
    const kinds = ["transport", "helper", "auth"]
    let checked = 0
    words([0, 1, 2, 3, 4, 5], 2, function(indices) {
      const message = indices.map(function(i) { return fragments[i] }).join(" / ")
      const category = indices.reduce(function(level, i) { return Math.max(level, categories[i]) }, 0)
      compare(Attention.failureKind(message), kinds[category])
      compare(Attention.unavailable(message), {
        configured: true, connected: false, state: "unreachable", stateText: labels[category],
        faulted: true, errorMessage: message || "OctoPrint status failed",
        job: { name: "", path: "" },
        progress: { completion: null, printTime: null, printTimeLeft: null, etaAt: null },
        temperature: { tool0: { actual: null, target: null }, bed: { actual: null, target: null } },
        fetchedAt: 0
      })
      checked++
    }, [])
    compare(checked, 1 + 6 + 36)
  }
}
