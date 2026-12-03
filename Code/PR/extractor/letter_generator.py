"""
Word document generator for Clarification Letters.
Fills employee/client details and dynamically populates provider notes across all 23 table rows.
Highlights triggered deficiency rows in bright green while preserving non-deficient rows with extracted provider notes.
"""
import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from docx import Document
from docx.enum.text import WD_COLOR_INDEX
from docx.shared import RGBColor
from docx.shared import RGBColor, Pt
import client_info

logger = logging.getLogger(__name__)

TEMPLATE_PATH = os.environ.get(
    "CLARIFICATION_TEMPLATE_PATH",
    str(Path(__file__).parent / "Clarification Letter Template.docx")
)

ROW_NOTES_MAPPERS = [
    ("factors (1a through 1g)", "part_a_factors"),
    ("dates for the overnight stay", "part_a_inpatient_dates"),
    ("specific job duties", "part_a_job_duties"),
    ("specific symptoms or treatments", "part_a_symptoms_diagnosis"),
    ("need to do for your family member", "part_a_caregiving"),
    ("when did this health condition start", "part_a_start_date_frequency"),
    ("medications medically necessary", "part_b_medications"),
    ("another provider involved", "part_b_other_provider"),
    ("who specifically", "part_b_provider_contact"),
    ("kind of specialist", "part_b_specialist_type"),
    ("when are you requesting continuous leave", "part_c_continuous_dates"),
    ("anticipate you will need to be away", "part_c_intermittent_details"),
    ("taken time off related to this health condition prior", "part_c_prior_time_off"),
    ("only forms signed, dated", "part_d_signature_details"),
]

SECTION_HEADERS = [
    "part a: medical facts",
    "part b: treatment needed",
    "part c: amount of leave needed",
    "part d: health care provider signature",
]

RULE_TO_TABLE_ROW_KEYWORDS = {
    1:  ["when are you requesting continuous leave"],
    2:  ["when are you requesting continuous leave"],
    3:  ["when are you requesting continuous leave"],
    4:  ["anticipate you will need to be away", "frequency"],
    5:  ["anticipate you will need to be away", "duration"],
    6:  ["anticipate you will need to be away", "frequency"],
    7:  ["another provider involved", "who specifically", "kind of specialist"],
    8:  ["dates listed on the employee statement", "different from the dates"],
    9:  ["factors (1a through 1g)"],
    10: ["dates listed on the employee statement", "different from the dates", "typo", "year"],
    11: ["only forms signed, dated"],
    12: ["only forms signed, dated"],
    13: ["health care provider section is illegible"],
    14: ["dates listed on the employee statement", "different from the dates", "mismatch"],
    15: ["certified you for continuous leave, but you requested reduced", "selected intermittent/reduced schedule"],
    16: ["selected intermittent/reduced schedule"],
}


