"""Rule-based PII detector for outbound LLM redaction (SCRUM-481, SCRUM-483).

Implements ``services.llm.redaction.detector.Detector`` for Egyptian
national IDs, mobile and landline phone numbers, emails, addresses,
car plates, and named persons.
"""

from __future__ import annotations

import bisect
import re

from services.llm.redaction.detector import Span
from services.llm.redaction.labels import EntityType
from services.llm.redaction.normalize import to_ascii_digits

_AR_LETTER = r"\u0621-\u063F\u0641-\u064A"
_ARABIC_FOLD = str.maketrans(
    {"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي"}
)


def _fold_word(word: str) -> str:
    return word.translate(_ARABIC_FOLD).casefold()


# Egyptian National ID: 14 digits starting with 2 (1900s) or 3 (2000s),
# YY MM (01-12) DD (01-31) GG (01-35 or 88) + 5 digits.
_NATIONAL_ID_RE = re.compile(
    r"(?<!\d)"
    r"[23]\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"
    r"(?:0[1-9]|[12]\d|3[0-5]|88)\d{5}"
    r"(?!\d)"
)

# Egyptian mobile numbers (010/011/012/015 + 8 digits, optional +20/0020/020/20)
# and landlines (02 + 8 digits, 03/013/04x/05x/06x/08x/09x + 7 digits,
# optional +20/0020/020 or parenthesized area code like (02)).
_PHONE_DELIM = r"[ \t\u00a0.\-/]?"
_MOBILE_PHONE_RE = (
    rf"(?:(?:\+|00|0)?20{_PHONE_DELIM})?0?1[0125](?:{_PHONE_DELIM}\d){{8}}"
)
_LANDLINE_CC = rf"(?:(?:\+|00|0)20{_PHONE_DELIM}|20[ \t\u00a0.\-/])"
_LANDLINE_AREA_8 = r"(?:2|\(0?2\))"
_LANDLINE_AREA_7 = r"(?:3|13|[45689]\d|\(0?(?:3|13|[45689]\d)\))"
_LANDLINE_PHONE_RE = (
    rf"(?:(?:{_LANDLINE_CC}0?|0)"
    rf"(?:{_LANDLINE_AREA_8}(?:{_PHONE_DELIM}\d){{8}}"
    rf"|{_LANDLINE_AREA_7}(?:{_PHONE_DELIM}\d){{7}})"
    rf"|\(02\){_PHONE_DELIM}\d{{4}}{_PHONE_DELIM}\d{{4}}"
    rf"|\(02\){_PHONE_DELIM}\d{{8}}"
    rf"|\(0(?:3|13|[45689]\d)\){_PHONE_DELIM}(?:\d{{3}}{_PHONE_DELIM}\d{{4}}|\d{{7}}))"
)
# Apply the ":\d" time guard ONLY to landlines so "01012345678:10" still matches.
_PHONE_RE = re.compile(
    rf"(?<!\d)(?:{_MOBILE_PHONE_RE}(?!\d)|{_LANDLINE_PHONE_RE}(?!(?:\d|:\d)))"
)
_DATE_FULL_RE = re.compile(
    r"^(?:0?[1-9]|[12]\d|3[01])[./\-](?:0?[1-9]|1[0-2])[./\-](?:19|20)\d{2}\b"
)
_DATE_TAIL_RE = re.compile(r"^(?:0?[1-9]|1[0-2])[./\-](?:19|20)\d{2}\b")
_DAY_PREFIX_RE = re.compile(r"(?<!\d)(?:0?[1-9]|[12]\d|3[01])[./\-]$")

_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9._%+-])"
)

# Egyptian license plates: 2-3 Arabic letters separated by spaces/delimiters
# or invisible bidi/zero-width chars + 3-4 digits (tatweel \u0640 excluded),
# plus compact 2-3 letters directly following an explicit vehicle/plate cue.
_PLATE_INV = (
    r"[\u064b-\u065f\u0670\u200b-\u200f\u061c\ufeff\u202a-\u202e\u2066-\u2069]*"
)
_PLATE_INV_ONLY = r"[\u200b-\u200f\u061c\ufeff\u202a-\u202e\u2066-\u2069]+"
_PLATE_WS = r"[ \t\u00a0\-/\r\n]+"
_PLATE_SEP = rf"(?:{_PLATE_INV}{_PLATE_WS}{_PLATE_INV}|{_PLATE_INV_ONLY})"
_CAR_PLATE_RE = re.compile(
    rf"(?:(?<![^\W_])|(?<=(?<![^\W_])و)|(?<=(?<![^\W_])ف)(?!ي(?![{_AR_LETTER}])))"
    rf"[{_AR_LETTER}](?:{_PLATE_SEP}[{_AR_LETTER}]){{1,2}}"
    rf"{_PLATE_INV}(?:{_PLATE_WS}{_PLATE_INV})?\d{{3,4}}(?!\d)"
)
_LEGAL_REF_BEFORE_PLATE_RE = re.compile(
    r"(?<!\w)(?:ال)?(?:ماد[ةه]|بند|فقر[ةه]|قسم|جدول|ملحق|شرط|فصل|باب)[ \t\u00a0:]*$"
)
_CAR_PLATE_CUE_RE = re.compile(
    r"(?<!\w)(?:رقم[ \t\u00a0]{1,16})?"
    r"(?:(?:ال)?لوح[ةه]|(?:ال)?نمر[ةه]|عربيت[يى]|(?:ال)?عربي[ةه]"
    r"|سيارت[يى]|(?:ال)?سيار[ةه]|(?:ال)?ميكروباص)"
    r"(?:[ \t\u00a0]{1,16}رقم)?"
    r"(?:[ \t\u00a0]{1,16}|[ \t\u00a0]{0,16}:[ \t\u00a0]{0,16})"
    r"(?P<plate>(?!(?:رقم|عام|سنة|سنه|نوع|لون|موديل|طراز|أجرة|اجرة"
    r"|نقل|جيب|دفع|خط|فان|ربع|نص|في|من|على|عن|كل|ده|دي|له|مع|بس|مش|حد|بها|او|أو|لا|ما"
    r"|كيا|لادا|فورد|فيات|اوبل|أوبل|بايك|شيري|ميني|اودي|أودي|بولو|جولف|صني|جاك"
    r"|منذ|قبل|بعد|حتى|حتي|خلال|نحو|حول|فوق|تحت|بين|عند|لدى|لدي|الى|إلى"
    r"|بلا|دون|غير|سوى|سوي|نفس|ذات|بعض|عدة|عده|جديد|قديم|ملاكي|تاكسي|خاص"
    r"|عقد|بيع|شراء|ثمن|سعر|قسط|مبلغ|الف|ألف|جنيه|شهر|يوم|عمل|شغل|مصر|اسم"
    r"|بي|ام|جي)"
    rf"(?![{_AR_LETTER}]))"
    rf"[{_AR_LETTER}]{{2,3}}[ \t\u00a0]{{0,8}}\d{{3,4}}(?!\d))"
)

# Neutralize idioms containing "طريق" ("عن طريق" = via, "سلوك طريق" = pursue a path)
# with equal-length Arabic semicolons so offsets stay 1-to-1 and any preceding
# address terminates cleanly before the idiom.
_AN_TAREEQ_RE = re.compile(r"(?<!\w)(?:[وف]?عن|سلوك)[ \t\u00a0]+طريق(?!\w)")

