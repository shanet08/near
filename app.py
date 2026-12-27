import hmac
import json
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import threading
import time
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

from flask import (Flask, abort, flash, g, redirect, render_template, request,
                   send_from_directory, session, url_for)

env = os.environ.get
HR_PASSWORD = os.environ["HR_PASSWORD"]
HR_EMAIL = os.environ["HR_EMAIL"]
BASE_URL = os.environ["BASE_URL"].rstrip("/")
if not HR_PASSWORD:
    raise SystemExit("HR_PASSWORD must not be empty")
TECH_EMAIL = env("TECH_EMAIL") or HR_EMAIL
REMINDER_DAYS = int(env("REMINDER_DAYS") or 3)
DATA = Path(env("DATA_DIR") or "data").resolve()
FILES = DATA / "files"
FILES.mkdir(parents=True, exist_ok=True, mode=0o700)
ALLOWED = {".pdf", ".jpg", ".jpeg", ".png", ".heic", ".doc", ".docx"}

STANDARD_DOCS = ["Signed offer letter", "Form W-4 (federal tax withholding)",
                 "Form I-9, Section 1 (employment eligibility)", "Direct deposit form",
                 "Emergency contact form", "Employee handbook acknowledgment"]
STANDARD_ITEMS = [
    (1, "09:00", "Welcome and office tour", ""),
    (1, "10:00", "Computer, email and account setup", ""),
    (1, "11:00", "Form I-9 document check with HR", "Bring your original identity and work authorization documents."),
    (1, "12:00", "Team lunch", ""),
    (1, "14:00", "Meet with your supervisor", "Your role, expectations and first-week goals."),
    (2, "09:00", "Benefits and payroll overview with HR", ""),
    (2, "10:30", "Handbook and policy review", ""),
    (3, "10:00", "Shadow a teammate", ""),
    (5, "15:00", "First-week check-in with your supervisor", ""),
]
TECH_FIELDS = {"computer": "Computer", "monitors": "External monitors", "accessories": "Accessories",
               "software": "Software and system access", "deliver_to": "Deliver to", "notes": "Notes"}

app = Flask(__name__)
app.config.update(
    # shortcut: new key each start signs HR out on restart; use a stored key if running several processes.
    SECRET_KEY=secrets.token_hex(),
    MAX_CONTENT_LENGTH=20 * 1024 * 1024,
    SESSION_COOKIE_SAMESITE="Lax",  # also blocks cross-site form posts to HR pages
    SESSION_COOKIE_SECURE=BASE_URL.startswith("https://"),
)


@app.template_filter()
def nice_date(value):
    d = date.fromisoformat(value)
    return f"{d:%a, %b} {d.day}, {d.year}"


@app.template_filter()
def nice_time(value):
    return datetime.strptime(value, "%H:%M").strftime("%I:%M %p").lstrip("0") if value else "Any time"


# ---------- database ----------

def db():
    if "db" not in g:
        g.db = sqlite3.connect(DATA / "onboarding.db")
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(_):
    if "db" in g:
        g.pop("db").close()


def one(sql, *args):
    return db().execute(sql, args).fetchone() or abort(404)


def every(sql, *args):
    return db().execute(sql, args).fetchall()


def write(sql, *args):
    with db():
        return db().execute(sql, args)


def init_db():
    new = not (DATA / "onboarding.db").exists()
    db().executescript((Path(__file__).parent / "schema.sql").read_text())
    if new:
        with db():
            db().executemany("INSERT INTO standard_docs (name) VALUES (?)", [(n,) for n in STANDARD_DOCS])
            db().executemany("INSERT INTO standard_items (day, time, title, details) VALUES (?,?,?,?)", STANDARD_ITEMS)


# ---------- form input ----------

def field(name, required=True):
    value = " ".join(request.form.get(name, "").split())
    if required and not value:
        abort(400, f"Please fill in: {name.replace('_', ' ')}")
    return value


