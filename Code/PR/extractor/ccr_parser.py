"""
CCR (Clinical Case Review) Notes Parser for Clarification Letters.
Extracts paperwork due dates, determination due dates, and clinical deficiency items
directly from Case Manager / Appian claim notes, completely bypassing Bedrock trigger rules.
"""
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Master Question & Section Catalog for Clarification Letter Template (23 rows)
TEMPLATE_CATALOG = {
    2: {
        "section": "PART A: MEDICAL FACTS",
        "section_idx": 1,
        "section_form_ref": "page 2 and 3",
        "question": "Which factors (1a through 1g) apply to your leave request?",
        "default_provider_note": "Please check all the boxes that apply for this leave request, plus any dates requested.",
        "form_ref": "Question 1",
        "keywords": [
            r"factors\s*\(\s*1[a-z]\s+through\s+1[a-z]\s*\)",
            r"serious\s+health\s+condition",
            r"checked\s+G[;:]",
            r"None\s+of\s+the\s+above",
            r"Part\s+A\s+question\s+1",
            r"Part\s+A\s*-\s*Medical\s+Facts\s*-\s*Question\s+1",
        ]
    },
    3: {
        "section": "PART A: MEDICAL FACTS",
        "section_idx": 1,
        "section_form_ref": "page 2 and 3",
        "question": "What are the dates for the overnight stay in a hospital, hospice, or residential medical care facility?",
        "default_provider_note": "Please list the admission and discharge dates to support the inpatient care selection.",
        "form_ref": "Question 1a",
        "keywords": [
            r"overnight\s+stay",
            r"inpatient\s+care",
            r"admission\s+and\s+discharge",
            r"residential\s+medical\s+care",
            r"Part\s+A\s*-\s*Question\s+1a",
        ]
    },
    4: {
        "section": "PART A: MEDICAL FACTS",
        "section_idx": 1,
        "section_form_ref": "page 2 and 3",
        "question": "What specific job duties are you not able to complete during your requested leave?",
        "default_provider_note": "After discussing with your patient their essential job functions, please indicate whether their condition makes them unable to perform any of them and list which ones.",
        "form_ref": "Question 2",
        "keywords": [
            r"job\s+duties",
            r"essential\s+job\s+functions",
            r"unable\s+to\s+perform",
            r"Part\s+A\s*-\s*Question\s+2",
        ]
    },
    5: {
        "section": "PART A: MEDICAL FACTS",
        "section_idx": 1,
        "section_form_ref": "page 2 and 3",
        "question": "What specific symptoms or treatments support the identification of this condition as a serious health condition?",
        "default_provider_note": "Please include medical specifics about the serious health condition, such as the diagnosis, symptoms, or treatment appointments. ICD codes are optional. If your patient is also the employee, please include the job duties that are impacted by the condition.",
        "form_ref": "Question 3",
        "keywords": [
            r"specific\s+symptoms",
            r"diagnosis",
            r"ICD\s+code",
            r"treatment\s+appointments",
            r"Part\s+A\s*-\s*Question\s+3",
        ]
    },
    6: {
        "section": "PART A: MEDICAL FACTS",
        "section_idx": 1,
        "section_form_ref": "page 2 and 3",
        "question": "What do you need to do for your family member that is medically necessary?",
        "default_provider_note": "Please describe the medically necessary caregiving duties. For instance, the patient needs to be driven to/from regularly scheduled in-person treatment appointments because they cannot drive.",
        "form_ref": "Question 4",
        "keywords": [
            r"family\s+member",
            r"caregiving\s+duties",
            r"ADL",
            r"activities\s+of\s+daily\s+living",
            r"Part\s+A\s*-\s*Question\s+4",
        ]
    },
    7: {
        "section": "PART A: MEDICAL FACTS",
        "section_idx": 1,
        "section_form_ref": "page 2 and 3",
        "question": "When did this health condition start? How frequent are appointments? When will they end?",
        "default_provider_note": "Please include dates for past visits related to the patient’s condition and your medically informed best guess of the treatment timetable.",
        "form_ref": "Question 5\nQuestion 5a\nQuestion 5b\nQuestion 5c\nQuestion 5d\nQuestion 5e",
        "keywords": [
            r"past\s+visits",
            r"treatment\s+timetable",
            r"how\s+frequent\s+are\s+appointments",
            r"when\s+will\s+they\s+end",
            r"condition\s+start",
            r"Question\s+5",
            r"Part\s+A\s*-\s*Question\s+5",
        ]
    },
    9: {
        "section": "PART B: TREATMENT NEEDED",
        "section_idx": 8,
        "section_form_ref": "page 3 and 4",
        "question": "Are medications medically necessary for this condition?",
        "default_provider_note": "Please indicate whether you prescribed medication(s) for this condition.",
        "form_ref": "Question 1",
        "keywords": [
            r"medications?\s+medically\s+necessary",
            r"prescribed\s+medication",
            r"Part\s+B\s*-\s*Question\s+1",
        ]
    },
    10: {
        "section": "PART B: TREATMENT NEEDED",
        "section_idx": 8,
        "section_form_ref": "page 3 and 4",
        "question": "Was another provider involved in evaluation or treatment?",
        "default_provider_note": "Please indicate whether your patient has been referred to another provider for care.",
        "form_ref": "Question 2",
        "keywords": [
            r"another\s+provider\s+involved",
            r"referred\s+to\s+another\s+provider",
            r"Part\s+B\s*-\s*Question\s+2",
        ]
    },
    11: {
        "section": "PART B: TREATMENT NEEDED",
        "section_idx": 8,
        "section_form_ref": "page 3 and 4",
        "question": "Who specifically? Please include contact information.",
        "default_provider_note": "Please list the name and contact information for the referral.",
        "form_ref": "Question 3",
        "keywords": [
            r"who\s+specifically",
            r"contact\s+information\s+for\s+the\s+referral",
            r"Part\s+B\s*-\s*Question\s+3",
        ]
    },
    12: {
        "section": "PART B: TREATMENT NEEDED",
        "section_idx": 8,
        "section_form_ref": "page 3 and 4",
        "question": "What kind of specialist?",
        "default_provider_note": "Please include the kind of specialist to which you referred your patient.",
        "form_ref": "Question 4",
        "keywords": [
            r"what\s+kind\s+of\s+specialist",
            r"kind\s+of\s+specialist",
            r"Part\s+B\s*-\s*Question\s+4",
        ]
    },
    14: {
        "section": "PART C: AMOUNT OF LEAVE NEEDED",
        "section_idx": 13,
        "section_form_ref": "page 4",
        "question": "When are you requesting continuous leave? Please list dates.",
        "default_provider_note": "Please add a start and end date for a continuous leave. The Employee Statement (page 1 of the form) and your statement need to match. This definition may help you clarify: Continuous: It is medically necessary for the employee to take leave in a single continuous period of time due to the patient’s serious health condition.",
        "form_ref": "Question 1a",
        "keywords": [
            r"when\s+are\s+you\s+requesting\s+continuous\s+leave",
            r"continuous\s+leave.*?(?:missing|dates|start|end)",
            r"start\s+and\s+end\s+date\s+for\s+a\s+continuous\s+leave",
            r"Part\s+C\s*-\s*Continuous",
        ]
    },
    15: {
        "section": "PART C: AMOUNT OF LEAVE NEEDED",
        "section_idx": 13,
        "section_form_ref": "page 4",
        "question": "The dates listed on the Employee Statement (page 1) are different than the dates certified by the health care provider. Can you clarify?",
        "default_provider_note": "After discussion with your patient (or their family member), please confirm or adjust the leave dates.",
        "form_ref": "Question 1",
        "keywords": [
            r"different\s+than\s+the\s+dates",
            r"dates\s+listed\s+on\s+the\s+employee\s+statement",
            r"dates\s+mismatch",
            r"dates\s+do\s+not\s+match",
        ]
    },
    16: {
        "section": "PART C: AMOUNT OF LEAVE NEEDED",
        "section_idx": 13,
        "section_form_ref": "page 4",
        "question": "The health care provider certified you for continuous leave, but you requested reduced/intermittent.",
        "default_provider_note": "After discussion with your patient (or their family member), please clarify if the leave needs to be continuous, reduced, or intermittent or a combination...",
        "form_ref": "Question 1",
        "keywords": [
            r"certified\s+you\s+for\s+continuous\s+leave,\s*but\s+you\s+requested",
            r"certified\s+continuous.*?requested\s+intermittent",
            r"different\s+leave\s+type",
        ]
    },
    17: {
        "section": "PART C: AMOUNT OF LEAVE NEEDED",
        "section_idx": 13,
        "section_form_ref": "page 4",
        "question": "The health care provider selected intermittent/reduced schedule leave but provided medical details that certified your leave of absence for your full work schedule, or a continuous leave.",
        "default_provider_note": "After discussion with your patient (or their family member), please provide your best estimate for the periods of time when leave is needed...",
        "form_ref": "Question 2 Question 2a Question 2b Question 3 Question 3a Question 3b",
        "keywords": [
            r"selected\s+intermittent.*?full\s+work\s+schedule",
            r"full\s+work\s+schedule",
        ]
    },
    18: {
        "section": "PART C: AMOUNT OF LEAVE NEEDED",
        "section_idx": 13,
        "section_form_ref": "page 4",
        "question": "When do you anticipate you will need to be away from work for your requested intermittent leave? For example, you might need once-a-week outpatient cancer treatments that last eight hours for the next month, and intermittent/reduced time leave for the follow-up appointments for an additional month afterwards. Future time off can be an estimate.",
        "default_provider_note": "Please estimate the dates, duration, and frequency for incapacity/flare-ups. Please include dates, duration, and frequency of the anticipated treatment plan—when the patient needs medical treatment or supervision.",
        "form_ref": "Question 3 Question 3a Question 3b",
        "keywords": [
            r"anticipate\s+you\s+will\s+need\s+to\s+be\s+away",
            r"intermittent\s+leave",
            r"frequency\s+or\s+duration",
            r"flare-ups",
            r"episodes",
        ]
    },
    19: {
        "section": "PART C: AMOUNT OF LEAVE NEEDED",
        "section_idx": 13,
        "section_form_ref": "page 4",
        "question": "Have you taken time off related to this health condition prior to the leave you are now requesting? If yes, make sure the start date accounts for that missed time.",
        "default_provider_note": "Intermittent leave can include recent time off and future time off, for instance, if a chronic condition unexpectedly flared up. Please include the dates, frequency, and/or duration of both recent and future time off for incapacity (condition)/office visits. Future time off can be an estimate.",
        "form_ref": "Question 3 Question 3a Question 3b",
        "keywords": [
            r"prior\s+to\s+the\s+leave",
            r"taken\s+time\s+off\s+related\s+to\s+this\s+health\s+condition\s+prior",
        ]
    },
    21: {
        "section": "PART D: HEALTH CARE PROVIDER SIGNATURE",
        "section_idx": 20,
        "section_form_ref": "page 4",
        "question": "Only forms signed, dated, and submitted within the last 30 days are valid for a leave application. Please ask your provider to review and resubmit.",
        "default_provider_note": "Please review the out-of-date completed form, update as appropriate, and sign and date.",
        "form_ref": "Part D – Health Care Provider Signature",
        "keywords": [
            r"last\s+30\s+days",
            r"within\s+the\s+last\s+30\s+days",
            r"signature\s+date.*?older",
            r"out-of-date\s+completed\s+form",
        ]
    },
    22: {
        "section": "PART D: HEALTH CARE PROVIDER SIGNATURE",
        "section_idx": 20,
        "section_form_ref": "page 4",
        "question": "The health care provider section is illegible.",
        "default_provider_note": "Please update this section so that it is legible, for instance by using white out and clearly printing the information. Please initial and date any changes.",
        "form_ref": "Part D – Health Care Provider Signature",
        "keywords": [
            r"illegible",
            r"unreadable",
            r"cannot\s+read",
        ]
    }
}