# Egyptian street / building / district address phrases.
# Requires a word boundary so words ending in "ش" (e.g. "معاش") never match,
# while still matching "ش " / "ش. " / "ش.النصر", leading building numbers,
# digit-leading street names ("شارع 26 يوليو", "شارع 9"), "قرية", "حى", and
# "المنطقة". Comma- and newline-separated continuations are appended in Python.
_ADDRESS_STOP_RE = re.compile(
    r"(?<!\w)(?:وهاتف|وهاتفي|هاتفي|هاتف(?=[ \t\u00a0]*[:\d])"
    r"|وبريد|وبريدي|بريدي|بريد(?=[ \t\u00a0]*[:@]|[ \t\u00a0]+[إا]لكتروني)"
    r"|ورقم|ورقمي|رقمي|والرقم|والبريد|والهاتف"
    r"|وإيميلي|وايميلي|وعنواني|وعنوانه|عنواني|عنوانه|والعنوان"
    r"|واسمي|اسمي|إسمي|وتليفوني|تليفوني)(?!\w)"
)
_ADDRESS_KW_RE = re.compile(
    r"(?<!\w)"
    r"(?:(?P<num>\d{1,5})[ \t\u00a0]+)?"
    r"(?P<kw>شارع|ش\.|ش|طريق|ميدان|ح[يى]|قرية|قريه|عمارة|عماره|برج|المنطقة|المنطقه)"
    rf"(?:[ \t\u00a0]*\r?\n[ \t\u00a0]*|[ \t\u00a0]+"
    rf"|(?<=ش\.)(?!(?:م|ذ)\.(?:[^\w]|$|[{_AR_LETTER}])))"
)
_ABBR_DOT_RE = re.compile(rf"(?<![{_AR_LETTER}A-Za-z])(?:د|م|أ|Dr|Mr|Ms|St)\.$")

_GENERIC_ADDRESS_HEADS: dict[str, frozenset[str]] = {
    "شارع": frozenset(
        {
            "تجاري",
            "رئيسي",
            "عام",
            "فرعي",
            "جانبي",
            "مظلم",
            "واحد",
            "اخر",
            "تاني",
            "ثاني",
        }
    ),
    "ش": frozenset(
        {
            "تجاري",
            "رئيسي",
            "عام",
            "فرعي",
            "جانبي",
            "مظلم",
            "واحد",
            "اخر",
            "تاني",
            "ثاني",
        }
    ),
    "ش.": frozenset(
        {
            "تجاري",
            "رئيسي",
            "عام",
            "فرعي",
            "جانبي",
            "مظلم",
            "واحد",
            "اخر",
            "تاني",
            "ثاني",
        }
    ),
    "حي": frozenset(
        {
            "تاني",
            "ثاني",
            "اخر",
            "جديد",
            "قديم",
            "تجاري",
            "سكني",
            "شعبي",
            "راقي",
            "واحد",
        }
    ),
    "برج": frozenset(
        {
            "المراقبه",
            "مراقبه",
            "الكهرباء",
            "كهرباء",
            "الاشاره",
            "اشاره",
            "الاتصالات",
            "اتصالات",
            "التحكم",
            "تحكم",
            "التبريد",
            "تبريد",
            "الارسال",
            "ارسال",
            "المياه",
            "مياه",
            "الحراسه",
            "حراسه",
        }
    ),
    "طريق": frozenset(
        {
            "عام",
            "سريع",
            "قانوني",
            "صحيح",
            "غير",
            "اخر",
            "واحد",
            "مباشر",
            "الخطا",
            "العمل",
            "التعويض",
            "التفاوض",
            "التقاضي",
            "الطعن",
            "التسويه",
            "التحكيم",
            "التاديب",
            "القانون",
        }
    ),
    "المنطقه": frozenset(
        {
            "الحره",
            "الاقتصاديه",
            "الصناعيه",
            "الحدوديه",
            "الجمركيه",
            "المحدده",
            "المخصصه",
            "الجغرافيه",
        }
    ),
}

_ADDRESS_CONT_QUALIFIERS: frozenset[str] = frozenset(
    {
        "الدور",
        "دور",
        "شقه",
        "عماره",
        "مبني",
        "قطعه",
        "بلوك",
        "وحده",
        "مكتب",
        "محل",
        "مصنع",
        "فيلا",
        "برج",
        "مركز",
        "مدينه",
        "قريه",
        "حي",
        "قسم",
        "منطقه",
        "محافظه",
        "شارع",
        "ش",
        "ميدان",
        "كورنيش",
        "طريق",
        "ناصيه",
        "حدائق",
        "كفر",
        "ميت",
        "ابو",
        "منشاه",
        "بولاق",
        "زهراء",
        "جنب",
        "بجنب",
        "امام",
        "بجوار",
        "خلف",
        "قرب",
        "مقابل",
        "تقاطع",
        "رقم",
        "الحي",
        "عزبه",
        "العزبه",
        "مساكن",
        "المساكن",
        "كومباوند",
        "كمبوند",
        "التجمع",
        "تجمع",
        "الشقه",
        "العماره",
        "البرج",
        "المنطقه",
        "المدينه",
        "القريه",
        "الشارع",
        "المركز",
        "القسم",
        "المحافظه",
        "مجاوره",
        "المجاوره",
        "القطاع",
        "قطاع",
        "المرحله",
        "مرحله",
        "القطعه",
        "البلوك",
        "العقار",
        "عقار",
    }
)
_AR_ORDINALS: frozenset[str] = frozenset(
    {
        "الاولي",
        "الاول",
        "الثانيه",
        "الثاني",
        "التانيه",
        "التاني",
        "الثالثه",
        "الثالث",
        "التالته",
        "التالت",
        "الرابعه",
        "الرابع",
        "الخامسه",
        "الخامس",
        "السادسه",
        "السادس",
        "السابعه",
        "السابع",
        "الثامنه",
        "الثامن",
        "التامنه",
        "التامن",
        "التاسعه",
        "التاسع",
        "العاشره",
        "العاشر",
        "الحاديه",
    }
)
_NON_ADDR_BRIDGE_STARTS: frozenset[str] = frozenset(
    {
        "هل",
        "عايز",
        "عايزه",
        "محتاج",
        "محتاجه",
        "انا",
        "وانا",
        "اللي",
        "مش",
        "لا",
        "لم",
        "لن",
        "لكن",
        "ولكن",
        "بس",
        "عشان",
    }
)

