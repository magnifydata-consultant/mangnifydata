-- =============================================================================
-- reference_glossary_ingest_template.sql
-- Load platform reference glossary content straight into the tables.
-- Safe to re-run: a term whose AUTHORED content hasn't changed is left alone,
-- so re-running this file never undoes standardization or sends terms back to
-- 'pending'. A term you actually changed goes back to 'pending' (the schema
-- trigger does that) and must be standardized again.
--
-- After loading:   python standardize_reference_glossary.py --credential-tenant <T>
-- Check status:    python standardize_reference_glossary.py --report
--
-- Rules for the values:
--   ref_term_id  '<pack_id>:<slug>', stable forever (links and adoptions point at it)
--   synonyms     comma-separated everyday wording ('salary, pay')
--   name_aliases comma-separated physical names ('rate, pay_rate')
--   data_kind    numeric | text | date | identifier | boolean | any
--   applies_to   column | table
-- =============================================================================
BEGIN;

INSERT INTO reference_glossary_pack (pack_id, domain, pack_name, version, description, source_note)
VALUES
    ('finance', 'Finance', 'Finance Core', '1.0', 'General ledger and accounts vocabulary.', 'Authored for MagnifyData.')
ON CONFLICT (pack_id) DO UPDATE SET
    domain = EXCLUDED.domain, pack_name = EXCLUDED.pack_name, version = EXCLUDED.version,
    description = EXCLUDED.description, source_note = EXCLUDED.source_note, active_flag = TRUE;

WITH incoming (ref_term_id, pack_id, term, definition, synonyms, name_aliases, data_kind, applies_to) AS (
    VALUES
    ('finance:invoice_amount', 'finance', 'Invoice Amount',
     'The total amount billed to a customer on one invoice, including tax.',
     'invoice total, billed amount', 'invoice_amount, invoice_total', 'numeric', 'column'),
    ('finance:posting_date', 'finance', 'Posting Date',
     'The date a transaction was recorded in the general ledger.',
     'gl date, booking date', 'posting_date, gl_date', 'date', 'column')
    -- add one line per term
)
INSERT INTO reference_glossary_term AS t
    (ref_term_id, pack_id, term, definition, synonyms, name_aliases, data_kind, applies_to, authored_content)
SELECT ref_term_id, pack_id, term, definition, synonyms, name_aliases, data_kind, applies_to,
       byod_reference_term_authored(term, definition, synonyms, name_aliases, data_kind, applies_to)
FROM incoming
ON CONFLICT (ref_term_id) DO UPDATE SET
    term = EXCLUDED.term, definition = EXCLUDED.definition, synonyms = EXCLUDED.synonyms,
    name_aliases = EXCLUDED.name_aliases, data_kind = EXCLUDED.data_kind, applies_to = EXCLUDED.applies_to,
    authored_content = EXCLUDED.authored_content, active_flag = TRUE, updated_at = now()
-- Only when what you AUTHORED changed -- not when the standardizer has since
-- rewritten the live columns. This is what makes a re-run a no-op.
WHERE t.authored_content IS DISTINCT FROM EXCLUDED.authored_content
   OR t.active_flag = FALSE;

COMMIT;
