import { redirect } from "next/navigation";

/** The admin area has one screen for now: evaluation (SCRUM-439). */
export default function AdminHome() {
  redirect("/admin/eval");
}