_EGYPT_PLACES: frozenset[str] = frozenset(
    {
        "القاهره",
        "الجيزه",
        "الاسكندريه",
        "الاسكندرية",
        "القليوبيه",
        "الغربيه",
        "الدقهليه",
        "الشرقيه",
        "المنوفيه",
        "البحيره",
        "كفر الشيخ",
        "دمياط",
        "بورسعيد",
        "الاسماعيليه",
        "السويس",
        "الفيوم",
        "بني سويف",
        "المنيا",
        "اسيوط",
        "سوهاج",
        "قنا",
        "الاقصر",
        "اسوان",
        "البحر الاحمر",
        "مطروح",
        "الوادي الجديد",
        "شمال سيناء",
        "جنوب سيناء",
        "المعادي",
        "الزمالك",
        "الدقي",
        "المهندسين",
        "مصر الجديده",
        "مدينه نصر",
        "حلوان",
        "شبرا",
        "الهرم",
        "فيصل",
        "امبابه",
        "العجوزه",
        "العباسيه",
        "جاردن سيتي",
        "وسط البلد",
        "التجمع",
        "التجمع الاول",
        "التجمع الثالث",
        "التجمع الخامس",
        "القاهره الجديده",
        "الشيخ زايد",
        "اكتوبر",
        "6 اكتوبر",
        "السادس من اكتوبر",
        "العاشر من رمضان",
        "الشروق",
        "العبور",
        "بدر",
        "الرحاب",
        "مدينتي",
        "حدائق القبه",
        "المقطم",
        "القطاميه",
        "زهراء المعادي",
        "بولاق",
        "بولاق الدكرور",
        "الزاويه الحمراء",
        "روض الفرج",
        "حدائق الاهرام",
        "شبرا الخيمه",
        "ميت غمر",
        "كفر الدوار",
        "ابو كبير",
        "بلبيس",
        "عين شمس",
        "المطريه",
        "المرج",
        "دار السلام",
        "البساتين",
        "السيده زينب",
        "مصر القديمه",
        "طنطا",
        "المحله",
        "المحله الكبري",
        "المنصوره",
        "الزقازيق",
        "بنها",
        "شبين الكوم",
        "دمنهور",
        "الغردقه",
        "شرم الشيخ",
        "سموحه",
        "جليم",
        "ميامي",
        "سيدي جابر",
        "ستانلي",
        "لوران",
        "المنتزه",
        "العجمي",
        "سيدي بشر",
    }
)
_FOLDED_EGYPT_PLACES: frozenset[str] = frozenset(_fold_word(p) for p in _EGYPT_PLACES)
_CONT_SEP_RE = re.compile(r"(?:[،,][ \t\u00a0]*|\r?\n[ \t\u00a0]*)")
_WORD_TOKEN = rf"[A-Za-z{_AR_LETTER}]{{2,}}"
_NAME_CAPTURE = rf"(?P<name>{_WORD_TOKEN}(?:[ \t\u00a0]+{_WORD_TOKEN}){{0,4}})"
_SEP = (
    r"(?:[ \t\u00a0]*/[ \t\u00a0]*(?:\r?\n[ \t\u00a0]*)?"
    r"|[ \t\u00a0]*:[ \t\u00a0]*(?:\r?\n[ \t\u00a0]*)?"
    r"|[ \t\u00a0]+)"
)

_HONORIFIC_PERSON_RE = re.compile(
    r"(?<!\w)[وف]?"
    r"(?:السيدة|السيده|السيد|الأستاذة|الأستاذه|الأستاذ|الاستاذة|الاستاذه|الاستاذ"
    r"|الحاجة|الحاجه|الحاج|الدكتورة|الدكتوره|الدكتور|المهندسة|المهندسه|المهندس"
    r"|أ\.|د\.|م\.|Mr\.?|Mrs\.?|Ms\.?|Dr\.?)"
    rf"{_SEP}(?={_NAME_CAPTURE})"
)
# Distinguish "الحاجة" (Hajja) from the legal idiom "دعت/دون الحاجة إلى/لذلك".
_HAJJA_PRE_RE = re.compile(r"(?:دعت|دون|لعدم)[ \t\u00a0]+$")
_HAJJA_POST_RE = re.compile(
    r"^(?:إلى|الى|لذلك|له|لها|لهم|لوجود|لاستمرار|لتمديد|لتحديد|لتقديم"
    r"|لإصلاح|لاصلاح|لمراجعة|لتعديل|لتنفيذ|لتوقيع|يمكن)(?!\w)"
)

_ROLE_PERSON_RE = re.compile(
    r"(?<!\w)[وفل]?"
    r"(?:اسم[ \t\u00a0]+الموكل|الموكلة|الموكله|الموكل"
    r"|المدعى[ \t\u00a0]+عليه|المدعي[ \t\u00a0]+عليه"
    r"|المدعى[ \t\u00a0]+عليها|المدعي[ \t\u00a0]+عليها"
    r"|المدعي[ \t\u00a0]+بالحق[ \t\u00a0]+المدني|المدعية|المدعيه|المدعي"
    r"|المتهمة|المتهمه|المتهم|الشاهدة|الشاهده|الشاهد"
    r"|(?:المحامي|الوكيل|المدير)[ \t\u00a0]+"
    r"(?:القديم|السابق|الحالي)[ \t\u00a0]+كان"
    r"|المحامية|المحاميه|المحامي)"
    rf"{_SEP}(?={_NAME_CAPTURE})"
)

# Generic nouns "العامل/الموظف" appear in almost every labour-law article, so
# require a case-narrative cue before them to avoid masking statutory prose.
_WORKER_ROLE_PERSON_RE = re.compile(
    r"(?<!\w)[وف]?"
    r"(?:أصيب|اصيب|أصيبت|اصيبت|حضر|حضرت|قدم|قدمت|طعن|طعنت|وقع|وقعت"
    r"|أقر|اقر|أقرت|اقرت|أفاد|افاد|أفادت|افادت|أبلغ|ابلغ|أبلغت|ابلغت"
    r"|اشتكى|اشتكت|ادعى|ادعت|استقال|استقالت|أحيل|احيل|أحيلت|احيلت|اسم)"
    r"[ \t\u00a0]+"
    r"(?:العاملة|العامله|العامل|الموظفة|الموظفه|الموظف)"
    rf"{_SEP}(?={_NAME_CAPTURE})"
)

# Self-introductions and relation/party triggers (SCRUM-481).
_SELF_INTRO_ANA_RE = re.compile(rf"(?<!\w)[وف]?[أا]نا[ \t\u00a0]+(?={_NAME_CAPTURE})")
_EXPLICIT_SELF_INTRO_RE = re.compile(
    r"(?<!\w)"
    r"(?:[وف]?ب?[أاإ]سم[يى](?:[ \t\u00a0]+هو)?|(?i:my[ \t]+name(?:[ \t]+is|['’]s)))"
    rf"{_SEP}(?={_NAME_CAPTURE})"
)
_STRICT_KNOWN_FIRST_RE = re.compile(
    rf"(?<!\w)[وف]?(?:معاك|رئيس[يى]){_SEP}(?={_NAME_CAPTURE})"
)
_RELATION_PERSON_RE = re.compile(
    r"(?<!\w)[وف]?(?:أخت[يى]|اخت[يى]|أخ[يى]|اخ[يى]|اخويا|زوج[يى]|زوجت[يى]"
    r"|والد[يى]|والدت[يى]|مدير[يى])"
    rf"{_SEP}(?={_NAME_CAPTURE})"
)
_PREPOSITION_PERSON_RE = re.compile(
    rf"(?<!\w)[وف]?(?:باسم|ضد)[ \t\u00a0]+(?={_NAME_CAPTURE})"
)

