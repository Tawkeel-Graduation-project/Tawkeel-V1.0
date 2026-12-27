/**
 * The signed-in lawyer's own profile (SCRUM-351, backend SCRUM-350, PRD L2).
 *
 * With NEXT_PUBLIC_API_URL set:
 *
 *   GET   {API}/lawyer/profile   -> the profile
 *   PATCH {API}/lawyer/profile   { changed fields only } -> the whole profile
 *     422 -> a value the server refuses (e.g. lowest fee above highest fee)
 *     409 -> the name or bar card number while the verification is pending
 *            or approved: the admin checked the ID against them (SCRUM-548)
 *
 * Signing up as a lawyer creates an empty, unverified profile; the first save
 * fills it in. Only an admin sets `verified`, and only once the name, niches
 * and city are filled. The form never sends `verified`.
 *
 * Without a backend (practice mode) the profile lives in memory only and is
 * gone after a reload.
 */

import { NICHE_LABELS } from "@/lib/intake/fields";
import { noticeConsentRequired } from "@/lib/legal/api";

export interface LawyerProfile {
  id: string;
  fullName: string | null;
  niches: string[];
  city: string | null;
  feeMin: number | null;
  feeMax: number | null;
  yearsExperience: number | null;
  bio: string | null;
  verified: boolean;
  /** Checked by the admin against the bar card image (SCRUM-546). */
  barCardNumber: string | null;
}

/** Fields the lawyer can change. `null` clears an optional field. */
export interface ProfileChanges {
  fullName?: string;
  niches?: string[];
  city?: string | null;
  feeMin?: number | null;
  feeMax?: number | null;
  yearsExperience?: number | null;
  bio?: string | null;
  barCardNumber?: string | null;
}

// Same limits as the API (services/lawyers/profile.py).
export const PROFILE_LIMITS = {
  nameMin: 2,
  nameMax: 200,
  cityMax: 200,
  bioMax: 2000,
  yearsMax: 70,
  feeMax: 2_147_483_647,
  nichesMax: 10,
  barCardMax: 64,
} as const;

/** Niches a lawyer can pick: the intake's list without "غير محدد". */
export const SELECTABLE_NICHES: { key: string; label: string }[] = Object.entries(NICHE_LABELS)
  .filter(([key]) => key !== "unsure")
  .map(([key, label]) => ({ key, label }));

/** An admin can't verify the profile while one of these is empty. */
export function missingForVerification(p: Pick<LawyerProfile, "fullName" | "niches" | "city">): string[] {
  const missing: string[] = [];
  if (!p.fullName?.trim()) missing.push("الاسم");
  if (p.niches.length === 0) missing.push("التخصصات");
  if (!p.city?.trim()) missing.push("المدينة");
  return missing;
}

export type ProfileErrorCode =
  | "unauthorized"
  | "no_profile"
  | "invalid"
  | "locked"
  | "consent_required"
  | "network"
  | "unknown";

export class ProfileApiError extends Error {
  constructor(public code: ProfileErrorCode) {
    super(code);
  }
}

export const profileErrorCopy: Record<ProfileErrorCode, string> = {
  unauthorized: "انتهت جلستك. يرجى تسجيل الدخول مرة أخرى.",
  no_profile: "لا يوجد ملف محامٍ مرتبط بحسابك. تواصل مع فريق توكيل.",
  invalid: "لم يقبل الخادم بعض القيم. راجع الحقول ثم أعد الحفظ.",
  locked: "لا يمكن تغيير الاسم أو رقم القيد أثناء مراجعة مستنداتك أو بعد توثيقها.",
  consent_required: "يجب الموافقة على الشروط المحدّثة أولاً. بعد الموافقة، أعد المحاولة.",
  network: "تعذّر الاتصال بالخادم. تحقّق من اتصالك بالإنترنت ثم أعد المحاولة.",
  unknown: "حدث خطأ غير متوقع. يرجى المحاولة مرة أخرى.",
};

const API_URL = process.env.NEXT_PUBLIC_API_URL?.replace(/\/$/, "");

interface ProfileResponse {
  id: string;
  full_name: string | null;
  niches: string[];
  city: string | null;
  fee_min: number | null;
  fee_max: number | null;
  years_experience: number | null;
  bio: string | null;
  verified: boolean;
  bar_card_number?: string | null;
}

function fromResponse(data: ProfileResponse): LawyerProfile {
  return {
    id: data.id,
    fullName: data.full_name,
    niches: data.niches ?? [],
    city: data.city,
    feeMin: data.fee_min,
    feeMax: data.fee_max,
    yearsExperience: data.years_experience,
    bio: data.bio,
    verified: data.verified,
    barCardNumber: data.bar_card_number ?? null,
  };
}

function toBody(changes: ProfileChanges): Record<string, unknown> {
  const body: Record<string, unknown> = {};
  if (changes.fullName !== undefined) body.full_name = changes.fullName;
  if (changes.niches !== undefined) body.niches = changes.niches;
  if (changes.city !== undefined) body.city = changes.city;
  if (changes.feeMin !== undefined) body.fee_min = changes.feeMin;
  if (changes.feeMax !== undefined) body.fee_max = changes.feeMax;
  if (changes.yearsExperience !== undefined) body.years_experience = changes.yearsExperience;
  if (changes.bio !== undefined) body.bio = changes.bio;
  if (changes.barCardNumber !== undefined) body.bar_card_number = changes.barCardNumber;
  return body;
}

async function call(token: string | null, init: { method: "GET" | "PATCH"; body?: unknown }) {
  let res: Response;
  try {
    res = await fetch(`${API_URL}/lawyer/profile`, {
      method: init.method,
      cache: "no-store",
      headers: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}) },
      ...(init.body === undefined ? {} : { body: JSON.stringify(init.body) }),
    });
  } catch {
    throw new ProfileApiError("network");
  }
  if (!res.ok) {
    if (await noticeConsentRequired(res)) throw new ProfileApiError("consent_required");
    const codes: Record<number, ProfileErrorCode> = {
      401: "unauthorized",
      404: "no_profile",
      409: "locked",
      422: "invalid",
    };
    throw new ProfileApiError(codes[res.status] ?? "unknown");
  }
  return fromResponse((await res.json()) as ProfileResponse);
}

// --- practice mode -------------------------------------------------------------

const delay = () => new Promise((r) => setTimeout(r, 300));

let practiceProfile: LawyerProfile = {
  id: "practice-lawyer",
  fullName: "أ. محامٍ تجريبي",
  niches: ["labor"],
  city: null,
  feeMin: null,
  feeMax: null,
  yearsExperience: null,
  bio: null,
  verified: false,
  barCardNumber: null,
};

function applyChanges(profile: LawyerProfile, changes: ProfileChanges): LawyerProfile {
  const next = { ...profile };
  for (const [key, value] of Object.entries(changes)) {
    if (value !== undefined) (next as Record<string, unknown>)[key] = value;
  }
  return next;
}

// --- public API ----------------------------------------------------------------

export async function getLawyerProfile(token: string | null): Promise<LawyerProfile> {
  if (!API_URL) {
    await delay();
    return { ...practiceProfile, niches: [...practiceProfile.niches] };
  }
  return call(token, { method: "GET" });
}

/** Send only what changed; returns the saved profile. */
export async function updateLawyerProfile(token: string | null, changes: ProfileChanges): Promise<LawyerProfile> {
  if (!API_URL) {
    await delay();
    practiceProfile = applyChanges(practiceProfile, changes);
    return { ...practiceProfile, niches: [...practiceProfile.niches] };
  }
  return call(token, { method: "PATCH", body: toBody(changes) });
}
