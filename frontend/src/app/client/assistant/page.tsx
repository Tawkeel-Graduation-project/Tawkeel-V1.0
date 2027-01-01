import type { Metadata } from "next";
import { ClientChat } from "@/components/chat/client-chat";

export const metadata: Metadata = {
  title: "المساعد القانوني",
  description: "اسأل سؤالًا قانونيًا واحصل على إجابة موثّقة بالنصوص والتشريعات المصرية",
};

export default function AssistantPage() {
  return <ClientChat />;
}