def parse_appian_notes(text: str) -> dict:
    """Extract clinical details from Appian claim notes in the email body."""
    notes = {}
    if not text:
        return notes

    # Part A Q1: Serious Health Conditions
    m = re.search(
        r"Part A\s*-\s*Medical Facts\s*-\s*Question 1\s*(.*?)(?=Part A\s*-\s*Medical Facts\s*-\s*Question\s*[2-9]|Part B|Part C|Part D|CCR notes|Clarification|Paperwork|$)",
        text,
        re.DOTALL | re.IGNORECASE
    )
    if m:
        notes["part_a_factors"] = m.group(1).strip()

    # Part A Q2: Job Duties
    m = re.search(
        r"Part A\s*-\s*Medical Facts\s*-\s*Question 2\s*(.*?)(?=Part A\s*-\s*Medical Facts\s*-\s*Question 3|Part B|Part C|Part D|CCR notes|Clarification|Paperwork|$)",
        text,
        re.DOTALL | re.IGNORECASE
    )
    if m:
        notes["part_a_job_duties"] = m.group(1).strip()

    # Part A Q3: Diagnosis / Symptoms
    m = re.search(
        r"Part A\s*-\s*Medical Facts\s*-\s*Question 3\s*(.*?)(?=Part B|Part C|Part D|CCR notes|Clarification|Paperwork|$)",
        text,
        re.DOTALL | re.IGNORECASE
    )
    if m:
        v = m.group(1).strip()
        v = re.sub(r"ICD Code:\s*$", "", v, flags=re.IGNORECASE).strip()
        notes["part_a_symptoms_diagnosis"] = v

    # Part B: Treatment Needed / Medications / Referral
    m = re.search(
        r"Part B\s*[\-\–]\s*Treatment Needed\s*(.*?)(?=Part C|Part D|CCR notes|Clarification|Paperwork|$)",
        text,
        re.DOTALL | re.IGNORECASE
    )
    if m:
        bt = m.group(1).strip()
        med = re.search(r"Medication Prescribed:\s*([^\n\•]+)", bt, re.IGNORECASE)
        if med:
            notes["part_b_medications"] = f"Medication Prescribed: {med.group(1).strip()}"
        ref = re.search(r"Refer(?:r)?ed\s+to\s+othe?r?\s+healthcare\s+provider:\s*([^\n]+)", bt, re.IGNORECASE)
        if ref:
            notes["part_b_other_provider"] = f"Referred to other healthcare provider: {ref.group(1).strip()}"
        if not med and not ref:
            notes["part_b_medications"] = bt

    # Part C: Amount of Leave Needed (Intermittent or Continuous)
    m = re.search(
        r"Part C\s*-\s*Amount of Leave Needed\s*(.*?)(?=Part D|Decision|Clarification|Paperwork|CCR notes|$)",
        text,
        re.DOTALL | re.IGNORECASE
    )
    if m:
        ct = m.group(1).strip()
        has_cont = "continuous" in ct.lower()
        has_interm = "intermittent" in ct.lower()
        if has_cont and not has_interm:
            # continuous dates belong under the "requesting continuous leave" row, not the intermittent row
            notes["part_c_continuous_dates"] = ct
        else:
            notes["part_c_intermittent_details"] = ct
        if has_cont:
            notes["part_c_leave_type"] = "Continuous Leave"
        elif has_interm:
            notes["part_c_leave_type"] = "Intermittent Leave"

    # Part D: Provider Signature
    m = re.search(
        r"Part D\s*-\s*(?:Health Care\s*)?Provider\s*Signature\s*(.*?)(?=Decision|Clarification|Paperwork|CCR notes|$)",
        text,
        re.DOTALL | re.IGNORECASE
    )
    if m:
        notes["part_d_signature_details"] = m.group(1).strip()

    return notes


