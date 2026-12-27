/** Admins are made by the team, never by sign-up (see `RegisterRole`). */
export type Role = "client" | "lawyer" | "admin";

/** The roles a person can choose when signing up. */
export type RegisterRole = Exclude<Role, "admin">;

export interface SessionUser {
  id: string;
  name: string;
  email: string;
  role: Role;
}

export const roleLabel: Record<Role, string> = {
  client: "عميل",
  lawyer: "محامٍ",
  admin: "الإدارة",
};

/** Where each role lands after sign-in. */
export const roleHome: Record<Role, string> = {
  client: "/client",
  lawyer: "/lawyer",
  admin: "/admin",
};
