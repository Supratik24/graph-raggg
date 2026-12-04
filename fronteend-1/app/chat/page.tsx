"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useSearchParams } from "next/navigation";
import dynamic from "next/dynamic";
import Link from "next/link";
import { useAuth } from "@/lib/auth";
import { ChatHeader } from "@/components/chat/chat-header";
import { ChatSidebar } from "@/components/chat/chat-sidebar";
import { ChatMessages, fromApiMessage, type ChatMessage, type DoshaQuizState, type PhotoState } from "@/components/chat/chat-messages";
import { ChatInput } from "@/components/chat/chat-input";
import { streamChat, type ChatStreamDone } from "@/lib/chat-stream";
import herbImages from "@/lib/herb-images.json";
import { TokenSmoother } from "@/lib/stream-smoother";
import { extractPlantSubject, isJunkKeyword } from "@/lib/photo-subject";
import { shouldShowPhotos } from "@/lib/answer-meta";
import { calculateResults, doshaProfiles, quizQuestions, type Dosha } from "@/lib/prakriti-data";
import { generateQuiz, savePrakritiResult } from "@/lib/prakriti-api";
import {
  ApiError,
  AUTH_EXPIRED_MESSAGE,
  deleteJson,
  getJson,
  postJson,
  uploadFiles,
  type MessageItem,
  type AgentStep,
  type SessionItem,
  type UnsplashIntent,
  type UnsplashPhoto,
} from "@/lib/rag-api";

const SandParticles = dynamic(
  () => import("@/components/chat/sand-particles").then((mod) => mod.SandParticles),
  { ssr: false }
);

type ChatResponse = {
  answer: string;
  sources: unknown[];
  retrieval_query: string;
  session_title?: string | null;
  trace_id?: string;
  user_message?: MessageItem;
  assistant_message?: MessageItem;
  steps?: AgentStep[];
};

const FALLBACK_DOSHA_QUESTIONS = quizQuestions.slice(0, 12);
const CHAT_DOSHA_QUESTION_COUNT = 12;

function isDoshaAnalysisTrigger(text: string) {
  const normalized = text.toLowerCase().replace(/\s+/g, " ").trim();
  return (
    normalized === "analyze my dosha" ||
    normalized === "analyse my dosha" ||
    normalized.includes("analyze my dosha") ||
    normalized.includes("analyse my dosha") ||
    normalized.includes("what is my dosha") ||
    normalized.includes("find my dosha")
  );
}

function doshaLabel(dosha: Dosha) {
  return doshaProfiles[dosha].name;
}

function formatList(items: string[]) {
  return items.map((item) => `- ${item}`).join("\n");
}

function buildDoshaAnalysisMessage(answers: Record<number, Dosha>, saved: boolean) {
  const result = calculateResults(answers);
  const primary = doshaProfiles[result.primary];
  const secondary = doshaProfiles[result.secondary];
  const herbs = primary.herbs.map((herb) => herb.charAt(0).toUpperCase() + herb.slice(1)).join(", ");
  const saveLine = saved
    ? "I saved this result to your Prakriti history."
    : "I could not save this to your Prakriti history right now, but your analysis is ready here.";

  return [
    `## Your Dosha Analysis: ${result.prakritiName}`,
    "",
    `Based on your 12 MCQ answers, your current profile leans **${result.prakritiName}**.`,
    "",
    `- Vata: ${result.percentages.vata}%`,
    `- Pitta: ${result.percentages.pitta}%`,
    `- Kapha: ${result.percentages.kapha}%`,
    `- Primary dosha: ${doshaLabel(result.primary)}`,
    `- Secondary dosha: ${doshaLabel(result.secondary)}`,
    "",
    `### ${primary.name} Pattern`,
    primary.description,
    "",
    result.isDual ? `Your result is close enough to read as a dual constitution, so also watch the **${secondary.name}** pattern: ${secondary.description}` : `Your secondary influence is **${secondary.name}**, so some traits from that dosha may show up too.`,
    "",
    "### Strengths",
    formatList(primary.strengths),
    "",
    "### Watch-Outs",
    formatList(primary.watchFor),
    "",
    "### Diet Guidance",
    "**Favor:**",
    formatList(primary.diet.favor),
    "",
    "**Reduce when imbalanced:**",
    formatList(primary.diet.avoid),
    "",
    "### Lifestyle Guidance",
    formatList(primary.lifestyle),
    "",
    "### Helpful Ayurvedic Herbs",
    herbs,
    "",
    "Use herbs thoughtfully, especially if you are pregnant, managing a condition, or taking medication.",
    "",
    `_${saveLine} This is wellness guidance for self-understanding, not a medical diagnosis or treatment plan._`,
  ].join("\n");
}