_KNOWN_AR_FIRST_NAMES: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "احمد",
        "محمود",
        "محمد",
        "مصطفي",
        "يوسف",
        "كريم",
        "عادل",
        "سامح",
        "ايهاب",
        "حسني",
        "خليفه",
        "مؤمن",
        "مومن",
        "فؤاد",
        "لؤي",
        "رؤوف",
        "رووف",
        "ياسين",
        "زكي",
        "صبري",
        "بيشوي",
        "كيرلس",
        "ابانوب",
        "بيتر",
        "ماركو",
        "جورج",
        "ميشيل",
        "توني",
        "مايكل",
        "رمسيس",
        "بولس",
        "مكرم",
        "بطرس",
        "خديجه",
        "حفصه",
        "جني",
        "بيومي",
        "متولي",
        "شحاته",
        "كرم",
        "حنفي",
        "راشد",
        "غالي",
        "شاذلي",
        "مالك",
        "هيلين",
        "سعديه",
        "عطا",
        "حمدان",
        "عيسي",
        "صابرين",
        "ميرنا",
        "مارينا",
        "دميانه",
        "فيفيان",
        "رائد",
        "رايد",
        "فائز",
        "عايشه",
        "مؤنس",
        "يس",
        "نصر",
        "سرحان",
        "دسوقي",
        "شناوي",
        "سلامه",
        "بكري",
        "بدوي",
        "مهدي",
        "مرسي",
        "بركات",
        "عوض",
        "رزق",
        "حلمي",
        "فهمي",
        "بسيوني",
        "محجوب",
        "مهران",
        "عمرو",
        "خالد",
        "طارق",
        "ياسر",
        "حسام",
        "فريد",
        "حازم",
        "جمال",
        "وليد",
        "سيد",
        "اسلام",
        "ساره",
        "هاله",
        "مني",
        "رانيا",
        "سلوي",
        "ايمان",
        "ناديه",
        "شيماء",
        "فاطمه",
        "علي",
        "حسن",
        "حسين",
        "ابراهيم",
        "اسماعيل",
        "عمر",
        "سعيد",
        "شريف",
        "هشام",
        "تامر",
        "ايمن",
        "اشرف",
        "علاء",
        "عماد",
        "عصام",
        "رامي",
        "شادي",
        "هاني",
        "مينا",
        "جرجس",
        "ماجد",
        "مجدي",
        "نبيل",
        "سامي",
        "سمير",
        "عاطف",
        "صلاح",
        "ناصر",
        "منصور",
        "فتحي",
        "فوزي",
        "رشدي",
        "شوقي",
        "سليمان",
        "رمضان",
        "شعبان",
        "رجب",
        "محسن",
        "مدحت",
        "ممدوح",
        "معتز",
        "مروان",
        "مازن",
        "ادهم",
        "اكرم",
        "امير",
        "انس",
        "باسم",
        "باسل",
        "بلال",
        "بهاء",
        "توفيق",
        "ثروت",
        "جابر",
        "جلال",
        "حاتم",
        "حامد",
        "حمدي",
        "حمزه",
        "داود",
        "رافت",
        "راغب",
        "رامز",
        "ربيع",
        "رضا",
        "رفعت",
        "زكريا",
        "زياد",
        "سالم",
        "سعد",
        "سليم",
        "سيف",
        "شاكر",
        "شهاب",
        "صابر",
        "صادق",
        "صالح",
        "صبحي",
        "صفوت",
        "ضاحي",
        "ضياء",
        "طلعت",
        "طه",
        "ظافر",
        "عامر",
        "عباس",
        "عبد",
        "عثمان",
        "عدلي",
        "عزت",
        "عزمي",
        "عطيه",
        "عفيفي",
        "فادي",
        "فارس",
        "فاروق",
        "فاضل",
        "فايز",
        "فخري",
        "فرج",
        "فواد",
        "فيصل",
        "قاسم",
        "كامل",
        "كمال",
        "لطفي",
        "لوي",
        "ماهر",
        "مبارك",
        "مختار",
        "مراد",
        "مسعد",
        "مشاري",
        "منير",
        "مهند",
        "موسي",
        "نادر",
        "ناجي",
        "نبيه",
        "نجيب",
        "نزار",
        "نور",
        "هادي",
        "هاشم",
        "هيثم",
        "وائل",
        "وجدي",
        "وجيه",
        "وحيد",
        "وسام",
        "وسيم",
        "وهبه",
        "وهبي",
        "يحيي",
        "يسري",
        "يعقوب",
        "يونس",
        "ابو",
        "ام",
        "امين",
        "راضي",
        "جميل",
        "لطيف",
        "حكيم",
        "عزيز",
        "ناجح",
        "اميره",
        "امنيه",
        "امل",
        "اماني",
        "انتصار",
        "انجي",
        "اسماء",
        "اسراء",
        "الاء",
        "ايه",
        "ابتسام",
        "ايناس",
        "بسمه",
        "بسنت",
        "تغريد",
        "تهاني",
        "ثناء",
        "جهاد",
        "جيهان",
        "حبيبه",
        "حسناء",
        "حنان",
        "خلود",
        "داليا",
        "دعاء",
        "دينا",
        "رحاب",
        "رحمه",
        "رشا",
        "رضوي",
        "رغده",
        "رفيده",
        "رقيه",
        "رنا",
        "روان",
        "ريم",
        "ريهام",
        "زينب",
        "سالي",
        "ساميه",
        "سحر",
        "سعاد",
        "سلمي",
        "سماح",
        "سمر",
        "سميره",
        "سميه",
        "سناء",
        "سندس",
        "سها",
        "سهام",
        "سهير",
        "سوزان",
        "شاهنده",
        "شروق",
        "شيرين",
        "صفاء",
        "صفيه",
        "ضحي",
        "عائشه",
        "عبير",
        "عزه",
        "عفاف",
        "علا",
        "علياء",
        "غاده",
        "فاتن",
        "فاديه",
        "فرح",
        "فريده",
        "كريمه",
        "كوثر",
        "لامياء",
        "لبني",
        "لمياء",
        "ليلي",
        "ماجده",
        "ماري",
        "ماريان",
        "مايسه",
        "مروه",
        "مريم",
        "مشيره",
        "ملك",
        "منار",
        "منال",
        "منه",
        "مها",
        "مهجه",
        "ميار",
        "مياده",
        "مي",
        "ميرفت",
        "نادين",
        "ناهد",
        "نجلاء",
        "نجوي",
        "ندي",
        "نرمين",
        "نسمه",
        "نسرين",
        "نشوي",
        "نعمه",
        "نهال",
        "نهله",
        "نهي",
        "نورا",
        "نوران",
        "نورهان",
        "نيره",
        "هاجر",
        "هبه",
        "هدي",
        "هدير",
        "هناء",
        "هند",
        "هويدا",
        "وفاء",
        "ولاء",
        "يارا",
        "ياسمين",
        "يسرا",
        "يمني",
    }
)
_ADJECTIVE_AMBIGUOUS_FIRST_NAMES: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "سعيد",
        "كريم",
        "عادل",
        "شريف",
        "صالح",
        "امين",
        "محسن",
        "راضي",
        "صابر",
        "جميل",
        "لطيف",
        "نبيل",
        "ماهر",
        "نادر",
        "حكيم",
        "فريد",
        "وحيد",
        "امل",
        "نور",
        "رحمه",
        "نعمه",
        "حنان",
        "سليم",
        "عزيز",
        "سامي",
        "ناجح",
        "راغب",
        "عبد",
    }
)
_WAW_NAME_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "وليد",
        "وائل",
        "وسام",
        "وفاء",
        "وحيد",
        "وجدي",
        "وجيه",
        "وداد",
        "ورده",
        "وسيم",
        "وهبه",
        "وهيب",
        "وهبي",
        "وصفي",
        "واصل",
        "وافي",
        "وعد",
        "ولاء",
        "ونيس",
        "وديع",
        "وهيبه",
        "وجدان",
        "ورود",
        "وسيله",
        "وصال",
        "وضاح",
        "وليم",
        "ويصا",
        "واصف",
        "وقار",
        "وفيه",
        "وفيق",
        "وفقي",
        "وهدان",
        "وسن",
        "وتين",
        "وريف",
        "وشاح",
    }
)
_COLLOQUIAL_NON_NAME_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "اللي",
        "الي",
        "حق",
        "ده",
        "دي",
        "دول",
        "بتاع",
        "بتاعه",
        "لسه",
        "مسيحي",
        "مسلم",
        "جدا",
        "طرد",
        "فصل",
        "خصم",
        "سافر",
        "مات",
        "راح",
        "جه",
        "عمل",
        "باع",
        "اشتري",
        "ضرب",
        "شتم",
        "هدد",
        "رفض",
        "وقف",
        "غير",
        "حول",
        "عنده",
        "عندها",
        "عندهم",
        "عندي",
        "عندك",
        "ساب",
        "سابت",
        "سابني",
        "خدت",
        "خد",
        "اخد",
        "اخدت",
        "فتح",
        "فتحت",
        "تعبان",
        "تعبانه",
        "مريض",
        "مريضه",
        "بيخصم",
        "بيضايقني",
        "بيضرب",
        "بيضربني",
        "بيشتم",
        "بيشتمني",
        "بيهدد",
        "بيهددني",
        "بيرفض",
        "بيطلب",
        "بيعمل",
        "بيعملي",
        "بيقول",
        "بيقولي",
        "بيشتغل",
        "بيسافر",
        "بيصرف",
        "بيطرد",
        "بيطردني",
        "بتشتغل",
        "بتقول",
        "بنشتغل",
        "هيموت",
        "هيسافر",
        "هيعمل",
        "هيفصل",
        "هيفصلني",
        "طردني",
        "ضربني",
        "فصلني",
        "شتمني",
        "هددني",
        "بعتلي",
        "قالي",
        "ماجرلي",
        "قالتلي",
        "عايز",
        "عايزه",
        "مش",
        "محتاج",
        "محتاجه",
    }
)
_AMBIG_ROLE_NEXT_NON_NAMES: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "التصالح",
        "التنازل",
        "التسويه",
        "في",
        "عليه",
        "عليها",
        "له",
        "لها",
        "محكمه",
        "بالبراءه",
        "بالادانه",
        "بالغرامه",
        "بالحبس",
        "الجنسيه",
        "مقيم",
        "مقيمه",
        "الجنسي",
        "قضائي",
        "نهائي",
        "غيابي",
        "حضوري",
        "براءه",
        "ادانه",
    }
)


