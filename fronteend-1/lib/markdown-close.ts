const FOLLOWUPS_LABEL = "follow-ups:"
const FOLLOWUPS_LINE = /(?:^|\n)[ \t]*(?:\*\*|__|_)?follow-?ups?(?:\s+questions)?\s*:/gi

/**
 * The model may end its reply with a "Follow-ups: ..." line that the server strips
 * (and sends as chips) once the stream is done. Hide it while streaming so it never
 * flashes: cut from the last such line, and drop a half-typed "Follo" at the very end.
 */
export function hideFollowupsLine(text: string, streaming = true): string {
  if (!text) return text
  let cut = -1
  let m: RegExpExecArray | null
  FOLLOWUPS_LINE.lastIndex = 0
  while ((m = FOLLOWUPS_LINE.exec(text))) cut = m.index
  if (cut !== -1 && text.length - cut <= 800) return text.slice(0, cut).replace(/\s+$/, "")
  if (streaming) {
    const nl = text.lastIndexOf("\n")
    const last = text.slice(nl + 1).trim().toLowerCase()
    if (nl !== -1 && last.length >= 3 && FOLLOWUPS_LABEL.startsWith(last)) return text.slice(0, nl).replace(/\s+$/, "")
  }
  return text
}

/**
 * Make a half-streamed markdown string safe to render: close an unterminated
 * code fence and unbalanced **bold** / *italic* / `code`, and hide dangling
 * list markers, heading hashes, partial citations and half-typed links.
 * Render-only: the stored/streamed text is never modified.
 */
export function closeOpenMarkdown(input: string): string {
  let text = input
  if (!text) return text

  // 1) Unterminated code fence: everything after it is code, so just close it.
  let inFence = false
  for (const line of text.split("\n")) {
    if (line.trim().startsWith("```")) inFence = !inFence
  }
  if (inFence) return text.endsWith("\n") ? `${text}\`\`\`` : `${text}\n\`\`\``

  // 2) A bare list marker / heading hashes on the last line flicker as an empty bullet.
  text = text.replace(/(^|\n)[ \t]*(?:[-*•]|\d+[.)]|#{1,3})[ \t]*$/, "$1")

  // 3) Inline fixes only matter for the paragraph still being written.
  const idx = text.lastIndexOf("\n\n")
  const head = idx < 0 ? "" : text.slice(0, idx + 2)
  let tail = idx < 0 ? text : text.slice(idx + 2)

  // Partial citation "[1" and half-typed link "[label](http://exa".
  tail = tail.replace(/\s?\[\d{0,3}$/, "")
  tail = tail.replace(/\[([^\]\n]*)\]\([^)\n]*$/, "$1")

  // Inline code.
  const ticks = (tail.match(/`/g) || []).length
  if (ticks % 2 === 1) tail = tail.endsWith("`") ? tail.slice(0, -1) : `${tail}\``

  // Bold.
  const bold = (tail.match(/\*\*/g) || []).length
  if (bold % 2 === 1) tail = tail.endsWith("**") ? tail.slice(0, -2) : `${tail}**`

  // Italic: ignore ** pairs and leading "* " bullets, then count what is left.
  const stripped = tail.replace(/\*\*/g, "").replace(/^[ \t]*\*[ \t]/gm, "")
  if (((stripped.match(/\*/g) || []).length) % 2 === 1) {
    tail = tail.endsWith("*") && !tail.endsWith("**") ? tail.slice(0, -1) : `${tail}*`
  }

  return head + tail
}