function answersForHistory(quiz: DoshaQuizState) {
  return Object.fromEntries(
    quiz.questions.map((question) => [
      String(question.id),
      {
        answer: quiz.answers[question.id] || "",
        category: question.category,
        question: question.question,
        options: question.options,
      },
    ])
  );
}

function validDoshaQuestions(questions: unknown) {
  if (!Array.isArray(questions)) return [];
  return questions.filter((question) => {
    if (!question || typeof question !== "object") return false;
    const q = question as { id?: unknown; category?: unknown; question?: unknown; options?: unknown };
    if (typeof q.id !== "number" || typeof q.category !== "string" || typeof q.question !== "string") return false;
    if (!Array.isArray(q.options) || q.options.length !== 3) return false;
    const doshas = new Set(q.options.map((option) => {
      if (!option || typeof option !== "object") return "";
      return String((option as { dosha?: unknown }).dosha || "");
    }));
    return doshas.has("vata") && doshas.has("pitta") && doshas.has("kapha");
  });
}

function predictedSteps(text: string, hasFiles: boolean): AgentStep[] {
  const lowered = ` ${text.toLowerCase()} `;
  const complex =
    hasFiles ||
    lowered.includes("compare") ||
    lowered.includes("research") ||
    lowered.includes("dosage") ||
    lowered.includes("dose") ||
    lowered.includes("safe") ||
    lowered.includes("safety") ||
    lowered.includes("side effect") ||
    lowered.includes("interaction") ||
    lowered.split(" and ").length > 2;
  const steps: AgentStep[] = [
    { key: "understand", label: "Reading your question" },
    { key: "context", label: "Searching knowledge" },
  ];
  if (complex) steps.push({ key: "safety", label: "Checking safety" });
  if (hasFiles) steps.push({ key: "compare", label: "Comparing sources" });
  steps.push({ key: "answer", label: "Preparing answer" });
  return steps;
}

const herbImageMap = herbImages as Record<string, string[]>;
const herbAliases: Array<[string, string]> = [
  ["ashwagandha", "ashwagandha"],
  ["ashvgandha", "ashwagandha"],
  ["ashvagandha", "ashwagandha"],
  ["aswagandha", "ashwagandha"],
  ["ashwaganda", "ashwagandha"],
  ["tulsi", "tulasi"],
  ["tulasi", "tulasi"],
  ["holy basil", "tulasi"],
  ["turmeric", "turmeric"],
  ["haldi", "turmeric"],
  ["haridra", "haridra"],
  ["neem", "neem"],
  ["amla", "amalaki"],
  ["amalaki", "amalaki"],
  ["giloy", "guduchi"],
  ["guduchi", "guduchi"],
  ["brahmi", "brahmi"],
  ["shatavari", "shatavari"],
  ["triphala", "triphala"],
  ["saffron", "saffron"],
  ["kesar", "saffron"],
];

function localHerbPhotos(text: string): UnsplashPhoto[] {
  const lowered = text.toLowerCase();
  const match = herbAliases.find(([alias, key]) => lowered.includes(alias) && herbImageMap[key]?.length);
  if (!match) return [];
  const [, key] = match;
  const label = key === "tulasi" ? "Tulsi" : key.charAt(0).toUpperCase() + key.slice(1);
  return herbImageMap[key].slice(0, 3).map((url, index) => ({
    id: `local-${key}-${index}`,
    url,
    thumb_url: url,
    alt: `${label} herb image`,
    photographer: "Vaidya AI herb library",
    photographer_url: "",
    unsplash_url: url,
  }));
}