def _is_colloquial_non_name(word: str) -> bool:
    folded = _fold_word(word)
    if folded in _KNOWN_AR_FIRST_NAMES:
        return False
    if folded in _COLLOQUIAL_NON_NAME_WORDS:
        return True
    if folded.startswith(("ات", "ماجر", "ال")):
        return True
    return False


_OFFICIAL_TITLE_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "الوزير",
        "الوزيرة",
        "الرئيس",
        "الرئيسة",
        "المستشار",
        "المستشارة",
        "القاضي",
        "القاضية",
        "المحافظ",
        "النائب",
        "النائبة",
        "المدير",
        "المديرة",
        "المختص",
        "المختصة",
        "العام",
        "العامة",
        "الأمين",
        "الوكيل",
        "الوكيلة",
        "المفتش",
        "المفتشة",
        "النيابة",
        "الشرطة",
        "الشركة",
        "القانون",
        "الأول",
        "الأولى",
        "الثاني",
        "الثالث",
        "الرابع",
        "الخامس",
        "الحالي",
        "السابق",
        "القديم",
        "الجديد",
        "الوحيد",
        "المتهم",
        "المتهمة",
        "المدعي",
        "المدعية",
        "الموكل",
        "الموكلة",
        "الشاهد",
        "الشاهدة",
        "المحامي",
        "المحامية",
        "الطبيب",
        "المهندس",
        "الدكتور",
        "الخبير",
        "الموظف",
        "الموظفة",
        "العامل",
        "العاملة",
        "الخصم",
        "البنك",
        "المالك",
        "المستأجر",
        "المؤجر",
        "الزوج",
        "الزوجة",
        "الأب",
        "الأم",
        "الإداري",
        "العاملين",
        "المسؤول",
        "المسئول",
        "الكريم",
        "الفاضل",
        "المحترم",
    }
)

# Preposition targets that indicate raw "على" is the preposition "on",
# not the Egyptian given name "علي".
_PREP_AFTER_ALA: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "أن",
        "إن",
        "ما",
        "كل",
        "بعض",
        "غير",
        "هذا",
        "هذه",
        "ذلك",
        "تلك",
        "سبيل",
        "أساس",
        "حساب",
        "موقع",
        "رقم",
        "هاتف",
        "بريد",
        "عنوان",
        "أجر",
        "موعد",
        "نحو",
        "وجه",
        "مدى",
        "عكس",
        "رغم",
        "إثر",
        "غرار",
        "ذات",
        "نفس",
        "يد",
        "عاتق",
        "نفقة",
        "فيسبوك",
        "واتساب",
        "علم",
        "خلاف",
        "وشك",
        "درايه",
        "اتصال",
        "تواصل",
        "ذمه",
        "قيد",
        "راس",
        "اتم",
        "امل",
        "مكتب",
        "مكتبه",
        "باب",
        "طريق",
        "طريقه",
        "حسابه",
        "عاتقه",
        "نفقته",
        "ذمته",
        "راسه",
        "يده",
        "يدي",
        "مسؤوليه",
        "مسئوليه",
        "درجه",
        "مستوي",
        "استعداد",
        "اتفاق",
        "موعده",
        "وجوب",
        "خطا",
        "حق",
        "باطل",
        "صواب",
        "مضض",
        "فور",
        "فورا",
        "حد",
        "بينه",
        "بصيره",
        "ثقه",
        "يقين",
        "صله",
        "علاقه",
        "مدار",
        "مر",
        "طول",
        "مسافه",
        "بعد",
        "قرب",
        "راحته",
        "كفاله",
        "ضمان",
    }
)

# First tokens allowed directly before "الله" in Egyptian compound names.
_ALLAH_PREFIXES: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "عبد",
        "هبة",
        "منة",
        "سعد",
        "فرج",
        "رزق",
        "عوض",
        "عطا",
        "فتح",
        "نصر",
        "سيف",
        "نور",
        "فضل",
        "شكر",
        "خلف",
        "جبر",
        "أمة",
        "جار",
        "حمد",
        "نعمة",
    }
)

