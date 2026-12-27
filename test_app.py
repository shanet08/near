import io
import os
import tempfile
import unittest
from datetime import date, timedelta
from unittest.mock import patch

os.environ.update(HR_PASSWORD="pw", HR_EMAIL="hr@example.com", BASE_URL="http://localhost",
                  DATA_DIR=tempfile.mkdtemp(), SMTP_HOST="smtp.test", REMINDER_DAYS="3", TECH_EMAIL="it@example.com")
import app as onboarding  # noqa: E402


class OnboardingTest(unittest.TestCase):
    def setUp(self):
        smtp = patch("smtplib.SMTP").start()
        self.addCleanup(patch.stopall)
        self.send = smtp.return_value.__enter__.return_value.send_message
        self.hr = onboarding.app.test_client()
        self.hr.post("/login", data={"password": "pw"})
        self.outsider = onboarding.app.test_client()
        self.form = dict(name="Ana Lee", email="ana@example.com", job_title="Analyst", start_date="2030-01-04",
                         sup_name="Sam", sup_email="sam@example.com")
        self.url = self.hr.post("/hires/new", data=self.form).location
        self.id = int(self.url.rsplit("/", 1)[1])

    def row(self, sql="SELECT * FROM hires WHERE id = ?"):
        with onboarding.app.app_context():
            return onboarding.one(sql, self.id)

    def sent(self):
        messages = [call.args[0] for call in self.send.call_args_list]
        self.send.reset_mock()
        return messages

    def remind(self, last_emailed):
        with onboarding.app.app_context():
            onboarding.write("DELETE FROM hires WHERE id != ?", self.id)
            onboarding.write("UPDATE hires SET last_emailed = ?", last_emailed)
            onboarding.send_reminders()
        return self.sent()

    def upload(self, doc_id, name="w4.pdf"):
        return self.outsider.post(f"/paperwork/{self.row()['token']}/{doc_id}",
                                  data={"file": (io.BytesIO(b"secret"), name)}, follow_redirects=True)

    def test_new_hire_emails_both_people_private_links(self):
        employee, supervisor = self.sent()
        self.assertEqual((employee["To"], supervisor["To"]), ("ana@example.com", "sam@example.com"))
        self.assertIn(self.row()["token"], employee.get_content())
        self.assertIn(self.row()["sup_token"], supervisor.get_content())
        self.assertNotIn(self.row()["token"], supervisor.get_content())

    def test_hr_pages_need_password(self):
        doc = self.row("SELECT * FROM docs WHERE hire_id = ?")["id"]
        for rule in onboarding.app.url_map.iter_rules():
            if rule.endpoint in onboarding.PUBLIC:
                continue
            path = rule.rule.replace("<int:hire_id>", str(self.id)).replace("<int:doc_id>", str(doc)) \
                .replace("<int:row_id>", "1").replace("<any(docs, items):kind>", "docs").replace("<who>", "employee")
            method = "GET" if "GET" in rule.methods else "POST"
            self.assertEqual(self.outsider.open(path, method=method).location, "/login", path)
        self.assertEqual(self.outsider.get("/paperwork/wrong").status_code, 404)
        self.assertEqual(self.outsider.get(f"/supervisor/{self.row()['token']}").status_code, 404)

    def test_upload_download_no_overwrite_and_reopen(self):
        doc = self.row("SELECT * FROM docs WHERE hire_id = ? ORDER BY id")["id"]
        self.assertEqual(self.upload(doc, "virus.exe").status_code, 400)
        self.assertIn(b"Thank you", self.upload(doc).data)
        self.assertIn(b"already have", self.upload(doc).data)
        with self.hr.get(f"/docs/{doc}/file") as response:
            self.assertEqual(response.data, b"secret")
        stored = onboarding.FILES / self.row("SELECT file FROM docs WHERE hire_id = ? AND file IS NOT NULL")["file"]
        self.hr.post(f"/docs/{doc}/reopen")
        self.assertFalse(stored.exists())
        self.assertIn(b"Thank you", self.upload(doc).data)

    def test_cannot_upload_to_someone_else(self):
        other = self.row("SELECT * FROM docs WHERE hire_id = ?")["id"]
        self.id = int(self.hr.post("/hires/new", data=self.form).location.rsplit("/", 1)[1])
        self.assertEqual(self.upload(other).status_code, 404)

    def test_reminders_only_when_due_and_missing(self):
        self.sent()
        today = date.today()
        self.assertEqual(self.remind((today - timedelta(days=2)).isoformat()), [])
        due = (today - timedelta(days=3)).isoformat()
        [message] = self.remind(due)
        self.assertIn("Reminder", message["Subject"])
        self.assertEqual(self.row()["last_emailed"], today.isoformat())
        self.send.side_effect = OSError("down")
        self.remind(due)
        self.assertEqual(self.row()["last_emailed"], due)  # failed send is retried
        self.send.side_effect = None
        with onboarding.app.app_context():
            onboarding.write("UPDATE docs SET received = '2030-01-01'")
        self.assertEqual(self.remind(due), [])

    def test_tech_request(self):
        self.sent()
        url = f"/supervisor/{self.row()['sup_token']}/tech"
        self.assertEqual(self.outsider.post(url, data={"computer": "Toaster"}).status_code, 400)
        self.outsider.post(url, data={"computer": "MacBook", "accessories": ["Headset", "Webcam"]})
        [message] = self.sent()
        self.assertEqual((message["To"], message["Cc"]), ("it@example.com", "sam@example.com"))
        self.assertIn("Computer: MacBook", message.get_content())
        self.assertIn("Headset, Webcam", message.get_content())

    def test_schedule_prefill_draft_and_send(self):
        self.sent()
        url = f"/supervisor/{self.row()['sup_token']}"
        page = self.outsider.get(url).data
        self.assertIn(b"Team lunch", page)
        self.assertIn(b"2030-01-07", page)  # start is a Friday, so working day 2 is Monday
        data = {"date": ["2030-01-05", "2030-01-04"], "time": ["", "09:00"], "title": ["Read", "It's <b>R&D</b>"],
                "details": ["", "Room 4"], "action": "save"}
        self.outsider.post(url + "/schedule", data=data)
        self.assertEqual(self.sent(), [])
        self.send.side_effect = OSError("down")
        self.outsider.post(url + "/schedule", data={**data, "action": "send"})
        self.assertIsNone(self.row()["schedule_sent"])
        self.send.side_effect = None
        self.sent()
        self.outsider.post(url + "/schedule", data={**data, "action": "send"})
        [message] = self.sent()
        body = message.get_content()
        self.assertEqual(message["To"], "ana@example.com")
        self.assertIn("9:00 AM - It's <b>R&D</b> (Room 4)", body)
        self.assertLess(body.index("R&D"), body.index("Read"))
        self.assertIn(b"&lt;b&gt;", self.outsider.get(url).data)
        self.assertIn(b"Last sent", self.hr.get(self.url).data)

    def test_changed_address_replaces_link(self):
        self.sent()
        old = self.row()["token"]
        self.hr.post(self.url + "/edit", data={**self.form, "email": "new@example.com"})
        self.assertEqual([m["To"] for m in self.sent()], ["new@example.com"])
        self.assertEqual(self.outsider.get(f"/paperwork/{old}").status_code, 404)

    def test_delete_removes_files(self):
        self.upload(self.row("SELECT * FROM docs WHERE hire_id = ?")["id"])
        stored = onboarding.FILES / self.row("SELECT file FROM docs WHERE hire_id = ? AND file IS NOT NULL")["file"]
        token = self.row()["token"]
        self.hr.post(self.url + "/delete")
        self.assertFalse(stored.exists())
        self.assertEqual(self.outsider.get(f"/paperwork/{token}").status_code, 404)

    def test_setup_blank_reaches_employee(self):
        self.hr.post("/setup/docs", data={"name": "NDA", "blank": (io.BytesIO(b"blank nda"), "nda.pdf")})
        self.id = int(self.hr.post("/hires/new", data=self.form).location.rsplit("/", 1)[1])
        doc = self.row("SELECT * FROM docs WHERE name = 'NDA' AND hire_id = ?")
        with self.outsider.get(f"/paperwork/{self.row()['token']}/{doc['id']}/blank") as response:
            self.assertEqual(response.data, b"blank nda")
        self.hr.post("/setup/items", data={"day": "4", "time": "", "title": "Safety training"})
        self.assertIn(b"Safety training", self.hr.get("/setup").data)


if __name__ == "__main__":
    unittest.main()
