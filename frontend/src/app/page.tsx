import type { Metadata } from "next";
import { LandingPage } from "@/components/landing/landing-page";
import { SignedInRedirect } from "@/components/landing/signed-in-redirect";

export const metadata: Metadata = {
  title: { absolute: "توكيل | من سؤالك القانوني إلى المحامي المناسب" },
  description:
    "توكيل مساعد قانوني للقانون المصري: إجابات تذكر مصدرها، وملخص لمشكلتك يصل إلى محامٍ متخصص بعد موافقتك.",
};

/** Site root: the public landing page; signed-in users are sent to their home. */
export default function IndexPage() {
  return (
    <>
      <SignedInRedirect />
      <LandingPage />
    </>
  );
}
