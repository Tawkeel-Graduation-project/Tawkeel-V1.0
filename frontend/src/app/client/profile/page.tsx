import type { Metadata } from "next";
import { pageTitle } from "@/components/placeholder-page";
import { AccountSettings } from "@/components/account/account-settings";

export const metadata: Metadata = { title: pageTitle("client", "/client/profile") };

export default function Page() {
  return <AccountSettings />;
}
