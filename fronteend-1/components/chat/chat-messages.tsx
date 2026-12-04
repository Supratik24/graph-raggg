"use client";

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ArrowDown, Check, ChevronDown, ChevronLeft, ChevronRight, Copy, HeartHandshake, Leaf, Sparkles, MessageSquare, BookOpen, Heart, RefreshCw, ShieldAlert, Square, Volume2 } from "lucide-react";
import { fetchAuthedBlob, type AgentStep, type MessageItem, type SourceItem, type UnsplashPhoto } from "@/lib/rag-api";
import { MarkdownRenderer } from "@/components/chat/markdown-renderer";
import { type Dosha, type QuizQuestion } from "@/lib/prakriti-data";
import { SpeechPlayer, voiceLanguage } from "@/lib/voice";
import { followupChips, isAlertKind, shouldShowPhotos, shouldShowSources, topicChips, type AnswerMeta } from "@/lib/answer-meta";

export interface ChatMessage {
  id: string;
  role: "user" | "assistant";
  content: string;
  timestamp: Date;
  sources?: SourceItem[] | null;
  /** True while tokens are still arriving for this assistant message. */
  streaming?: boolean;
  /** Stable React key across optimistic -> saved id swaps (prevents a remount flash). */
  clientKey?: string;
  /** Live-only metadata from the stream's `done` event (kind, quality, chips). */
  meta?: AnswerMeta;
}

/** "loading" shows a skeleton while the photo lookup is in flight. */
export type PhotoState = UnsplashPhoto[] | "loading";

interface ChatMessagesProps {
  messages: ChatMessage[];
  isTyping: boolean;
  token: string;
  agentSteps?: AgentStep[];
  photosByMessageId?: Record<string, PhotoState>;
  doshaQuiz?: DoshaQuizState | null;
  onSuggestionClick: (text: string) => void;
  /** Ask the last question again (ChatGPT-style "Regenerate"). */
  onRegenerate?: () => void;
  /** A follow-up / topic chip was clicked: send this text as the next user message. */
  onFollowup?: (text: string) => void;
  onDoshaSelect?: (dosha: Dosha) => void;
  onDoshaNext?: () => void;
  onDoshaBack?: () => void;
  onDoshaCancel?: () => void;
}

export interface DoshaQuizState {
  active: boolean;
  questions: QuizQuestion[];
  currentIndex: number;
  answers: Record<number, Dosha>;
  saving?: boolean;
}

export function fromApiMessage(message: MessageItem): ChatMessage {
  return {
    id: message.id,
    role: message.role,
    content: message.content,
    timestamp: new Date(message.created_at),
    sources: message.sources,
  };
}

const suggestions = [
  { icon: Sparkles, title: "Analyze my Dosha", description: "Discover your Ayurvedic constitution" },
  { icon: Leaf, title: "Tell me about Ashwagandha", description: "Benefits, uses, and precautions" },
  { icon: Heart, title: "Stress relief remedies", description: "Natural herbs for anxiety & calm" },
  { icon: BookOpen, title: "Panchakarma explained", description: "Ancient detox therapy overview" },
];

function prefersReducedMotion(): boolean {
  return typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
}

function TypingIndicator({ agentSteps }: { agentSteps: AgentStep[] }) {
  const steps = agentSteps.slice(-3);
  return (
    <div className="flex items-start gap-3 thinking-in" role="status" aria-live="polite">
      <div className="w-8 h-8 rounded-full bg-ayur-gold/15 flex items-center justify-center flex-shrink-0">
        <Leaf className="w-4 h-4 text-ayur-gold" />
      </div>
      <div className="bg-chat-ai-bg rounded-2xl rounded-tl-sm px-4 py-3 min-w-[180px] space-y-1">
        {steps.length === 0 && (
          <div className="flex items-center gap-2 text-sm text-foreground/90">
            <span className="thinking-dots" aria-hidden><i /><i /><i /></span>
            Thinking
          </div>
        )}
        {steps.map((step, i) => {
          const current = i === steps.length - 1;
          return (
            <div key={step.key} className={`flex items-center gap-2 text-sm ${current ? "text-foreground/90" : "text-muted-foreground/70"}`}>
              {current ? <span className="thinking-dots" aria-hidden><i /><i /><i /></span> : <Check className="w-3 h-3 text-ayur-gold/70" />}
              {step.label}
            </div>
          );
        })}
      </div>
    </div>
  );
}

