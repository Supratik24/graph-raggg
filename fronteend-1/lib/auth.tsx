"use client";

/**
 * Amazon Cognito authentication (user pool, e-mail + password, SRP).
 *
 * Token used for the API: the Cognito **ID token**, sent as
 * `Authorization: Bearer <idToken>`. The backend verifies its RS256 signature
 * against the pool's JWKS and checks issuer, expiry, `token_use=id` and
 * `aud == app client id` (it also accepts an access token).
 *
 * Tokens live in the browser's localStorage (managed by amazon-cognito-identity-js).
 * `getToken()` transparently refreshes an expired ID token with the refresh token.
 * Route protection is a client-side guard (see `useRequireAuth`): Next.js middleware
 * cannot read localStorage, and the API enforces auth on every request anyway.
 */

import {
  AuthenticationDetails,
  CognitoUser,
  CognitoUserAttribute,
  CognitoUserPool,
  type CognitoUserSession,
} from "amazon-cognito-identity-js";
import { useRouter } from "next/navigation";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

const USER_POOL_ID = process.env.NEXT_PUBLIC_COGNITO_USER_POOL_ID ?? "";
const CLIENT_ID = process.env.NEXT_PUBLIC_COGNITO_CLIENT_ID ?? "";

let _pool: CognitoUserPool | null = null;
function getPool(): CognitoUserPool | null {
  if (!USER_POOL_ID || !CLIENT_ID) return null;
  if (!_pool) _pool = new CognitoUserPool({ UserPoolId: USER_POOL_ID, ClientId: CLIENT_ID });
  return _pool;
}

export type AuthUser = { email: string; sub: string };

export type SignInResult = { status: "SIGNED_IN" } | { status: "NEW_PASSWORD_REQUIRED" };

/** Machine-readable Cognito error name (e.g. "UserNotConfirmedException"). */
export function authErrorCode(err: unknown): string {
  const e = err as { code?: string; name?: string } | null;
  return e?.code || e?.name || "";
}

/** Friendly, non-leaky message for a Cognito error. */
export function authErrorMessage(err: unknown): string {
  switch (authErrorCode(err)) {
    case "NotAuthorizedException":
    case "UserNotFoundException":
      return "Incorrect email or password.";
    case "UserNotConfirmedException":
      return "Please verify your email first. Enter the code we sent you.";
    case "UsernameExistsException":
      return "An account with this email already exists. Try signing in.";
    case "CodeMismatchException":
      return "That code is not correct. Check it and try again.";
    case "ExpiredCodeException":
      return "That code has expired. Request a new one.";
    case "InvalidPasswordException":
      return "Password must be at least 10 characters with upper and lower case letters and a number.";
    case "InvalidParameterException":
      return "Please check the details you entered.";
    case "LimitExceededException":
    case "TooManyRequestsException":
    case "TooManyFailedAttemptsException":
      return "Too many attempts. Please wait a few minutes and try again.";
    case "NetworkError":
      return "Network problem. Check your connection and try again.";
    case "NotConfigured":
      return "Sign-in is not configured for this deployment.";
    default:
      return "Something went wrong. Please try again.";
  }
}

function notConfigured(): Error {
  const e = new Error("not configured") as Error & { code: string };
  e.code = "NotConfigured";
  return e;
}

function newUser(email: string): CognitoUser {
  const pool = getPool();
  if (!pool) throw notConfigured();
  return new CognitoUser({ Username: email.trim().toLowerCase(), Pool: pool });
}

function readSession(): Promise<CognitoUserSession | null> {
  return new Promise((resolve) => {
    const pool = getPool();
    const user = pool?.getCurrentUser();
    if (!user) return resolve(null);
    // getSession refreshes an expired ID/access token using the refresh token.
    user.getSession((err: Error | null, session: CognitoUserSession | null) => {
      resolve(!err && session && session.isValid() ? session : null);
    });
  });
}

/**
 * Current ID token (refreshed if needed), or null when signed out.
 * Usable outside React (e.g. from lib code) as well as through `useAuth().getToken`.
 */
export async function getAuthToken(): Promise<string | null> {
  const session = await readSession();
  return session ? session.getIdToken().getJwtToken() : null;
}

function userFromSession(session: CognitoUserSession | null): AuthUser | null {
  if (!session) return null;
  const p = session.getIdToken().payload as Record<string, unknown>;
  return { email: String(p.email ?? ""), sub: String(p.sub ?? "") };
}

