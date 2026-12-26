import type { Metadata } from "next";

export const metadata: Metadata = { title: "نسيت كلمة المرور" };

export default function Layout({ children }: LayoutProps<"/forgot-password">) {
  return children;
}
