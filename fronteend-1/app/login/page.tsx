"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState, type FormEvent } from "react";
import { ArrowRight, Leaf } from "lucide-react";

import { authErrorCode, authErrorMessage, safeNextPath, useAuth } from "@/lib/auth";

type Mode = "signIn" | "signUp" | "verify" | "forgot" | "reset" | "newPassword";

const TITLES: Record<Mode, [string, string]> = {
  signIn: ["Welcome back", "Continue your Ayurvedic journey"],
  signUp: ["Create your account", "Begin your Ayurvedic journey"],
  verify: ["Check your email", "Enter the verification code we sent you"],
  forgot: ["Reset your password", "We will email you a code"],
  reset: ["Choose a new password", "Enter the code from your email"],
  newPassword: ["Set a new password", "Your account needs a new password to continue"],
};

const inputClass =
  "w-full h-11 rounded-xl bg-white/5 border border-white/10 px-4 text-sm text-foreground placeholder:text-muted-foreground outline-none focus:border-ayur-gold/60 transition-colors";
const primaryClass =
  "w-full h-11 rounded-xl bg-ayur-gold text-background font-medium hover:bg-ayur-amber transition-colors disabled:opacity-60";
const linkClass = "text-ayur-gold hover:underline underline-offset-4";

export default function LoginPage() {
  const router = useRouter();
  const auth = useAuth();
  const [mode, setMode] = useState<Mode>("signIn");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const goToApp = () => {
    const next = new URLSearchParams(window.location.search).get("next");
    router.replace(safeNextPath(next));
  };

  useEffect(() => {
    if (auth.isLoaded && auth.isSignedIn) goToApp();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [auth.isLoaded, auth.isSignedIn]);

  if (!auth.isLoaded || auth.isSignedIn) {
    return (
      <div className="relative min-h-screen flex items-center justify-center overflow-hidden bg-background px-6 text-sm text-muted-foreground">
        Loading...
      </div>
    );
  }

  const switchMode = (m: Mode, message: string | null = null) => {
    setMode(m);
    setError(null);
    setNotice(message);
    setCode("");
    // Keep the password while a flow still needs it (verify -> auto sign-in, reset, new password).
    if (m === "signIn" || m === "forgot") setPassword("");
  };

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError(null);
    setNotice(null);
    try {
      await action();
    } catch (err) {
      if (authErrorCode(err) === "UserNotConfirmedException") {
        // Signed up earlier but never verified: send a fresh code and move on.
        try {
          await auth.resendCode(email);
        } catch {
          /* the message below still tells the user what to do */
        }
        switchMode("verify", "Your email is not verified yet. We sent you a new code.");
      } else {
        setError(authErrorMessage(err));
      }
    } finally {
      setBusy(false);
    }
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    void run(async () => {
      if (mode === "signIn") {
        const result = await auth.signIn(email, password);
        if (result.status === "NEW_PASSWORD_REQUIRED") switchMode("newPassword");
        // On SIGNED_IN the effect above redirects.
      } else if (mode === "signUp") {
        await auth.signUp(email, password);
        switchMode("verify", "Account created. Enter the code we emailed you.");
      } else if (mode === "verify") {
        await auth.confirmSignUp(email, code);
        // Sign in straight away when we still have the password they just chose.
        if (password) {
          await auth.signIn(email, password);
        } else {
          switchMode("signIn", "Email verified. You can sign in now.");
        }
      } else if (mode === "forgot") {
        await auth.forgotPassword(email);
        switchMode("reset", "If that email has an account, a code is on its way.");
      } else if (mode === "reset") {
        await auth.confirmForgotPassword(email, code, password);
        switchMode("signIn", "Password updated. Sign in with your new password.");
      } else if (mode === "newPassword") {
        await auth.completeNewPassword(password);
      }
    });
  }

  const [title, subtitle] = TITLES[mode];
  const needsPassword = mode === "signIn" || mode === "signUp" || mode === "reset" || mode === "newPassword";
  const needsCode = mode === "verify" || mode === "reset";
  const needsEmail = mode !== "newPassword";
  const submitLabel: Record<Mode, string> = {
    signIn: "Sign in",
    signUp: "Create account",
    verify: "Verify email",
    forgot: "Send code",
    reset: "Update password",
    newPassword: "Continue",
  };

  return (
    <div className="relative min-h-screen flex items-center justify-center overflow-hidden bg-background px-6">
      <Link href="/" className="absolute top-8 left-8 z-20 flex items-center gap-2 text-sm text-muted-foreground hover:text-foreground transition-colors">
        <ArrowRight className="w-4 h-4 rotate-180" />
        Back
      </Link>
      <div className="relative z-10 w-full max-w-md">
        <div className="text-center mb-8">
          <div className="inline-flex items-center justify-center w-16 h-16 rounded-2xl glass-card-strong mb-5">
            <Leaf className="w-8 h-8 text-ayur-gold" />
          </div>
          <h1 className="text-3xl font-display tracking-tight mb-2">{title}</h1>
          <p className="text-muted-foreground text-sm">{subtitle}</p>
        </div>

        <form onSubmit={onSubmit} className="glass-card-strong rounded-2xl p-6 space-y-4" noValidate>
          {notice && <p role="status" className="text-sm text-ayur-gold">{notice}</p>}
          {error && <p role="alert" className="text-sm text-red-400">{error}</p>}

          {needsEmail && (
            <input
              type="email"
              autoComplete="email"
              required
              placeholder="Email"
              aria-label="Email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              disabled={busy || mode === "verify" || mode === "reset"}
              className={inputClass}
            />
          )}
          {needsCode && (
            <input
              inputMode="numeric"
              autoComplete="one-time-code"
              required
              placeholder="6-digit code"
              aria-label="Verification code"
              value={code}
              onChange={(e) => setCode(e.target.value)}
              disabled={busy}
              className={inputClass}
            />
          )}
          {needsPassword && (
            <input
              type="password"
              autoComplete={mode === "signIn" ? "current-password" : "new-password"}
              required
              minLength={mode === "signIn" ? undefined : 10}
              placeholder={mode === "signIn" ? "Password" : "New password (10+ characters)"}
              aria-label="Password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              disabled={busy}
              className={inputClass}
            />
          )}

          <button type="submit" disabled={busy} className={primaryClass}>
            {busy ? "Please wait..." : submitLabel[mode]}
          </button>

          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
            {mode === "signIn" && (
              <>
                <button type="button" className={linkClass} onClick={() => switchMode("forgot")}>
                  Forgot password?
                </button>
                <button type="button" className={linkClass} onClick={() => switchMode("signUp")}>
                  Create an account
                </button>
              </>
            )}
            {mode === "signUp" && (
              <button type="button" className={linkClass} onClick={() => switchMode("signIn")}>
                I already have an account
              </button>
            )}
            {mode === "verify" && (
              <>
                <button
                  type="button"
                  className={linkClass}
                  disabled={busy}
                  onClick={() =>
                    void run(async () => {
                      await auth.resendCode(email);
                      setNotice("A new code is on its way.");
                    })
                  }
                >
                  Resend code
                </button>
                <button type="button" className={linkClass} onClick={() => switchMode("signIn")}>
                  Back to sign in
                </button>
              </>
            )}
            {(mode === "forgot" || mode === "reset") && (
              <button type="button" className={linkClass} onClick={() => switchMode("signIn")}>
                Back to sign in
              </button>
            )}
          </div>
        </form>
      </div>
    </div>
  );
}
