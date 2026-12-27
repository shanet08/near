# New hire onboarding

A small web app for HR.

1. **HR adds a new hire.** The employee is emailed a private link to download blank forms and upload completed ones. The supervisor is emailed a private link of their own.
2. **The supervisor fills in the technology request** (PC or MacBook, accessories, software). It is emailed to `TECH_EMAIL`, with a copy to the supervisor.
3. **The supervisor builds the schedule** from pre-built items plus their own, then sends it to the employee.
4. **Reminders** go to the employee every 3 days, 9am to 5pm, until every document is uploaded or HR marks it received.

HR signs in with one shared password. Employees and supervisors need no account.

## Run it

Needs Python 3.10 or newer.

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env        # then fill it in
set -a; . ./.env; set +a
.venv/bin/python app.py
```

Before adding the first hire, open **Standard paperwork and schedule** and attach your blank forms.

Run the tests with `.venv/bin/python test_app.py`.

## Before using it with real employees

Uploads contain Social Security and bank details.

- Host it behind HTTPS, set `BASE_URL` to that `https://` address, and use a long `HR_PASSWORD`.
  The app listens on `127.0.0.1` for a reverse proxy; set `HOST=0.0.0.0` if your host needs it.
- Keep `DATA_DIR` on an encrypted, persistent, backed-up disk. The app does not encrypt files itself.
- Run exactly one copy, and keep it running: reminders are sent from inside the app.
- Delete people once their paperwork is filed. Ask whoever handles compliance how Form I-9 must be completed and kept.
