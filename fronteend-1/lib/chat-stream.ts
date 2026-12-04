import type { AgentStep, MessageItem, SourceItem } from "@/lib/rag-api"
import type { AnswerKind, AnswerQuality } from "@/lib/answer-meta"
import { ApiError, apiUrl, authHeaders, parseResponse } from "@/lib/rag-api"

/** Payload of the final `done` event of POST /sessions/{id}/chat/stream. */
export type ChatStreamDone = {
  answer: string
  retrieval_query?: string
  trace_id?: string
  steps?: AgentStep[]
  session_title?: string | null
  user_message_id: string
  assistant_message_id: string
  user_message: MessageItem
  assistant_message: MessageItem
  /** 0-3 suggested next questions. Not persisted: only present in this event. */
  followups?: string[]
  kind?: AnswerKind | (string & {})
  quality?: AnswerQuality | null
  /** Nearest known topics when coverage is weak/none. */
  suggestions?: string[]
  language?: string
}

export type ChatStreamHandlers = {
  onStep?: (step: AgentStep) => void
  onSources?: (sources: SourceItem[]) => void
  onToken?: (text: string) => void
  /** Server post-processed the answer (e.g. added a citation): replace all text. */
  onReplace?: (text: string) => void
  onDone?: (done: ChatStreamDone) => void
}

/** Thrown for `error` events; the message is already safe to show. */
export class ChatStreamError extends ApiError {
  constructor(message: string, status = 502) {
    super(message, status)
    this.name = "ChatStreamError"
  }
}

type RawEvent = { event: string; data: unknown }

function parseBlock(block: string): RawEvent | null {
  let event = "message"
  const data: string[] = []
  for (const line of block.split(/\r?\n/)) {
    if (!line || line.startsWith(":")) continue // comment / keep-alive
    if (line.startsWith("event:")) event = line.slice(6).trim()
    else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""))
  }
  if (!data.length) return null
  try {
    return { event, data: JSON.parse(data.join("\n")) }
  } catch {
    return null
  }
}

/** Incremental SSE parser: feed decoded text, get complete events back. */
export function createSseParser() {
  let buffer = ""
  return (chunk: string): RawEvent[] => {
    buffer += chunk
    const out: RawEvent[] = []
    let match: RegExpExecArray | null
    while ((match = /\r?\n\r?\n/.exec(buffer))) {
      const block = buffer.slice(0, match.index)
      buffer = buffer.slice(match.index + match[0].length)
      const parsed = parseBlock(block)
      if (parsed) out.push(parsed)
    }
    return out
  }
}

/**
 * POST and consume a text/event-stream response.
 * fetch + ReadableStream is used (not EventSource) because the Cognito bearer
 * token must go in a header. Resolves after `done`; throws on HTTP errors, an
 * `error` event, or a stream that ends without `done`. `signal` aborts it.
 */
export async function streamChat(
  path: string,
  body: unknown,
  token: string,
  handlers: ChatStreamHandlers,
  signal?: AbortSignal
): Promise<ChatStreamDone> {
  const response = await fetch(apiUrl(path), {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Accept: "text/event-stream",
      ...authHeaders(token),
    },
    body: JSON.stringify(body),
    signal,
  })
  if (!response.ok) await parseResponse(response) // throws ApiError with the server message
  if (!response.body) throw new ChatStreamError("Streaming is not supported here.", 501)

  const reader = response.body.getReader()
  const decoder = new TextDecoder()
  const feed = createSseParser()
  const result: { done: ChatStreamDone | null } = { done: null }

  const dispatch = (ev: RawEvent) => {
    const data = ev.data as Record<string, unknown>
    switch (ev.event) {
      case "step":
        handlers.onStep?.({ key: String(data.key ?? ""), label: String(data.label ?? "") })
        break
      case "sources":
        handlers.onSources?.((data.sources as SourceItem[]) ?? [])
        break
      case "token":
        if (typeof data.text === "string" && data.text) handlers.onToken?.(data.text)
        break
      case "replace":
        if (typeof data.text === "string") handlers.onReplace?.(data.text)
        break
      case "done":
        result.done = data as unknown as ChatStreamDone
        handlers.onDone?.(result.done)
        break
      case "error":
        throw new ChatStreamError(
          typeof data.message === "string" ? data.message : "The assistant is unavailable.",
          typeof data.status === "number" ? data.status : 502
        )
    }
  }

  try {
    for (;;) {
      const { value, done: finished } = await reader.read()
      if (finished) break
      for (const ev of feed(decoder.decode(value, { stream: true }))) dispatch(ev)
    }
    for (const ev of feed(decoder.decode() + "\n\n")) dispatch(ev)
  } finally {
    reader.cancel().catch(() => undefined) // closes the connection if we bail early
  }
  if (!result.done) throw new ChatStreamError("The response ended unexpectedly.", 502)
  return result.done
}
