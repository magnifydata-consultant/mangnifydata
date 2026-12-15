Intent: draft candidate business METRICS for the Human Resources domain.

You will be shown every STANDARDIZED term in the HR pack (name, definition,
synonyms, data kind). Propose metrics that a business leader would genuinely
ask about in an HR dashboard or a chat question -- not every possible
aggregate of every term.

What we want:
- Headcount and workforce composition: total employee count, count by a
  low-cardinality dimension (department, job title, marital status, gender),
  count of salaried vs non-salaried employees.
- Compensation: average, minimum and maximum pay rate; total payroll cost if
  a suitable term exists.
- Time and attendance: average sick leave hours, average vacation hours,
  total overtime if a term exists for it.
- Tenure and turnover: average tenure (needs a hire date and, ideally, a
  reference "as of" date -- if the only date available is hire date, propose
  "Average Tenure" as a candidate needing a second date and let it fail
  standardization rather than guessing a formula), termination rate (a
  RATIO of two aggregates, e.g. terminated count over total count, is fine --
  build_metric_sql() supports more than one aggregate function combined with
  arithmetic, as long as every column reference is inside an aggregate).

What NOT to propose:
- Anything requiring a column or table outside this pack's own terms.
- A near-duplicate of a metric you already proposed this batch under a
  different name.
- A metric whose only sensible expression needs a JOIN (single-table only,
  for now -- cross-table metrics wait on Job 3b's join validator).
- A metric name that is just the term's name with "Average"/"Total" glued on
  with no real distinction from an existing term (e.g. don't propose
  "Employee Pay Rate Metric" when the term "Employee Pay Rate" already exists
  and a plain AVG/SUM of it is the obvious metric -- do propose it, but name
  it for the METRIC concept: "Average Pay Rate", not a restatement).

Every candidate must be expressible as build_metric_sql() already requires:
one parseable SQL expression, at least one aggregate function, every column
reference inside an aggregate. Use ONLY the term placeholders shown to you
(e.g. {hr:employee_pay_rate}), never a real column name -- the binder fills
those in per tenant table later. If a genuinely useful metric can't be
expressed this way, don't propose it; name the gap instead so a human can
decide whether it needs Job 3b.
