import os
import secrets
import json
from datetime import datetime
from io import BytesIO
import mimetypes
from functools import wraps

import click
from flask import (
    Flask, abort, flash, redirect, render_template, request, send_from_directory,
    url_for, send_file
)
from flask_sqlalchemy import SQLAlchemy
from flask_wtf import CSRFProtect
from flask_wtf.csrf import CSRFError
from flask_login import (
    LoginManager, UserMixin, current_user, login_required, login_user, logout_user
)
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import boto3
from botocore.exceptions import BotoCoreError, ClientError

BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_DIR = os.path.join(BASE_DIR, "uploads")
os.makedirs(UPLOAD_DIR, exist_ok=True)

app = Flask(__name__, instance_relative_config=True)
os.makedirs(app.instance_path, exist_ok=True)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-change-this-secret")

# Prefer a managed database in production. For SQLite, SQLITE_DB_PATH can point
# to a persistent mounted disk (for example, /var/data/grant_system.db on Render).
database_url = os.environ.get("DATABASE_URL", "").strip()
if database_url.startswith("postgres://"):
    database_url = database_url.replace("postgres://", "postgresql://", 1)
if not database_url:
    sqlite_path = os.environ.get(
        "SQLITE_DB_PATH", os.path.join(app.instance_path, "grant_system.db")
    )
    sqlite_path = os.path.abspath(sqlite_path)
    os.makedirs(os.path.dirname(sqlite_path), exist_ok=True)
    database_url = "sqlite:///" + sqlite_path.replace("\\", "/")
app.config["SQLALCHEMY_DATABASE_URI"] = database_url
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # 20 MB per request
app.config["UPLOAD_FOLDER"] = UPLOAD_DIR

# Cloudflare R2 uses its S3-compatible API. Keep the bucket private.
R2_ACCOUNT_ID = os.environ.get("R2_ACCOUNT_ID", "").strip()
R2_ACCESS_KEY_ID = os.environ.get("R2_ACCESS_KEY_ID", "").strip()
R2_SECRET_ACCESS_KEY = os.environ.get("R2_SECRET_ACCESS_KEY", "").strip()
R2_BUCKET_NAME = os.environ.get("R2_BUCKET_NAME", "").strip()
R2_VALUES = (R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_BUCKET_NAME)
if any(R2_VALUES) and not all(R2_VALUES):
    raise RuntimeError(
        "Cloudflare R2 configuration is incomplete. Set R2_ACCOUNT_ID, "
        "R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, and R2_BUCKET_NAME."
    )
R2_ENABLED = all(R2_VALUES)
R2_CLIENT = None
if R2_ENABLED:
    R2_CLIENT = boto3.client(
        "s3",
        endpoint_url=f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com",
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        region_name="auto",
    )
app.config["ALLOWED_EXTENSIONS"] = {"pdf", "doc", "docx", "odt"}
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

db = SQLAlchemy(app)
csrf = CSRFProtect(app)
login_manager = LoginManager(app)
login_manager.login_view = "login"
login_manager.login_message_category = "warning"

RDG_DOCS = [
    ("rdg_checklist", "FMDS RPC Review and Evaluation Checklist", True),
    ("rdg_form_1a", "UPOU RDG Application Form (Form 1A)", True),
    ("rdg_full_paper", "Full Paper (Form 1 Appendix B)", True),
    ("rdg_acceptance", "Notice/Letter of Acceptance from conference organizer", True),
    ("rdg_conference_info", "Conference information (program, website, or announcement)", True),
    ("rdg_consent", "UPOU RDG Form 1B / co-author consent (if applicable)", False),
    ("rdg_previous_report", "Completion report of previous RDG (if applicable)", False),
    ("rdg_other", "Other supporting documents required under RDG policy", False),
    ("rdg_justification", "Justification letter (if submitting less than 70 days before conference)", False),
]
URG_DOCS = [
    ("urg_form", "FMDS RPC URG Evaluation and Endorsement Form", True),
    ("urg_proposal", "UPOU Research Proposal Format", True),
    ("urg_cv", "Curriculum Vitae(s) of the Proponent(s)", True),
    ("urg_nda", "FMDS RPC URG Non-Disclosure Agreement", True),
    ("urg_previous_report", "Completion report of previous URG (if applicable)", False),
    ("urg_other", "Other supporting documents required under URG policy", False),
]

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(160), nullable=False)
    email = db.Column(db.String(180), unique=True, nullable=False, index=True)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(30), nullable=False, default="applicant")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