BOILERPLATE_PATTERNS = [
    r"^\s*Attached\s+clarification\s+letter",
    r"^\s*All\s+changes\s+made\s+need\s+to\s+be\s+initialed",
    r"^\s*I\s+emailed\s+and\s+mailed",
    r"^\s*Paperwork\s+due\s+date\s+is",
    r"^\s*Clarification\s+is\s+needed\s+for\s+the\s+following",
    r"^\s*Document\s+Received\s+Date",
    r"^\s*Certification\s+of\s+Health\s+Care\s+Provider",
    r"^\s*Part\s+[A-D]\s*-\s*Health\s+Care\s+Provider\s+Signature",
    r"^\s*Part\s+[A-D]\s*-\s*Amount\s+of\s+Leave\s+Needed",
    r"^\s*Part\s+[A-D]\s*-\s*Reason\s+for\s+Leave",
    r"^\s*Part\s+[A-D]\s*-\s*Medical\s+Facts",
    r"^\s*Continuous\s+Leave:\s*$",
    r"^\s*Start\s+Date:\s*",
    r"^\s*End\s+Date:\s*",
    r"^\s*Employee's\s+Own\s+Condition",
    r"^\s*Name:\s*",
    r"^\s*Specialty:\s*",
    r"^\s*Signature:\s*",
    r"^\s*Signature\s+Date:\s*",
    r"^\s*Sent\s+clarification",
    r"^\s*Emailed\s+to\s+ee",
    r"^\s*Mailed\s+to\s+ee",
]