def extract_all_provider_notes(leave_config: dict) -> dict:
    """Extract notes across tiers: Appian regex, table_row_notes, and structured fallback."""
    raw_text = leave_config.get("raw_text", "")
    notes = parse_appian_notes(raw_text)

    extracted_form = leave_config.get("extracted_form", {}) or {}
    tr_notes = extracted_form.get("table_row_notes", {}) or {}

    # Merge Claude's table_row_notes for any missing items
    for k, v in tr_notes.items():
        if v and str(v).strip().lower() not in ("none", "null", "not_specified", "not specified", "n/a", "") and not notes.get(k):
            notes[k] = str(v).strip()

    # Fallback to structured fields if still missing
    if not notes.get("part_a_factors"):
        cats = (extracted_form.get("serious_health_condition", {}) or {}).get("categories_selected", [])
        if cats:
            notes["part_a_factors"] = "\n".join(f"• {c}" for c in cats)

    if not notes.get("part_a_job_duties"):
        inability = (extracted_form.get("job_functions", {}) or {}).get("inability_details")
        if inability:
            notes["part_a_job_duties"] = str(inability)

    if not notes.get("part_a_symptoms_diagnosis"):
        diag = (extracted_form.get("medical_facts", {}) or {}).get("diagnosis")
        symptoms = (extracted_form.get("medical_facts", {}) or {}).get("symptoms_or_treatments")
        parts = []
        if diag:
            parts.append(f"Medical Diagnosis: {diag}")
        if symptoms:
            parts.append(f"Symptoms: {symptoms}")
        if parts:
            notes["part_a_symptoms_diagnosis"] = "\n".join(parts)

    if not notes.get("part_b_medications"):
        trt = extracted_form.get("treatment_and_referrals", {}) or {}
        if trt.get("treatment_dates"):
            notes["part_b_medications"] = f"Treatment Dates: {', '.join(trt['treatment_dates'])}"

    if not notes.get("part_b_other_provider"):
        trt = extracted_form.get("treatment_and_referrals", {}) or {}
        ref = trt.get("referred_to_specialist")
        if ref is not None:
            notes["part_b_other_provider"] = f"Referred to other healthcare provider: {'YES' if ref else 'NO'}"
            if trt.get("specialist_name"):
                notes["part_b_provider_contact"] = f"Specialist: {trt['specialist_name']} ({trt.get('specialist_contact', '')})"

    if not notes.get("part_c_intermittent_details"):
        leave_amt = extracted_form.get("amount_of_leave_needed", {}) or {}
        interm = leave_amt.get("intermittent_frequency_duration")
        if interm:
            notes["part_c_intermittent_details"] = str(interm)

    if not notes.get("part_d_signature_details"):
        hcp = extracted_form.get("health_care_provider", {}) or {}
        hcp_lines = []
        if hcp.get("name"):
            hcp_lines.append(f"Name: {hcp['name']}")
        if hcp.get("medical_specialty"):
            hcp_lines.append(f"Specialty: {hcp['medical_specialty']}")
        if hcp.get("signature_present") is not None:
            sig = "Signed" if hcp["signature_present"] else "Not Signed"
            hcp_lines.append(f"Signature: {sig}")
        if hcp.get("date_signed"):
            hcp_lines.append(f"Signature Date: {hcp['date_signed']}")
        if hcp_lines:
            notes["part_d_signature_details"] = "\n".join(hcp_lines)

    return notes


def _set_cell_text(cell, text: str, highlight_color=None):
    """Set text of a table cell, removing extra paragraphs and optionally highlighting runs."""
    p0 = cell.paragraphs[0]
    p0.clear()
    for p in cell.paragraphs[1:]:
        p_elem = p._element
        p_elem.getparent().remove(p_elem)
    run = p0.add_run(text)
    if highlight_color is not None:
        run.font.highlight_color = highlight_color


