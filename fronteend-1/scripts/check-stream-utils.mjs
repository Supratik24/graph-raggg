// Dependency-free checks for the pure streaming helpers. Run: node scripts/check-stream-utils.mjs
// (Node 22.18+/24 strips TypeScript types natively.)
import assert from "node:assert/strict"
import { closeOpenMarkdown, hideFollowupsLine } from "../lib/markdown-close.ts"
import { followupChips, topicChips, shouldShowPhotos, shouldShowSources, isAlertKind } from "../lib/answer-meta.ts"
import { TokenSmoother, emitCount, safeCut } from "../lib/stream-smoother.ts"
import { extractPlantSubject, subjectFromQuestion, subjectFromAnswer, isJunkKeyword } from "../lib/photo-subject.ts"

let n = 0
const t = (name, fn) => { fn(); n++; console.log("ok  ", name) }

// ---- closeOpenMarkdown
t("closes an open code fence", () => assert.equal(closeOpenMarkdown("```js\nconst a = 1"), "```js\nconst a = 1\n```"))
t("leaves a closed fence alone", () => assert.equal(closeOpenMarkdown("```\nx\n```"), "```\nx\n```"))
t("closes bold", () => assert.equal(closeOpenMarkdown("This is **impor"), "This is **impor**"))
t("drops a dangling bold opener", () => assert.equal(closeOpenMarkdown("Take **"), "Take "))
t("keeps balanced bold", () => assert.equal(closeOpenMarkdown("a **b** c"), "a **b** c"))
t("closes italics", () => assert.equal(closeOpenMarkdown("an *emph"), "an *emph*"))
t("does not treat a * bullet as italics", () => assert.equal(closeOpenMarkdown("* one\n* two"), "* one\n* two"))
t("closes inline code", () => assert.equal(closeOpenMarkdown("run `npm"), "run `npm`"))
t("hides a partial citation", () => assert.equal(closeOpenMarkdown("Tulsi helps [1"), "Tulsi helps"))
t("keeps a finished citation", () => assert.equal(closeOpenMarkdown("Tulsi helps [12]"), "Tulsi helps [12]"))
t("hides a half-typed link target", () => assert.equal(closeOpenMarkdown("see [docs](https://exa"), "see docs"))
t("hides an empty trailing bullet", () => assert.equal(closeOpenMarkdown("Intro\n\n- one\n-"), "Intro\n\n- one\n"))
t("hides trailing heading hashes", () => assert.equal(closeOpenMarkdown("Text\n\n##"), "Text\n\n"))
t("only touches the last paragraph", () => assert.equal(closeOpenMarkdown("a * b\n\nok **x"), "a * b\n\nok **x**"))
t("empty string", () => assert.equal(closeOpenMarkdown(""), ""))

// ---- smoother helpers
t("emitCount never exceeds backlog and is at least 1", () => {
  assert.equal(emitCount(0, 16), 0)
  assert.equal(emitCount(1, 16), 1)
  assert.ok(emitCount(5, 16) >= 1 && emitCount(5, 16) <= 5)
})
t("emitCount grows with backlog (catch-up)", () => assert.ok(emitCount(800, 16) > emitCount(20, 16)))
t("safeCut keeps a surrogate pair together", () => assert.equal(safeCut("a\u{1F33F}b", 2), 3))
t("safeCut finishes a half-typed citation", () => assert.equal(safeCut("see [12] ok", 6), 8))
t("safeCut leaves a normal cut alone", () => assert.equal(safeCut("hello world", 5), 5))

function harness(opts = {}) {
  let clock = 0
  const queue = []
  const frames = []
  const scheduler = { request: (cb) => (queue.push(cb), queue.length), cancel: () => { queue.length = 0 } }
  const sm = new TokenSmoother((s) => frames.push(s), { scheduler, now: () => clock, ...opts })
  const step = (ms = 16) => { clock += ms; const cb = queue.shift(); if (cb) cb() }
  return { sm, frames, step, queue }
}
t("smoother reveals gradually and ends complete", () => {
  const h = harness()
  h.sm.push("x".repeat(300))
  let guard = 0
  while (h.queue.length && guard++ < 500) h.step()
  assert.ok(h.frames.length > 3, "should take several frames")
  assert.equal(h.frames.at(-1), "x".repeat(300))
  for (let i = 1; i < h.frames.length; i++) assert.ok(h.frames[i].length > h.frames[i - 1].length)
})
t("smoother flush shows everything immediately", () => {
  const h = harness()
  h.sm.push("hello world")
  h.sm.flush()
  assert.equal(h.frames.at(-1), "hello world")
  assert.equal(h.queue.length, 0)
})
t("smoother flush with nothing buffered is silent", () => {
  const h = harness(); h.sm.flush(); assert.equal(h.frames.length, 0)
})
t("smoother replace keeps the common prefix visible", () => {
  const h = harness()
  h.sm.push("Tulsi is good.")
  h.sm.flush()
  h.sm.replace("Tulsi is good. [1]")
  h.sm.flush()
  assert.equal(h.frames.at(-1), "Tulsi is good. [1]")
})
t("smoother replace with different text rewinds", () => {
  const h = harness()
  h.sm.push("abc"); h.sm.flush()
  h.sm.replace("xyz"); h.sm.flush()
  assert.equal(h.frames.at(-1), "xyz")
})
t("reduced motion reveals the whole backlog per frame", () => {
  const h = harness({ reducedMotion: true })
  h.sm.push("y".repeat(500)); h.step()
  assert.equal(h.frames.at(-1).length, 500)
})