KNOWN_ITEM_TRIGGERS = [
    r"Which\s+factors\s*\([^)]+\)\s*apply",
    r"What\s+are\s+the\s+dates\s+for\s+the\s+overnight\s+stay",
    r"What\s+specific\s+job\s+duties",
    r"What\s+specific\s+symptoms",
    r"What\s+do\s+you\s+need\s+to\s+do\s+for\s+your\s+family\s+member",
    r"When\s+did\s+this\s+health\s+condition\s+start",
    r"Please\s+include\s+dates\s+for\s+past\s+visits",
    r"Are\s+medications\s+medically\s+necessary",
    r"Was\s+another\s+provider\s+involved",
    r"Who\s+specifically\?",
    r"What\s+kind\s+of\s+specialist",
    r"When\s+are\s+you\s+requesting\s+continuous\s+leave",
    r"The\s+dates\s+listed\s+on\s+the\s+Employee\s+Statement",
    r"The\s+health\s+care\s+provider\s+certified\s+you\s+for\s+continuous\s+leave",
    r"The\s+health\s+care\s+provider\s+selected\s+intermittent",
    r"When\s+do\s+you\s+anticipate\s+you\s+will\s+need\s+to\s+be\s+away",
    r"Have\s+you\s+taken\s+time\s+off\s+related\s+to\s+this\s+health\s+condition",
    r"Only\s+forms\s+signed,\s*dated",
    r"The\s+health\s+care\s+provider\s+section\s+is\s+illegible",
    r"Attached\s+clarification\s+letter",
    r"All\s+changes\s+made\s+need\s+to\s+be\s+initialed",
]