def populate_table_provider_notes(table, notes: dict, assessment: dict):
    """Populate Column 1 ('Provider notes') across all 23 rows and highlight deficiencies in bright green."""
    triggered = assessment.get("triggered_rules", [])
    rule_questions = {}
    for r in triggered:
        if isinstance(r, dict):
            num = r.get("rule_number")
            if isinstance(num, str):
                m = re.search(r"\d+", num)
                num = int(m.group(0)) if m else None
            q = r.get("clarification_question") or r.get("description") or ""
            if num and q:
                rule_questions[int(num)] = q
        elif isinstance(r, str):
            m = re.search(r"Rule\s*(\d+)", r, re.IGNORECASE)
            if m:
                rule_questions[int(m.group(1))] = r

    filled_rows = set()
    for ri in range(1, len(table.rows)):
        c0 = table.rows[ri].cells[0]
        c1 = table.rows[ri].cells[1]
        c0_text = c0.text.lower().strip()

        if any(sh in c0_text for sh in SECTION_HEADERS):
            continue

        matched_key = None
        for kw, note_k in ROW_NOTES_MAPPERS:
            if kw in c0_text:
                matched_key = note_k
                break

        raw_note = notes.get(matched_key) if matched_key else None
        note_val = raw_note if (raw_note and str(raw_note).strip().lower() not in ("none", "null", "not_specified", "not specified", "n/a", "")) else None

        # Check if this row is triggered by any deficiency rule
        matched_q = None
        for r_num, q_text in rule_questions.items():
            for rkw in RULE_TO_TABLE_ROW_KEYWORDS.get(r_num, []):
                if rkw in c0_text:
                    matched_q = q_text
                    break
            if matched_q:
                break

        if matched_q:
            # Highlight Col 0 runs in green
            for cp in c0.paragraphs:
                for cr in cp.runs:
                    cr.font.highlight_color = WD_COLOR_INDEX.BRIGHT_GREEN
            
            # Format Col 1: Provider note (if available) + Clarification Needed
            full_col1_text = f"{note_val}\n\n[Clarification Needed]: {matched_q}" if note_val else matched_q
            _set_cell_text(c1, full_col1_text, highlight_color=WD_COLOR_INDEX.BRIGHT_GREEN)
            filled_rows.add(ri)
        elif note_val:
            # Populated provider note (e.g. Part A, Part B, Part C, Part D):
            # Highlight Col 0 in green
            for cp in c0.paragraphs:
                for cr in cp.runs:
                    cr.font.highlight_color = WD_COLOR_INDEX.BRIGHT_GREEN
            # Replace boilerplate instruction with provider note and highlight in green
            _set_cell_text(c1, note_val, highlight_color=WD_COLOR_INDEX.BRIGHT_GREEN)
            filled_rows.add(ri)

    _prune_unfilled_rows(table, filled_rows)


def _prune_unfilled_rows(table, filled_rows: set):
    """
    Keep only the header row, the rows that received data, and the section header rows that still have a
    kept row beneath them. If nothing was filled the template is left intact rather than emptied.
    """
    if not filled_rows:
        logger.info("No table rows received provider data; leaving the full template table in place.")
        return

    rows = list(table.rows)
    keep = {0} | set(filled_rows)
    section_idx = None
    for ri in range(1, len(rows)):
        if any(sh in rows[ri].cells[0].text.lower().strip() for sh in SECTION_HEADERS):
            section_idx = ri
        elif ri in filled_rows and section_idx is not None:
            keep.add(section_idx)

    for ri in range(len(rows) - 1, 0, -1):
        if ri not in keep:
            table._tbl.remove(rows[ri]._tr)
    logger.info(f"Pruned table to {len(keep)} rows (header + {len(filled_rows)} filled + section headers).")


def _update_cell(cell, text: str, bold: bool = False, highlight=None, font_size_pt: int = 10):
    """Set text on cell, preserving cell properties while ensuring font size and highlight."""
    cell.text = text
    for p in cell.paragraphs:
        for r in p.runs:
            r.font.size = Pt(font_size_pt)
            if bold:
                r.font.bold = True
            if highlight:
                r.font.highlight_color = highlight


