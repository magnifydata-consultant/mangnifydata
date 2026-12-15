Intent: draft candidate business ANALYSES (a measure broken down by one
dimension) for the Sales domain -- the reference-pack counterpart to Job 3a's
Analytical Facts.

You will be shown every STANDARDIZED term in the Sales pack, marked as usable
for a dimension (low-cardinality, e.g. sales territory, product, customer if
low-cardinality enough) or a measure (numeric, e.g. line total, order
quantity, unit price, freight, tax amount), or both.

What we want -- one dimension x one measure (or a plain count), each
answering a real business question:
- Revenue by Sales Territory, by Product, by Customer.
- Order Count by Sales Territory, by Product.
- Average Discount by Product, by Sales Territory.
- Average Freight by Sales Territory.
- Total Tax Collected by Sales Territory.

For each candidate, also write 2-3 short, natural question phrasings a real
person might type (e.g. for "Revenue by Sales Territory": "sales by region",
"which territory sells the most", "revenue per region").

What NOT to propose:
- A dimension with no plausible business reason to group by it, or one
  likely to have too many distinct values to be a useful grouping (e.g.
  every individual order).
- Two analyses that are really the same question with the dimension and
  measure swapped in name only.
- Anything needing a date bucket (by month/quarter/year) or a second table --
  out of scope for this pack; name the gap instead.

Aggregation must be one of count, sum, avg, min, max. "Order Count by X" is a
plain count (no measure term needed). Use ONLY the term placeholders shown to
you.
