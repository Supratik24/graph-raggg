/**
 * Work out WHICH plant a question/answer is about so the photo search is precise.
 * (The backend's fallback keyword is built from the first words of the whole
 * text, which gives junk like "tell me plant" for any herb it does not know.)
 */

const LEAD_PHRASES = [
  /^(?:please\s+)?(?:can|could|would)\s+you\s+/i,
  /^(?:tell|show|give)\s+me\s+(?:everything\s+|more\s+|some\s+|all\s+)?(?:about|on)\s+/i,
  /^(?:tell|show|give)\s+me\s+/i,
  /^(?:what|who)(?:'s|\s+is|\s+are|\s+was)\s+/i,
  /^explain\s+/i,
  /^describe\s+/i,
  /^(?:more\s+)?(?:info|information|details)\s+(?:about|on)\s+/i,
  /^how\s+(?:do\s+i|to)\s+use\s+/i,
  /^(?:the\s+)?(?:benefits|uses|side\s+effects|dosage|properties)\s+of\s+/i,
  /^about\s+/i,
  /^(?:the|a|an)\s+/i,
]

const TRAILING = /\s+(?:for|in|and|with|to|good|safe|when|during|while|if|benefits?|uses?|side\s+effects?|dosage|properties|work|works|help|helps)\b.*$/i

const GENERIC = new Set([
  "herb", "herbs", "plant", "plants", "remedy", "remedies", "ayurveda", "ayurvedic", "medicine",
  "dosha", "doshas", "vata", "pitta", "kapha", "tridosha", "my", "me", "it", "this", "that", "these",
  "those", "note", "important", "benefits", "uses", "summary", "overview", "caution", "warning", "tip",
  "key", "dosage", "safety", "precautions", "pregnancy", "digestion", "stress", "sleep", "immunity",
  "panchakarma", "yoga", "diet", "lifestyle", "traditional", "modern", "research", "evidence", "answer",
])

// Question/verb words: if one of these survives the trimming, it is not a plant name.
const STOP = new Set([
  "which", "what", "who", "whom", "whose", "when", "where", "why", "how", "are", "is", "was", "were", "do",
  "does", "did", "can", "could", "should", "would", "will", "may", "i", "you", "we", "they", "he", "she", "your",
  "analyze", "analyse", "suggest", "recommend", "help", "find", "list", "compare", "identify", "check",
  "make", "take", "use", "using", "get", "give", "show", "tell", "explain", "describe", "hello", "hi", "hey",
  "thanks", "thank", "yes", "no", "ok", "okay", "good", "best", "better", "any", "some", "from", "into", "than",
])

const MAX_WORDS = 3

function titleCase(s: string): string {
  return s
    .split(/\s+/)
    .map((w) => (w ? w[0].toUpperCase() + w.slice(1).toLowerCase() : w))
    .join(" ")
}

function clean(candidate: string): string | null {
  const words = candidate
    .replace(/\(.*?\)/g, " ")
    .replace(/[^A-Za-z\s-]/g, " ")
    .split(/\s+/)
    .filter(Boolean)
  if (!words.length || words.length > MAX_WORDS) return null
  if (words.some((w) => STOP.has(w.toLowerCase()))) return null
  if (words.length === 1 && words[0].length < 3) return null
  if (words.every((w) => GENERIC.has(w.toLowerCase()))) return null
  if (words.some((w) => GENERIC.has(w.toLowerCase())) && words.length === 1) return null
  return titleCase(words.join(" "))
}

/** "Tell me about Ashwagandha benefits?" -> "Ashwagandha" */
export function subjectFromQuestion(question: string): string | null {
  let q = question.trim().replace(/[?!.]+$/g, "")
  if (!q) return null
  // Use the first sentence/line only.
  q = q.split(/[\n.?!]/)[0].trim()
  for (let i = 0; i < 4; i++) {
    let changed = false
    for (const re of LEAD_PHRASES) {
      const next = q.replace(re, "")
      if (next !== q) {
        q = next
        changed = true
      }
    }
    if (!changed) break
  }
  q = q.replace(TRAILING, "").trim()
  return clean(q)
}

/** First **bold** term near the start of the answer that looks like a plant name. */
export function subjectFromAnswer(answer: string): string | null {
  const head = answer.slice(0, 700)
  const re = /\*\*([^*\n]{2,40})\*\*/g
  let m: RegExpExecArray | null
  while ((m = re.exec(head))) {
    const c = clean(m[1])
    if (c) return c
  }
  return null
}

export function extractPlantSubject(question: string, answer: string): string | null {
  return subjectFromQuestion(question) ?? subjectFromAnswer(answer)
}

/** True for backend fallback keywords built from chatty first words. */
export function isJunkKeyword(keyword: string): boolean {
  return /\b(tell|me|which|what|who|how|can|please|give|show|about|is|are|the)\b/i.test(keyword)
}
