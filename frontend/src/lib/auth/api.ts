/**
 * Auth API used by the login / register screens.
 *
 * When NEXT_PUBLIC_API_URL is set, requests go to the FastAPI backend
 * (backend/app/auth):
 *
 *   POST {API}/auth/register  { email, password, full_name, role,
 *                              accept_terms: true, accept_privacy: true,
 *                              terms_version, privacy_version }
 *     201 -> user (no token)   409 -> email already registered, or
 *     { detail: { code: "stale_version" } } when the terms or privacy notice
 *     changed after the form loaded them (SCRUM-558/559)
 *   POST {API}/auth/login     { email, password }
 *     200 -> { access_token, token_type, expires_in }
 *     401 -> wrong email or password   422 -> not an email   429 -> too many tries
 *   GET  {API}/auth/me        (Bearer token) -> { id, email, full_name, role }
 *     (and consent_required, read by lib/legal/api.ts)
 *
 * Registering signs the user in right after. The backend signs in by email
 * only, so a phone number is refused there (the mock accepts both).
 *
 * Password hashing, token signing and expiry are the backend's job. Without
 * NEXT_PUBLIC_API_URL a browser-only mock answers instead, so the screens can
 * be demoed before the backend exists. The mock is NOT secure.
 */
import { errorCode } from "@/lib/legal/api";
import type { RegisterRole, SessionUser } from "./types";

export interface Session {
  user: SessionUser;
  token: string;
  /** Epoch ms after which the session is no longer valid. */
  expiresAt: number;
}

export interface RegisterInput {
  name: string;
  email: string;
  phone?: string;
  password: string;
  role: RegisterRole;
  /** The versions of the texts the user was shown and accepted (GET /legal/…). */
  termsVersion: string;
  privacyVersion: string;
}

export interface LoginInput {
  identifier: string;
  password: string;
}

export type AuthErrorCode =
  | "invalid_credentials"
  | "email_taken"
  | "invalid_email"
  | "phone_not_supported"
  | "rate_limited"
  | "stale_version"
  | "network"
  | "unknown";

export class AuthError extends Error {
  constructor(public code: AuthErrorCode) {
    super(code);
  }
}

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

export function register(input: RegisterInput): Promise<Session> {
  return API_URL ? real.register(input) : mock.register(input);
}

export function login(input: LoginInput): Promise<Session> {
  return API_URL ? real.login(input) : mock.login(input);
}

// --- real backend -----------------------------------------------------------
interface TokenResponse {
  access_token: string;
  expires_in: number;
}

interface UserResponse {
  id: string;
  email: string;
  full_name: string | null;
  role: string;
}

async function request(
  path: string,
  init: RequestInit,
  errors: Record<number, AuthErrorCode>,
): Promise<unknown> {
  let res: Response;
  try {
    res = await fetch(API_URL + path, {
      ...init,
      headers: { "Content-Type": "application/json", ...(init.headers ?? {}) },
    });
  } catch {
    throw new AuthError("network");
  }
  if (!res.ok) {
    if ((await errorCode(res)) === "stale_version") throw new AuthError("stale_version");
    throw new AuthError(errors[res.status] ?? "unknown");
  }
  return res.json();
}

const LOGIN_ERRORS: Record<number, AuthErrorCode> = {
  401: "invalid_credentials",
  // The email field failed validation: for a sign-in form, "wrong details".
  422: "invalid_credentials",
  429: "rate_limited",
};