class Application(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    applicant_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    grant_type = db.Column(db.String(10), nullable=False)  # RDG / URG
    protocol_number = db.Column(db.String(40), unique=True, nullable=True)
    title = db.Column(db.String(300), nullable=False)
    applicant_position = db.Column(db.String(160), default="")
    program_unit = db.Column(db.String(200), default="")
    co_proponents = db.Column(db.Text, default="")
    conference_name = db.Column(db.String(250), default="")
    conference_dates = db.Column(db.String(160), default="")
    conference_days_until = db.Column(db.Integer, nullable=True)
    budget = db.Column(db.String(100), default="")
    research_period = db.Column(db.String(160), default="")
    status = db.Column(db.String(60), default="Submitted")
    admin_remarks = db.Column(db.Text, default="")
    eligibility_status = db.Column(db.String(40), default="Pending")
    assigned_reviewer_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    applicant = db.relationship("User", foreign_keys=[applicant_id], backref="applications")
    assigned_reviewer = db.relationship("User", foreign_keys=[assigned_reviewer_id])

class Document(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("application.id"), nullable=False)
    doc_key = db.Column(db.String(80), nullable=False)
    label = db.Column(db.String(300), nullable=False)
    filename = db.Column(db.String(300), nullable=False)
    stored_name = db.Column(db.String(300), nullable=False)
    uploaded_at = db.Column(db.DateTime, default=datetime.utcnow)
    application = db.relationship("Application", backref=db.backref("documents", lazy=True, cascade="all, delete-orphan"))

class Evaluation(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("application.id"), nullable=False)
    reviewer_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    criterion = db.Column(db.String(250), nullable=False)
    rating = db.Column(db.String(5), nullable=False)
    comments = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    reviewer = db.relationship("User")
    application = db.relationship("Application", backref=db.backref("evaluations", lazy=True, cascade="all, delete-orphan"))

class Decision(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("application.id"), nullable=False)
    actor_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    stage = db.Column(db.String(40), nullable=False)
    decision = db.Column(db.String(100), nullable=False)
    remarks = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    actor = db.relationship("User")
    application = db.relationship("Application", backref=db.backref("decisions", lazy=True, cascade="all, delete-orphan"))

class Notification(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=False)
    application_id = db.Column(db.Integer, db.ForeignKey("application.id"), nullable=True)
    message = db.Column(db.String(500), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    is_read = db.Column(db.Boolean, default=False)
    user = db.relationship("User")
    application = db.relationship("Application")

class GrantFormData(db.Model):
    """Flexible grant-specific form answers; avoids destructive changes to existing Application rows."""
    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("application.id"), unique=True, nullable=False)
    payload = db.Column(db.Text, nullable=False, default="{}")
    application = db.relationship("Application", backref=db.backref("form_data", uselist=False, cascade="all, delete-orphan"))

class EligibilityScreening(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("application.id"), nullable=False)
    item_key = db.Column(db.String(80), nullable=False)
    answer = db.Column(db.String(20), nullable=False)
    remarks = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    application = db.relationship("Application", backref=db.backref("screenings", lazy=True, cascade="all, delete-orphan"))

class ActivityLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    application_id = db.Column(db.Integer, db.ForeignKey("application.id"), nullable=False)
    actor_id = db.Column(db.Integer, db.ForeignKey("user.id"), nullable=True)
    action = db.Column(db.String(160), nullable=False)
    details = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    actor = db.relationship("User")
    application = db.relationship("Application", backref=db.backref("activity_logs", lazy=True, cascade="all, delete-orphan"))

@login_manager.user_loader
def load_user(user_id):
    return db.session.get(User, int(user_id))

def notify(user_id, message, application_id=None):
    db.session.add(Notification(user_id=user_id, message=message, application_id=application_id))

def log_activity(application, action, details="", actor=None):
    db.session.add(ActivityLog(application_id=application.id,
        actor_id=(actor or current_user).id if (actor or current_user).is_authenticated else None,
        action=action, details=details))

def role_required(*roles):
    def decorator(fn):
        @wraps(fn)
        @login_required
        def wrapped(*args, **kwargs):
            if current_user.role not in roles:
                abort(403)
            return fn(*args, **kwargs)
        return wrapped
    return decorator

def docs_for(grant_type):
    return RDG_DOCS if grant_type == "RDG" else URG_DOCS

def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in app.config["ALLOWED_EXTENSIONS"]

def store_uploaded_file(file_storage, object_key):
    """Store an uploaded file in private R2, or locally during development."""
    if R2_ENABLED:
        content_type = file_storage.mimetype or "application/octet-stream"
        R2_CLIENT.upload_fileobj(
            file_storage.stream,
            R2_BUCKET_NAME,
            object_key,
            ExtraArgs={"ContentType": content_type},
        )
    else:
        file_storage.save(os.path.join(UPLOAD_DIR, object_key))


def document_response(document):
    """Return a protected download response after the route checks application access."""
    if R2_ENABLED:
        try:
            result = R2_CLIENT.get_object(Bucket=R2_BUCKET_NAME, Key=document.stored_name)
            body = result["Body"].read()
        except (BotoCoreError, ClientError) as exc:
            app.logger.exception("Unable to retrieve document from R2")
            abort(404)
        content_type = mimetypes.guess_type(document.filename)[0] or "application/octet-stream"
        return send_file(
            BytesIO(body),
            mimetype=content_type,
            as_attachment=True,
            download_name=document.filename,
        )
    return send_from_directory(
        UPLOAD_DIR,
        document.stored_name,
        as_attachment=True,
        download_name=document.filename,
    )

def can_view_application(application):
    if current_user.role in ("admin", "chair", "dean"):
        return True
    if current_user.role == "reviewer":
        return True
    return application.applicant_id == current_user.id

def protocol_for(app_obj):
    # Unique protocol number; use an opaque random suffix rather than personal data.
    year = datetime.utcnow().year
    while True:
        candidate = f"FMDS-{app_obj.grant_type}-{year}-{secrets.token_hex(3).upper()}"
        if not Application.query.filter_by(protocol_number=candidate).first():
            return candidate

@app.route("/")
def index():
    if current_user.is_authenticated:
        return redirect(url_for("dashboard"))
    return render_template("index.html")

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        if not name or not email or len(password) < 10:
            flash("Complete all fields. Password must be at least 10 characters.", "danger")
        elif User.query.filter_by(email=email).first():
            flash("That email address is already registered.", "danger")
        else:
            user = User(name=name, email=email, role="applicant")
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            login_user(user)
            flash("Account created. You can now submit an application.", "success")
            return redirect(url_for("dashboard"))
    return render_template("register.html")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user = User.query.filter_by(email=email).first()
        if user and user.check_password(password):
            login_user(user)
            return redirect(url_for("dashboard"))
        flash("Invalid email or password.", "danger")
    return render_template("login.html")

@app.route("/logout", methods=["POST"])
@login_required
def logout():
    logout_user()
    flash("You have been logged out.", "info")
    return redirect(url_for("index"))

@app.route("/dashboard")
@login_required
def dashboard():
    if current_user.role == "applicant":
        apps = Application.query.filter_by(applicant_id=current_user.id).order_by(Application.created_at.desc()).all()
    else:
        apps = Application.query.order_by(Application.created_at.desc()).all()
    notifications = Notification.query.filter_by(user_id=current_user.id).order_by(Notification.created_at.desc()).limit(10).all()
    return render_template("dashboard.html", applications=apps, notifications=notifications)

@app.route("/application/new", methods=["GET", "POST"])
@role_required("applicant")
def new_application():
    if request.method == "POST":
        grant_type = request.form.get("grant_type", "").upper()
        title = request.form.get("title", "").strip()
        if grant_type not in ("RDG", "URG") or not title:
            flash("Select RDG or URG and enter the research title.", "danger")
            return redirect(url_for("new_application"))
        app_obj = Application(
            applicant_id=current_user.id,
            grant_type=grant_type,
            title=title,
            applicant_position=request.form.get("applicant_position", "").strip(),
            program_unit=request.form.get("program_unit", "").strip(),
            co_proponents=request.form.get("co_proponents", "").strip(),
            conference_name=request.form.get("conference_name", "").strip() if grant_type == "RDG" else "",
            conference_dates=request.form.get("conference_dates", "").strip() if grant_type == "RDG" else "",
            conference_days_until=int(request.form["conference_days_until"]) if grant_type == "RDG" and request.form.get("conference_days_until", "").isdigit() else None,
            budget=request.form.get("budget", "").strip() if grant_type == "URG" else "",
            research_period=request.form.get("research_period", "").strip() if grant_type == "URG" else "",
            status="Submitted"
        )
        db.session.add(app_obj)
        db.session.flush()
        if grant_type == "RDG":
            form_payload = {key: request.form.get(key, "").strip() for key in [
                "field_entry", "date_submitted", "applicant_program", "rdg_application_count", "paper_category",
                "coauthor_affiliations"]}
        else:
            form_payload = {key: request.form.get(key, "").strip() for key in [
                "date_submitted", "proposal_link", "applicant_email", "prior_urg_same_year", "prior_urg_explanation",
                 "previous_urg_title", "previous_urg_period", "previous_urg_public_forum",
                "previous_urg_final_report", "previous_urg_date_submitted", "previous_urg_remarks",
                "previous_urg_status", "recognition_certificate_link", "recognition_status", "article_link",
                "article_status"]}
            form_payload["research_type"] = request.form.getlist("research_type")
        db.session.add(GrantFormData(application_id=app_obj.id, payload=json.dumps(form_payload)))

        missing = []
        for key, label, required in docs_for(grant_type):
            file = request.files.get(key)
            conditional = required
            if key in ("rdg_consent", "rdg_previous_report", "urg_previous_report", "rdg_other", "urg_other"):
                conditional = False
            if key == "rdg_justification":
                conditional = app_obj.conference_days_until is not None and app_obj.conference_days_until < 70
            if conditional and (not file or not file.filename):
                missing.append(label)
            if file and file.filename:
                if not allowed_file(file.filename):
                    db.session.rollback()
                    flash("Only PDF, DOC, DOCX, and ODT files are accepted.", "danger")
                    return redirect(url_for("new_application"))
                original = secure_filename(file.filename)
                stored = f"{secrets.token_hex(16)}_{original}"
                store_uploaded_file(file, stored)
                db.session.add(Document(application_id=app_obj.id, doc_key=key, label=label,
                                        filename=original, stored_name=stored))
        if missing:
            db.session.rollback()
            flash("Please upload all required files: " + "; ".join(missing), "danger")
            return redirect(url_for("new_application"))
        notify(current_user.id, f"Your {grant_type} application has been submitted and is awaiting administrator verification.", app_obj.id)
        log_activity(app_obj, "Application submitted", f"{grant_type} application submitted.")
        db.session.commit()
        flash("Application submitted. It will receive a protocol number after administrator verification.", "success")
        return redirect(url_for("dashboard"))
    return render_template("new_application.html", rdg_docs=RDG_DOCS, urg_docs=URG_DOCS)

@app.route("/application/<int:app_id>")
@login_required
def application_detail(app_id):
    app_obj = db.get_or_404(Application, app_id)
    if not can_view_application(app_obj):
        abort(403)
    try:
        form_payload = json.loads(app_obj.form_data.payload) if app_obj.form_data else {}
    except (ValueError, TypeError):
        form_payload = {}
    return render_template("application_detail.html", app=app_obj, form_payload=form_payload)

@app.route("/document/<int:doc_id>")
@login_required
def download_document(doc_id):
    doc = db.get_or_404(Document, doc_id)
    if not can_view_application(doc.application):
        abort(403)
    return document_response(doc)

@app.route("/application/<int:app_id>/verify", methods=["POST"])
@role_required("admin")
def verify_application(app_id):
    app_obj = db.get_or_404(Application, app_id)
    action = request.form.get("action")
    remarks = request.form.get("remarks", "").strip()

    # Document-completeness review happens before eligibility screening.
    # Returning an incomplete application must not require eligibility answers.
    if action == "incomplete":
        if app_obj.status not in ("Submitted", "Revision Submitted", "Incomplete - Applicant Action Required"):
            flash("This application is not currently open for completeness review.", "warning")
            return redirect(url_for("application_detail", app_id=app_id))
        if not remarks:
            flash("Explain which documents or requirements are incomplete.", "danger")
            return redirect(url_for("application_detail", app_id=app_id))
        app_obj.admin_remarks = remarks
        app_obj.eligibility_status = "Incomplete"
        app_obj.status = "Incomplete - Applicant Action Required"
        log_activity(app_obj, "Application returned for completion", remarks)
        notify(app_obj.applicant_id,
               "Your application is incomplete. Please review the administrator's remarks, upload revised or additional files, and resubmit it for review.",
               app_obj.id)
        db.session.commit()
        flash("Application returned to the applicant for completion.", "success")
        return redirect(url_for("application_detail", app_id=app_id))

    if app_obj.eligibility_status != "Pending":
        flash("An administrator decision has already been recorded. The applicant must resubmit before another screening.", "warning")
        return redirect(url_for("application_detail", app_id=app_id))
    if app_obj.status not in ("Submitted", "Revision Submitted"):
        flash("This application is not currently open for eligibility screening.", "warning")
        return redirect(url_for("application_detail", app_id=app_id))
    app_obj.admin_remarks = remarks
    screening_items = [
        ("annual_limit", "Within annual RDG limit"),
        ("current_cycle", "Eligible under current RDG cycle"),
        ("publication", "Publication requirement satisfied (if applicable)"),
        ("good_standing", "In good standing"),
        ("no_case", "No pending administrative/disciplinary case"),
        ("previous_reports", "Previous RDG completion reports submitted"),
    ] if app_obj.grant_type == "RDG" else [
        ("regular_personnel", "UPOU regular personnel belonging to faculty, REPS, or administrative staff"),
        ("no_same_year_urg", "Has not received a URG as lead proponent within the same calendar year"),
        ("retirement", "Not due for compulsory or optional retirement within one year from application date"),
        ("previous_completion", "Fulfilled completion requirements of previously awarded URG"),
    ]
    answers = []
    for key, label in screening_items:
        answer = request.form.get("screen_" + key, "")
        item_remarks = request.form.get("remark_" + key, "").strip()
        if answer not in ("Yes", "No", "N/A"):
            flash("Complete every applicable eligibility screening item.", "danger")
            return redirect(url_for("application_detail", app_id=app_id))
        answers.append((key, label, answer, item_remarks))
    for key, label, answer, item_remarks in answers:
        db.session.add(EligibilityScreening(application_id=app_obj.id, item_key=key, answer=answer, remarks=item_remarks))
    failed = any(answer == "No" for _, _, answer, _ in answers)
    log_activity(app_obj, "Eligibility screening completed", remarks)
    if action == "ineligible":
        app_obj.eligibility_status = "Not Eligible"
        app_obj.status = "Not Eligible"
        notify(app_obj.applicant_id, "Your application was marked not eligible. Please review the administrator's remarks.", app_obj.id)
    elif action == "approve" and failed:
        app_obj.eligibility_status = "Not Eligible"
        app_obj.status = "Not Eligible"
        notify(app_obj.applicant_id, "Your application was marked not eligible after screening. Please review the administrator's remarks.", app_obj.id)
    elif action == "approve":
        app_obj.eligibility_status = "Eligible"
        app_obj.protocol_number = app_obj.protocol_number or protocol_for(app_obj)
        app_obj.status = "For Committee Review"
        notify(app_obj.applicant_id, f"Your application passed initial verification. Protocol number: {app_obj.protocol_number}", app_obj.id)
    else:
        flash("Choose a valid verification action.", "danger")
        return redirect(url_for("application_detail", app_id=app_id))
    log_activity(app_obj, "Administrator verification", f"Eligibility: {app_obj.eligibility_status}. {remarks}")
    db.session.commit()
    flash("Verification status updated.", "success")
    return redirect(url_for("application_detail", app_id=app_id))

URG_CRITERIA = [
    "Relevance and alignment with UPOU/FMDS research thrusts",
    "Research problem and objectives",
    "Conceptual or Theoretical Framework",
    "Research design/methodology",
    "Feasibility within one-year grant period",
    "Expected contribution/impact",
    "Potential for scholarly output / publishable peer-reviewed output",
    "Budget justification",
]

@app.route("/application/<int:app_id>/evaluate", methods=["GET", "POST"])
@role_required("reviewer", "admin")
def evaluate_application(app_id):
    app_obj = db.get_or_404(Application, app_id)
    if app_obj.status not in ("For Committee Review", "Under Review", "Revision Submitted"):
        flash("This application is not currently open for evaluation.", "warning")
        return redirect(url_for("application_detail", app_id=app_id))
    criteria = URG_CRITERIA if app_obj.grant_type == "URG" else [
        "Research quality and relevance", "Conference suitability", "Dissemination value"
    ]
    if request.method == "POST":
        for i, criterion in enumerate(criteria):
            rating = request.form.get(f"rating_{i}")
            comments = request.form.get(f"comments_{i}", "").strip()
            if rating not in ("S", "NR", "U"):
                flash("Select S, NR, or U for every criterion.", "danger")
                return redirect(url_for("evaluate_application", app_id=app_id))
            db.session.add(Evaluation(application_id=app_obj.id, reviewer_id=current_user.id,
                                      criterion=criterion, rating=rating, comments=comments))
        app_obj.status = "Evaluation Submitted"
        log_activity(app_obj, "Research proposal evaluation submitted", "Reviewer ratings and comments recorded.")
        notify(app_obj.applicant_id, "A committee evaluation has been recorded for your application.", app_obj.id)
        db.session.commit()
        flash("Evaluation submitted.", "success")
        return redirect(url_for("application_detail", app_id=app_id))
    return render_template("evaluate.html", app=app_obj, criteria=criteria)

@app.route("/application/<int:app_id>/revision", methods=["POST"])
@role_required("admin", "chair")
def request_revision(app_id):
    app_obj = db.get_or_404(Application, app_id)
    remarks = request.form.get("remarks", "").strip()
    if not remarks:
        flash("Enter the revision instructions.", "danger")
    else:
        app_obj.admin_remarks = remarks
        app_obj.status = "Revision Required"
        log_activity(app_obj, "Revision requested", remarks)
        notify(app_obj.applicant_id, "Revisions are required. Please open your application to view the instructions.", app_obj.id)
        db.session.commit()
        flash("Revision request sent.", "success")
    return redirect(url_for("application_detail", app_id=app_id))

@app.route("/application/<int:app_id>/revision-upload", methods=["POST"])
@role_required("applicant")
def upload_revision(app_id):
    app_obj = db.get_or_404(Application, app_id)
    if app_obj.applicant_id != current_user.id:
        abort(403)
    if app_obj.status not in ("Revision Required", "Incomplete - Applicant Action Required"):
        flash("This application is not currently open for revisions or completion.", "warning")
        return redirect(url_for("application_detail", app_id=app_id))
    files = request.files.getlist("revision_files")
    files = [f for f in files if f and f.filename]
    if not files:
        flash("Choose at least one revised document to upload.", "danger")
        return redirect(url_for("application_detail", app_id=app_id))
    for file in files:
        if not allowed_file(file.filename):
            flash("Only PDF, DOC, DOCX, and ODT files are accepted.", "danger")
            return redirect(url_for("application_detail", app_id=app_id))
    saved_names = []
    for file in files:
        original = secure_filename(file.filename)
        stored = f"{secrets.token_hex(16)}_{original}"
        store_uploaded_file(file, stored)
        db.session.add(Document(application_id=app_obj.id, doc_key="revision", label="Applicant revised document", filename=original, stored_name=stored))
        saved_names.append(original)
    # Reopen administrative review after every applicant resubmission.
    # Existing screening and decision rows are retained as history.
    app_obj.eligibility_status = "Pending"
    app_obj.status = "Revision Submitted"
    app_obj.admin_remarks = app_obj.admin_remarks
    log_activity(app_obj, "Applicant revision resubmitted for review", "; ".join(saved_names))
    notify(app_obj.applicant_id, f"Your revised document(s) have been uploaded: {', '.join(saved_names)}", app_obj.id)
    db.session.commit()
    flash("Revised document(s) uploaded. Previous versions remain in the record.", "success")
    return redirect(url_for("application_detail", app_id=app_id))

@app.route("/application/<int:app_id>/recommend", methods=["POST"])
@role_required("chair", "admin")
def recommend(app_id):
    app_obj = db.get_or_404(Application, app_id)
    decision = request.form.get("decision")
    remarks = request.form.get("remarks", "").strip()
    valid = ("Endorsed for Funding", "Endorsed with Conditions", "Not Endorsed", "Endorse to Dean", "Return to Applicant for Compliance", "Do Not Endorse")
    if decision not in valid:
        flash("Choose a valid committee recommendation.", "danger")
    else:
        db.session.add(Decision(application_id=app_obj.id, actor_id=current_user.id, stage="Committee", decision=decision, remarks=remarks))
        if decision in ("Endorsed for Funding", "Endorse to Dean"):
            app_obj.status = "For Dean Endorsement"
        elif decision in ("Endorsed with Conditions", "Return to Applicant for Compliance"):
            app_obj.status = "Revision Required"
        else:
            app_obj.status = "Not Endorsed"
        log_activity(app_obj, "Committee recommendation", f"{decision}. {remarks}")
        notify(app_obj.applicant_id, f"Committee recommendation: {decision}.", app_obj.id)
        dean_users = User.query.filter_by(role="dean").all()
        if app_obj.status == "For Dean Endorsement":
            for dean in dean_users:
                notify(dean.id, f"Application {app_obj.protocol_number or app_obj.id} is awaiting Dean endorsement.", app_obj.id)
        db.session.commit()
        flash("Committee recommendation recorded.", "success")
    return redirect(url_for("application_detail", app_id=app_id))

@app.route("/application/<int:app_id>/endorse", methods=["POST"])
@role_required("dean", "admin")
def dean_endorse(app_id):
    app_obj = db.get_or_404(Application, app_id)
    decision = request.form.get("decision")
    remarks = request.form.get("remarks", "").strip()
    if decision not in ("Endorsed", "Not Endorsed", "Returned for Clarification"):
        flash("Choose a valid endorsement decision.", "danger")
    else:
        db.session.add(Decision(application_id=app_obj.id, actor_id=current_user.id, stage="Dean", decision=decision, remarks=remarks))
        app_obj.status = decision
        log_activity(app_obj, "Dean endorsement recorded", f"{decision}. {remarks}")
        notify(app_obj.applicant_id, f"Dean's endorsement status: {decision}.", app_obj.id)
        db.session.commit()
        flash("Dean's decision recorded.", "success")
    return redirect(url_for("application_detail", app_id=app_id))

@app.route("/notifications")
@login_required
def notifications_page():
    items = Notification.query.filter_by(user_id=current_user.id).order_by(Notification.created_at.desc()).all()
    return render_template("notifications.html", notifications=items)

@app.route("/notifications/<int:notif_id>/read", methods=["POST"])
@login_required
def mark_notification(notif_id):
    item = db.get_or_404(Notification, notif_id)
    if item.user_id != current_user.id:
        abort(403)
    item.is_read = True
    db.session.commit()
    return redirect(url_for("notifications_page"))

@app.route("/users")
@role_required("admin")
def users():
    return render_template("users.html", users=User.query.order_by(User.created_at.desc()).all())

@app.route("/users/<int:user_id>/role", methods=["POST"])
@role_required("admin")
def change_role(user_id):
    user = db.get_or_404(User, user_id)
    role = request.form.get("role")
    if role not in ("applicant", "admin", "reviewer", "chair", "dean"):
        flash("Invalid role.", "danger")
    elif user.id == current_user.id and role != "admin":
        flash("You cannot remove your own administrator role.", "danger")
    else:
        user.role = role
        db.session.commit()
        flash("User role updated.", "success")
    return redirect(url_for("users"))

@app.cli.command("init-db")
def init_db():
    """Create any missing tables without deleting existing records."""
    db.create_all()
    click.echo("Database tables are ready. Existing records were not deleted.")

@app.cli.command("reset-db")
@click.option("--confirm", is_flag=True, help="Confirm the destructive reset after a backup is created.")
def reset_db(confirm):
    """Back up and reset a LOCAL SQLite database. PostgreSQL is never reset by this command."""
    engine_url = db.engine.url
    if engine_url.get_backend_name() != "sqlite":
        raise click.ClickException(
            "Safe reset is limited to SQLite. For official publication, create a NEW empty PostgreSQL database "
            "and point DATABASE_URL to it. This command will not erase a PostgreSQL database."
        )
    db_path = engine_url.database
    if not db_path or db_path == ":memory:":
        raise click.ClickException("A file-based SQLite database is required for a backed-up reset.")
    if not os.path.isabs(db_path):
        db_path = os.path.abspath(db_path)
    if not os.path.exists(db_path):
        db.create_all()
        click.echo("No previous SQLite database existed. A fresh database has been created.")
        return
    if not confirm:
        raise click.ClickException(
            "This will remove all accounts and application records from the selected SQLite database. "
            "Run again with --confirm only after verifying the database path and making sure its data is not needed."
        )
    confirmation = click.prompt('Type exactly "RESET FMDS DATABASE" to continue')
    if confirmation != "RESET FMDS DATABASE":
        raise click.ClickException("Confirmation did not match. No changes were made.")

    # Use SQLite's online backup API so the backup is consistent even if WAL mode is enabled.
    import sqlite3
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_path = f"{db_path}.{stamp}.backup"
    db.session.remove()
    db.engine.dispose()
    source_conn = sqlite3.connect(db_path)
    backup_conn = sqlite3.connect(backup_path)
    try:
        source_conn.backup(backup_conn)
        backup_conn.commit()
    finally:
        backup_conn.close()
        source_conn.close()

    try:
        os.remove(db_path)
        # Remove stale SQLite sidecar files only after the consistent backup exists.
        for suffix in ("-wal", "-shm"):
            sidecar = db_path + suffix
            if os.path.exists(sidecar):
                os.remove(sidecar)
        db.create_all()
    except Exception as exc:
        raise click.ClickException(
            f"Reset failed. A backup was preserved at {backup_path}. Restore it before restarting the app. Details: {exc}"
        )
    click.echo(f"Fresh database created. Previous database backup: {backup_path}")
    click.echo("Uploaded files were NOT deleted. Review and archive the uploads folder separately.")

@app.cli.command("check-r2")
def check_r2():
    """Check that the configured private R2 bucket can be accessed."""
    if not R2_ENABLED:
        raise click.ClickException(
            "R2 is not configured. Set all four R2 environment variables first."
        )
    try:
        R2_CLIENT.head_bucket(Bucket=R2_BUCKET_NAME)
    except (BotoCoreError, ClientError) as exc:
        raise click.ClickException(f"R2 bucket check failed: {exc}") from exc
    click.echo(f"R2 connection successful. Bucket '{R2_BUCKET_NAME}' is reachable.")


@app.cli.command("create-admin")
def create_admin():
    """Create the first administrator only; additional staff must be managed in the app."""
    db.create_all()
    if User.query.filter_by(role="admin").first():
        raise click.ClickException(
            "An administrator already exists. This first-admin command is locked. "
            "Ask an existing administrator to manage additional staff accounts."
        )
    name = click.prompt("Administrator name").strip()
    email = click.prompt("Administrator email").lower().strip()
    password = click.prompt("Password (minimum 14 characters)", hide_input=True, confirmation_prompt=True)
    if not name or not email or len(password) < 14:
        raise click.ClickException("Name and email are required. Password must be at least 14 characters.")
    if User.query.filter_by(email=email).first():
        raise click.ClickException("That email already exists. Use a different email address.")
    user = User(name=name, email=email, role="admin")
    user.set_password(password)
    db.session.add(user)
    db.session.commit()
    click.echo("First administrator account created successfully.")
    click.echo("The first-admin command is now locked because an administrator exists.")

@app.errorhandler(403)
def forbidden(_):
    return render_template("error.html", code=403, message="You do not have permission to access this page."), 403

@app.errorhandler(404)
def not_found(_):
    return render_template("error.html", code=404, message="The requested page could not be found."), 404

@app.errorhandler(CSRFError)
def csrf_error(_):
    return render_template("error.html", code=400, message="The form expired or could not be verified. Please go back and try again."), 400

@app.errorhandler(413)
def too_large(_):
    return render_template("error.html", code=413, message="The uploaded file is too large. The request limit is 20 MB."), 413

if __name__ == "__main__":
    app.run(debug=True)
