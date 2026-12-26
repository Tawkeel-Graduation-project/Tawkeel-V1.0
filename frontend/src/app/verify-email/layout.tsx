import type { Metadata } from "next";

// The page reads a one-use token from its link: don't send the URL to other sites.
export const metadata: Metadata = { title: "تأكيد البريد الإلكتروني", referrer: "no-referrer" };

export default function Layout({ children }: LayoutProps<"/verify-email">) {
  return children;
}
