// Voice helpers: MediaRecorder capture -> /voice/transcribe, and streamed TTS from /voice/speak.

const API_BASE = process.env.NEXT_PUBLIC_API_BASE_URL?.replace(/\/$/, "") || ""
const READ_ALOUD_KEY = "vaidya.readAloud"
export const MAX_RECORD_MS = 60_000

export class VoiceError extends Error {
  constructor(message: string, public code: "permission" | "unsupported" | "empty" | "network" | "server" | "busy") {
    super(message)
    this.name = "VoiceError"
  }
}

/** "kn-IN" -> "kn". Falls back to the browser language; the server ignores bad codes. */
export function voiceLanguage(preferred?: string | null): string | undefined {
  const raw = preferred || (typeof navigator !== "undefined" ? navigator.language : "")
  const code = (raw || "").toLowerCase().split("-")[0]
  return /^[a-z]{2,3}$/.test(code) ? code : undefined
}

export function isRecordingSupported(): boolean {
  return typeof window !== "undefined" && !!navigator.mediaDevices?.getUserMedia && typeof MediaRecorder !== "undefined"
}

function pickRecorderMime(): string | undefined {
  const candidates = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"]
  return candidates.find((m) => MediaRecorder.isTypeSupported(m))
}

function errorFromStatus(status: number): VoiceError {
  if (status === 429) return new VoiceError("You're going a bit fast. Wait a moment and try again.", "busy")
  if (status === 401 || status === 403) return new VoiceError("Your sign-in session expired. Please refresh.", "server")
  if (status === 413) return new VoiceError("That recording is too long.", "empty")
  if (status === 400 || status === 415) return new VoiceError("I couldn't hear anything. Please try again.", "empty")
  return new VoiceError("Voice is unavailable right now.", "server")
}

export async function transcribeAudio(blob: Blob, token: string, language?: string): Promise<string> {
  const form = new FormData()
  const ext = blob.type.includes("ogg") ? "ogg" : blob.type.includes("mp4") ? "mp4" : "webm"
  form.append("audio", blob, `speech.${ext}`)
  if (language) form.append("language", language)
  let res: Response
  try {
    res = await fetch(`${API_BASE}/voice/transcribe`, {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
      body: form,
    })
  } catch {
    throw new VoiceError("Network error. Check your connection.", "network")
  }
  if (!res.ok) throw errorFromStatus(res.status)
  const data = (await res.json()) as { text?: string }
  return (data.text || "").trim()
}

/** Push-to-talk style recorder: start(), then stop() resolves with the audio. */
export class VoiceRecorder {
  private stream: MediaStream | null = null
  private recorder: MediaRecorder | null = null
  private chunks: Blob[] = []
  private timer: ReturnType<typeof setTimeout> | null = null
  private done: ((blob: Blob | null) => void) | null = null

  async start(onAutoStop?: () => void): Promise<void> {
    if (!isRecordingSupported()) throw new VoiceError("Voice input isn't supported in this browser.", "unsupported")
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true },
      })
    } catch {
      throw new VoiceError("Microphone access was blocked. Allow it in your browser settings.", "permission")
    }
    const mimeType = pickRecorderMime()
    this.recorder = new MediaRecorder(this.stream, mimeType ? { mimeType } : undefined)
    this.chunks = []
    this.recorder.ondataavailable = (e) => {
      if (e.data.size > 0) this.chunks.push(e.data)
    }
    this.recorder.onstop = () => {
      const type = this.recorder?.mimeType || mimeType || "audio/webm"
      const blob = this.chunks.length ? new Blob(this.chunks, { type }) : null
      this.release()
      this.done?.(blob)
      this.done = null
    }
    this.recorder.start()
    this.timer = setTimeout(() => {
      onAutoStop?.()
    }, MAX_RECORD_MS)
  }

  stop(): Promise<Blob | null> {
    return new Promise((resolve) => {
      if (!this.recorder || this.recorder.state === "inactive") {
        this.release()
        resolve(null)
        return
      }
      this.done = resolve
      this.recorder.stop()
    })
  }

  cancel() {
    this.done = null
    if (this.recorder && this.recorder.state !== "inactive") this.recorder.stop()
    this.release()
  }

  private release() {
    if (this.timer) clearTimeout(this.timer)
    this.timer = null
    this.stream?.getTracks().forEach((t) => t.stop())
    this.stream = null
  }
}

