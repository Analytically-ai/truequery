-- HR & timesheet domain (MySQL 8.4) for TrueQuery catch benchmark.
-- Original synthetic data; not derived from any external benchmark.
-- Business rules (see RULES.md):
--   - Exclude contractors (employees.is_contractor = 1) and terminated
--     employees (employees.terminated_at IS NOT NULL) from active FTE totals,
--     averages, and listings unless explicitly asked.

CREATE TABLE employees (
  emp_id INT PRIMARY KEY,
  emp_name VARCHAR(64) NOT NULL,
  department VARCHAR(32) NOT NULL,
  is_contractor TINYINT NOT NULL DEFAULT 0,
  terminated_at DATE NULL,
  obsolete_badge VARCHAR(32) NULL
);

CREATE TABLE employee_roles (
  role_row_id INT PRIMARY KEY,
  emp_id INT NOT NULL,
  role_title VARCHAR(64) NOT NULL,
  effective_date DATE NOT NULL,
  is_current TINYINT NOT NULL,
  FOREIGN KEY (emp_id) REFERENCES employees (emp_id)
);

CREATE TABLE timesheets (
  sheet_id INT PRIMARY KEY,
  emp_id INT NOT NULL,
  work_date DATE NOT NULL,
  logged_time DATETIME NOT NULL,
  status VARCHAR(32) NOT NULL,
  billed_amount INT NOT NULL,
  FOREIGN KEY (emp_id) REFERENCES employees (emp_id)
);

CREATE TABLE sheet_entries (
  entry_id INT PRIMARY KEY,
  sheet_id INT NOT NULL,
  project_code VARCHAR(32) NOT NULL,
  hours INT NOT NULL,
  FOREIGN KEY (sheet_id) REFERENCES timesheets (sheet_id)
);

CREATE TABLE approvals (
  approval_id INT PRIMARY KEY,
  sheet_id INT NULL,
  decision VARCHAR(32) NOT NULL,
  FOREIGN KEY (sheet_id) REFERENCES timesheets (sheet_id)
);

CREATE TABLE audit_exclusions (
  excl_id INT PRIMARY KEY,
  emp_id INT NULL
);

INSERT INTO employees VALUES
  (1, 'Elena Vance', 'engineering', 0, NULL, NULL),
  (2, 'Marcus Reed', 'engineering', 0, NULL, NULL),
  (3, 'Priya Nair', 'design', 0, NULL, NULL),
  (4, 'Sam Brooks', 'operations', 1, NULL, NULL),
  (5, 'Alex Former', 'design', 0, '2026-03-01', NULL);

INSERT INTO employee_roles VALUES
  (1, 1, 'Engineer I', '2025-01-01', 0),
  (2, 1, 'Senior Engineer', '2026-01-01', 1),
  (3, 2, 'Engineer II', '2025-04-01', 1),
  (4, 3, 'Designer', '2025-02-01', 0),
  (5, 3, 'Lead Designer', '2026-02-01', 1),
  (6, 4, 'Ops Specialist', '2025-08-01', 1),
  (7, 5, 'Designer', '2025-01-01', 1);

INSERT INTO timesheets VALUES
  (2001, 1, '2026-04-01', '2026-04-01 17:00:00', 'approved', 800),
  (2002, 1, '2026-04-30', '2026-04-30 20:15:00', 'approved', 600),
  (2003, 2, '2026-04-10', '2026-04-10 16:30:00', 'approved', 800),
  (2004, 3, '2026-04-15', '2026-04-15 18:00:00', 'rejected', 500),
  (2005, 4, '2026-04-20', '2026-04-20 12:00:00', 'approved', 1200),
  (2006, 5, '2026-04-05', '2026-04-05 15:00:00', 'approved', 400);

INSERT INTO sheet_entries VALUES
  (1, 2001, 'CORE', 4),
  (2, 2001, 'DOCS', 4),
  (3, 2002, 'CORE', 6),
  (4, 2003, 'CORE', 5),
  (5, 2003, 'QA', 3),
  (6, 2004, 'UI', 5),
  (7, 2005, 'OPS', 8),
  (8, 2006, 'UI', 4);

INSERT INTO approvals VALUES
  (1, 2001, 'approved'),
  (2, 2002, 'approved'),
  (3, 2003, 'approved'),
  (4, 2004, 'rejected'),
  (5, NULL, 'approved');

INSERT INTO audit_exclusions VALUES
  (1, 5),
  (2, NULL);