function DoshaQuizCard({
  quiz,
  onSelect,
  onNext,
  onBack,
  onCancel,
}: {
  quiz: DoshaQuizState;
  onSelect: (dosha: Dosha) => void;
  onNext: () => void;
  onBack: () => void;
  onCancel: () => void;
}) {
  const question = quiz.questions[quiz.currentIndex];
  const total = quiz.questions.length;
  const selected = question ? quiz.answers[question.id] : undefined;
  const progress = total ? ((quiz.currentIndex + 1) / total) * 100 : 0;
  const isLast = quiz.currentIndex === total - 1;
  const optionTone: Record<Dosha, string> = {
    vata: "border-blue-400/40 bg-blue-400/10",
    pitta: "border-red-400/40 bg-red-400/10",
    kapha: "border-green-400/40 bg-green-400/10",
  };

  if (!question) return null;

  return (
    <div className="flex items-start gap-3 msg-enter">
      <div className="w-8 h-8 rounded-full bg-ayur-gold/15 flex items-center justify-center flex-shrink-0">
        <Sparkles className="w-4 h-4 text-ayur-gold" />
      </div>
      <div className="w-full max-w-[75%] rounded-2xl rounded-tl-sm bg-chat-ai-bg border border-white/10 px-4 py-4 space-y-4">
        <div className="space-y-2">
          <div className="flex items-center justify-between gap-3 text-[10px] font-mono text-muted-foreground">
            <span>Question {quiz.currentIndex + 1} of {total}</span>
            <span className="text-ayur-gold truncate">{question.category}</span>
          </div>
          <div className="h-1 bg-white/[0.06] rounded-full overflow-hidden">
            <div className="h-full bg-gradient-to-r from-ayur-gold to-ayur-amber transition-all duration-300" style={{ width: `${progress}%` }} />
          </div>
        </div>

        <div>
          <p className="text-lg font-display leading-snug text-foreground">{question.question}</p>
          <p className="mt-1 text-xs text-muted-foreground">Choose the answer that feels most naturally true for you.</p>
        </div>

        <div className="grid gap-2">
          {question.options.map((option) => {
            const isSelected = selected === option.dosha;
            return (
              <button
                key={`${question.id}-${option.dosha}`}
                type="button"
                onClick={() => onSelect(option.dosha)}
                className={`w-full rounded-xl border px-4 py-3 text-left transition-all ${isSelected ? optionTone[option.dosha] : "border-border/30 bg-white/[0.02] hover:border-border/60 hover:bg-white/[0.04]"}`}
              >
                <span className="flex items-start gap-3">
                  <span className={`mt-0.5 h-4 w-4 rounded-full border-2 flex-shrink-0 ${isSelected ? "border-ayur-gold bg-ayur-gold" : "border-border/60"}`} />
                  <span className={`text-sm leading-relaxed ${isSelected ? "text-foreground" : "text-muted-foreground"}`}>{option.text}</span>
                </span>
              </button>
            );
          })}
        </div>

        <div className="flex items-center justify-between gap-3 pt-1">
          <button type="button" onClick={onBack} disabled={quiz.currentIndex === 0 || quiz.saving} className="inline-flex items-center gap-1.5 rounded-lg px-3 py-2 text-xs text-muted-foreground hover:bg-white/5 hover:text-foreground disabled:cursor-not-allowed disabled:opacity-35">
            <ChevronLeft className="w-3.5 h-3.5" />Back
          </button>
          <div className="flex items-center gap-2">
            <button type="button" onClick={onCancel} disabled={quiz.saving} className="rounded-lg px-3 py-2 text-xs text-muted-foreground hover:bg-white/5 hover:text-foreground disabled:opacity-35">
              Cancel
            </button>
            <button type="button" onClick={onNext} disabled={!selected || quiz.saving} className="inline-flex items-center gap-1.5 rounded-lg bg-ayur-gold px-4 py-2 text-xs font-medium text-background hover:bg-ayur-amber disabled:cursor-not-allowed disabled:opacity-45">
              {quiz.saving ? "Saving..." : isLast ? "Analyze My Dosha" : "Next"}
              {!isLast && <ChevronRight className="w-3.5 h-3.5" />}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

function AttachmentPreview({ file, token }: { file: SourceItem; token: string }) {
  const [blobUrl, setBlobUrl] = useState("");

  useEffect(() => {
    let cancelled = false;
    if (!file.url || !token || !file.mime_type?.startsWith("image/")) return;
    fetchAuthedBlob(file.url, token)
      .then((url) => {
        if (!cancelled) setBlobUrl(url);
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
      if (blobUrl) URL.revokeObjectURL(blobUrl);
    };
  }, [file.url, file.mime_type, token]);

  return (
    <div className="flex items-center gap-2 px-3 py-2 rounded-lg glass-card text-xs">
      {file.mime_type?.startsWith("image/") ? (
        <div className="w-10 h-10 rounded bg-white/5 flex items-center justify-center overflow-hidden">
          {blobUrl ? (
            // eslint-disable-next-line @next/next/no-img-element
            <img src={blobUrl} alt={file.filename || "Upload"} className="w-full h-full object-cover" />
          ) : (
            <span className="text-muted-foreground text-[8px]">IMG</span>
          )}
        </div>
      ) : (
        <div className="w-10 h-10 rounded bg-ayur-gold/10 flex items-center justify-center">
          <BookOpen className="w-4 h-4 text-ayur-gold" />
        </div>
      )}
      <div>
        <p className="text-foreground truncate max-w-[120px]">{file.filename || "Uploaded file"}</p>
        <p className="text-muted-foreground text-[10px]">{file.status || file.mime_type?.split("/")[1]?.toUpperCase()}</p>
      </div>
    </div>
  );
}

const UTM = "utm_source=vaidya_ai&utm_medium=referral";
function withUtm(url: string): string {
  if (!url) return url;
  return `${url}${url.includes("?") ? "&" : "?"}${UTM}`;
}

function PhotoSkeleton() {
  return (
    <div className="grid grid-cols-2 sm:grid-cols-3 gap-2 pt-1" aria-hidden>
      {[0, 1, 2].map((i) => (
        <div key={i} className="aspect-[4/3] rounded-lg bg-white/[0.06] animate-pulse" />
      ))}
    </div>
  );
}

function PhotoTile({ photo, onFail }: { photo: UnsplashPhoto; onFail: (id: string) => void }) {
  const [loaded, setLoaded] = useState(false);
  const isUnsplash = !photo.id.startsWith("local-");
  return (
    <figure className="group overflow-hidden rounded-lg bg-white/[0.04] border border-white/10">
      <a href={isUnsplash ? withUtm(photo.unsplash_url) : photo.url} target="_blank" rel="noreferrer" className="block relative aspect-[4/3] bg-white/[0.06]">
        {/* eslint-disable-next-line @next/next/no-img-element */}
        <img
          src={photo.thumb_url || photo.url}
          alt={photo.alt || "Plant photo"}
          loading="lazy"
          decoding="async"
          onLoad={() => setLoaded(true)}
          onError={() => onFail(photo.id)}
          className={`absolute inset-0 h-full w-full object-cover transition-all duration-500 group-hover:scale-105 ${loaded ? "opacity-100" : "opacity-0"}`}
        />
      </a>
      <figcaption className="px-2 py-1 text-[10px] text-muted-foreground truncate">
        {isUnsplash ? (
          <>
            Photo by{" "}
            <a href={withUtm(photo.photographer_url)} target="_blank" rel="noreferrer" className="underline underline-offset-2 hover:text-foreground">
              {photo.photographer || "Unsplash"}
            </a>{" "}
            on{" "}
            <a href={withUtm("https://unsplash.com")} target="_blank" rel="noreferrer" className="underline underline-offset-2 hover:text-foreground">
              Unsplash
            </a>
          </>
        ) : (
          photo.photographer || "Herb library"
        )}
      </figcaption>
    </figure>
  );
}

function PhotoStrip({ photos }: { photos: PhotoState }) {
  const [failed, setFailed] = useState<Set<string>>(new Set());
  const onFail = useCallback((id: string) => setFailed((prev) => new Set(prev).add(id)), []);
  if (photos === "loading") return <PhotoSkeleton />;
  const visible = photos.filter((photo) => photo.url && !failed.has(photo.id));
  if (!visible.length) return null;
  return (
    <div className="grid grid-cols-2 sm:grid-cols-3 gap-2 pt-1 msg-enter">
      {visible.map((photo) => (
        <PhotoTile key={photo.id} photo={photo} onFail={onFail} />
      ))}
    </div>
  );
}

const actionClass = "inline-flex items-center gap-1.5 px-2 py-1 rounded-md text-[11px] text-muted-foreground hover:text-foreground hover:bg-white/5 transition-colors disabled:opacity-40";

function MessageActions({
  text,
  token,
  canRegenerate,
  onRegenerate,
}: {
  text: string;
  token: string;
  canRegenerate: boolean;
  onRegenerate?: () => void;
}) {
  const [copied, setCopied] = useState(false);
  const [speaking, setSpeaking] = useState(false);
  const [voiceError, setVoiceError] = useState("");
  const playerRef = useRef<SpeechPlayer | null>(null);

  useEffect(() => {
    const player = new SpeechPlayer((state) => setSpeaking(state !== "idle"));
    playerRef.current = player;
    return () => player.stop();
  }, []);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1400);
    } catch {
      setCopied(false);
    }
  };

  const toggleSpeech = async () => {
    if (speaking) {
      playerRef.current?.stop();
      return;
    }
    setVoiceError("");
    try {
      await playerRef.current?.speak(text, token, { language: voiceLanguage() });
    } catch (e) {
      setVoiceError(e instanceof Error ? e.message : "Couldn't read that aloud.");
    }
  };

  return (
    <div className="flex flex-wrap items-center gap-0.5 -ml-1.5 opacity-70 hover:opacity-100 focus-within:opacity-100 transition-opacity">
      <button type="button" onClick={copy} className={actionClass} aria-label="Copy answer">
        {copied ? <Check className="w-3.5 h-3.5" /> : <Copy className="w-3.5 h-3.5" />}
        {copied ? "Copied" : "Copy"}
      </button>
      <button type="button" onClick={toggleSpeech} disabled={!token} className={actionClass} aria-label={speaking ? "Stop reading aloud" : "Read answer aloud"}>
        {speaking ? <Square className="w-3.5 h-3.5 fill-current" /> : <Volume2 className="w-3.5 h-3.5" />}
        {speaking ? "Stop" : "Read aloud"}
      </button>
      {canRegenerate && onRegenerate && (
        <button type="button" onClick={onRegenerate} className={actionClass} aria-label="Regenerate answer">
          <RefreshCw className="w-3.5 h-3.5" />
          Regenerate
        </button>
      )}
      {voiceError && <span role="alert" className="text-[11px] text-red-400/90 pl-1">{voiceError}</span>}
    </div>
  );
}