type AuthContextValue = {
  /** False until the stored session has been checked (avoids a signed-out flash). */
  isLoaded: boolean;
  isSignedIn: boolean;
  user: AuthUser | null;
  /** Fresh ID token for the API. The optional argument is accepted for call-site compatibility. */
  getToken: (options?: { skipCache?: boolean }) => Promise<string | null>;
  signIn: (email: string, password: string) => Promise<SignInResult>;
  completeNewPassword: (newPassword: string) => Promise<void>;
  signUp: (email: string, password: string) => Promise<void>;
  confirmSignUp: (email: string, code: string) => Promise<void>;
  resendCode: (email: string) => Promise<void>;
  forgotPassword: (email: string) => Promise<void>;
  confirmForgotPassword: (email: string, code: string, newPassword: string) => Promise<void>;
  signOut: () => void;
};

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [isLoaded, setIsLoaded] = useState(false);
  const [user, setUser] = useState<AuthUser | null>(null);
  // Held between signIn() and completeNewPassword() for admin-created accounts.
  const challengeUser = useRef<CognitoUser | null>(null);

  const refresh = useCallback(async () => {
    setUser(userFromSession(await readSession()));
    setIsLoaded(true);
  }, []);

  useEffect(() => {
    void refresh();
    // Sign in/out in another tab changes localStorage; keep this tab in sync.
    const onStorage = () => void refresh();
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [refresh]);

  const signIn = useCallback(
    (email: string, password: string) =>
      new Promise<SignInResult>((resolve, reject) => {
        let cu: CognitoUser;
        try {
          cu = newUser(email);
        } catch (e) {
          return reject(e);
        }
        cu.authenticateUser(
          new AuthenticationDetails({ Username: email.trim().toLowerCase(), Password: password }),
          {
            onSuccess: () => {
              void refresh().then(() => resolve({ status: "SIGNED_IN" }));
            },
            onFailure: reject,
            newPasswordRequired: () => {
              challengeUser.current = cu;
              resolve({ status: "NEW_PASSWORD_REQUIRED" });
            },
          },
        );
      }),
    [refresh],
  );

  const completeNewPassword = useCallback(
    (newPassword: string) =>
      new Promise<void>((resolve, reject) => {
        const cu = challengeUser.current;
        if (!cu) return reject(notConfigured());
        cu.completeNewPasswordChallenge(newPassword, {}, {
          onSuccess: () => {
            challengeUser.current = null;
            void refresh().then(() => resolve());
          },
          onFailure: reject,
        });
      }),
    [refresh],
  );

  const signUp = useCallback(
    (email: string, password: string) =>
      new Promise<void>((resolve, reject) => {
        const pool = getPool();
        if (!pool) return reject(notConfigured());
        const e = email.trim().toLowerCase();
        pool.signUp(e, password, [new CognitoUserAttribute({ Name: "email", Value: e })], [], (err) =>
          err ? reject(err) : resolve(),
        );
      }),
    [],
  );

  const confirmSignUp = useCallback(
    (email: string, code: string) =>
      new Promise<void>((resolve, reject) => {
        try {
          newUser(email).confirmRegistration(code.trim(), true, (err) => (err ? reject(err) : resolve()));
        } catch (e) {
          reject(e);
        }
      }),
    [],
  );

  const resendCode = useCallback(
    (email: string) =>
      new Promise<void>((resolve, reject) => {
        try {
          newUser(email).resendConfirmationCode((err) => (err ? reject(err) : resolve()));
        } catch (e) {
          reject(e);
        }
      }),
    [],
  );

  const forgotPassword = useCallback(
    (email: string) =>
      new Promise<void>((resolve, reject) => {
        try {
          newUser(email).forgotPassword({ onSuccess: () => resolve(), onFailure: reject });
        } catch (e) {
          reject(e);
        }
      }),
    [],
  );

  const confirmForgotPassword = useCallback(
    (email: string, code: string, newPassword: string) =>
      new Promise<void>((resolve, reject) => {
        try {
          newUser(email).confirmPassword(code.trim(), newPassword, {
            onSuccess: () => resolve(),
            onFailure: reject,
          });
        } catch (e) {
          reject(e);
        }
      }),
    [],
  );

  const signOut = useCallback(() => {
    // Revoke the refresh token server-side (best effort), and clear local tokens at once.
    const cu = getPool()?.getCurrentUser();
    if (cu) {
      cu.getSession((err: Error | null, session: CognitoUserSession | null) => {
        if (!err && session) cu.globalSignOut({ onSuccess: () => {}, onFailure: () => {} });
        cu.signOut();
      });
    }
    setUser(null);
  }, []);

  const value = useMemo<AuthContextValue>(
    () => ({
      isLoaded,
      isSignedIn: user !== null,
      user,
      getToken: () => getAuthToken(),
      signIn,
      completeNewPassword,
      signUp,
      confirmSignUp,
      resendCode,
      forgotPassword,
      confirmForgotPassword,
      signOut,
    }),
    [isLoaded, user, signIn, completeNewPassword, signUp, confirmSignUp, resendCode, forgotPassword, confirmForgotPassword, signOut],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used inside <AuthProvider>");
  return ctx;
}

/** Only same-site relative paths are allowed as a post-login redirect target. */
export function safeNextPath(next: string | null | undefined, fallback = "/chat"): string {
  return next && next.startsWith("/") && !next.startsWith("//") ? next : fallback;
}

/** Client-side route guard: redirects to /login?next=<current path> when signed out. */
export function useRequireAuth(): { isLoaded: boolean; isSignedIn: boolean } {
  const { isLoaded, isSignedIn } = useAuth();
  const router = useRouter();
  useEffect(() => {
    if (isLoaded && !isSignedIn) {
      const here = window.location.pathname + window.location.search;
      router.replace(`/login?next=${encodeURIComponent(here)}`);
    }
  }, [isLoaded, isSignedIn, router]);
  return { isLoaded, isSignedIn };
}
