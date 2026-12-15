Intent: draft candidate business METRICS for the Sales domain.

You will be shown every STANDARDIZED term in the Sales pack (name,
definition, synonyms, data kind). Propose metrics a sales or finance leader
would genuinely ask about -- not every possible aggregate of every term.

What we want:
- Revenue and volume: total revenue (from order total or line total),
  total quantity ordered, count of orders, count of distinct customers if a
  suitable identifier term exists.
- Averages: average order value, average unit price, average discount
  given, average shipping cost (freight).
- Cost and margin inputs: total standard cost, total tax collected, total
  freight -- propose these even if a true margin metric (revenue minus cost)
  would need two different tables' terms; a single-table version using only
  this pack's terms is fine, a cross-table one is not (single-table only,
  for now).
- Rates: discount rate as a ratio (e.g. total discount over total order
  amount) is fine -- more than one aggregate combined by arithmetic is
  allowed, as long as every column reference sits inside an aggregate.

What NOT to propose:
- Anything needing a column or table outside this pack's own terms.
- A near-duplicate of a metric you already proposed this batch.
- A metric whose only sensible expression needs a JOIN.
- On-time shipment rate or any metric that compares two DATE terms directly
  (ship date vs due date) -- that's a row-level comparison, not a single
  aggregate expression; name it as a gap instead of forcing it into this
  shape.

Every candidate must be expressible as build_metric_sql() already requires:
one parseable SQL expression, at least one aggregate function, every column
reference inside an aggregate. Use ONLY the term placeholders shown to you
(e.g. {sales:line_total}), never a real column name.