_NON_NAME_WORDS: frozenset[str] = frozenset(
    _fold_word(w)
    for w in {
        "رقمه",
        "رقم",
        "القومي",
        "هاتف",
        "هاتفه",
        "وهاتف",
        "بريد",
        "بريده",
        "وبريد",
        "عنوان",
        "عنوانه",
        "وعنوانه",
        "وعنواني",
        "وإيميلي",
        "وايميلي",
        "إيميلي",
        "ايميلي",
        "ورقمي",
        "ومديري",
        "في",
        "من",
        "إلى",
        "عن",
        "مع",
        "ضد",
        "أن",
        "إن",
        "الذي",
        "التي",
        "تقديم",
        "طلب",
        "يريد",
        "يعمل",
        "يسكن",
        "يقيم",
        "ساكن",
        "ساكنة",
        "عايش",
        "عايشة",
        "مقيم",
        "مقيمة",
        "شغال",
        "شغالة",
        "وشغال",
        "وشغالة",
        "بشتغل",
        "اشتغل",
        "اشتغلت",
        "واشتغلت",
        "شغلنا",
        "نزلني",
        "مريض",
        "مريضة",
        "بريء",
        "اتوفى",
        "توفي",
        "بيضايقني",
        "رافض",
        "مش",
        "عايز",
        "عايزة",
        "محتاج",
        "محتاجة",
        "تقدر",
        "يقدر",
        "عندي",
        "معايا",
        "رايح",
        "جاي",
        "هعمل",
        "اتفصلت",
        "اتطردت",
        "لديه",
        "حيث",
        "قد",
        "لم",
        "لا",
        "هل",
        "ما",
        "يجوز",
        "يمكن",
        "تسري",
        "تلتزم",
        "يلتزم",
        "تنص",
        "يجب",
        "يحق",
        "يعاقب",
        "يكون",
        "تكون",
        "عدم",
        "حالة",
        "بند",
        "يقدم",
        "رفع",
        "قدم",
        "قدمت",
        "وقدم",
        "وقدمت",
        "حضر",
        "حضرت",
        "وحضر",
        "وحضرت",
        "قال",
        "وقالت",
        "وقال",
        "ذكر",
        "وذكرت",
        "وذكر",
        "وطلب",
        "وطلبت",
        "ورفع",
        "ورفعت",
        "وطعن",
        "وطعنت",
        "ووقع",
        "ووقعت",
        "أعمل",
        "أسكن",
        "أقيم",
        "أرغب",
        "أريد",
        "أطلب",
        "أحتاج",
        "أشتغل",
        "أتعرض",
        "أعاني",
        "أحاول",
        "بشتكي",
        "بسأل",
        "متزوج",
        "متجوز",
        "أعزب",
        "مظلوم",
        "خريج",
        "مغترب",
        "مصرية",
        "يدعي",
        "أنكر",
        "اعترف",
        "اتصل",
        "اتصلت",
        "بي",
        "بنا",
        "به",
        "بها",
        "لي",
        "لنا",
        "له",
        "لها",
        "سيتواصل",
        "يتواصل",
        "تواصل",
        "معي",
        "معنا",
        "معه",
        "معها",
        "بموجب",
        "بحسب",
        "وفقا",
        "وفقاً",
        "أمام",
        "لدى",
        "يمثل",
        "أقام",
        "وقع",
        "استلم",
        "دفع",
        "عليه",
        "عليها",
        "شركة",
        "مؤسسة",
        "هيئة",
        "بنك",
        "جهة",
        "وزارة",
        "محكمة",
        "نيابة",
        "مكتب",
        "نقابة",
        "جمعية",
        "دعوى",
        "قضية",
        "جنحة",
        "جناية",
        "هرب",
        "أحال",
        "رفض",
        "يطلب",
        "يطالب",
        "ادعى",
        "تقدم",
        "استأنف",
        "طعن",
        "تنازل",
        "تصالح",
        "سدد",
        "امتنع",
        "تخلف",
        "تغيب",
        "غاب",
        "يشهد",
        "حلف",
        "خالف",
        "ارتكب",
        "بالحق",
        "أثناء",
        "أرسل",
        "أرسلت",
        "وأرسل",
        "وأرسلت",
        "صاحب",
        "يقرر",
        "قررت",
        "وقررت",
        "موظف",
        "موظفة",
        "عامل",
        "عاملة",
        "المحامي",
        "المحامية",
        "المدعي",
        "المدعية",
        "الموكل",
        "الموكلة",
        "المتهم",
        "المتهمة",
        "الشاهد",
        "الشاهدة",
        "صورة",
        "قرار",
        "فصل",
        "خصم",
        "تعويض",
        "عيوب",
        "أحد",
        "أي",
        "بعض",
        "كل",
        "غير",
        "نفس",
        "نفسه",
        "نفسها",
        "مصلحة",
        "مصالح",
        "ومؤهله",
        "ومقدار",
        "بما",
        "للتحقيق",
        "للمحاكمة",
        "بالجهة",
        "قانون",
        "مبدأ",
        "الله",
        "التصالح",
        "التنازل",
        "التسويه",
        "اللي",
        "الي",
        "ده",
        "دي",
        "دول",
        "ولا",
        "لأ",
        "حق",
        "لسه",
        "بتاع",
        "بتاعه",
        "جدا",
        "مسيحي",
        "مسلم",
        "مطلقة",
        "يصدر",
        "تصدر",
        "اصدر",
        "أصدر",
        "قرارا",
        "بتحديد",
        "ينظم",
        "تنظم",
        "يحدد",
        "تحدد",
        "يلغي",
        "تلغي",
        "يعتمد",
        "تعتمد",
        # Trigger words themselves must never be captured as names.
        "أنا",
        "اسمي",
        "معاك",
        "أختي",
        "أخي",
        "اخويا",
        "زوجي",
        "زوجتي",
        "والدي",
        "والدتي",
        "مديري",
        "رئيسي",
        "هو",
        "هي",
        "هم",
        "هذا",
        "هذه",
        "ذلك",
        "تلك",
        "كان",
        "كانت",
        # English stop / clause words
        "and",
        "or",
        "is",
        "are",
        "was",
        "were",
        "the",
        "my",
        "his",
        "her",
        "our",
        "their",
        "from",
        "with",
        "for",
        "to",
        "at",
        "in",
        "on",
        "of",
        "but",
        "who",
        "that",
        "this",
        "here",
        "refuses",
        "wants",
        "called",
        "has",
        "have",
        "not",
        "no",
        "never",
        "also",
        "still",
        "already",
        "written",
        "listed",
        "mentioned",
        "missing",
        "spelled",
        "wrong",
        "different",
        "registered",
        "signed",
        "printed",
        "shown",
        "included",
        "there",
        "up",
        "off",
        "out",
        "about",
        "under",
        "above",
        "below",
        "just",
        "only",
        "very",
        "really",
        "actually",
        "currently",
        "used",
        "being",
        "been",
        "be",
        "can",
        "will",
        "would",
        "should",
        "could",
        "may",
        "might",
        "must",
        "does",
        "do",
        "did",
        "isn",
        "wasn",
        "don",
    }
)


def _is_generic_address_head(keyword: str, body: str, *, has_leading_num: bool) -> bool:
    if has_leading_num:
        return False
    folded_kw = _fold_word(keyword)
    if folded_kw == "المنطقه":
        stripped = body.lstrip()
        if not stripped:
            return True
        if stripped[0].isdigit():
            return False
        toks = re.findall(rf"[{_AR_LETTER}A-Za-z]+", stripped)
        if not toks:
            return True
        first_f = _fold_word(toks[0])
        if first_f in _AR_ORDINALS or first_f in _FOLDED_EGYPT_PLACES:
            return False
        if (
            first_f in {"الصناعيه", "الحره", "الاقتصاديه"}
            and len(toks) >= 2
            and _fold_word(toks[1]) in _AR_ORDINALS
        ):
            return False
        if first_f in {"الصناعيه", "الحره", "الاقتصاديه"} and re.search(
            rf"^{re.escape(toks[0])}[ \t\u00a0]+\d", stripped
        ):
            return False
        if (
            len(toks) >= 2
            and f"{first_f} {_fold_word(toks[1])}" in _FOLDED_EGYPT_PLACES
        ):
            return False
        return True
    generic = _GENERIC_ADDRESS_HEADS.get(folded_kw)
    if not generic:
        return False
    first = re.match(rf"[{_AR_LETTER}A-Za-z\d]+", body.lstrip())
    if first is None:
        return True
    return _fold_word(first.group(0)) in generic


def _is_address_continuation(segment: str) -> bool:
    cleaned = segment.strip()
    if not cleaned:
        return False
    if _ADDRESS_STOP_RE.search(cleaned):
        return False
    folded = _fold_word(" ".join(cleaned.split()))
    if folded in _FOLDED_EGYPT_PLACES:
        return True
    first = re.match(rf"[{_AR_LETTER}A-Za-z]+", cleaned)
    if first is not None and _fold_word(first.group(0)) in _ADDRESS_CONT_QUALIFIERS:
        return True
    return False