def email_field(name):
    value = field(name)
    if not re.fullmatch(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+", value):
        abort(400, f"That email address doesn't look right: {value}")
    return value


def valid_date(value):
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        abort(400, "Please enter a valid date.")


def valid_time(value):
    try:
        return datetime.strptime(value, "%H:%M").strftime("%H:%M") if value else ""
    except ValueError:
        abort(400, "Please enter a valid time.")


def save_upload(upload):
    """Store under a random name, so nothing the sender typed touches the disk path."""
    if Path(upload.filename).suffix.lower() not in ALLOWED:
        abort(400, "Please upload a PDF, Word document or photo (JPG, PNG, HEIC).")
    stored = secrets.token_hex(16)
    upload.save(FILES / stored)
    return stored


# ---------- email ----------

def send(to, subject, body, reply_to=HR_EMAIL, cc=None):
    try:
        if not env("SMTP_HOST"):
            raise OSError("SMTP_HOST is not set")
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"], msg["Reply-To"] = HR_EMAIL, to, subject, reply_to
        if cc:
            msg["Cc"] = cc
        msg.set_content(body)
        with smtplib.SMTP(env("SMTP_HOST"), int(env("SMTP_PORT") or 587), timeout=20) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            if env("SMTP_USER"):
                smtp.login(env("SMTP_USER"), env("SMTP_PASSWORD", ""))
            smtp.send_message(msg)
        return True
    except (OSError, smtplib.SMTPException, ValueError) as error:
        app.logger.error("Email not sent (%s): %s", subject, error)
        return False


def email_employee(hire):
    missing = every("SELECT name FROM docs WHERE hire_id = ? AND received IS NULL ORDER BY id", hire["id"])
    if not missing:
        return False
    reminder = hire["last_emailed"] is not None
    ok = send(hire["email"], "Reminder: paperwork still needed" if reminder else "Welcome! Paperwork to complete before you start",
              render_template("email_employee.txt", hire=hire, missing=missing, reminder=reminder,
                              link=f"{BASE_URL}/paperwork/{hire['token']}"))
    if ok:
        write("UPDATE hires SET last_emailed = ? WHERE id = ?", date.today().isoformat(), hire["id"])
    return ok


def email_supervisor(hire):
    return send(hire["sup_email"], f"Action needed: get ready for {hire['name']}",
                render_template("email_supervisor.txt", hire=hire, link=f"{BASE_URL}/supervisor/{hire['sup_token']}"))


def report(ok, who):
    if ok:
        flash(f"Email sent to {who}.")
    else:
        flash(f"The email to {who} could NOT be sent. Check the email settings, or copy the link below and send it yourself.", "error")


def send_reminders():
    cutoff = (date.today() - timedelta(days=REMINDER_DAYS)).isoformat()
    for hire in every("""SELECT * FROM hires WHERE (last_emailed IS NULL OR last_emailed <= ?)
                         AND EXISTS (SELECT 1 FROM docs WHERE hire_id = hires.id AND received IS NULL)""", cutoff):
        email_employee(hire)


def reminder_loop():
    while True:
        if 9 <= datetime.now().hour < 17:
            try:
                with app.app_context():
                    send_reminders()
            except Exception:  # one bad pass must not end reminders for good
                app.logger.exception("Reminder check failed")
        time.sleep(3600)


# ---------- access ----------

# Everything else needs the HR password. These check a private link's token instead.
PUBLIC = {"login", "static", "paperwork", "blank", "upload", "supervisor", "save_tech", "save_schedule"}


@app.before_request
def require_hr():
    if request.endpoint not in PUBLIC and not session.get("hr"):
        return redirect(url_for("login"))


@app.after_request
def private_pages(response):
    response.headers.update({"Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
                             "X-Content-Type-Options": "nosniff", "X-Robots-Tag": "noindex"})
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "no-store"
    return response


@app.errorhandler(400)
@app.errorhandler(404)
@app.errorhandler(413)
def problem(error):
    text = {404: "We couldn't find that page. The link may have been replaced; please contact HR.",
            413: "That file is too large. The limit is 20 MB."}.get(error.code, error.description)
    return render_template("problem.html", text=text), error.code


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        # shortcut: one shared HR password; add per-person accounts if you need to know who did what.
        if hmac.compare_digest(request.form.get("password", "").encode(), HR_PASSWORD.encode()):
            session["hr"] = True
            return redirect(url_for("dashboard"))
        time.sleep(1)
        flash("That password isn't right.", "error")
    return render_template("login.html")


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------- HR ----------

@app.get("/")
def dashboard():
    return render_template("dashboard.html", hires=every("""
        SELECT hires.*, COUNT(docs.id) AS total, COUNT(docs.received) AS done
        FROM hires LEFT JOIN docs ON docs.hire_id = hires.id GROUP BY hires.id ORDER BY start_date"""),
        today=date.today().isoformat())


def hire_form():
    return (field("name"), email_field("email"), field("job_title"), valid_date(field("start_date")),
            field("sup_name"), email_field("sup_email"))


@app.route("/hires/new", methods=["GET", "POST"])
def new_hire():
    if request.method == "GET":
        return render_template("hire_form.html", hire=None, docs=every("SELECT * FROM standard_docs ORDER BY id"))
    values = hire_form()
    with db():
        hire_id = db().execute("""INSERT INTO hires (name, email, job_title, start_date, sup_name, sup_email, token, sup_token)
            VALUES (?,?,?,?,?,?,?,?)""", (*values, secrets.token_urlsafe(32), secrets.token_urlsafe(32))).lastrowid
        db().execute("""INSERT INTO docs (hire_id, name, blank, blank_name)
            SELECT ?, name, blank, blank_name FROM standard_docs ORDER BY id""", (hire_id,))
    hire = one("SELECT * FROM hires WHERE id = ?", hire_id)
    report(email_employee(hire), hire["name"])
    report(email_supervisor(hire), hire["sup_name"])
    return redirect(url_for("show_hire", hire_id=hire_id))


@app.get("/hires/<int:hire_id>")
def show_hire(hire_id):
    hire = one("SELECT * FROM hires WHERE id = ?", hire_id)
    return render_template("hire.html", hire=hire, base_url=BASE_URL, tech_fields=TECH_FIELDS,
                           tech=json.loads(hire["tech"] or "null"), schedule=json.loads(hire["schedule"] or "[]"),
                           docs=every("SELECT * FROM docs WHERE hire_id = ? ORDER BY id", hire_id))


@app.route("/hires/<int:hire_id>/edit", methods=["GET", "POST"])
def edit_hire(hire_id):
    old = one("SELECT * FROM hires WHERE id = ?", hire_id)
    if request.method == "GET":
        return render_template("hire_form.html", hire=old)
    write("UPDATE hires SET name=?, email=?, job_title=?, start_date=?, sup_name=?, sup_email=? WHERE id=?",
          *hire_form(), hire_id)
    flash("Changes saved.")
    # A changed address gets a new link, so whoever had the old one loses access.
    if old["email"] != field("email"):
        write("UPDATE hires SET token = ?, last_emailed = NULL WHERE id = ?", secrets.token_urlsafe(32), hire_id)
    if old["sup_email"] != field("sup_email"):
        write("UPDATE hires SET sup_token = ? WHERE id = ?", secrets.token_urlsafe(32), hire_id)
    hire = one("SELECT * FROM hires WHERE id = ?", hire_id)
    if old["token"] != hire["token"] and every("SELECT 1 FROM docs WHERE hire_id = ? AND received IS NULL", hire_id):
        report(email_employee(hire), hire["name"])
    if old["sup_token"] != hire["sup_token"]:
        report(email_supervisor(hire), hire["sup_name"])
    if old["start_date"] != hire["start_date"] and hire["schedule"]:
        flash("The start date moved, but the saved schedule still has its old dates. Ask the supervisor to update and resend it.", "error")
    return redirect(url_for("show_hire", hire_id=hire_id))


@app.post("/hires/<int:hire_id>/email/<who>")
def email_now(hire_id, who):
    hire = one("SELECT * FROM hires WHERE id = ?", hire_id)
    if who == "employee":
        report(email_employee(hire), hire["name"])
    else:
        report(email_supervisor(hire), hire["sup_name"])
    return redirect(url_for("show_hire", hire_id=hire_id))


@app.post("/hires/<int:hire_id>/delete")
def delete_hire(hire_id):
    hire = one("SELECT * FROM hires WHERE id = ?", hire_id)
    files = every("SELECT file FROM docs WHERE hire_id = ? AND file IS NOT NULL", hire_id)
    write("DELETE FROM hires WHERE id = ?", hire_id)
    for row in files:
        (FILES / row["file"]).unlink(missing_ok=True)
    flash(f"{hire['name']} and their files were deleted.")
    return redirect(url_for("dashboard"))


@app.get("/docs/<int:doc_id>/file")
def doc_file(doc_id):
    doc = one("SELECT * FROM docs WHERE id = ? AND file IS NOT NULL", doc_id)
    return send_from_directory(FILES, doc["file"], as_attachment=True, download_name=doc["file_name"])


@app.post("/docs/<int:doc_id>/received")
def mark_received(doc_id):
    doc = one("SELECT * FROM docs WHERE id = ?", doc_id)
    write("UPDATE docs SET received = ? WHERE id = ? AND received IS NULL", date.today().isoformat(), doc_id)
    return redirect(url_for("show_hire", hire_id=doc["hire_id"]))


@app.post("/docs/<int:doc_id>/reopen")
def reopen(doc_id):
    doc = one("SELECT * FROM docs WHERE id = ?", doc_id)
    write("UPDATE docs SET received = NULL, file = NULL, file_name = NULL WHERE id = ?", doc_id)
    if doc["file"]:
        (FILES / doc["file"]).unlink(missing_ok=True)
    flash(f"{doc['name']} is needed again. The next reminder will include it.")
    return redirect(url_for("show_hire", hire_id=doc["hire_id"]))


@app.get("/setup")
def setup():
    return render_template("setup.html", docs=every("SELECT * FROM standard_docs ORDER BY id"),
                           items=every("SELECT * FROM standard_items ORDER BY day, time"))


@app.post("/setup/docs")
def add_standard_doc():
    name, upload = field("name"), request.files.get("blank")
    blank = save_upload(upload) if upload else None
    write("INSERT INTO standard_docs (name, blank, blank_name) VALUES (?,?,?)", name, blank, upload.filename if blank else None)
    return redirect(url_for("setup"))


@app.post("/setup/docs/<int:doc_id>/blank")
def set_blank(doc_id):
    upload = request.files.get("blank") or abort(400, "Please choose a file.")
    write("UPDATE standard_docs SET blank = ?, blank_name = ? WHERE id = ?", save_upload(upload), upload.filename, doc_id)
    return redirect(url_for("setup"))


@app.post("/setup/items")
def add_standard_item():
    day = request.form.get("day", type=int)
    if not day or not 1 <= day <= 260:
        abort(400, "Working day must be between 1 and 260.")
    write("INSERT INTO standard_items (day, time, title, details) VALUES (?,?,?,?)",
          day, valid_time(field("time", False)), field("title"), field("details", False))
    return redirect(url_for("setup"))


@app.post("/setup/<any(docs, items):kind>/<int:row_id>/delete")
def delete_standard(kind, row_id):
    # Blank files stay on disk: people already being onboarded may still need to download them.
    write(f"DELETE FROM standard_{kind} WHERE id = ?", row_id)
    return redirect(url_for("setup"))


# ---------- employee (private link) ----------

@app.get("/paperwork/<token>")
def paperwork(token):
    hire = one("SELECT * FROM hires WHERE token = ?", token)
    return render_template("paperwork.html", hire=hire, accept=",".join(sorted(ALLOWED)),
                           docs=every("SELECT * FROM docs WHERE hire_id = ? ORDER BY id", hire["id"]))


def employee_doc(token, doc_id):
    return one("SELECT docs.* FROM docs JOIN hires ON hires.id = docs.hire_id WHERE token = ? AND docs.id = ?", token, doc_id)


@app.get("/paperwork/<token>/<int:doc_id>/blank")
def blank(token, doc_id):
    doc = employee_doc(token, doc_id)
    if not doc["blank"]:
        abort(404)
    return send_from_directory(FILES, doc["blank"], as_attachment=True, download_name=doc["blank_name"])


@app.post("/paperwork/<token>/<int:doc_id>")
def upload(token, doc_id):
    doc = employee_doc(token, doc_id)
    sent = request.files.get("file") or abort(400, "Please choose a file first.")
    stored = save_upload(sent)
    # Never overwrite something HR already has; HR can reopen an item if a new copy is needed.
    if write("UPDATE docs SET received = ?, file = ?, file_name = ? WHERE id = ? AND received IS NULL",
             date.today().isoformat(), stored, sent.filename, doc_id).rowcount:
        flash(f"Thank you! We received your {doc['name']}.")
    else:
        (FILES / stored).unlink()
        flash(f"We already have your {doc['name']}. Contact HR if you need to replace it.", "error")
    return redirect(url_for("paperwork", token=token))


# ---------- supervisor (private link) ----------

def working_day(start, number):
    """Working day 1 is the start date; later days skip weekends."""
    # shortcut: ignores public holidays; the supervisor can change any date on the form.
    day = date.fromisoformat(start)
    while number > 1:
        day += timedelta(days=1)
        number -= day.weekday() < 5
    return day.isoformat()


@app.get("/supervisor/<token>")
def supervisor(token):
    hire = one("SELECT * FROM hires WHERE sup_token = ?", token)
    schedule = json.loads(hire["schedule"]) if hire["schedule"] else [
        {**dict(item), "date": working_day(hire["start_date"], item["day"])}
        for item in every("SELECT * FROM standard_items ORDER BY day, time")]
    return render_template("supervisor.html", hire=hire, schedule=schedule, tech=json.loads(hire["tech"] or "{}"))


@app.post("/supervisor/<token>/tech")
def save_tech(token):
    hire = one("SELECT * FROM hires WHERE sup_token = ?", token)
    if request.form.get("computer") not in ("PC", "MacBook", "No computer needed"):
        abort(400, "Please choose a computer.")
    tech = {name: field(name, False) for name in TECH_FIELDS}
    tech["accessories"] = ", ".join(request.form.getlist("accessories"))
    write("UPDATE hires SET tech = ? WHERE id = ?", json.dumps(tech), hire["id"])
    ok = send(TECH_EMAIL, f"Technology request for {hire['name']}, starting {nice_date(hire['start_date'])}",
              render_template("email_tech.txt", hire=hire, tech=tech, tech_fields=TECH_FIELDS), cc=hire["sup_email"])
    if ok:
        flash("Technology request sent. A copy is in your email.")
    else:
        flash("Your request was saved, but the email could not be sent. Please let HR know.", "error")
    return redirect(url_for("supervisor", token=token))


@app.post("/supervisor/<token>/schedule")
def save_schedule(token):
    hire = one("SELECT * FROM hires WHERE sup_token = ?", token)
    columns = [request.form.getlist(name) for name in ("date", "time", "title", "details")]
    if len({len(column) for column in columns}) != 1:
        abort(400, "The schedule didn't arrive complete. Please try again.")
    schedule = [{"date": valid_date(day), "time": valid_time(at), "title": title.strip(), "details": details.strip()}
                for day, at, title, details in zip(*columns) if title.strip()]
    if not schedule:
        abort(400, "Please add at least one item to the schedule.")
    schedule.sort(key=lambda item: (item["date"], item["time"]))
    write("UPDATE hires SET schedule = ? WHERE id = ?", json.dumps(schedule), hire["id"])
    if request.form.get("action") != "send":
        flash("Draft saved. It has not been sent yet.")
    elif send(hire["email"], "Your onboarding schedule",
              render_template("email_schedule.txt", hire=hire, schedule=schedule),
              reply_to=hire["sup_email"], cc=hire["sup_email"]):
        write("UPDATE hires SET schedule_sent = ? WHERE id = ?", date.today().isoformat(), hire["id"])
        flash(f"Schedule sent to {hire['name']}. A copy is in your email.")
    else:
        flash("The schedule was saved, but the email could NOT be sent. Please try again or let HR know.", "error")
    return redirect(url_for("supervisor", token=token))


with app.app_context():
    init_db()

if __name__ == "__main__":
    import waitress
    threading.Thread(target=reminder_loop, daemon=True).start()
    print(f"Onboarding app running. Open {BASE_URL}")
    waitress.serve(app, host=env("HOST") or "127.0.0.1", port=int(env("PORT") or 8000))
