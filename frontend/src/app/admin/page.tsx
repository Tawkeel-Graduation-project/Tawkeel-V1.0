import { redirect } from "next/navigation";

/** The admin home opens evaluation (SCRUM-439); verification review is in the sidebar (SCRUM-549). */
export default function AdminHome() {
  redirect("/admin/eval");
}
