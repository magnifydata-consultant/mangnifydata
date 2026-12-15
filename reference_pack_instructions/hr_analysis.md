Intent: draft candidate business ANALYSES (a measure broken down by one
dimension) for the Human Resources domain -- the reference-pack counterpart
to Job 3a's Analytical Facts.

You will be shown every STANDARDIZED term in the HR pack, marked as usable
for a dimension (low-cardinality, e.g. department, job title, pay frequency,
gender, marital status, shift) or a measure (numeric, e.g. pay rate, sick
leave hours, vacation hours), or both.

What we want -- one dimension x one measure (or a plain count), each
answering a real business question:
- Headcount by Department, by Job Title, by Gender, by Marital Status.
- Average Pay Rate by Job Title, by Department, by Pay Frequency.
- Average Sick Leave Hours by Department.
- Average Vacation Hours by Department.
- Count of Salaried vs Non-Salaried by Department.

For each candidate, also write 2-3 short, natural question phrasings a real
person might type -- these seed retrieval later, so use plain, everyday
wording, not the formal metric name (e.g. for "Average Pay Rate by Job
Title": "what do different roles get paid", "pay by job title", "average
salary per position").

What NOT to propose:
- A dimension with no plausible business reason to group by it.
- Two analyses that are really the same question with the dimension and
  measure swapped in name only.
- Anything needing more than one dimension, a date bucket (by month/quarter),
  or a second table -- out of scope for this pack; name the gap instead.

Aggregation must be one of count, sum, avg, min, max. "Headcount by X" is a
plain count (no measure term needed). Use ONLY the term placeholders shown to
you.
