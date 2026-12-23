-- Allow more than one instrument per book/page.
--
-- The old UNIQUE (book, page, source) constraint kept only the first instrument
-- imported at each book/page. Deed, deed of trust and lien books reuse the same
-- numbers, so 2,136 instruments in the DuProcess spreadsheets were never stored.
--
-- After this migration, run import_index_data.py again to add them. Existing
-- records and their download status are kept.
--
--   source index_database/.db_credentials
--   PGPASSWORD=$DB_PASSWORD psql -h $DB_HOST -U $DB_USER -d $DB_NAME -f index_database/migrate_instrument_key.sql

\set ON_ERROR_STOP on
BEGIN;

ALTER TABLE index_documents DROP CONSTRAINT IF EXISTS unique_book_page_source;

CREATE UNIQUE INDEX IF NOT EXISTS unique_duprocess_gin
    ON index_documents (gin) WHERE source = 'DuProcess';

CREATE UNIQUE INDEX IF NOT EXISTS unique_historical_book_page
    ON index_documents (book, page) WHERE source = 'Historical';

COMMIT;
