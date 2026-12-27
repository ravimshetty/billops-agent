-- Least-privilege database logins for the agents. Run once, as the owner of the
-- billops tables, AFTER `python -m billops init`:
--   psql "postgresql://billops:...@localhost:5433/billops" \
--        -v reader_pw=... -v fixer_pw=... -f deploy/postgres-roles.sql
-- The login running this needs CREATEROLE (or run it as postgres).
-- Already ran an earlier version? Skip the two CREATE ROLE lines and run the GRANTs again.
CREATE ROLE billops_reader LOGIN PASSWORD :'reader_pw';
CREATE ROLE billops_fixer  LOGIN PASSWORD :'fixer_pw';

-- Six agents: read runbooks and billing data. No users, approvals or audit.
GRANT SELECT ON runbooks, tariffs, pbf_map_template, pbf_map, mediation_jobs, switch_files, rated_cdr_stage,
  billing_accounts, plan_changes, payments, credit_notes, bill_runs, tax_rates, invoices, account_discounts
  TO billops_reader, billops_fixer;

-- Remediation: exactly the columns the catalogue changes, plus its own execution record.
GRANT INSERT ON pbf_map TO billops_fixer;
GRANT UPDATE (status) ON mediation_jobs TO billops_fixer;
GRANT UPDATE (meta_present, status) ON switch_files TO billops_fixer;
GRANT UPDATE (status, rate_paise, charge_paise) ON rated_cdr_stage TO billops_fixer;
GRANT UPDATE (product_id, balance_paise) ON billing_accounts TO billops_fixer;
GRANT UPDATE (billing_status) ON plan_changes TO billops_fixer;
GRANT UPDATE (posted) ON payments TO billops_fixer;
GRANT UPDATE (applied) ON credit_notes TO billops_fixer;
GRANT UPDATE (status) ON bill_runs TO billops_fixer;
GRANT UPDATE (tax_bp, tax_paise) ON invoices TO billops_fixer;
GRANT UPDATE (active) ON account_discounts TO billops_fixer;
GRANT SELECT, INSERT ON executions TO billops_fixer;
GRANT USAGE ON SEQUENCE executions_id_seq TO billops_fixer;