function SignedOutPanel() {
  return (
    <div className="min-h-screen flex items-center justify-center bg-background px-6">
      <div className="max-w-md w-full glass-card-strong rounded-2xl p-8 text-center">
        <h1 className="text-3xl font-display mb-3">Sign in to use Vaidya AI</h1>
        <p className="text-sm text-muted-foreground mb-6">
          Your chats, uploads, and plant image analysis are stored under your account.
        </p>
        <Link
          href="/login?next=/chat"
          className="inline-flex items-center justify-center h-11 px-5 rounded-xl bg-ayur-gold text-background font-medium hover:bg-ayur-amber transition-colors"
        >
          Sign in
        </Link>
      </div>
    </div>
  );
}

function ChatApp() {
  const { getToken, isLoaded, isSignedIn } = useAuth();
  const searchParams = useSearchParams();
  const herbParam = searchParams.get("herb");
  const herbSentRef = useRef(false);
  const lastSendRef = useRef<{ text: string; files?: File[] } | null>(null);
  const bootStartedRef = useRef(false);
  const creatingSessionRef = useRef<Promise<string> | null>(null);
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [sessions, setSessions] = useState<SessionItem[]>([]);
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [isTyping, setIsTyping] = useState(false);
  const [error, setError] = useState("");
  const [token, setToken] = useState("");
  // Text of the newest reply produced live in this session; ChatInput reads it aloud (server TTS) when enabled.
  const [liveReplyText, setLiveReplyText] = useState<string | null>(null);
  const [deletingSessionId, setDeletingSessionId] = useState<string | null>(null);
  const [photosByMessageId, setPhotosByMessageId] = useState<Record<string, PhotoState>>({});
  const [abortController, setAbortController] = useState<AbortController | null>(null);
  const [agentSteps, setAgentSteps] = useState<AgentStep[]>([]);
  const [doshaQuiz, setDoshaQuiz] = useState<DoshaQuizState | null>(null);

  const speak = useCallback((text: string) => setLiveReplyText(text), []);

  const loadToken = useCallback(async () => {
    if (!isLoaded || !isSignedIn) {
      throw new Error("Sign in again to load your chat history.");
    }
    const idToken = await getToken({ skipCache: true });
    if (!idToken) throw new Error("Could not get your session token. Please sign in again.");
    setToken(idToken);
    return idToken;
  }, [getToken, isLoaded, isSignedIn]);

  const withFreshToken = useCallback(async <T,>(request: (authToken: string) => Promise<T>): Promise<T> => {
    try {
      return await request(await loadToken());
    } catch (exc) {
      if (exc instanceof ApiError && exc.status === 401) {
        return await request(await loadToken());
      }
      throw exc;
    }
  }, [loadToken]);

  const friendlyError = useCallback((exc: unknown) => {
    if (exc instanceof ApiError && exc.status === 401) return AUTH_EXPIRED_MESSAGE;
    return exc instanceof Error ? exc.message : String(exc);
  }, []);

  const refreshSessions = useCallback(async (authToken: string) => {
    const list = await getJson<SessionItem[]>("/sessions/", authToken);
    setSessions(list);
    return list;
  }, []);

  const loadMessages = useCallback(async (sessionId: string, authToken: string) => {
    const rows = await getJson<MessageItem[]>(`/sessions/${sessionId}/messages`, authToken);
    setMessages(rows.map(fromApiMessage));
    setPhotosByMessageId({});
    setDoshaQuiz(null);
  }, []);

  const createSession = useCallback(async (authToken: string) => {
    if (creatingSessionRef.current) return creatingSessionRef.current;
    creatingSessionRef.current = (async () => {
    const created = await postJson<{ id: string }>("/sessions/", {}, authToken);
    setActiveSessionId(created.id);
    setMessages([]);
    setDoshaQuiz(null);
    await refreshSessions(authToken);
    return created.id;
    })();
    try {
      return await creatingSessionRef.current;
    } finally {
      creatingSessionRef.current = null;
    }
  }, [refreshSessions]);

  useEffect(() => {
    if (!isLoaded || !isSignedIn) return;
    if (bootStartedRef.current) return;
    bootStartedRef.current = true;
    let cancelled = false;
    async function boot() {
      setError("");
      try {
        const list = await withFreshToken((authToken) => refreshSessions(authToken));
        if (cancelled) return;
        if (list.length > 0) {
          setActiveSessionId(list[0].id);
          await withFreshToken((authToken) => loadMessages(list[0].id, authToken));
        } else {
          await withFreshToken((authToken) => createSession(authToken));
        }
      } catch (exc) {
        if (!cancelled) setError(friendlyError(exc));
      }
    }
    boot();
    return () => {
      cancelled = true;
    };
  }, [isLoaded, isSignedIn, withFreshToken, refreshSessions, loadMessages, createSession, friendlyError]);

  const handleSelectSession = useCallback(async (id: string) => {
    setError("");
    try {
      setActiveSessionId(id);
      await withFreshToken((authToken) => loadMessages(id, authToken));
    } catch (exc) {
      setError(friendlyError(exc));
    }
  }, [withFreshToken, loadMessages, friendlyError]);

  const handleNewChat = useCallback(async () => {
    setError("");
    setDoshaQuiz(null);
    try {
      await withFreshToken((authToken) => createSession(authToken));
    } catch (exc) {
      setError(friendlyError(exc));
    }
  }, [withFreshToken, createSession, friendlyError]);

  const handleDeleteSession = useCallback(async (id: string) => {
    if (deletingSessionId) return;
    setError("");
    setDeletingSessionId(id);
    try {
      setSessions((prev) => prev.filter((session) => session.id !== id));
      await withFreshToken((authToken) => deleteJson(`/sessions/${id}`, authToken));
      const list = await withFreshToken((authToken) => refreshSessions(authToken));
      if (activeSessionId === id) {
        if (list.length > 0) {
          setActiveSessionId(list[0].id);
          await withFreshToken((authToken) => loadMessages(list[0].id, authToken));
        } else {
          setActiveSessionId(null);
          setMessages([]);
          setDoshaQuiz(null);
        }
      }
    } catch (exc) {
      setError(friendlyError(exc));
      try {
        await withFreshToken((authToken) => refreshSessions(authToken));
      } catch {
        // Keep the original delete error visible.
      }
    }
    finally {
      setDeletingSessionId(null);
    }
  }, [activeSessionId, withFreshToken, refreshSessions, loadMessages, deletingSessionId, friendlyError]);

  const loadUnsplashForMessage = useCallback(async (userText: string, message: ChatMessage) => {
    const setPhotos = (value: PhotoState | null) =>
      setPhotosByMessageId((prev) => {
        const next = { ...prev };
        if (value === null) delete next[message.id];
        else next[message.id] = value;
        return next;
      });
    try {
      const loweredMessage = message.content.toLowerCase();
      if (
        loweredMessage.startsWith("i can only help with ayurveda") ||
        loweredMessage.startsWith("i am focused on ayurveda") ||
        loweredMessage.includes("only help with ayurveda")
      ) return;

      // Which plant is this about? Decide from the question first, then the answer's first bold name.
      const subject = extractPlantSubject(userText, message.content);

      // Curated library photos, matched on the question/subject only (not on every herb the answer mentions).
      const localPhotos = localHerbPhotos(`${userText}\n${subject ?? ""}`);
      if (localPhotos.length) {
        setPhotos(localPhotos);
        return;
      }

      setPhotos("loading");
      // Cheap gate: is this a plant/herb conversation at all? Keep the text short; the backend only scans it.
      const intent = await withFreshToken((authToken) =>
        postJson<UnsplashIntent>(
          "/unsplash/intent",
          { text: `${userText}\n\n${message.content.slice(0, 600)}` },
          authToken
        )
      );
      if (!intent.show_images) {
        setPhotos(null);
        return;
      }
      const keyword = subject
        ? /plant|herb|flower|tree|leaf/i.test(subject) ? subject : `${subject} plant`
        : intent.keyword && !isJunkKeyword(intent.keyword) ? intent.keyword : "";
      if (!keyword) {
        setPhotos(null);
        return;
      }
      const photos = await withFreshToken((authToken) =>
        postJson<UnsplashPhoto[]>("/unsplash/search", { keyword, per_page: 3 }, authToken)
      );
      setPhotos(photos.length ? photos : null);
    } catch {
      // Photos are decorative: never surface an error, just drop the skeleton.
      setPhotos(null);
    }
  }, [withFreshToken]);

  const handleStop = useCallback(() => {
    abortController?.abort();
    setAbortController(null);
    setIsTyping(false);
    setAgentSteps([]);
  }, [abortController]);

  const startDoshaQuiz = useCallback(async (content = "Analyze my Dosha") => {
    const now = new Date();
    setError("");
    setAbortController(null);
    setPhotosByMessageId({});
    setIsTyping(true);
    setAgentSteps([
      { key: "understand", label: "Preparing Dosha questions" },
      { key: "context", label: "Generating MCQ cards" },
      { key: "answer", label: "Building quiz" },
    ]);
    setMessages((prev) => [
      ...prev,
      {
        id: `dosha-user-${Date.now()}`,
        role: "user",
        content,
        timestamp: now,
      },
      {
        id: `dosha-assistant-${Date.now()}`,
        role: "assistant",
        content: "Sure. I will generate 12 MCQ cards for your Dosha analysis, then calculate your Vata, Pitta, and Kapha balance.",
        timestamp: now,
      },
    ]);
    try {
      const generatedQuestions = await withFreshToken((freshToken) =>
        generateQuiz(
          {
            count: CHAT_DOSHA_QUESTION_COUNT,
            focus: "chat dosha analysis with body, digestion, emotions, sleep, energy, and lifestyle",
          },
          freshToken
        )
      );
      const safeQuestions = validDoshaQuestions(generatedQuestions);
      setDoshaQuiz({
        active: true,
        questions: safeQuestions.length >= CHAT_DOSHA_QUESTION_COUNT ? safeQuestions.slice(0, CHAT_DOSHA_QUESTION_COUNT) : FALLBACK_DOSHA_QUESTIONS,
        currentIndex: 0,
        answers: {},
      });
    } catch {
      setError("I could not generate fresh Dosha questions, so I started the fallback MCQ set.");
      setDoshaQuiz({
        active: true,
        questions: FALLBACK_DOSHA_QUESTIONS,
        currentIndex: 0,
        answers: {},
      });
    } finally {
      setIsTyping(false);
      setAgentSteps([]);
    }
  }, [withFreshToken]);

  const handleDoshaSelect = useCallback((dosha: Dosha) => {
    setDoshaQuiz((prev) => {
      if (!prev?.active) return prev;
      const question = prev.questions[prev.currentIndex];
      if (!question) return prev;
      return {
        ...prev,
        answers: {
          ...prev.answers,
          [question.id]: dosha,
        },
      };
    });
  }, []);

  const handleDoshaBack = useCallback(() => {
    setDoshaQuiz((prev) => {
      if (!prev?.active) return prev;
      return { ...prev, currentIndex: Math.max(0, prev.currentIndex - 1) };
    });
  }, []);

  const handleDoshaCancel = useCallback(() => {
    setDoshaQuiz(null);
    setMessages((prev) => [
      ...prev,
      {
        id: `dosha-cancel-${Date.now()}`,
        role: "assistant",
        content: "No problem. I stopped the Dosha analysis flow.",
        timestamp: new Date(),
      },
    ]);
  }, []);

  const handleDoshaNext = useCallback(async () => {
    const quiz = doshaQuiz;
    if (!quiz?.active || quiz.saving) return;
    const question = quiz.questions[quiz.currentIndex];
    if (!question || !quiz.answers[question.id]) return;
    if (quiz.currentIndex < quiz.questions.length - 1) {
      setDoshaQuiz((prev) => prev ? { ...prev, currentIndex: prev.currentIndex + 1 } : prev);
      return;
    }

    setDoshaQuiz((prev) => prev ? { ...prev, saving: true } : prev);
    const result = calculateResults(quiz.answers);
    let saved = false;
    try {
      await withFreshToken((freshToken) =>
        savePrakritiResult(
          {
            mode: "chat-mcq",
            question_count: quiz.questions.length,
            prakriti_name: result.prakritiName,
            primary_dosha: result.primary,
            secondary_dosha: result.secondary,
            vata_pct: result.percentages.vata,
            pitta_pct: result.percentages.pitta,
            kapha_pct: result.percentages.kapha,
            answers_json: answersForHistory(quiz) as unknown as Record<string, string>,
            focus_area: "chat",
          },
          freshToken
        )
      );
      saved = true;
    } catch {
      saved = false;
      setError("Dosha analysis is ready, but I could not save it to Prakriti history.");
    }

    const analysis = buildDoshaAnalysisMessage(quiz.answers, saved);
    setDoshaQuiz(null);
    setMessages((prev) => [
      ...prev,
      {
        id: `dosha-result-${Date.now()}`,
        role: "assistant",
        content: analysis,
        timestamp: new Date(),
      },
    ]);
    speak(analysis);
  }, [doshaQuiz, speak, withFreshToken]);

  const handleSend = useCallback(async (text: string, files?: File[]) => {
    const content = text.trim() || (files?.length ? "Please help me with the attached file(s)." : "");
    if (!content || isTyping) return;
    if (!files?.length && isDoshaAnalysisTrigger(content)) {
      startDoshaQuiz(content);
      return;
    }
    setError("");
    lastSendRef.current = { text: content, files };
    setIsTyping(true);
    setAgentSteps(predictedSteps(content, Boolean(files?.length)));
    const controller = new AbortController();
    setAbortController(controller);
    const optimisticId = `local-${Date.now()}`;
    const optimisticMessage: ChatMessage = {
      id: optimisticId,
      role: "user",
      content,
      timestamp: new Date(),
      sources: files?.map((file, index) => ({
        type: "attachment",
        upload_id: `${optimisticId}-${index}`,
        filename: file.name,
        mime_type: file.type,
        status: "uploading",
      })),
    };
    setMessages((prev) => [...prev, optimisticMessage]);
    try {
      const sessionId = activeSessionId || (await withFreshToken((freshToken) => createSession(freshToken)));
      let uploadIds: string[] | null = null;
      if (files?.length) {
        const uploaded = await withFreshToken((freshToken) => uploadFiles(sessionId, files, content, freshToken));
        uploadIds = uploaded.map((item) => item.id);
      }
      const chatBody = { content, language: null, upload_ids: uploadIds };
      const streamId = `stream-${Date.now()}`;
      let streamed = "";
      const reducedMotion =
        typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
      let streamSources: ChatMessage["sources"] = null;
      let bubbleShown = false;
      const showStream = (text: string) => {
        streamed = text;
        // Decide now: React runs the updater later, after this flag has flipped.
        const create = !bubbleShown;
        bubbleShown = true;
        const sources = streamSources;
        setMessages((prev) =>
          create
            ? [
                ...prev,
                { id: streamId, role: "assistant", content: text, timestamp: new Date(), sources, streaming: true },
              ]
            : prev.map((message) => (message.id === streamId ? { ...message, content: text, sources } : message))
        );
      };
      const applyDone = (done: ChatStreamDone) => {
        // Keep the optimistic/stream React keys so the bubbles are updated in place, not remounted.
        const realUser = { ...fromApiMessage(done.user_message), clientKey: optimisticId };
        const meta = { kind: done.kind, quality: done.quality, followups: done.followups, suggestions: done.suggestions, language: done.language };
        const realAssistant = { ...fromApiMessage(done.assistant_message), clientKey: streamId, meta };
        setMessages((prev) => [
          ...prev.filter((message) => message.id !== optimisticId && message.id !== streamId),
          realUser,
          realAssistant,
        ]);
        speak(realAssistant.content);
        if (done.steps?.length) setAgentSteps(done.steps);
        // No photos for refusals, small talk, crisis messages or answers with no grounding.
        if (shouldShowPhotos(meta)) loadUnsplashForMessage(content, realAssistant);
        if (done.session_title) {
          setSessions((prev) => prev.map((session) =>
            session.id === sessionId ? { ...session, title: done.session_title || session.title } : session
          ));
        }
      };

      // Releases text at a steady pace (ChatGPT-like) instead of in network-sized bursts.
      const smoother = new TokenSmoother((shown) => showStream(shown), { reducedMotion });
      let streamFailed: unknown = null;
      setAgentSteps([]);
      try {
        await withFreshToken((freshToken) =>
          streamChat(
            `/sessions/${sessionId}/chat/stream`,
            chatBody,
            freshToken,
            {
              onStep: (step) =>
                setAgentSteps((prev) => (prev.some((existing) => existing.key === step.key) ? prev : [...prev, step])),
              onSources: (sources) => {
                streamSources = sources;
                if (bubbleShown) showStream(streamed);
              },
              onToken: (text) => smoother.push(text),
              onReplace: (text) => smoother.replace(text),
              onDone: (done) => {
                smoother.flush();
                applyDone(done);
              },
            },
            controller.signal
          )
        );
      } catch (exc) {
        smoother.flush(); // show everything that already arrived, then stop
        if (exc instanceof DOMException && exc.name === "AbortError") {
          // Stop pressed: keep what already arrived (the server saves it too).
          setMessages((prev) => prev.map((message) => (message.id === streamId ? { ...message, streaming: false } : message)));
          throw exc;
        }
        streamFailed = exc;
      }

      if (streamFailed) {
        if (bubbleShown) {
          // Part of the answer is already on screen: keep it and report the failure.
          setMessages((prev) => prev.map((message) => (message.id === streamId ? { ...message, streaming: false } : message)));
          throw streamFailed;
        }
        // Nothing streamed (old server, proxy buffering, network): use the one-shot endpoint.
        setAgentSteps(predictedSteps(content, Boolean(files?.length)));
        const response = await withFreshToken((freshToken) =>
          postJson<ChatResponse>(`/sessions/${sessionId}/chat/`, chatBody, freshToken, controller.signal)
        );
        if (response.user_message && response.assistant_message) {
          const realUser = fromApiMessage(response.user_message as MessageItem);
          const realAssistant = fromApiMessage(response.assistant_message as MessageItem);
          setMessages((prev) => [
            ...prev.filter((message) => message.id !== optimisticId),
            realUser,
            realAssistant,
          ]);
          speak(realAssistant.content);
          if (response.steps?.length) setAgentSteps(response.steps);
          loadUnsplashForMessage(content, realAssistant);
        } else {
          await withFreshToken((freshToken) => loadMessages(sessionId, freshToken));
          speak(response.answer);
        }
        if (response.session_title) {
          setSessions((prev) => prev.map((session) =>
            session.id === sessionId ? { ...session, title: response.session_title || session.title } : session
          ));
        }
      }
      await withFreshToken((freshToken) => refreshSessions(freshToken));
    } catch (exc) {
      const keepsPartial = (id: string) => id.startsWith("stream-");
      setMessages((prev) =>
        prev.some((message) => keepsPartial(message.id))
          ? prev // a partial answer is on screen: keep the exchange together
          : prev.filter((message) => message.id !== optimisticId)
      );
      if (exc instanceof DOMException && exc.name === "AbortError") {
        setError("Response stopped.");
      } else {
        setError(friendlyError(exc));
      }
    } finally {
      setIsTyping(false);
      setAbortController(null);
      setAgentSteps([]);
    }
  }, [activeSessionId, isTyping, createSession, loadMessages, refreshSessions, speak, loadUnsplashForMessage, withFreshToken, friendlyError, startDoshaQuiz]);

  const handleSuggestionClick = useCallback((text: string) => {
    handleSend(text);
  }, [handleSend]);

  // Ask the most recent question again.
  const handleRegenerate = useCallback(() => {
    if (isTyping) return;
    const lastUser = [...messages].reverse().find((m) => m.role === "user");
    if (lastUser?.content) handleSend(lastUser.content);
  }, [handleSend, isTyping, messages]);

  const handleRetry = useCallback(() => {
    const last = lastSendRef.current;
    if (last && !isTyping) handleSend(last.text, last.files);
  }, [handleSend, isTyping]);

  // Esc stops a response in progress.
  useEffect(() => {
    if (!isTyping) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") handleStop();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [isTyping, handleStop]);

  // Auto-send herb query when navigating from plant detail page
  useEffect(() => {
    if (herbParam && isLoaded && isSignedIn && !herbSentRef.current && !isTyping && messages.length === 0) {
      herbSentRef.current = true;
      handleSend(`Tell me everything about ${herbParam} — its history, appearance, benefits, uses, and precautions.`);
    }
  }, [herbParam, isLoaded, isSignedIn, isTyping, messages.length, handleSend]);

  return (
    <div className="h-screen flex flex-col bg-background overflow-hidden">
      <ChatHeader
        sidebarOpen={sidebarOpen}
        onToggleSidebar={() => setSidebarOpen(!sidebarOpen)}
      />
      {error && (
        <div role="alert" className="relative z-40 flex items-center justify-between gap-3 bg-destructive/15 border-b border-destructive/30 px-4 py-2 text-sm text-red-200">
          <span>{error}</span>
          {lastSendRef.current && !isTyping && (
            <button type="button" onClick={handleRetry} className="shrink-0 rounded-md border border-red-300/30 px-2.5 py-1 text-xs hover:bg-red-300/10 transition-colors">
              Try again
            </button>
          )}
        </div>
      )}
      <div className="flex-1 flex overflow-hidden relative">
        <SandParticles />
        <ChatSidebar
          isOpen={sidebarOpen}
          sessions={sessions}
          activeSessionId={activeSessionId}
          onSelectSession={handleSelectSession}
          onNewChat={handleNewChat}
          onDeleteSession={handleDeleteSession}
          deletingSessionId={deletingSessionId}
        />
        <div className="flex-1 flex flex-col min-w-0">
          <ChatMessages
            messages={messages}
            isTyping={isTyping}
            token={token}
            agentSteps={agentSteps}
            photosByMessageId={photosByMessageId}
            doshaQuiz={doshaQuiz}
            onSuggestionClick={handleSuggestionClick}
            onRegenerate={handleRegenerate}
            onFollowup={handleSuggestionClick}
            onDoshaSelect={handleDoshaSelect}
            onDoshaNext={handleDoshaNext}
            onDoshaBack={handleDoshaBack}
            onDoshaCancel={handleDoshaCancel}
          />
          <ChatInput onSend={handleSend} onStop={handleStop} disabled={!isLoaded || !isSignedIn} isThinking={isTyping} lastAssistantText={liveReplyText} language={null} />
        </div>
      </div>
    </div>
  );
}

export default function ChatPage() {
  const { isLoaded, isSignedIn } = useAuth();
  if (!isLoaded) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-background text-sm text-muted-foreground">
        Loading...
      </div>
    );
  }
  if (!isSignedIn) {
    return <SignedOutPanel />;
  }
  return (
    <ChatApp />
  );
}
