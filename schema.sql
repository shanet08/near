CREATE TABLE IF NOT EXISTS hires (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL, email TEXT NOT NULL, job_title TEXT NOT NULL, start_date TEXT NOT NULL,
  sup_name TEXT NOT NULL, sup_email TEXT NOT NULL,
  token TEXT NOT NULL UNIQUE, sup_token TEXT NOT NULL UNIQUE,
  last_emailed TEXT,          -- last date the employee was successfully sent the paperwork link
  tech TEXT, schedule TEXT,   -- JSON
  schedule_sent TEXT
);
CREATE TABLE IF NOT EXISTS docs (
  id INTEGER PRIMARY KEY,
  hire_id INTEGER NOT NULL REFERENCES hires(id) ON DELETE CASCADE,
  name TEXT NOT NULL, blank TEXT, blank_name TEXT,
  received TEXT, file TEXT, file_name TEXT
);
CREATE TABLE IF NOT EXISTS standard_docs (
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, blank TEXT, blank_name TEXT
);
CREATE TABLE IF NOT EXISTS standard_items (
  id INTEGER PRIMARY KEY, day INTEGER NOT NULL, time TEXT NOT NULL, title TEXT NOT NULL, details TEXT NOT NULL
);