def _parse_date_string(date_str: str) -> Optional[datetime]:
    """Parse various date formats into datetime object."""
    date_str = date_str.strip().rstrip('.')
    for fmt in ("%m/%d/%Y", "%m-%d-%Y", "%m/%d/%y", "%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(date_str, fmt)
        except ValueError:
            pass
    m = re.search(r"([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})", date_str)
    if m:
        try:
            return datetime.strptime(f"{m.group(1)} {m.group(2)}, {m.group(3)}", "%B %d, %Y")
        except ValueError:
            pass
    return None


def extract_due_dates(raw_text: str) -> Tuple[Optional[str], Optional[str]]:
    """
    Extract paperwork_due_date and determination_due_date from text.
    Returns (paperwork_due_date_str, determination_due_date_str).
    """
    p_due_str = None
    d_due_str = None

    # Paperwork due date (e.g. Paperwork due date is: 10/26/2026, resubmit it by 10/26/2026)
    # capture the date token itself (not the rest of the line) so flattened / single-line notes still parse
    m_p = re.search(
        r"(?:Paperwork\s+due\s+date\s*(?:is)?\s*[:=-]?|resubmit\s+it\s+by:?|submit\s+it\s+by:?|due\s+date\s*[:=-])\s*"
        r"([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4})",
        raw_text,
        re.I
    )
    if m_p:
        dt = _parse_date_string(m_p.group(1))
        if dt:
            p_due_str = dt.strftime("%B %d, %Y")
            d_due_str = (dt + timedelta(days=1)).strftime("%B %d, %Y")

    # Explicit determination due date if present (e.g. DUE October 27, 2026 or Determination due date is: 10/27/2026)
    m_d = re.search(
        r"(?:Determination\s+due\s+date\s*(?:is)?\s*[:=-]?|DUE\s+)\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{1,2}/\d{1,2}/\d{4})",
        raw_text,
        re.I
    )
    if m_d:
        dt = _parse_date_string(m_d.group(1))
        if dt:
            d_due_str = dt.strftime("%B %d, %Y")

    return p_due_str, d_due_str


_DATE = r"\d{1,2}/\d{1,2}/\d{2,4}"
_DECISION_END = r"(?=Paperwork\s+due\s+date|Determination\s+due\s+date|Next\s+Step\s+CCR|$)"

DATE_MISMATCH_QUESTION = (
    "The dates Employee requested are different than the dates certified by the health care provider. Can you clarify?"
)
CHIROPRACTOR_WHAT_NEEDS = (
    "Forms were signed and completed by a DC (chiropractor). A DC Title is not a qualifying health care provider "
    "under FMLA. Please have a FMLA qualifying health care provider complete the Certification of Health Care "
    "Provider form in its entirety."
)
CHIROPRACTOR_PROVIDER_NOTES = (
    "Please confirm the name under which you are licensed to practice chiropractic care: ___________________\n"
    "Please confirm the name under which you are licensed to practice chiropractic care: ___________________\n"
    "Please confirm the medical facts that support that you found and are treating this employee for subluxation "
    "of the spine ________________________\n"
    "Please confirm treatment dates that manual manipulations/adjustments of the spine were made on this employee "
    "within the last six months:\n"
    "Has this employee had an X-ray of the back taken which you have used in conjunction with subluxation of the "
    "spine? Circle One: Yes or No\n"
    "If yes, please provide most recent date of X-Ray ________________________\n"
    "By signing below, I certify that the information provided above is true and correct.\n"
    "Provider Printed Name: __________________________\n"
    "Provider Signature: _______________________________________  Date: __________________"
)


def _isolate_ccr_body(raw_text: str) -> Tuple[str, str]:
    """
    Return (body, kind) where kind is 'ccr' (CCR notes:), 'clarification' (Clarification is needed for:),
    'decision' (free-text Decision: block) or 'none' when the text has no clarification section at all.
    """
    m_ccr = re.search(r"CCR\s*notes\s*:\s*([\s\S]+)", raw_text, re.I)
    if m_ccr:
        return m_ccr.group(1).strip(), "ccr"
    m_clar = re.search(r"Clarification\s+is\s+needed\s+for(?:\s+the\s+following)?\s*:\s*([\s\S]+)", raw_text, re.I)
    if m_clar:
        return m_clar.group(1).strip(), "clarification"
    # CMs also write the decision without the "Decision:" label: "Clarification needed for different ..."
    m_dec = re.search(r"(?:\bDecision\s*:|\bClarification\s+needed\s+for)\s*([\s\S]*?)" + _DECISION_END, raw_text, re.I)
    if m_dec and m_dec.group(1).strip():
        return m_dec.group(1).strip(), "decision"
    return "", "none"


def _decision_items(decision_text: str) -> List[Dict[str, Any]]:
    """
    Build table rows from a free-text CM 'Decision:' block, e.g.
    'Clarification needed for different dates as EE is requesting intermittent leave from A - B. However,
     provider is supporting intermittent ... from C - D and Part D as provider is a Chiropractor.'
    """
    text = re.sub(r"\s+", " ", decision_text or "").strip()
    items: List[Dict[str, Any]] = []

    if re.search(r"different\s+dates|dates?\s+(?:do\s+not|don't)\s+match", text, re.I):
        req = re.search(
            r"request(?:ing|ed)\s+(?:an?\s+)?(?P<kind>[A-Za-z/ ]*?leave)\s+(?:from|for\s+the\s+dates)\s+"
            r"(?P<a>" + _DATE + r")\s*(?:-|to|through)\s*(?P<b>" + _DATE + r")", text, re.I)
        sup = re.search(
            r"support(?:ing|s|ed)\s+(?P<what>[A-Za-z/ ,]*?)\s*(?:dates\s+)?from\s+"
            r"(?P<a>" + _DATE + r")\s*(?:-|to|through)\s*(?P<b>" + _DATE + r")", text, re.I)
        if req and sup:
            kind = req.group("kind").strip()
            what = sup.group("what").strip().rstrip(",") or "the dates"
            notes = (
                f"Please confirm or adjust the leave dates. As Employee have requested "
                f"{('an ' + kind.lower()) if kind.lower().startswith('intermittent') else kind.lower()} "
                f"for the dates {req.group('a')} - {req.group('b')}. However, the provider is supporting "
                f"{what} from {sup.group('a')} - {sup.group('b')}."
            )
            form_ref = "Question 1a" if "continuous" in kind.lower() else "Question 3a(i), 3b(i)"
        else:
            # could not read both date ranges: keep the CM's own sentence rather than inventing one
            first = re.split(r"(?<=[a-z0-9])\.\s+(?=[A-Z])", text)
            notes = "Please confirm or adjust the leave dates. " + " ".join(
                s for s in first if re.search(_DATE, s)
            ).strip()
            form_ref = "Question 3a(i), 3b(i)"
        items.append({
            "template_row_idx": 15,
            "section": "PART C: AMOUNT OF LEAVE NEEDED",
            "section_idx": 13,
            "section_form_ref": "page 4",
            "what_needs_attention": DATE_MISMATCH_QUESTION,
            "provider_notes": notes,
            "find_it_on_form": form_ref,
        })

    if re.search(r"different\s+leave\s+types?", text, re.I):
        rng = r"(" + _DATE + r")\s*(?:-|to|through)\s*(" + _DATE + r")"
        req = re.search(r"request(?:ing|ed)\s+(continuous|intermittent|reduced(?:\s+schedule)?)\s+leave\s+from\s+" + rng, text, re.I)
        sup = re.findall(
            r"(continuous|intermittent|reduced(?:\s+schedule)?)\s+leave(\s+for\s+incapacity)?\s+from\s+" + rng,
            re.split(r"\.\s+(?=[A-Z])", text[text.lower().find("supporting"):])[0] if "supporting" in text.lower() else "", re.I)
        if req and sup:
            kinds = list(dict.fromkeys(s[0].lower() for s in sup))
            names = [kinds[0].capitalize()] + kinds[1:]
            what = (f"The health care provider certified you for {'both ' if len(kinds) > 1 else ''}"
                    f"{' and '.join(names)} leave, but you requested {req.group(1).lower()}.")
            sup_desc = " and ".join(f"{s[0].lower()} leave{s[1].lower()} from {s[2]} - {s[3]}" for s in sup)
            notes = (f"Employee have requested {req.group(1).lower()} leave for dates {req.group(2)} - {req.group(3)}; "
                     f"however, the health care provider is supporting {'both ' if len(sup) > 1 else ''}{sup_desc}. "
                     f"Please have your provider review and indicate the leave type they are supporting.")
            refs = list(dict.fromkeys("1a" if k == "continuous" else "3a (i)(ii),3b(i),(ii)" for k in kinds))
            form_ref = "Question " + ", ".join(refs)
        else:
            # could not read the date ranges: keep the CM's own sentence rather than inventing one
            what = "The health care provider certified you for a different leave type than you requested."
            notes = text + " Please have your provider review and indicate the leave type they are supporting."
            form_ref = "Question 1, 3"
        items.append({
            "template_row_idx": 16,
            "section": "PART C: AMOUNT OF LEAVE NEEDED",
            "section_idx": 13,
            "section_form_ref": "page 4",
            "what_needs_attention": what,
            "provider_notes": notes,
            "find_it_on_form": form_ref,
        })

    if re.search(r"chiropract|\bDC\b", text, re.I):
        items.append({
            "template_row_idx": 22,
            "section": "PART D: HEALTH CARE PROVIDER SIGNATURE",
            "section_idx": 20,
            "section_form_ref": "page 4",
            "what_needs_attention": CHIROPRACTOR_WHAT_NEEDS,
            "provider_notes": CHIROPRACTOR_PROVIDER_NOTES,
            "find_it_on_form": "",  # base letter leaves this cell blank
        })
    return items


def extract_ccr_paragraphs(raw_text: str) -> List[str]:
    """
    Extract the CCR notes section and segment into discrete deficiency items.
    Strips internal CM closing notes and boilerplate lines.
    Returns [] when the text has no clarification section (no 'CCR notes:', 'Clarification is needed for:'
    or 'Decision:'), instead of treating the whole note as a deficiency.
    """
    # 1. Isolate text after CCR notes: / Clarification is needed for: / Decision:
    ccr_body, kind = _isolate_ccr_body(raw_text)
    if kind in ("none", "decision"):
        return []

    # Normalize newlines
    ccr_body = ccr_body.replace("\r\n", "\n")

    # 2. Split on known trigger phrases if multiple items are concatenated
    trigger_pat = r"(?=(" + "|".join(KNOWN_ITEM_TRIGGERS) + r"))"
    raw_segments = [s.strip() for s in re.split(trigger_pat, ccr_body, flags=re.I) if s.strip()]

    # If trigger split didn't create distinct chunks, split by paragraph or bullets
    items_to_clean: List[str] = []
    if len(raw_segments) > 1:
        items_to_clean = raw_segments
    elif re.search(r"^\s*[-*•]\s+", ccr_body, re.M):
        items_to_clean = [p.strip() for p in re.split(r"^\s*[-*•]\s+", ccr_body, flags=re.M) if p.strip()]
    elif "\n\n" in ccr_body:
        items_to_clean = [p.strip() for p in re.split(r"\n\s*\n", ccr_body) if p.strip()]
    else:
        items_to_clean = [p.strip() for p in ccr_body.split("\n") if p.strip()]

    # 3. Filter out boilerplate
    clean_items: List[str] = []
    for it in items_to_clean:
        # Check against full trigger match without content
        if any(re.fullmatch(trig, it, re.I) for trig in KNOWN_ITEM_TRIGGERS):
            continue
        is_bp = False
        for bp in BOILERPLATE_PATTERNS:
            if re.search(bp, it, re.I):
                is_bp = True
                break
        if not is_bp and len(it) > 10:
            clean_items.append(it)

    return clean_items


def match_item_to_catalog(item_text: str) -> Optional[Dict[str, Any]]:
    """
    Match an item text against TEMPLATE_CATALOG and extract what_needs_attention,
    provider_notes, and find_it_on_form.
    """
    matched_row_idx = None
    for row_idx, cat in TEMPLATE_CATALOG.items():
        if any(re.search(pat, item_text, re.I) for pat in cat["keywords"]):
            matched_row_idx = row_idx
            break

    if not matched_row_idx:
        return None

    cat = TEMPLATE_CATALOG[matched_row_idx]

    # Decompose into what_needs_attention vs provider_notes
    if "?" in item_text:
        q_pos = item_text.find("?")
        q_part = item_text[:q_pos + 1].strip()
        rest = item_text[q_pos + 1:].strip()

        # Check for observation prefix like 'As provider checked G; None of the above(Part A question 1).'
        if rest.lower().startswith("as provider checked") or rest.lower().startswith("provider checked") or rest.lower().startswith("as provider selected"):
            dot_pos = rest.find(".")
            if dot_pos != -1:
                obs = rest[:dot_pos].strip()
                notes = rest[dot_pos + 1:].strip()
            else:
                obs = rest.strip()
                notes = cat["default_provider_note"]

            # Clean form reference artifacts from observation (e.g. '(Part A question 1)')
            obs_clean = re.sub(r"\(Part\s+[A-D]\s+question\s+\d+\)", "", obs).strip().rstrip(";")
            what_needs = f"{q_part}\n{obs_clean}"
            if not notes:
                notes = cat["default_provider_note"]
        else:
            what_needs = q_part
            notes = rest if rest else cat["default_provider_note"]
    else:
        what_needs = cat["question"]
        notes = item_text

    return {
        "template_row_idx": matched_row_idx,
        "section": cat["section"],
        "section_idx": cat["section_idx"],
        "section_form_ref": cat["section_form_ref"],
        "what_needs_attention": what_needs,
        "provider_notes": notes,
        "find_it_on_form": cat["form_ref"]
    }


def parse_ccr_data(raw_text: str) -> Dict[str, Any]:
    """
    Main entry point: Parse CCR notes, paperwork due date, and deficiency items.
    
    Returns:
        {
            "paperwork_due_date": "October 26, 2026",
            "determination_due_date": "October 27, 2026",
            "clarifications": [
                {
                    "template_row_idx": 2,
                    "section": "PART A: MEDICAL FACTS",
                    "section_idx": 1,
                    "section_form_ref": "page 2 and 3",
                    "what_needs_attention": "...",
                    "provider_notes": "...",
                    "find_it_on_form": "..."
                },
                ...
            ]
        }
    """
    if not raw_text:
        return {"paperwork_due_date": None, "determination_due_date": None, "clarifications": []}

    p_due, d_due = extract_due_dates(raw_text)
    body, kind = _isolate_ccr_body(raw_text)

    if kind == "decision":
        candidates = _decision_items(body)
    else:
        candidates = [m for m in (match_item_to_catalog(p) for p in extract_ccr_paragraphs(raw_text)) if m]

    clarifications: List[Dict[str, Any]] = []
    seen_rows = set()
    for matched in candidates:
        row_idx = matched["template_row_idx"]
        if row_idx not in seen_rows:
            seen_rows.add(row_idx)
            clarifications.append(matched)

    # Sort clarifications by canonical template row index
    clarifications.sort(key=lambda x: x["template_row_idx"])

    logger.info(
        f"CCR Parser result: {len(clarifications)} deficient items parsed. "
        f"Paperwork due: {p_due}, Determination due: {d_due}"
    )

    return {
        "paperwork_due_date": p_due,
        "determination_due_date": d_due,
        "clarifications": clarifications
    }