function sourceName(source?: string) {
  if (!source) return "Retrieved source";
  if (source.startsWith("http")) {
    try {
      return new URL(source).hostname.replace(/^www\./, "");
    } catch {
      return source;
    }
  }
  const clean = source.replaceAll("\\", "/");
  const name = clean.split("/").filter(Boolean).pop() || source;
  if (name === "book.txt") return "Ayurveda Encyclopedia";
  if (name === "herb.json") return "Herb database";
  return name;
}

function citedRanks(content: string): number[] {
  const found = new Set<number>();
  for (const m of content.matchAll(/\[(\d{1,3})\]/g)) found.add(Number(m[1]));
  return [...found].sort((a, b) => a - b);
}

function CitationSources({
  sources,
  content,
  messageId,
  open,
  onToggle,
  highlight,
}: {
  sources: SourceItem[];
  content: string;
  messageId: string;
  open: boolean;
  onToggle: () => void;
  highlight: number | null;
}) {
  const all = useMemo(
    () => (sources || []).filter((s) => s.type !== "attachment" && s.rank && s.snippet),
    [sources]
  );
  const shown = useMemo(() => {
    const cited = new Set(citedRanks(content));
    const picked = all.filter((s) => cited.has(s.rank as number));
    return picked.length ? picked : all.slice(0, 5);
  }, [all, content]);

  if (!shown.length) return null;

  return (
    <div className="rounded-xl border border-white/10 bg-white/[0.025] px-3 py-2">
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        className="flex w-full items-center justify-between gap-3 text-left"
      >
        <span className="flex items-center gap-2 text-[11px] text-muted-foreground">
          <BookOpen className="w-3.5 h-3.5 text-ayur-gold" />
          Sources
          <span className="rounded-full bg-white/5 px-2 py-0.5 text-[10px] text-foreground/70">{shown.length}</span>
        </span>
        <ChevronDown className={`h-3.5 w-3.5 text-muted-foreground transition-transform ${open ? "rotate-180" : ""}`} />
      </button>

      {open && (
        <div className="grid gap-2 pt-2">
          {shown.map((source) => {
            const id = `${messageId}-source-${source.rank}`;
            const isHot = highlight === source.rank;
            const body = (
              <>
                <div className="flex items-center gap-2">
                  <span className="inline-flex h-5 min-w-5 items-center justify-center rounded-full bg-ayur-gold/15 px-1.5 text-[10px] font-mono text-ayur-gold">
                    {source.rank}
                  </span>
                  <span className="truncate text-xs font-medium text-foreground">{sourceName(source.source)}</span>
                  {source.source_type && <span className="text-[10px] text-muted-foreground">{source.source_type}</span>}
                </div>
                <p className="mt-1 line-clamp-3 text-xs leading-relaxed text-muted-foreground">{source.snippet}</p>
              </>
            );
            const cls = `block rounded-lg border bg-background/35 p-2 scroll-mt-24 transition-colors duration-500 ${isHot ? "border-ayur-gold/70 bg-ayur-gold/10" : "border-white/5"}`;
            return source.source?.startsWith("http") ? (
              <a id={id} key={id} href={source.source} target="_blank" rel="noreferrer" className={`${cls} hover:border-ayur-gold/40`}>
                {body}
              </a>
            ) : (
              <div id={id} key={id} className={cls}>
                {body}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

function SafetyCard({ kind }: { kind: "emergency" | "self_harm" }) {
  const emergency = kind === "emergency";
  const Icon = emergency ? ShieldAlert : HeartHandshake;
  return (
    <div
      role={emergency ? "alert" : "status"}
      className={`flex items-start gap-3 rounded-xl border px-3.5 py-3 ${emergency ? "border-amber-400/45 bg-amber-400/10" : "border-rose-300/40 bg-rose-300/10"}`}
    >
      <Icon className={`mt-0.5 h-5 w-5 flex-shrink-0 ${emergency ? "text-amber-300" : "text-rose-200"}`} />
      <div className="space-y-1">
        <p className="text-sm font-medium text-foreground">
          {emergency ? "This could be a medical emergency" : "You matter, and you don't have to face this alone"}
        </p>
        <p className="text-xs leading-relaxed text-foreground/80">
          {emergency
            ? "Please contact your local emergency services or get to the nearest hospital now. Herbal guidance can wait."
            : "If you might act on these thoughts, please contact your local emergency services or a crisis line right now, or ask someone you trust to be with you."}
        </p>
      </div>
    </div>
  );
}

function ChipRow({ label, items, onPick, prefix }: { label?: string; items: string[]; onPick: (text: string) => void; prefix?: string }) {
  if (!items.length) return null;
  return (
    <div className="space-y-1.5 msg-enter">
      {label && <p className="text-[11px] text-muted-foreground">{label}</p>}
      <div className="flex flex-wrap gap-1.5">
        {items.map((item) => (
          <button
            key={item}
            type="button"
            onClick={() => onPick(prefix ? `${prefix}${item}` : item)}
            className="max-w-full rounded-full border border-white/12 bg-white/[0.03] px-3 py-1.5 text-left text-xs text-foreground/85 transition-colors hover:border-ayur-gold/45 hover:bg-ayur-gold/10 hover:text-foreground"
          >
            {item}
          </button>
        ))}
      </div>
    </div>
  );
}

function MessageBubble({
  message,
  token,
  photos,
  isLastAssistant,
  canRegenerate,
  onRegenerate,
  onFollowup,
}: {
  message: ChatMessage;
  token: string;
  photos?: PhotoState;
  isLastAssistant: boolean;
  canRegenerate: boolean;
  onRegenerate?: () => void;
  onFollowup?: (text: string) => void;
}) {
  const isUser = message.role === "user";
  const attachments = (message.sources || []).filter((source) => source.type === "attachment");
  const [sourcesOpen, setSourcesOpen] = useState(false);
  const [highlight, setHighlight] = useState<number | null>(null);
  const done = !message.streaming;
  const meta = message.meta;

  const goToSource = useCallback(
    (rank: number) => {
      setSourcesOpen(true);
      setHighlight(rank);
      window.setTimeout(() => {
        document
          .getElementById(`${message.id}-source-${rank}`)
          ?.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "center" });
      }, 60);
      window.setTimeout(() => setHighlight(null), 1800);
    },
    [message.id]
  );

  return (
    <div className={`flex items-start gap-2.5 sm:gap-3 msg-enter ${isUser ? "flex-row-reverse" : ""}`}>
      {!isUser && (
        <div className="w-8 h-8 rounded-full bg-ayur-gold/15 flex items-center justify-center flex-shrink-0">
          <Leaf className="w-4 h-4 text-ayur-gold" />
        </div>
      )}
      {isUser && (
        <div className="w-8 h-8 rounded-full bg-white/10 flex items-center justify-center flex-shrink-0">
          <span className="text-xs font-medium">Y</span>
        </div>
      )}

      <div className={`min-w-0 max-w-[88%] sm:max-w-[75%] space-y-2 ${isUser ? "items-end" : ""}`}>
        {attachments.length > 0 && (
          <div className={`flex flex-wrap gap-2 ${isUser ? "justify-end" : ""}`}>
            {attachments.map((file) => (
              <AttachmentPreview key={file.upload_id || file.url} file={file} token={token} />
            ))}
          </div>
        )}

        {!isUser && done && isAlertKind(meta) && <SafetyCard kind={meta?.kind === "self_harm" ? "self_harm" : "emergency"} />}

        <div className={`rounded-2xl px-3.5 sm:px-4 py-3 text-sm leading-relaxed break-words ${isUser ? "bg-chat-user-bg rounded-tr-sm text-foreground whitespace-pre-wrap" : "bg-chat-ai-bg rounded-tl-sm text-foreground/90"}`}>
          {isUser ? (
            message.content
          ) : (
            <MarkdownRenderer content={message.content} streaming={message.streaming} onCitation={goToSource} />
          )}
        </div>

        {!isUser && done && photos && shouldShowPhotos(meta) && <PhotoStrip photos={photos} />}
        {!isUser && done && shouldShowSources(meta) && (
          <CitationSources
            sources={message.sources || []}
            content={message.content}
            messageId={message.id}
            open={sourcesOpen}
            onToggle={() => setSourcesOpen((v) => !v)}
            highlight={highlight}
          />
        )}
        {!isUser && done && message.content && (
          <MessageActions text={message.content} token={token} canRegenerate={isLastAssistant && canRegenerate} onRegenerate={onRegenerate} />
        )}
        {!isUser && done && isLastAssistant && canRegenerate && onFollowup && (
          <>
            <ChipRow label="Closest topics I know" items={topicChips(meta)} onPick={onFollowup} prefix="Tell me about " />
            <ChipRow items={followupChips(meta)} onPick={onFollowup} />
          </>
        )}

        <p className={`text-[10px] text-muted-foreground/50 font-mono px-1 ${isUser ? "text-right" : ""}`}>
          {message.timestamp.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}
        </p>
      </div>
    </div>
  );
}

export function ChatMessages({
  messages,
  isTyping,
  token,
  agentSteps = [],
  photosByMessageId = {},
  doshaQuiz,
  onSuggestionClick,
  onRegenerate,
  onFollowup,
  onDoshaSelect,
  onDoshaNext,
  onDoshaBack,
  onDoshaCancel,
}: ChatMessagesProps) {
  const scrollRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const stickRef = useRef(true);
  const lastUserIdRef = useRef<string | null>(null);
  const [atBottom, setAtBottom] = useState(true);

  const scrollToBottom = useCallback((smooth = false) => {
    const el = scrollRef.current;
    if (!el) return;
    if (smooth && !prefersReducedMotion()) el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    else el.scrollTop = el.scrollHeight;
  }, []);

  const onScroll = useCallback(() => {
    const el = scrollRef.current;
    if (!el) return;
    const near = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
    stickRef.current = near; // scrolling up releases the lock; reaching the bottom re-engages it
    setAtBottom(near);
  }, []);

  // New message from the user: always follow the conversation again.
  useLayoutEffect(() => {
    const lastUser = [...messages].reverse().find((m) => m.role === "user");
    if (lastUser && lastUser.id !== lastUserIdRef.current) {
      lastUserIdRef.current = lastUser.id;
      stickRef.current = true;
      scrollToBottom();
    }
  }, [messages, scrollToBottom]);

  // Follow growth (tokens, photos loading, steps) while the lock is on.
  useEffect(() => {
    const target = contentRef.current;
    if (!target || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (stickRef.current) scrollToBottom();
    });
    observer.observe(target);
    return () => observer.disconnect();
  }, [scrollToBottom, messages.length === 0]);

  useLayoutEffect(() => {
    if (stickRef.current) scrollToBottom();
  }, [messages, isTyping, agentSteps, doshaQuiz?.currentIndex, photosByMessageId, scrollToBottom]);

  if (messages.length === 0 && !isTyping && !doshaQuiz?.active) {
    return (
      <div className="flex-1 flex flex-col items-center justify-center px-6 relative z-10">
        <div className="text-center mb-12">
          <div className="inline-flex items-center justify-center w-20 h-20 rounded-2xl glass-card-strong mb-6 float-subtle">
            <Leaf className="w-10 h-10 text-ayur-gold" />
          </div>
          <h2 className="text-2xl font-display tracking-tight mb-2">How can I help you today?</h2>
          <p className="text-sm text-muted-foreground max-w-md">
            Ask about Ayurvedic herbs, doshas, remedies, uploads, or plant images.
          </p>
        </div>

        <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 w-full max-w-xl">
          {suggestions.map((s) => (
            <button key={s.title} onClick={() => onSuggestionClick(s.title)} className="group glass-card rounded-xl p-4 text-left hover:bg-white/[0.04] transition-all duration-300 hover:border-ayur-gold/20">
              <div className="flex items-start gap-3">
                <s.icon className="w-4 h-4 text-ayur-gold/70 mt-0.5 flex-shrink-0" />
                <div>
                  <p className="text-sm font-medium group-hover:text-ayur-gold transition-colors">{s.title}</p>
                  <p className="text-xs text-muted-foreground mt-1">{s.description}</p>
                </div>
              </div>
            </button>
          ))}
        </div>

        <p className="mt-12 text-[10px] font-mono text-muted-foreground/40 flex items-center gap-2">
          <MessageSquare className="w-3 h-3" />
          Connected to your RAG backend
        </p>
      </div>
    );
  }

  const lastAssistantId = [...messages].reverse().find((m) => m.role === "assistant")?.id;

  return (
    <div className="relative flex-1 min-h-0 z-10">
      <div ref={scrollRef} onScroll={onScroll} className="h-full overflow-y-auto scrollbar-thin">
        <div ref={contentRef} className="max-w-3xl mx-auto px-3 sm:px-4 py-6 sm:py-8 space-y-5 sm:space-y-6">
          {messages.map((msg) => (
            <MessageBubble
              key={msg.clientKey ?? msg.id}
              message={msg}
              token={token}
              photos={photosByMessageId[msg.id]}
              isLastAssistant={msg.id === lastAssistantId}
              canRegenerate={!isTyping}
              onRegenerate={onRegenerate}
              onFollowup={onFollowup}
            />
          ))}
          {doshaQuiz?.active && onDoshaSelect && onDoshaNext && onDoshaBack && onDoshaCancel && (
            <DoshaQuizCard
              quiz={doshaQuiz}
              onSelect={onDoshaSelect}
              onNext={onDoshaNext}
              onBack={onDoshaBack}
              onCancel={onDoshaCancel}
            />
          )}
          {isTyping && !messages.some((m) => m.streaming && m.content) && <TypingIndicator agentSteps={agentSteps} />}
        </div>
      </div>

      {!atBottom && (
        <button
          type="button"
          onClick={() => {
            stickRef.current = true;
            setAtBottom(true);
            scrollToBottom(true);
          }}
          className="absolute bottom-3 left-1/2 -translate-x-1/2 inline-flex items-center gap-1.5 rounded-full border border-white/15 bg-background/90 px-3 py-1.5 text-xs text-foreground shadow-lg backdrop-blur hover:border-ayur-gold/40 transition-colors"
        >
          <ArrowDown className="w-3.5 h-3.5" />
          {isTyping ? "Jump to latest" : "Scroll to bottom"}
        </button>
      )}
    </div>
  );
}