const real = {
  async login({ identifier, password }: LoginInput): Promise<Session> {
    if (!identifier.includes("@")) throw new AuthError("phone_not_supported");
    const token = (await request(
      "/auth/login",
      { method: "POST", body: JSON.stringify({ email: identifier, password }) },
      LOGIN_ERRORS,
    )) as TokenResponse;
    const me = (await request(
      "/auth/me",
      { headers: { Authorization: `Bearer ${token.access_token}` } },
      { 401: "invalid_credentials" },
    )) as UserResponse;
    return {
      user: {
        id: me.id,
        name: me.full_name ?? me.email,
        email: me.email,
        role: me.role === "lawyer" || me.role === "admin" ? me.role : "client",
      },
      token: token.access_token,
      expiresAt: Date.now() + token.expires_in * 1000,
    };
  },

  async register(input: RegisterInput): Promise<Session> {
    await request(
      "/auth/register",
      {
        method: "POST",
        body: JSON.stringify({
          email: input.email,
          password: input.password,
          full_name: input.name,
          role: input.role,
          // Two separate, explicit consents (the form checks both boxes).
          accept_terms: true,
          accept_privacy: true,
          terms_version: input.termsVersion,
          privacy_version: input.privacyVersion,
        }),
      },
      // 422: the backend refused the address (strict email rules: no "_"
      // after @, no reserved domains such as .test). The form already checks
      // name and password, so a 422 here is about the email.
      { 409: "email_taken", 422: "invalid_email" },
    );
    return real.login({ identifier: input.email, password: input.password });
  },
};

// --- browser-only mock --------------------------------------------------------
const MOCK_USERS_KEY = "tawkeel.mockUsers";
const MOCK_SESSION_TTL_MS = 60 * 60 * 1000; // 1 hour, like a short-lived JWT

interface MockUserRecord extends SessionUser {
  phone?: string;
  salt: string;
  passwordHash: string;
}

/** Demo accounts, shown on the login screen while the mock is active. */
export const MOCK_DEMO_PASSWORD = "Tawkeel2026";
const demoSeed: (SessionUser & { phone?: string })[] = [
  { id: "u-client-1", name: "أحمد محمود", email: "client@example.com", phone: "01012345678", role: "client" },
  { id: "u-lawyer-1", name: "أ. سارة عبد الرحمن", email: "lawyer@example.com", role: "lawyer" },
];

async function sha256(text: string) {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(bytes), (b) => b.toString(16).padStart(2, "0")).join("");
}

async function hashPassword(password: string, salt: string) {
  return sha256(`${salt}:${password}`);
}

function readUsers(): MockUserRecord[] {
  try {
    return JSON.parse(window.localStorage.getItem(MOCK_USERS_KEY) ?? "[]") as MockUserRecord[];
  } catch {
    return [];
  }
}

function writeUsers(users: MockUserRecord[]) {
  try {
    window.localStorage.setItem(MOCK_USERS_KEY, JSON.stringify(users));
  } catch {
    /* storage unavailable — accounts last for this page only */
  }
}

async function allUsers(): Promise<MockUserRecord[]> {
  const users = readUsers();
  for (const seed of demoSeed) {
    if (users.some((u) => u.email === seed.email)) continue;
    const salt = crypto.randomUUID();
    users.push({ ...seed, salt, passwordHash: await hashPassword(MOCK_DEMO_PASSWORD, salt) });
  }
  return users;
}

function toSession({ id, name, email, role }: MockUserRecord): Session {
  return { user: { id, name, email, role }, token: `mock.${crypto.randomUUID()}`, expiresAt: Date.now() + MOCK_SESSION_TTL_MS };
}

const delay = () => new Promise((r) => setTimeout(r, 500));

const mock = {
  async register(input: RegisterInput): Promise<Session> {
    await delay();
    const users = await allUsers();
    const email = input.email.toLowerCase();
    if (users.some((u) => u.email === email)) throw new AuthError("email_taken");
    const salt = crypto.randomUUID();
    const record: MockUserRecord = {
      id: `u-${crypto.randomUUID()}`,
      name: input.name,
      email,
      phone: input.phone,
      role: input.role,
      salt,
      passwordHash: await hashPassword(input.password, salt),
    };
    writeUsers([...users, record]);
    return toSession(record);
  },

  async login({ identifier, password }: LoginInput): Promise<Session> {
    await delay();
    const users = await allUsers();
    writeUsers(users);
    const id = identifier.toLowerCase();
    const user = users.find((u) => u.email === id || (u.phone && u.phone === id));
    // Same error whether the account is missing or the password is wrong.
    if (!user || (await hashPassword(password, user.salt)) !== user.passwordHash) {
      throw new AuthError("invalid_credentials");
    }
    return toSession(user);
  },
};
