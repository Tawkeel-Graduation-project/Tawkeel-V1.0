"""Account emails, Arabic first with a short English line (SCRUM-562)."""

from __future__ import annotations

from html import escape

from services.email.sender import OutgoingEmail


def _greeting(full_name: str | None) -> str:
    name = (full_name or "").strip()
    return f"مرحباً {name}،" if name else "مرحباً،"


def _html(paragraphs: list[str], link: str, button: str, english: str) -> str:
    body = "".join(f"<p>{escape(p)}</p>" for p in paragraphs)
    safe_link = escape(link, quote=True)
    return (
        '<!doctype html><html lang="ar" dir="rtl"><body '
        'style="font-family:Tahoma,Arial,sans-serif;line-height:1.7;color:#1f2937">'
        f"{body}"
        f'<p><a href="{safe_link}" style="display:inline-block;padding:10px 18px;'
        'background:#1d4ed8;color:#ffffff;text-decoration:none;border-radius:6px">'
        f"{escape(button)}</a></p>"
        f'<p style="word-break:break-all;font-size:13px">{safe_link}</p>'
        '<hr><p dir="ltr" style="font-size:13px;color:#6b7280;text-align:left">'
        f"{escape(english)}</p></body></html>"
    )


def verification_email(
    *, to: str, full_name: str | None, link: str, ttl_hours: int
) -> OutgoingEmail:
    paragraphs = [
        _greeting(full_name),
        "شكراً لتسجيلك في توكيل. لتأكيد بريدك الإلكتروني افتح الرابط التالي:",
    ]
    after = [
        f"ينتهي هذا الرابط خلال {ttl_hours} ساعة ويمكن استخدامه مرة واحدة فقط.",
        "إذا لم تقم بإنشاء حساب في توكيل، يمكنك تجاهل هذه الرسالة.",
    ]
    english = (
        f"Confirm your Tawkeel email address with the link above. It expires in "
        f"{ttl_hours} hours. If you did not sign up, you can ignore this email."
    )
    text = "\n\n".join([*paragraphs, link, *after, "---", english])
    return OutgoingEmail(
        to=to,
        subject="تأكيد بريدك الإلكتروني - توكيل",
        text=text,
        html=_html([*paragraphs, *after], link, "تأكيد البريد الإلكتروني", english),
    )


def password_reset_email(
    *, to: str, full_name: str | None, link: str, ttl_minutes: int
) -> OutgoingEmail:
    paragraphs = [
        _greeting(full_name),
        "تلقينا طلباً لإعادة تعيين كلمة المرور لحسابك في توكيل. "
        "لاختيار كلمة مرور جديدة افتح الرابط التالي:",
    ]
    after = [
        f"ينتهي هذا الرابط خلال {ttl_minutes} دقيقة ويمكن استخدامه مرة واحدة فقط.",
        "إذا لم تطلب ذلك، تجاهل هذه الرسالة وستبقى كلمة مرورك كما هي.",
    ]
    english = (
        f"Reset your Tawkeel password with the link above. It expires in "
        f"{ttl_minutes} minutes and works once. If you did not ask for this, "
        "ignore this email and your password stays the same."
    )
    text = "\n\n".join([*paragraphs, link, *after, "---", english])
    return OutgoingEmail(
        to=to,
        subject="إعادة تعيين كلمة المرور - توكيل",
        text=text,
        html=_html([*paragraphs, *after], link, "إعادة تعيين كلمة المرور", english),
    )