def _scan_address_segment(text: str, start: int, max_len: int = 60) -> str:
    """Scan up to ``max_len`` chars, ignoring dots in honorifics like ``د.``."""
    end_limit = min(len(text), start + max_len)
    i = start
    while i < end_limit:
        ch = text[i]
        if ch in "\n\r،,؛!?@":
            break
        if ch == "." and not _ABBR_DOT_RE.search(text[max(start, i - 4) : i + 1]):
            break
        i += 1
    return text[start:i]


def _extend_address(norm: str, end: int) -> int:
    """Append up to 8 comma- or newline-separated address continuations."""
    cur_end = end
    for _ in range(8):
        sep_m = _CONT_SEP_RE.match(norm, cur_end)
        if sep_m is None:
            break
        seg_start = sep_m.end()
        seg = _scan_address_segment(norm, seg_start).rstrip()
        if not seg:
            break
        stop = _ADDRESS_STOP_RE.search(seg)
        if stop is not None:
            clipped = seg[: stop.start()].rstrip()
            if _is_address_continuation(clipped):
                cur_end = seg_start + len(clipped)
            break
        if not _is_address_continuation(seg):
            # Look past one short unknown comma-separated segment when a known
            # address continuation follows (e.g. "14 شارع النصر، عزبة النخل، القاهرة").
            sep_txt = sep_m.group(0)
            seg_words = seg.split()
            if (
                ("،" in sep_txt or "," in sep_txt)
                and 1 <= len(seg_words) <= 4
                and _fold_word(seg_words[0]).lstrip("و") not in _NON_ADDR_BRIDGE_STARTS
            ):
                mid_end = seg_start + len(seg)
                sep2 = _CONT_SEP_RE.match(norm, mid_end)
                if sep2 is not None and ("،" in sep2.group(0) or "," in sep2.group(0)):
                    next_start = sep2.end()
                    next_seg = _scan_address_segment(norm, next_start).rstrip()
                    if next_seg:
                        next_stop = _ADDRESS_STOP_RE.search(next_seg)
                        if next_stop is not None:
                            clipped_n = next_seg[: next_stop.start()].rstrip()
                            if _is_address_continuation(clipped_n):
                                cur_end = next_start + len(clipped_n)
                            break
                        if _is_address_continuation(next_seg):
                            cur_end = next_start + len(next_seg)
                            continue
            break
        cur_end = seg_start + len(seg)
    return cur_end


def _trim_person_name(
    raw_name: str,
    base_start: int,
    *,
    after_role: bool = False,
    reject_al_prefix: bool = False,
    check_official_title: bool = False,
    skip_leading_titles: bool = False,
    check_first_stopword: bool = False,
    require_known_first_name: bool = False,
    ana_intro: bool = False,
    relation_trigger: bool = False,
    prep_trigger: bool = False,
    min_words: int = 1,
) -> tuple[int, int, str] | None:
    """Stop name capture at non-name stopwords; enforce role/title/min-word guards."""
    words = list(re.finditer(_WORD_TOKEN, raw_name))
    if not words:
        return None
    start_idx = 0
    if skip_leading_titles:
        while (
            start_idx < len(words)
            and _fold_word(words[start_idx].group(0)) in _OFFICIAL_TITLE_WORDS
        ):
            start_idx += 1
        words = words[start_idx:]
        if not words:
            return None
    first_raw = words[0].group(0)
    first_folded = _fold_word(first_raw)
    if (after_role or reject_al_prefix) and first_raw.startswith("ال"):
        return None
    if check_official_title and first_folded in _OFFICIAL_TITLE_WORDS:
        return None
    if (after_role or prep_trigger) and first_folded in {"حكم", "مصري", "راغب"}:
        if len(words) == 1:
            return None
        next_f = _fold_word(words[1].group(0))
        if (
            next_f in _AMBIG_ROLE_NEXT_NON_NAMES
            or next_f.startswith("بال")
            or next_f in _NON_NAME_WORDS
        ):
            return None
    is_known_or_compound_first = (
        first_folded in _KNOWN_AR_FIRST_NAMES
        or (first_folded.startswith("عبد") and len(first_folded) >= 5)
        or (
            len(words) >= 2
            and re.fullmatch(r"[A-Z][a-z]+", first_raw) is not None
            and re.fullmatch(r"[A-Z][a-z]+", words[1].group(0)) is not None
        )
    )
    if (ana_intro or require_known_first_name) and not is_known_or_compound_first:
        return None
    if relation_trigger and (
        not is_known_or_compound_first and _is_colloquial_non_name(first_raw)
    ):
        return None
    effective_min = min_words
    if ana_intro:
        effective_min = 2 if first_folded in _ADJECTIVE_AMBIGUOUS_FIRST_NAMES else 1
    elif relation_trigger:
        if is_known_or_compound_first:
            effective_min = 2 if first_folded == "عبد" else 1
        else:
            effective_min = 2
    check_first = (
        after_role or reject_al_prefix or check_first_stopword or effective_min > 1
    )
    kept: list[re.Match[str]] = []
    for idx, w in enumerate(words):
        raw_word = w.group(0)
        folded = _fold_word(raw_word)
        is_compound_allah = (
            raw_word == "الله"
            and bool(kept)
            and _fold_word(kept[-1].group(0)) in _ALLAH_PREFIXES
        )
        if kept and raw_word.startswith("و") and folded not in _WAW_NAME_WORDS:
            break
        if raw_word == "على":
            next_w = words[idx + 1].group(0) if idx + 1 < len(words) else None
            if next_w is not None:
                next_f = _fold_word(next_w)
                if next_w.startswith("ال") or next_f in _PREP_AFTER_ALA:
                    break
        elif (
            (check_first or idx > 0)
            and not is_compound_allah
            and folded in _NON_NAME_WORDS
        ):
            break
        kept.append(w)
    if len(kept) < effective_min:
        return None
    rel_start = kept[0].start()
    rel_end = kept[-1].end()
    return base_start + rel_start, base_start + rel_end, raw_name[rel_start:rel_end]


