"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { Loader2, Mic, Square, Volume2, VolumeX } from "lucide-react";
import { VoiceError, VoiceRecorder, isRecordingSupported, transcribeAudio, voiceLanguage } from "@/lib/voice";

interface VoiceButtonProps {
  /** Resolves a fresh auth token (Cognito ID token). */
  getToken: () => Promise<string | null>;
  /** Called with the transcript; the host decides what to do (send it, edit it, ...). */
  onTranscript: (text: string) => void;
  /** Called when the user starts talking so the host can stop spoken replies (barge-in). */
  onStart?: () => void;
  onError?: (message: string | null) => void;
  disabled?: boolean;
  /** Language hint such as "kn" or "hi-IN"; defaults to the browser language. */
  language?: string | null;
}

type Phase = "idle" | "recording" | "transcribing";

export function VoiceButton({ getToken, onTranscript, onStart, onError, disabled, language }: VoiceButtonProps) {
  const [phase, setPhase] = useState<Phase>("idle");
  const recorderRef = useRef<VoiceRecorder | null>(null);
  const supported = typeof window === "undefined" ? true : isRecordingSupported();

  useEffect(() => () => recorderRef.current?.cancel(), []);

  const finish = useCallback(async () => {
    const recorder = recorderRef.current;
    if (!recorder) return;
    setPhase("transcribing");
    try {
      const blob = await recorder.stop();
      if (!blob) throw new VoiceError("I couldn't hear anything. Please try again.", "empty");
      const token = await getToken();
      if (!token) throw new VoiceError("Please sign in to use voice.", "server");
      const text = await transcribeAudio(blob, token, voiceLanguage(language));
      if (!text) throw new VoiceError("I couldn't hear anything. Please try again.", "empty");
      onTranscript(text);
    } catch (e) {
      onError?.(e instanceof VoiceError ? e.message : "Voice is unavailable right now.");
    } finally {
      recorderRef.current = null;
      setPhase("idle");
    }
  }, [getToken, language, onError, onTranscript]);

  const toggle = useCallback(async () => {
    if (phase === "transcribing") return;
    if (phase === "recording") {
      await finish();
      return;
    }
    onError?.(null);
    onStart?.();
    const recorder = new VoiceRecorder();
    recorderRef.current = recorder;
    try {
      await recorder.start(() => void finish());
      setPhase("recording");
    } catch (e) {
      recorderRef.current = null;
      onError?.(e instanceof VoiceError ? e.message : "Couldn't start the microphone.");
    }
  }, [finish, onError, onStart, phase]);

  if (!supported) return null;

  return (
    <button
      type="button"
      onClick={toggle}
      disabled={disabled || phase === "transcribing"}
      className={`flex-shrink-0 w-9 h-9 rounded-xl flex items-center justify-center transition-all duration-200 mb-0.5 ${
        phase === "recording" ? "bg-red-500/20 text-red-400 mic-pulse" : "text-muted-foreground hover:text-foreground hover:bg-white/5"
      }`}
      aria-label={phase === "recording" ? "Stop and send voice message" : "Speak your question"}
      aria-pressed={phase === "recording"}
      title={phase === "recording" ? "Tap to stop and send" : "Tap to speak"}
    >
      {phase === "transcribing" ? <Loader2 className="w-5 h-5 animate-spin" /> : phase === "recording" ? <Square className="w-4 h-4 fill-current" /> : <Mic className="w-5 h-5" />}
    </button>
  );
}

interface ReadAloudToggleProps {
  enabled: boolean;
  speaking: boolean;
  onToggle: () => void;
  disabled?: boolean;
}

/** Speaker button: toggles automatic read-aloud; while speaking, a click stops playback. */
export function ReadAloudToggle({ enabled, speaking, onToggle, disabled }: ReadAloudToggleProps) {
  return (
    <button
      type="button"
      onClick={onToggle}
      disabled={disabled}
      className={`flex-shrink-0 w-9 h-9 rounded-xl flex items-center justify-center transition-all duration-200 mb-0.5 ${
        enabled ? "bg-ayur-gold/15 text-ayur-gold" : "text-muted-foreground hover:text-foreground hover:bg-white/5"
      }`}
      aria-label={speaking ? "Stop reading aloud" : enabled ? "Turn off read aloud" : "Turn on read aloud"}
      aria-pressed={enabled}
      title={speaking ? "Stop" : enabled ? "Read aloud: on" : "Read aloud: off"}
    >
      {enabled ? <Volume2 className={`w-5 h-5 ${speaking ? "animate-pulse" : ""}`} /> : <VolumeX className="w-5 h-5" />}
    </button>
  );
}