def populate_table_with_pruning(table, clarifications: list):
    """
    Populate Table 0 dynamically with only the deficient items and prune non-deficient rows.
    Preserves exact XML borders, cell shading, and column widths by modifying template rows in-place.
    """
    if not clarifications:
        return

    # Check if we can perform in-place pruning using template row indices
    can_use_inplace = len(table.rows) >= 23 and all(it.get("template_row_idx") for it in clarifications)

    if can_use_inplace:
        keep_rows = {0}  # Row 0 is the table header
        for item in clarifications:
            sec_idx = item.get("section_idx", 1)
            row_idx = item.get("template_row_idx")
            keep_rows.add(sec_idx)
            keep_rows.add(row_idx)

            row = table.rows[row_idx]
            _update_cell(row.cells[0], item.get("what_needs_attention", ""), highlight=WD_COLOR_INDEX.BRIGHT_GREEN)
            _update_cell(row.cells[1], item.get("provider_notes", ""), highlight=WD_COLOR_INDEX.BRIGHT_GREEN)
            if "find_it_on_form" in item:  # an explicit "" clears the template's default reference
                _update_cell(row.cells[2], item.get("find_it_on_form") or "")

        # Remove unneeded rows from bottom to top to preserve indices
        for i in range(len(table.rows) - 1, 0, -1):
            if i not in keep_rows:
                table._tbl.remove(table.rows[i]._tr)
    else:
        # Fallback to rebuilding if template rows do not match standard 23 rows
        for r in list(table.rows)[1:]:
            table._tbl.remove(r._tr)

        curr_sec = None
        for item in clarifications:
            sec = (item.get("section") or "PART C: AMOUNT OF LEAVE NEEDED").upper().strip()
            sec_ref = item.get("section_form_ref", "")
            if sec != curr_sec:
                curr_sec = sec
                sec_row = table.add_row()
                _update_cell(sec_row.cells[0], sec, bold=True)
                if sec_ref and len(sec_row.cells) > 2:
                    _update_cell(sec_row.cells[2], sec_ref)

            row = table.add_row()
            _update_cell(row.cells[0], item.get("what_needs_attention", ""), highlight=WD_COLOR_INDEX.BRIGHT_GREEN)
            _update_cell(row.cells[1], item.get("provider_notes", ""), highlight=WD_COLOR_INDEX.BRIGHT_GREEN)
            _update_cell(row.cells[2], item.get("find_it_on_form", ""))