// ---- photo subject
t("question: tell me about X", () => assert.equal(subjectFromQuestion("Tell me about Ashwagandha"), "Ashwagandha"))
t("question: strips trailing benefits", () => assert.equal(subjectFromQuestion("benefits of Brahmi for memory?"), "Brahmi"))
t("question: what is X", () => assert.equal(subjectFromQuestion("What is Patha?"), "Patha"))
t("question: generic multi-word is rejected", () => assert.equal(subjectFromQuestion("Which herbs are good for cough?"), null))
t("question: dosha prompt is rejected", () => assert.equal(subjectFromQuestion("Analyze my Dosha"), null))
t("question: greeting is rejected", () => assert.equal(subjectFromQuestion("hello"), null))
t("answer: first bold plant name", () => assert.equal(subjectFromAnswer("Great:\n- **Dhanyaka (coriander)** - cooling\n- **Amrita**"), "Dhanyaka"))
t("answer: skips generic bold", () => assert.equal(subjectFromAnswer("**Note:** be careful. **Giloy** helps."), "Giloy"))
t("extract prefers the question", () => assert.equal(extractPlantSubject("Tell me about Tulsi", "**Neem** ..."), "Tulsi"))
t("extract falls back to the answer", () => assert.equal(extractPlantSubject("Which herbs help cough?", "Try **Vasaka** daily."), "Vasaka"))
t("junk keyword detection", () => { assert.ok(isJunkKeyword("tell me plant")); assert.ok(!isJunkKeyword("tulsi holy basil plant")) })

// ---- hideFollowupsLine
t("hides a trailing Follow-ups line", () => assert.equal(hideFollowupsLine("Tulsi helps.\n\nFollow-ups: a | b | c"), "Tulsi helps."))
t("hides bold/case variants", () => assert.equal(hideFollowupsLine("Ok.\n**Follow-ups:** x"), "Ok."))
t("hides a half-typed label while streaming", () => assert.equal(hideFollowupsLine("Ok.\nFollow-"), "Ok."))
t("keeps a half-typed label when not streaming", () => assert.equal(hideFollowupsLine("Ok.\nFollow-", false), "Ok.\nFollow-"))
t("leaves normal text alone", () => assert.equal(hideFollowupsLine("Ok.\nFollow the routine daily."), "Ok.\nFollow the routine daily."))

// ---- answer-meta rules
t("photos only for real answers", () => {
  assert.ok(shouldShowPhotos(undefined)); assert.ok(shouldShowPhotos({ kind: "answer", quality: "strong" }))
  assert.ok(!shouldShowPhotos({ kind: "offtopic" })); assert.ok(!shouldShowPhotos({ kind: "answer", quality: "none" }))
})
t("sources hidden for plain/alert kinds", () => {
  for (const k of ["offtopic", "smalltalk", "injection", "gibberish", "spam", "abusive", "too_long", "emergency"]) assert.ok(!shouldShowSources({ kind: k }), k)
  assert.ok(shouldShowSources({ kind: "answer" }))
})
t("no chips for crisis kinds", () => { assert.ok(isAlertKind({ kind: "self_harm" })); assert.deepEqual(followupChips({ kind: "emergency", followups: ["a"] }), []) })
t("followups trimmed and capped at 3", () => assert.deepEqual(followupChips({ followups: [" a ", "", "b", "c", "d"] }), ["a", "b", "c"]))
t("topic chips only when coverage is thin", () => {
  assert.deepEqual(topicChips({ quality: "strong", suggestions: ["x"] }), [])
  assert.deepEqual(topicChips({ quality: "weak", suggestions: ["Tulsi"] }), ["Tulsi"])
  assert.deepEqual(topicChips({ kind: "no_info", suggestions: ["Neem"] }), ["Neem"])
})

console.log(`\n${n} checks passed`)
