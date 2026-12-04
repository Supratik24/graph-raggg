/**
 * Releases streamed text at a steady, adaptive pace so it flows like ChatGPT
 * instead of arriving in lumpy bursts. Pure logic + an injectable scheduler,
 * so it is unit-testable without a browser.
 */

export type Scheduler = {
  request: (cb: () => void) => number
  cancel: (id: number) => void
}

const MIN_CHARS_PER_SECOND = 55 // floor speed so short answers still "type"
const CATCH_UP_TAU_MS = 110 // backlog is drained with this time constant
const MAX_FRAME_MS = 100 // clamp after tab throttling / long frames

/** How many characters to reveal this frame. */
export function emitCount(backlog: number, dtMs: number): number {
  if (backlog <= 0) return 0
  const byRate = (MIN_CHARS_PER_SECOND * dtMs) / 1000
  const byCatchUp = backlog * (1 - Math.exp(-dtMs / CATCH_UP_TAU_MS))
  return Math.min(backlog, Math.max(1, Math.ceil(Math.max(byRate, byCatchUp))))
}

/** Never cut inside a surrogate pair or a half-typed citation like "[12". */
export function safeCut(text: string, want: number): number {
  let n = Math.min(Math.max(0, want), text.length)
  if (n > 0 && n < text.length) {
    const code = text.charCodeAt(n - 1)
    if (code >= 0xd800 && code <= 0xdbff) n += 1
  }
  if (n < text.length && /\[\d{0,3}$/.test(text.slice(0, n))) {
    const close = text.indexOf("]", n)
    if (close !== -1 && close - n <= 4) n = close + 1
  }
  return Math.min(n, text.length)
}

function commonPrefixLength(a: string, b: string): number {
  const max = Math.min(a.length, b.length)
  let i = 0
  while (i < max && a.charCodeAt(i) === b.charCodeAt(i)) i++
  return i
}

export type SmootherOptions = {
  scheduler?: Scheduler
  now?: () => number
  /** Reveal everything each frame (no typing effect). */
  reducedMotion?: boolean
}

export class TokenSmoother {
  private target = ""
  private shown = 0
  private handle: number | null = null
  private last = 0
  private readonly scheduler: Scheduler
  private readonly now: () => number
  private readonly reducedMotion: boolean
  private readonly onFrame: (shownText: string) => void

  constructor(onFrame: (shownText: string) => void, opts: SmootherOptions = {}) {
    this.onFrame = onFrame
    this.reducedMotion = Boolean(opts.reducedMotion)
    this.now = opts.now ?? (() => (typeof performance !== "undefined" ? performance.now() : Date.now()))
    this.scheduler =
      opts.scheduler ??
      (typeof requestAnimationFrame !== "undefined"
        ? { request: (cb) => requestAnimationFrame(() => cb()), cancel: (id) => cancelAnimationFrame(id) }
        : { request: (cb) => setTimeout(cb, 16) as unknown as number, cancel: (id) => clearTimeout(id) })
  }

  /** Everything received so far (shown or not). */
  get text(): string {
    return this.target
  }

  push(chunk: string): void {
    if (!chunk) return
    this.target += chunk
    this.kick()
  }

  /** Server rewrote the answer (e.g. added a citation). Keep the shared prefix visible. */
  replace(full: string): void {
    this.shown = Math.min(this.shown, commonPrefixLength(full, this.target))
    this.target = full
    this.kick()
  }

  /** Show everything right now (stream finished, stopped or failed). */
  flush(): void {
    this.cancel()
    if (this.shown < this.target.length) {
      this.shown = this.target.length
      this.onFrame(this.target)
    }
  }

  cancel(): void {
    if (this.handle !== null) {
      this.scheduler.cancel(this.handle)
      this.handle = null
    }
  }

  private kick(): void {
    if (this.handle !== null) return
    this.last = this.now()
    this.handle = this.scheduler.request(this.tick)
  }

  private tick = (): void => {
    this.handle = null
    const t = this.now()
    const dt = Math.min(MAX_FRAME_MS, Math.max(1, t - this.last))
    this.last = t
    const backlog = this.target.length - this.shown
    if (backlog <= 0) {
      // `replace` may have shortened the target below what is shown.
      if (backlog < 0) {
        this.shown = this.target.length
        this.onFrame(this.target)
      }
      return
    }
    const want = this.reducedMotion ? backlog : emitCount(backlog, dt)
    this.shown = safeCut(this.target, this.shown + want)
    this.onFrame(this.target.slice(0, this.shown))
    if (this.shown < this.target.length) {
      this.last = this.now()
      this.handle = this.scheduler.request(this.tick)
    }
  }
}