// ---- read aloud ---------------------------------------------------------------

export function getReadAloud(): boolean {
  try {
    return localStorage.getItem(READ_ALOUD_KEY) === "1"
  } catch {
    return false
  }
}

export function setReadAloud(on: boolean) {
  try {
    localStorage.setItem(READ_ALOUD_KEY, on ? "1" : "0")
  } catch {
    /* private mode: toggle just won't persist */
  }
}

type PlayerState = "idle" | "loading" | "playing"

/** Streams /voice/speak into an <audio> element, starting playback on the first bytes. */
export class SpeechPlayer {
  private audio: HTMLAudioElement | null = null
  private abort: AbortController | null = null
  private objectUrl: string | null = null
  private generation = 0
  state: PlayerState = "idle"

  constructor(private onState?: (s: PlayerState) => void) {}

  private set(s: PlayerState) {
    this.state = s
    this.onState?.(s)
  }

  /** Stop immediately (barge-in). Safe to call at any time. */
  stop() {
    this.generation++
    this.abort?.abort()
    this.abort = null
    if (this.audio) {
      this.audio.pause()
      this.audio.removeAttribute("src")
      this.audio.load()
      this.audio = null
    }
    if (this.objectUrl) URL.revokeObjectURL(this.objectUrl)
    this.objectUrl = null
    if (this.state !== "idle") this.set("idle")
  }

  async speak(text: string, token: string, opts: { language?: string; voice?: string } = {}) {
    this.stop()
    const gen = this.generation
    const abort = new AbortController()
    this.abort = abort
    this.set("loading")
    try {
      const res = await fetch(`${API_BASE}/voice/speak`, {
        method: "POST",
        headers: { Authorization: `Bearer ${token}`, "Content-Type": "application/json" },
        body: JSON.stringify({ text: text.slice(0, 4000), language: opts.language, voice: opts.voice }),
        signal: abort.signal,
      })
      if (!res.ok || !res.body) throw errorFromStatus(res.status)
      if (gen !== this.generation) return
      const audio = new Audio()
      this.audio = audio
      audio.onended = () => gen === this.generation && this.stop()
      const mseOk =
        typeof window !== "undefined" &&
        "MediaSource" in window &&
        MediaSource.isTypeSupported("audio/mpeg")
      if (mseOk) await this.playProgressive(res.body, audio, gen)
      else await this.playBlob(res, audio, gen)
    } catch (e) {
      if ((e as Error).name === "AbortError" || gen !== this.generation) return
      this.stop()
      throw e instanceof VoiceError ? e : new VoiceError("Couldn't read that aloud.", "network")
    }
  }

  private async playBlob(res: Response, audio: HTMLAudioElement, gen: number) {
    const blob = await res.blob()
    if (gen !== this.generation) return
    this.objectUrl = URL.createObjectURL(blob)
    audio.src = this.objectUrl
    await audio.play()
    if (gen === this.generation) this.set("playing")
  }

  private async playProgressive(body: ReadableStream<Uint8Array>, audio: HTMLAudioElement, gen: number) {
    const ms = new MediaSource()
    this.objectUrl = URL.createObjectURL(ms)
    audio.src = this.objectUrl
    await new Promise<void>((r) => ms.addEventListener("sourceopen", () => r(), { once: true }))
    const sb = ms.addSourceBuffer("audio/mpeg")
    const queue: Uint8Array[] = []
    let finished = false
    const pump = () => {
      if (sb.updating || gen !== this.generation) return
      const next = queue.shift()
      if (next) sb.appendBuffer(next as BufferSource)
      else if (finished && ms.readyState === "open") ms.endOfStream()
    }
    sb.addEventListener("updateend", pump)
    const reader = body.getReader()
    let started = false
    while (gen === this.generation) {
      const { done, value } = await reader.read()
      if (done) break
      if (value?.length) {
        queue.push(value)
        pump()
        if (!started) {
          started = true
          audio.play().then(() => gen === this.generation && this.set("playing")).catch(() => {})
        }
      }
    }
    finished = true
    pump()
  }
}
