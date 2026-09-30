"""
LeavesPro Clarification Letter — Web UI

A Flask app that presents a form for all inputs required by
fill_clarification_letter.py, then runs the pipeline and emails the result.

Usage:
    pip install flask
    python app.py
    Open http://127.0.0.1:5000 in your browser.
"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import uuid
from pathlib import Path

from flask import Flask, render_template, request, jsonify, send_file

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------
_SCRIPT_DIR = Path(__file__).resolve().parent
_PROJECT_DIR = _SCRIPT_DIR.parent  # LeavesPro root

app = Flask(__name__, template_folder=str(_SCRIPT_DIR / "templates"))
app.secret_key = os.urandom(32)

# Store running jobs keyed by job_id
_jobs: dict = {}
_jobs_lock = threading.Lock()

# Allowed PDF extensions
ALLOWED_EXTENSIONS = {".pdf"}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _bool_field(val) -> bool:
    """Convert form checkbox / select value to bool."""
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.lower() in ("true", "1", "on", "yes")
    return bool(val)


def _optional_str(val) -> str | None:
    """Return None for empty strings so JSON has null rather than ''."""
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _optional_float(val):
    if val is None or str(val).strip() == "":
        return None
    try:
        return float(val)
    except ValueError:
        return None


def _optional_int(val):
    if val is None or str(val).strip() == "":
        return None
    try:
        return int(val)
    except ValueError:
        return None


def build_leave_config(form: dict) -> dict:
    """Build the leave_request_config.json structure from form data."""
    return {
        "leave_metadata": {
            "leave_id": _optional_str(form.get("leave_id")),
            "client_name": _optional_str(form.get("client_name")),
            "date_form_received": _optional_str(form.get("date_form_received")),
        },
        "employee": {
            "employee_id": _optional_str(form.get("employee_id_config")),
            "name": _optional_str(form.get("employee_name")),
            "employer_name": _optional_str(form.get("employer_name")),
            "work_schedule": {
                "hours_per_week": _optional_float(form.get("work_hours_per_week")),
                "schedule_description": _optional_str(form.get("work_schedule_desc")),
            },
        },
        "family_member": {
            "name": _optional_str(form.get("family_member_name")),
            "relationship": _optional_str(form.get("family_member_relationship")),
            "date_of_birth": _optional_str(form.get("family_member_dob")),
        },
        "leave_application": {
            "leave_reason": _optional_str(form.get("leave_reason")) or "own_health_condition",
            "continuous": {
                "requested": _bool_field(form.get("continuous_requested")),
                "start_date": _optional_str(form.get("continuous_start")),
                "end_date": _optional_str(form.get("continuous_end")),
            },
            "intermittent": {
                "requested": _bool_field(form.get("intermittent_requested")),
                "start_date": _optional_str(form.get("intermittent_start")),
                "end_date": _optional_str(form.get("intermittent_end")),
                "estimated_episodes_per_period": _optional_int(form.get("episodes_per_period")),
                "period_days": _optional_int(form.get("period_days")),
                "episode_duration_hours_or_days": _optional_str(form.get("episode_duration")),
            },
            "reduced_schedule": {
                "requested": _bool_field(form.get("reduced_requested")),
                "start_date": _optional_str(form.get("reduced_start")),
                "end_date": _optional_str(form.get("reduced_end")),
                "hours_per_day": _optional_float(form.get("reduced_hours_per_day")),
                "days_per_week": _optional_float(form.get("reduced_days_per_week")),
            },
        },
        "determination": {
            "determination_due_date": _optional_str(form.get("determination_due_date")),
            "current_leave_status": _optional_str(form.get("current_leave_status")) or "Pending",
            "partially_determined": _bool_field(form.get("partially_determined")),
            "partial_determination_start": _optional_str(form.get("partial_start")),
            "partial_determination_end": _optional_str(form.get("partial_end")),
        },
        "leavepro_data": {
            "leavepro_employee_name": _optional_str(form.get("lp_employee_name")),
            "leavepro_family_member_name": _optional_str(form.get("lp_family_member_name")),
            "leavepro_work_schedule_hours_per_week": _optional_float(form.get("lp_work_hours")),
            "leavepro_leave_type_on_file": _optional_str(form.get("lp_leave_type")),
            "leavepro_leave_reason_on_file": _optional_str(form.get("lp_leave_reason")),
        },
        "form_completeness_expectations": {
            "is_standard_chcp_form": _bool_field(form.get("is_standard_chcp", "true")),
            "part_a": {
                "q1_serious_health_condition_required": _bool_field(form.get("pa_q1_required", "true")),
                "q1_none_of_above_triggers_clarification": _bool_field(form.get("pa_q1_none_triggers", "true")),
                "q2_job_duties_required": _bool_field(form.get("pa_q2_required")),
                "q3_icd_code_and_medical_facts_required": _bool_field(form.get("pa_q3_required", "true")),
                "q4_adls_caregiving_required": _bool_field(form.get("pa_q4_required")),
                "q5_treatment_dates_required": _bool_field(form.get("pa_q5_required", "true")),
            },
            "part_b": {
                "specialist_contact_required_if_referred": _bool_field(form.get("pb_specialist_required", "true")),
            },
            "part_c": {
                "leave_dates_required": _bool_field(form.get("pc_dates_required", "true")),
            },
            "part_d": {
                "signature_required": _bool_field(form.get("pd_signature_required", "true")),
                "date_signed_required": _bool_field(form.get("pd_date_required", "true")),
                "address_required": _bool_field(form.get("pd_address_required", "true")),
                "phone_fax_required": _bool_field(form.get("pd_phone_required", "true")),
                "legibility_required": _bool_field(form.get("pd_legibility_required", "true")),
            },
        },
        "client_configuration": {
            "requires_cover_page_with_letter": _bool_field(form.get("cc_cover_page")),
            "client_phone_number": _optional_str(form.get("cc_client_phone")),
            "client_fax_number": _optional_str(form.get("cc_client_fax")),
            "client_mailbox_name": _optional_str(form.get("cc_mailbox_name")),
            "qualified_provider_types": [
                t.strip()
                for t in (form.get("cc_qualified_types") or "MD,DO,NP,PA,CNM,LCSW,PhD,PsyD,DC_with_addendum").split(",")
                if t.strip()
            ],
            "unqualified_provider_types": [
                t.strip()
                for t in (form.get("cc_unqualified_types") or "RN").split(",")
                if t.strip()
            ],
            "chiropractor_addendum_required": _bool_field(form.get("cc_chiro_addendum")),
            "attach_blank_chcp_with_letter": _bool_field(form.get("cc_attach_blank")),
            "upload_url": _optional_str(form.get("cc_upload_url")),
            "fax_number": _optional_str(form.get("cc_fax_number")),
            "mailing_address": _optional_str(form.get("cc_mailing_address")),
        },
    }


def _run_pipeline(job_id: str, cmd: list[str], env: dict):
    """Execute the fill_clarification_letter pipeline in a background thread."""
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            cwd=str(_SCRIPT_DIR),
        )
        output_lines = []
        for line in proc.stdout:
            output_lines.append(line)
        proc.wait()
        with _jobs_lock:
            _jobs[job_id]["status"] = "completed" if proc.returncode == 0 else "failed"
            _jobs[job_id]["output"] = "".join(output_lines)
            _jobs[job_id]["returncode"] = proc.returncode
    except Exception as exc:
        with _jobs_lock:
            _jobs[job_id]["status"] = "failed"
            _jobs[job_id]["output"] = f"Error launching pipeline: {exc}"
            _jobs[job_id]["returncode"] = -1


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/submit", methods=["POST"])
def submit():
    """Accept form data, build config, run the pipeline."""
    form = request.form.to_dict()

    # --- Build leave_request_config.json ---
    leave_cfg = build_leave_config(form)
    config_path = _SCRIPT_DIR / "leave_request_config.json"
    config_path.write_text(json.dumps(leave_cfg, indent=2), encoding="utf-8")

    # --- Handle PDF upload ---
    pdf_path = ""
    pdf_file = request.files.get("pdf_file")
    if pdf_file and pdf_file.filename:
        ext = Path(pdf_file.filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            return jsonify({"error": f"Invalid file type '{ext}'. Only PDF files are allowed."}), 400
        # Sanitize filename
        safe_name = Path(pdf_file.filename).name.replace("..", "").replace("/", "").replace("\\", "")
        dest = _PROJECT_DIR / "Extractions" / safe_name
        pdf_file.save(str(dest))
        pdf_path = str(dest)

    # --- Build CLI command ---
    tenant = form.get("tenant", "").strip() or "FISERV"
    employer_id_param = form.get("employer_id", "").strip()
    employee_id_param = form.get("employee_id", "").strip()
    leave_id = form.get("leave_id", "").strip()
    environment = form.get("environment", "").strip().lower() or "qa"
    dry_run = _bool_field(form.get("dry_run"))

    if not ((employer_id_param and employee_id_param) or leave_id):
        if not dry_run:
            return jsonify({"error": "Either (Employer ID & Employee ID) or a Leave ID are required (or enable Dry Run)."}), 400
        tenant = tenant or "DRY"
        employer_id_param = employer_id_param or "000"
        employee_id_param = employee_id_param or "000"

    script_path = str(_SCRIPT_DIR / "fill_clarification_letter.py")
    cmd = [sys.executable, script_path, "--env", environment]

    if employer_id_param and employee_id_param:
        config_str = f"tenant={tenant},employerId={employer_id_param},employeeId={employee_id_param}"
        cmd += ["--config", config_str]
    elif tenant:
        cmd += ["--tenant", tenant]

    if leave_id:
        cmd += ["--leave-id", leave_id]

    if pdf_path:
        cmd += ["--pdf", pdf_path]

    cmd += ["--leave-config", str(config_path)]

    if dry_run:
        cmd.append("--dry-run")

    # Pass current env (includes ALIGHT_TOKEN if set)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"  # prevent cp1252 crashes on Unicode output

    # Optional: override email recipients from the form
    email_to = form.get("email_recipients", "").strip()
    if email_to:
        env["LEAVESPRO_EMAIL_TO"] = email_to

    # --- Launch pipeline in background ---
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        _jobs[job_id] = {
            "status": "running",
            "output": "",
            "returncode": None,
            "email_to": email_to,
        }

    t = threading.Thread(target=_run_pipeline, args=(job_id, cmd, env), daemon=True)
    t.start()

    return jsonify({"job_id": job_id, "message": "Pipeline started."})


@app.route("/status/<job_id>")
def job_status(job_id):
    """Poll for job status and output."""
    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found."}), 404
    return jsonify({
        "status": job["status"],
        "output": job["output"],
        "returncode": job["returncode"],
    })


@app.route("/download")
def download():
    """Download the generated clarification letter DOCX."""
    primary = _SCRIPT_DIR / "Clarification_Letter_Filled.docx"
    alt = _SCRIPT_DIR / "Clarification_Letter_Filled_new.docx"
    path = primary if primary.exists() else alt if alt.exists() else None
    if not path:
        return jsonify({"error": "No generated letter found."}), 404
    return send_file(str(path), as_attachment=True)


@app.route("/mailbox/check", methods=["GET"])
def mailbox_check():
    """Verify mailbox connectivity and return status."""
    try:
        from process_mailbox import check_mailbox_access
        res = check_mailbox_access()
        return jsonify(res)
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


@app.route("/mailbox/unread", methods=["GET"])
def mailbox_unread():
    """Fetch unread emails and detect Leave IDs / attachments."""
    try:
        from process_mailbox import process_mailbox as _get_unread
        top = int(request.args.get("top", 10))
        folder = request.args.get("folder", "Inbox")
        results = _get_unread(folder_name=folder, top=top, download_files=False)
        return jsonify({"status": "success", "emails": results})
    except Exception as exc:
        return jsonify({"status": "error", "error": str(exc)}), 500


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print(f"LeavesPro UI starting at http://127.0.0.1:5000")
    print(f"Script dir: {_SCRIPT_DIR}")
    app.run(debug=True, host="127.0.0.1", port=5000)