def fill_clarification_letter(
    leave_id: str,
    assessment: dict,
    leave_config: dict,
    output_path: str,
    as_of_date: datetime = None,
    clarification_data: dict = None
) -> str:
    """Fill Clarification Letter template with employee details, green highlights, and pruned deficient table rows."""
    if not os.path.exists(TEMPLATE_PATH):
        raise FileNotFoundError(f"Clarification Letter Template not found at {TEMPLATE_PATH}")

    doc = Document(TEMPLATE_PATH)

    emp = leave_config.get("employee", {})
    emp_name = emp.get("name") or "Employee"
    address = emp.get("address") or leave_config.get("address") or {}
    tenant = leave_config.get("leave_metadata", {}).get("tenant") or ""

    # Load client info directly from client_details.txt
    org_key = emp.get("employer_name") or tenant
    c_info = client_info.get_client_info(org_key)
    client_name = c_info.get("display_name") or emp.get("employer_name") or tenant or "Alight Leave Solutions"
    client_phone = c_info.get("phone") or "844-391-6675"
    if client_phone.startswith("+1.") or client_phone.startswith("+1-"):
        client_phone = client_phone[3:]
    client_phone = client_phone.replace(".", "-")
    fax_number = c_info.get("fax") or "518-880-6906"
    if fax_number.startswith("+1.") or fax_number.startswith("+1-"):
        fax_number = fax_number[3:]
    fax_number = fax_number.replace(".", "-")
    portal_url = c_info.get("portal_url") or "https://myleaveproservice.com"
    mailing_address = c_info.get("mailing_address") or "P.O Box 299093 Lewisville, TX 75029-9093"

    today = as_of_date or datetime.now()
    today_str = today.strftime("%B %d, %Y")
    due_date = (today + timedelta(days=10)).strftime("%B %d, %Y")
    submission_date = (today + timedelta(days=9)).strftime("%B %d, %Y")

    # Use explicit due dates from clarification_data if present
    if clarification_data:
        p_due = clarification_data.get("paperwork_due_date")
        d_due = clarification_data.get("determination_due_date")
        if p_due:
            submission_date = p_due
        if d_due:
            due_date = d_due

    city_state_zip = ", ".join(filter(None, [address.get("city"), address.get("state")]))
    if address.get("zip"):
        city_state_zip += f" {address['zip']}"

    replacements = {}
    if emp_name:
        replacements["Employee Name"] = emp_name
    if address.get("line1"):
        replacements["Employee Address Line 1"] = address["line1"]
    else:
        replacements["Employee Address Line 1"] = "<<Not Found>>"

    replacements["Employee Address Line 2"] = address.get("line2", "")

    if city_state_zip:
        replacements["City, State Zip Code"] = city_state_zip
    else:
        replacements["City, State Zip Code"] = "<<Not Found>>"

    if client_name:
        replacements["[Client Name]"] = client_name
    if leave_id:
        replacements["[Leave ID]"] = str(leave_id)
    if client_phone:
        replacements["1.XXX.XXX.XXXX"] = client_phone

    if portal_url:
        replacements["[URL"] = portal_url
        replacements["URL"] = portal_url
        replacements[".com"] = ""
    if mailing_address:
        replacements["[Address]"] = mailing_address

    replacements["[Alight or another program name]"] = "Alight"
    replacements["[Alight or another "] = "Alight"
    replacements["program name"] = ""
    replacements["[Alight or "] = "Alight"
    replacements["Another"] = ""
    replacements[" Program"] = ""
    replacements[" name]"] = ""

    # Replace top date (e.g. August 13, 2026 or July 27, 2026) at the run level
    date_regex = re.compile(r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},\s+\d{4}")
    for p in doc.paragraphs[:20]:  # the date sits below the mailing cover page and logo
        m = date_regex.search(p.text)
        if m:
            target_date_str = m.group(0)
            for r in p.runs:
                if target_date_str in r.text:
                    r.text = r.text.replace(target_date_str, today_str)

    def process_runs(runs, para_text=""):
        for run in runs:
            if run.font.highlight_color != WD_COLOR_INDEX.YELLOW:
                continue
            raw = run.text
            if raw.strip() == "Month XX, year":
                run.text = due_date if ("DUE" in para_text and due_date) else (submission_date or due_date)
                run.font.highlight_color = WD_COLOR_INDEX.BRIGHT_GREEN
                continue

            if raw.strip() == "1.XXX.XXX.XXXX" and "Fax:" in para_text and fax_number:
                run.text = fax_number
                run.font.highlight_color = WD_COLOR_INDEX.BRIGHT_GREEN
                continue

            key = raw if raw in replacements else raw.strip()
            if key in replacements:
                val = replacements[key]
                if val is None:
                    val = ""
                run.text = val
                if val == "<<Not Found>>":
                    run.font.color.rgb = RGBColor(220, 38, 38)
                    run.font.bold = True
                    run.font.highlight_color = None
                else:
                    run.font.highlight_color = WD_COLOR_INDEX.BRIGHT_GREEN if val else None
            elif raw.strip() in ("[", "]"):
                run.text = ""
                run.font.highlight_color = None

    # Delete CM instruction paragraph
    for para in doc.paragraphs:
        if para.text.startswith("[CM:"):
            p_element = para._element
            p_element.getparent().remove(p_element)

    # The template starts with a mailing cover page (Alight return address + employee address); its address
    # line 2 is the first such placeholder in the document. Remove it when the employee has no line 2.
    cover_line2 = None
    if not address.get("line2"):
        cover_line2 = next((p for p in doc.paragraphs if p.text.strip() == "Employee Address Line 2"), None)

    # Process body paragraphs
    for para in doc.paragraphs:
        process_runs(para.runs, para_text=para.text)

    if cover_line2 is not None:
        cover_line2._element.getparent().remove(cover_line2._element)

    # Process table cells for yellow placeholders
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for para in cell.paragraphs:
                    process_runs(para.runs, para_text=para.text)

    # Table 0: Populate provider notes across rows and highlight deficient rows in green with pruning
    if doc.tables:
        table = doc.tables[0]
        clarifications = clarification_data.get("clarifications", []) if clarification_data else []
        if clarifications:
            logger.info(f"Populating Table 0 with {len(clarifications)} pruned clarification items...")
            populate_table_with_pruning(table, clarifications)
        else:
            notes = extract_all_provider_notes(leave_config)
            populate_table_provider_notes(table, notes, assessment)

    doc.save(output_path)
    logger.info(f"Clarification Letter populated and saved to {output_path} ({os.path.getsize(output_path):,} bytes)")
    return output_path
