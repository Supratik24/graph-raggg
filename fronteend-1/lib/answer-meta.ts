/** Per-answer metadata the backend adds to the SSE `done` event (all optional/additive). */
export type AnswerKind =
  | "answer" | "smalltalk" | "emergency" | "self_harm" | "offtopic" | "no_info" | "preference"
  | "injection" | "gibberish" | "spam" | "abusive" | "too_long" | "drugs" | "replace_rx"

export type AnswerQuality = "strong" | "weak" | "none"

export type AnswerMeta = {
  kind?: AnswerKind | (string & {})
  quality?: AnswerQuality | null
  followups?: string[]
  suggestions?: string[]
  language?: string
}

const ALERT_KINDS = new Set(["emergency", "self_harm"])
// Rendered normally but with no Sources row and no photos.
const PLAIN_KINDS = new Set(["offtopic", "smalltalk", "injection", "gibberish", "spam", "abusive", "too_long"])

const kindOf = (meta?: AnswerMeta | null) => meta?.kind ?? "answer"

export const isAlertKind = (meta?: AnswerMeta | null) => ALERT_KINDS.has(kindOf(meta))

/** Photos only for real answers with some grounding. */
export function shouldShowPhotos(meta?: AnswerMeta | null): boolean {
  return kindOf(meta) === "answer" && meta?.quality !== "none"
}

export function shouldShowSources(meta?: AnswerMeta | null): boolean {
  const k = kindOf(meta)
  return !PLAIN_KINDS.has(k) && !ALERT_KINDS.has(k)
}

/** Follow-up chips: never for crisis messages. */
export function followupChips(meta?: AnswerMeta | null): string[] {
  if (!meta || isAlertKind(meta)) return []
  return (meta.followups ?? []).map((s) => s.trim()).filter(Boolean).slice(0, 3)
}

/** "Closest topics I know": when coverage is weak/none or the answer was "no info". */
export function topicChips(meta?: AnswerMeta | null): string[] {
  if (!meta || isAlertKind(meta)) return []
  const thin = meta.quality === "weak" || meta.quality === "none" || meta.kind === "no_info"
  if (!thin) return []
  return (meta.suggestions ?? []).map((s) => s.trim()).filter(Boolean).slice(0, 5)
}
