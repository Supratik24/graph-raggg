"use client";

import { useState, useRef, useCallback, useEffect } from "react";
import { Paperclip, Send, X, FileText, ImageIcon, Square } from "lucide-react";
import { useAuth } from "@/lib/auth";
import { ReadAloudToggle, VoiceButton } from "@/components/chat/voice-button";
import { SpeechPlayer, getReadAloud, setReadAloud, voiceLanguage } from "@/lib/voice";

interface FilePreview {
  file: File;
  url?: string;
}

interface ChatInputProps {
  onSend: (message: string, files?: File[]) => Promise<void> | void;
  onStop?: () => void;
  disabled?: boolean;
  isThinking?: boolean;
  /** Finished assistant reply; spoken aloud when read-aloud is on. */
  lastAssistantText?: string | null;
  /** Language hint for voice (e.g. "kn", "hi"); defaults to the browser language. */
  language?: string | null;
}

export function ChatInput({ onSend, onStop, disabled, isThinking, lastAssistantText, language }: ChatInputProps) {
  const { getToken } = useAuth();
  const [input, setInput] = useState("");
  const [files, setFiles] = useState<FilePreview[]>([]);
  const [readAloud, setReadAloudState] = useState(false);
  const [speaking, setSpeaking] = useState(false);
  const [voiceError, setVoiceError] = useState<string | null>(null);
  const playerRef = useRef<SpeechPlayer | null>(null);
  const spokenRef = useRef<string | null>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const fileInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (textareaRef.current) {
      textareaRef.current.style.height = "auto";
      textareaRef.current.style.height = `${Math.min(textareaRef.current.scrollHeight, 200)}px`;
    }
  }, [input]);

  useEffect(() => {
    return () => {
      files.forEach((f) => {
        if (f.url) URL.revokeObjectURL(f.url);
      });
    };
  }, [files]);

  useEffect(() => {
    setReadAloudState(getReadAloud());
    const player = new SpeechPlayer((state) => setSpeaking(state !== "idle"));
    playerRef.current = player;
    return () => player.stop();
  }, []);

  // Read the newest finished reply aloud (once), unless the user has switched it off.
  useEffect(() => {
    const text = (lastAssistantText || "").trim();
    if (!readAloud || !text || isThinking || spokenRef.current === text) return;
    spokenRef.current = text;
    void (async () => {
      try {
        const token = await getToken();
        if (token) await playerRef.current?.speak(text, token, { language: voiceLanguage(language) });
      } catch (e) {
        setVoiceError(e instanceof Error ? e.message : "Couldn't read that aloud.");
      }
    })();
  }, [lastAssistantText, readAloud, isThinking, getToken, language]);

  const handleToggleReadAloud = () => {
    if (speaking) {
      playerRef.current?.stop();
      return;
    }
    const next = !readAloud;
    setReadAloudState(next);
    setReadAloud(next);
    if (!next) playerRef.current?.stop();
    // Don't replay the reply that is already on screen when switching on.
    if (next) spokenRef.current = (lastAssistantText || "").trim() || null;
  };

  const handleTranscript = (text: string) => {
    setVoiceError(null);
    if (disabled || isThinking) {
      setInput((prev) => (prev ? `${prev} ${text}` : text));
      return;
    }
    void onSend(text); // voice conversation: spoken question goes straight to the chat flow
  };

  const handleSend = useCallback(async () => {
    const trimmed = input.trim();
    if (isThinking) {
      onStop?.();
      return;
    }
    if ((!trimmed && files.length === 0) || disabled) return;
    playerRef.current?.stop();
    const selectedFiles = files.map((f) => f.file);
    setInput("");
    setFiles([]);
    if (textareaRef.current) textareaRef.current.style.height = "auto";
    files.forEach((f) => {
      if (f.url) URL.revokeObjectURL(f.url);
    });
    await onSend(trimmed, selectedFiles.length > 0 ? selectedFiles : undefined);
  }, [input, files, onSend, disabled, isThinking, onStop]);

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "Escape" && isThinking) {
      e.preventDefault();
      onStop?.();
      return;
    }
    // Enter sends, Shift+Enter inserts a newline (and never send mid-IME-composition).
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      handleSend();
    }
  };

  const handleFileSelect = (e: React.ChangeEvent<HTMLInputElement>) => {
    const selected = e.target.files;
    if (!selected) return;
    const next = Array.from(selected).map((file) => ({
      file,
      url: file.type.startsWith("image/") ? URL.createObjectURL(file) : undefined,
    }));
    setFiles((prev) => [...prev, ...next].slice(0, 12));
    if (fileInputRef.current) fileInputRef.current.value = "";
  };

  const removeFile = (index: number) => {
    setFiles((prev) => {
      const removed = prev[index];
      if (removed?.url) URL.revokeObjectURL(removed.url);
      return prev.filter((_, i) => i !== index);
    });
  };

  const hasContent = input.trim().length > 0 || files.length > 0;

  return (
    <div className="relative z-10 pb-3 sm:pb-4 px-2.5 sm:px-4">
      <div className="max-w-3xl mx-auto">
        {files.length > 0 && (
          <div className="flex flex-wrap gap-2 mb-3 p-3 rounded-xl glass-card">
            {files.map((f, i) => (
              <div key={`${f.file.name}-${i}`} className="relative group flex items-center gap-2 px-3 py-2 rounded-lg bg-white/[0.04] border border-border/30">
                {f.url ? (
                  // eslint-disable-next-line @next/next/no-img-element
                  <img src={f.url} alt={f.file.name} className="w-8 h-8 rounded object-cover" />
                ) : (
                  <div className="w-8 h-8 rounded bg-ayur-gold/10 flex items-center justify-center">
                    {f.file.type.includes("pdf") ? <FileText className="w-4 h-4 text-ayur-gold" /> : <ImageIcon className="w-4 h-4 text-ayur-gold" />}
                  </div>
                )}
                <div className="max-w-[120px]">
                  <p className="text-xs truncate">{f.file.name}</p>
                  <p className="text-[10px] text-muted-foreground">{(f.file.size / 1024).toFixed(0)} KB</p>
                </div>
                <button onClick={() => removeFile(i)} className="absolute -top-1.5 -right-1.5 w-5 h-5 rounded-full bg-destructive flex items-center justify-center opacity-0 group-hover:opacity-100 transition-opacity">
                  <X className="w-3 h-3 text-white" />
                </button>
              </div>
            ))}
          </div>
        )}

        <div className="relative glass-card-strong rounded-2xl transition-all duration-300 focus-within:shadow-[0_0_0_1px_rgba(201,169,110,0.2)]">
          <div className="flex items-end gap-2 p-3">
            <button onClick={() => fileInputRef.current?.click()} disabled={disabled} className="flex-shrink-0 w-9 h-9 rounded-xl flex items-center justify-center text-muted-foreground hover:text-foreground hover:bg-white/5 transition-all duration-200 mb-0.5" aria-label="Attach file">
              <Paperclip className="w-5 h-5" />
            </button>
            <input ref={fileInputRef} type="file" multiple accept="application/pdf,image/png,image/jpeg,image/webp,text/plain,text/markdown,.pdf,.png,.jpg,.jpeg,.webp,.txt,.md" onChange={handleFileSelect} className="hidden" />

            <textarea ref={textareaRef} value={input} onChange={(e) => setInput(e.target.value)} onKeyDown={handleKeyDown} disabled={disabled} placeholder={isThinking ? "Vaidya is replying\u2026 press Esc to stop" : "Ask about Ayurvedic herbs, doshas, remedies..."} rows={1} className="flex-1 bg-transparent border-none outline-none resize-none text-sm text-foreground placeholder:text-muted-foreground/50 leading-relaxed max-h-[200px] py-1.5 disabled:cursor-not-allowed disabled:opacity-50" />

            <ReadAloudToggle enabled={readAloud} speaking={speaking} onToggle={handleToggleReadAloud} disabled={disabled} />
            <VoiceButton
              getToken={() => getToken()}
              onTranscript={handleTranscript}
              onStart={() => playerRef.current?.stop()}
              onError={setVoiceError}
              disabled={disabled}
              language={language}
            />

            <button onClick={handleSend} disabled={!isThinking && (!hasContent || disabled)} className={`flex-shrink-0 w-9 h-9 rounded-xl flex items-center justify-center transition-all duration-300 mb-0.5 ${isThinking ? "bg-red-500/20 text-red-300 hover:bg-red-500/30" : hasContent ? "bg-ayur-gold text-background hover:bg-ayur-amber" : "bg-white/5 text-muted-foreground/30 cursor-not-allowed"}`} aria-label={isThinking ? "Stop response" : "Send message"}>
              {isThinking ? <Square className="w-4 h-4 fill-current" /> : <Send className="w-4 h-4" />}
            </button>
          </div>
        </div>

        {voiceError && (
          <p role="alert" className="text-center text-xs text-red-400/90 mt-2">
            {voiceError}
          </p>
        )}
        <p className="text-center text-[10px] text-muted-foreground/40 mt-2 font-mono">
          Vaidya AI may produce inaccurate information. Always consult a qualified practitioner.
        </p>
      </div>
    </div>
  );
}
