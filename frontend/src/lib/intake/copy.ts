import type { IntakeErrorCode, IntakePhase } from "./api";

export const intakeErrorCopy: Record<IntakeErrorCode, string> = {
  no_answer: "يمكن طلب محامٍ بعد أن يجيب المساعد على سؤالك أولاً.",
  lawyer_unavailable: "هذا المحامي غير متاح حالياً. اختر محامياً آخر من القائمة.",
  invalid_summary:"تعذّر حفظ التعديلات: إحدى القيم غير صالحة أو أطول من المسموح. راجعها ثم أعد المحاولة.",
  unauthorized: "انتهت جلستك. يرجى تسجيل الدخول مرة أخرى ثم المحاولة.",
  forbidden: "ليس لديك صلاحية للوصول إلى هذا الطلب.",
  not_found: "لم يتم العثور على هذا الطلب.",
  conflict: "تم تحديث الطلب من مكان آخر. أعدنا تحميل آخر نسخة، يرجى المتابعة.",
  stale_consent: "تم تحديث نص الموافقة على المشاركة. اقرأ النص الجديد ووافق عليه مرة أخرى.",
  consent_required: "يجب الموافقة على الشروط المحدّثة أولاً. بعد الموافقة، أعد المحاولة.",
  network: "تعذّر الاتصال بالخادم. تحقّق من اتصالك بالإنترنت ثم أعد المحاولة.",
  unknown: "حدث خطأ غير متوقع أثناء بدء طلب المحامي. يرجى المحاولة مرة أخرى.",
};

export const intakePhaseLabel: Record<IntakePhase, string> = {
  INTAKE: "جمع معلومات القضية",
  SUMMARY_REVIEW: "مراجعة الملخص",
  APPROVED: "تمت الموافقة على الملخص",
};