class RuleBasedDetector:
    """Detects PII spans in Arabic and English legal text."""

    def detect(self, text: str) -> list[Span]:
        """Return all detected identifier spans in ``text``."""
        if not isinstance(text, str):
            raise TypeError("Input text must be a string")

        norm = to_ascii_digits(text)
        spans: list[Span] = []

        for m in _NATIONAL_ID_RE.finditer(norm):
            spans.append(
                Span(
                    entity_type=EntityType.NATIONAL_ID,
                    start=m.start(),
                    end=m.end(),
                    text=text[m.start() : m.end()],
                )
            )

        for m in _PHONE_RE.finditer(norm):
            raw_phone = m.group(0)
            if _DATE_FULL_RE.match(raw_phone) or (
                _DATE_TAIL_RE.match(raw_phone)
                and _DAY_PREFIX_RE.search(norm[max(0, m.start() - 4) : m.start()])
            ):
                continue
            digits = re.sub(r"\D", "", raw_phone)
            if 9 <= len(digits) <= 15:
                spans.append(
                    Span(
                        entity_type=EntityType.PHONE,
                        start=m.start(),
                        end=m.end(),
                        text=text[m.start() : m.end()],
                    )
                )

        for m in _EMAIL_RE.finditer(text):
            spans.append(
                Span(
                    entity_type=EntityType.EMAIL,
                    start=m.start(),
                    end=m.end(),
                    text=text[m.start() : m.end()],
                )
            )

        # Keep car-plate intervals sorted for O(log C) overlap checks.
        pl_starts: list[int] = []
        pl_ends: list[int] = []

        def _overlaps_plate(start: int, end: int) -> bool:
            i = bisect.bisect_left(pl_starts, start)
            if i > 0 and pl_ends[i - 1] > start:
                return True
            return i < len(pl_starts) and pl_starts[i] < end

        for m in _CAR_PLATE_RE.finditer(norm):
            before = norm[max(0, m.start() - 25) : m.start()]
            if _LEGAL_REF_BEFORE_PLATE_RE.search(before):
                continue
            pl_starts.append(m.start())
            pl_ends.append(m.end())
            spans.append(
                Span(
                    entity_type=EntityType.CAR_PLATE,
                    start=m.start(),
                    end=m.end(),
                    text=text[m.start() : m.end()],
                )
            )
        for m in _CAR_PLATE_CUE_RE.finditer(norm):
            p_start, p_end = m.start("plate"), m.end("plate")
            if not _overlaps_plate(p_start, p_end):
                pos = bisect.bisect_left(pl_starts, p_start)
                pl_starts.insert(pos, p_start)
                pl_ends.insert(pos, p_end)
                spans.append(
                    Span(
                        entity_type=EntityType.CAR_PLATE,
                        start=p_start,
                        end=p_end,
                        text=text[p_start:p_end],
                    )
                )

        # Guard address spans against already-detected structured spans
        # (national IDs, phones, emails, car plates) in O(A + S) time.
        structured = sorted(spans, key=lambda s: (s.start, s.end))
        s_idx = 0
        s_count = len(structured)

        # Neutralize "عن طريق" / "سلوك طريق" with equal-length Arabic semicolons
        # so offsets match `text` 1-to-1 and preceding addresses stop before it.
        addr_norm = _AN_TAREEQ_RE.sub(lambda m: "؛" * len(m.group(0)), norm)
        addr_pos = 0
        while True:
            m = _ADDRESS_KW_RE.search(addr_norm, addr_pos)
            if m is None:
                break
            while s_idx < s_count and structured[s_idx].end <= m.start():
                s_idx += 1
            if s_idx < s_count and structured[s_idx].start <= m.start():
                addr_pos = structured[s_idx].end
                continue
            body_start = m.end()
            body_raw = _scan_address_segment(addr_norm, body_start)
            stop = _ADDRESS_STOP_RE.search(body_raw)
            if stop is not None:
                body_raw = body_raw[: stop.start()]
            body = body_raw.rstrip()
            has_num = m.group("num") is not None
            if (len(body) >= 2 or body.isdigit()) and not _is_generic_address_head(
                m.group("kw"), body, has_leading_num=has_num
            ):
                base_end = body_start + len(body)
                end = (
                    base_end
                    if stop is not None
                    else _extend_address(addr_norm, base_end)
                )
                clipped = (
                    structured[s_idx].start
                    if s_idx < s_count and m.start() < structured[s_idx].start < end
                    else None
                )
                if clipped is not None:
                    end = m.start() + len(
                        addr_norm[m.start() : clipped].rstrip(" \t\u00a0،,؛:-")
                    )
                rem_body = addr_norm[m.end("kw") : end].strip()
                if (
                    len(rem_body) >= 2 or rem_body.isdigit()
                ) and not _is_generic_address_head(
                    m.group("kw"),
                    rem_body,
                    has_leading_num=has_num,
                ):
                    spans.append(
                        Span(
                            entity_type=EntityType.ADDRESS,
                            start=m.start(),
                            end=end,
                            text=text[m.start() : end],
                        )
                    )
                    addr_pos = end
                else:
                    addr_pos = m.end("kw")
            else:
                addr_pos = m.end("kw")

        # Keep disjoint person intervals sorted by start for O(log N) overlap checks.
        p_starts: list[int] = []
        p_ends: list[int] = []

        def _overlaps_person(start: int, end: int) -> bool:
            i = bisect.bisect_left(p_starts, start)
            if i > 0 and p_ends[i - 1] > start:
                return True
            return i < len(p_starts) and p_starts[i] < end

        person_specs = (
            (
                _ROLE_PERSON_RE,
                True,
                False,
                False,
                False,
                True,
                False,
                False,
                False,
                False,
                1,
            ),
            (
                _WORKER_ROLE_PERSON_RE,
                True,
                False,
                False,
                False,
                True,
                False,
                False,
                False,
                False,
                2,
            ),
            (
                _HONORIFIC_PERSON_RE,
                False,
                False,
                False,
                True,
                True,
                False,
                False,
                False,
                False,
                1,
            ),
            (
                _SELF_INTRO_ANA_RE,
                False,
                True,
                True,
                False,
                True,
                False,
                True,
                False,
                False,
                1,
            ),
            (
                _EXPLICIT_SELF_INTRO_RE,
                False,
                False,
                True,
                False,
                True,
                False,
                False,
                False,
                False,
                1,
            ),
            (
                _STRICT_KNOWN_FIRST_RE,
                False,
                False,
                True,
                False,
                True,
                True,
                False,
                False,
                False,
                1,
            ),
            (
                _RELATION_PERSON_RE,
                False,
                False,
                True,
                False,
                True,
                False,
                False,
                True,
                False,
                1,
            ),
            (
                _PREPOSITION_PERSON_RE,
                False,
                True,
                True,
                False,
                True,
                False,
                False,
                False,
                True,
                1,
            ),
        )
        for (
            pattern,
            after_role,
            reject_al_prefix,
            check_official_title,
            skip_leading_titles,
            check_first_stopword,
            require_known_first_name,
            ana_intro,
            relation_trigger,
            prep_trigger,
            min_words,
        ) in person_specs:
            for m in pattern.finditer(text):
                if pattern is _HONORIFIC_PERSON_RE:
                    trigger = _fold_word(
                        m.group(0).strip().rstrip(":/").strip().lstrip("وف")
                    )
                    if trigger == "الحاجه":
                        if _HAJJA_PRE_RE.search(
                            text[max(0, m.start() - 12) : m.start()]
                        ) or _HAJJA_POST_RE.match(m.group("name")):
                            continue
                    if trigger in ("الحاج", "الحاجه"):
                        first_tok = re.match(_WORD_TOKEN, m.group("name"))
                        if first_tok is not None and _is_colloquial_non_name(
                            first_tok.group(0)
                        ):
                            continue
                elif _overlaps_person(m.start(), m.start() + 1):
                    continue
                trimmed = _trim_person_name(
                    m.group("name"),
                    m.start("name"),
                    after_role=after_role,
                    reject_al_prefix=reject_al_prefix,
                    check_official_title=check_official_title,
                    skip_leading_titles=skip_leading_titles,
                    check_first_stopword=check_first_stopword,
                    require_known_first_name=require_known_first_name,
                    ana_intro=ana_intro,
                    relation_trigger=relation_trigger,
                    prep_trigger=prep_trigger,
                    min_words=min_words,
                )
                if trimmed is None:
                    continue
                if pattern is _PREPOSITION_PERSON_RE and m.group(0).lstrip(
                    "وف"
                ).startswith("باسم"):
                    val_words = trimmed[2].split()
                    if val_words and all(_fold_word(w) == "باسم" for w in val_words):
                        continue
                start, end, val = trimmed
                if _overlaps_person(start, end):
                    continue
                pos = bisect.bisect_left(p_starts, start)
                p_starts.insert(pos, start)
                p_ends.insert(pos, end)
                spans.append(
                    Span(
                        entity_type=EntityType.PERSON,
                        start=start,
                        end=end,
                        text=val,
                    )
                )

        spans.sort(key=lambda s: (s.start, s.end))
        return spans
