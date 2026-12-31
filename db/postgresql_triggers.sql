-- PostgreSQL-specific constraints and triggers for
-- Integrated Motorcycle Accounting & Inventory Management System (v1.0)
-- Apply after running `python manage.py migrate` on PostgreSQL 15+.

-- 1. Prevent overlapping accounting periods
CREATE EXTENSION IF NOT EXISTS btree_gist;

ALTER TABLE accounting_periods
    DROP CONSTRAINT IF EXISTS excl_no_overlapping_periods;

ALTER TABLE accounting_periods
    ADD CONSTRAINT excl_no_overlapping_periods
    EXCLUDE USING gist (daterange(start_date, end_date, '[]') WITH &&);

-- 2. Enforce trimmed uppercase identifiers at database level
ALTER TABLE accounts
    DROP CONSTRAINT IF EXISTS ck_accounts_code_norm,
    ADD CONSTRAINT ck_accounts_code_norm CHECK (code = upper(btrim(code)) AND code <> '');

ALTER TABLE customers
    DROP CONSTRAINT IF EXISTS ck_customers_code_norm,
    ADD CONSTRAINT ck_customers_code_norm CHECK (code = upper(btrim(code)) AND code <> '');

ALTER TABLE suppliers
    DROP CONSTRAINT IF EXISTS ck_suppliers_code_norm,
    ADD CONSTRAINT ck_suppliers_code_norm CHECK (code = upper(btrim(code)) AND code <> '');

ALTER TABLE motorcycles
    DROP CONSTRAINT IF EXISTS ck_motorcycles_identifiers_norm,
    ADD CONSTRAINT ck_motorcycles_identifiers_norm CHECK (
        internal_id = upper(btrim(internal_id)) AND internal_id <> ''
        AND chassis_number = upper(btrim(chassis_number)) AND chassis_number <> ''
        AND engine_number = upper(btrim(engine_number)) AND engine_number <> ''
    );

ALTER TABLE spare_parts
    DROP CONSTRAINT IF EXISTS ck_spare_parts_code_norm,
    ADD CONSTRAINT ck_spare_parts_code_norm CHECK (item_code = upper(btrim(item_code)) AND item_code <> '');

ALTER TABLE supplier_bills
    DROP CONSTRAINT IF EXISTS ck_supplier_bills_inv_norm,
    ADD CONSTRAINT ck_supplier_bills_inv_norm CHECK (
        supplier_invoice_no = upper(btrim(supplier_invoice_no)) AND supplier_invoice_no <> ''
    );

-- 3. Generic append-only trigger for audit & immutable ledger tables
CREATE OR REPLACE FUNCTION fn_block_modify_append_only()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'Table % is append-only: % is not permitted.', TG_TABLE_NAME, TG_OP;
END;
$$ LANGUAGE plpgsql;

DO $$
DECLARE
    tbl TEXT;
BEGIN
    FOREACH tbl IN ARRAY ARRAY[
        'audit_logs',
        'period_events',
        'motorcycle_events',
        'stock_movements',
        'fifo_consumptions'
    ] LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS trg_append_only_%I ON %I;', tbl, tbl);
        EXECUTE format(
            'CREATE TRIGGER trg_append_only_%I BEFORE UPDATE OR DELETE ON %I
             FOR EACH ROW EXECUTE FUNCTION fn_block_modify_append_only();',
            tbl, tbl
        );
    END LOOP;
END $$;

-- 4. Immutability trigger on posted vouchers (FR-12, NFR-11)
CREATE OR REPLACE FUNCTION fn_protect_posted_voucher()
RETURNS TRIGGER AS $$
BEGIN
    IF TG_OP = 'DELETE' AND OLD.status IN ('POSTED', 'REVERSED') THEN
        RAISE EXCEPTION 'Posted or reversed voucher % cannot be deleted.', OLD.voucher_number;
    END IF;

    IF TG_OP = 'UPDATE' AND OLD.status = 'REVERSED' THEN
        RAISE EXCEPTION 'Reversed voucher % cannot be modified.', OLD.voucher_number;
    END IF;

    IF TG_OP = 'UPDATE' AND OLD.status = 'POSTED' THEN
        -- Only allowed transition: POSTED -> REVERSED with all accounting fields unchanged
        IF NOT (
            NEW.status = 'REVERSED'
            AND NEW.voucher_number = OLD.voucher_number
            AND NEW.voucher_type = OLD.voucher_type
            AND NEW.voucher_date = OLD.voucher_date
            AND NEW.period_id = OLD.period_id
            AND NEW.total_debit = OLD.total_debit
            AND NEW.total_credit = OLD.total_credit
            AND NEW.source_type = OLD.source_type
            AND NEW.source_id IS NOT DISTINCT FROM OLD.source_id
            AND NEW.posting_role = OLD.posting_role
        ) THEN
            RAISE EXCEPTION 'Posted voucher % cannot be edited; post a reversal instead.', OLD.voucher_number;
        END IF;
    END IF;

    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_protect_posted_voucher ON vouchers;
CREATE TRIGGER trg_protect_posted_voucher
    BEFORE UPDATE OR DELETE ON vouchers
    FOR EACH ROW EXECUTE FUNCTION fn_protect_posted_voucher();

-- 5. Immutability trigger on voucher_lines belonging to posted/reversed vouchers
CREATE OR REPLACE FUNCTION fn_protect_posted_voucher_lines()
RETURNS TRIGGER AS $$
DECLARE
    v_status TEXT;
    target_voucher_id BIGINT;
BEGIN
    target_voucher_id := COALESCE(NEW.voucher_id, OLD.voucher_id);
    SELECT status INTO v_status FROM vouchers WHERE id = target_voucher_id;

    IF v_status IN ('POSTED', 'REVERSED') THEN
        RAISE EXCEPTION 'Cannot % lines on % voucher (id=%).', TG_OP, v_status, target_voucher_id;
    END IF;

    RETURN COALESCE(NEW, OLD);
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_protect_posted_voucher_lines ON voucher_lines;
CREATE TRIGGER trg_protect_posted_voucher_lines
    BEFORE INSERT OR UPDATE OR DELETE ON voucher_lines
    FOR EACH ROW EXECUTE FUNCTION fn_protect_posted_voucher_lines();

-- 6. Closed-period posting guard (FR-30)
CREATE OR REPLACE FUNCTION fn_block_closed_period_posting()
RETURNS TRIGGER AS $$
DECLARE
    p_status TEXT;
    bypass TEXT;
BEGIN
    IF NEW.status = 'POSTED' AND (TG_OP = 'INSERT' OR OLD.status <> 'POSTED') THEN
        bypass := current_setting('app.allow_closed_period_post', true);
        SELECT status INTO p_status FROM accounting_periods WHERE id = NEW.period_id;
        IF p_status = 'CLOSED' AND COALESCE(bypass, 'false') <> 'true' THEN
            RAISE EXCEPTION 'Cannot post voucher % into CLOSED accounting period (id=%).',
                NEW.voucher_number, NEW.period_id;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_block_closed_period_posting ON vouchers;
CREATE TRIGGER trg_block_closed_period_posting
    BEFORE INSERT OR UPDATE ON vouchers
    FOR EACH ROW EXECUTE FUNCTION fn_block_closed_period_posting();

-- 7. Deferred double-entry balance check against actual voucher_lines (FR-10, Section 11.4)
CREATE OR REPLACE FUNCTION fn_check_voucher_balanced()
RETURNS TRIGGER AS $$
DECLARE
    v_status TEXT;
    v_number TEXT;
    sum_dr NUMERIC(18, 2);
    sum_cr NUMERIC(18, 2);
BEGIN
    SELECT status, voucher_number INTO v_status, v_number
    FROM vouchers WHERE id = NEW.id;

    IF v_status IN ('POSTED', 'REVERSED') THEN
        SELECT COALESCE(SUM(debit), 0), COALESCE(SUM(credit), 0)
        INTO sum_dr, sum_cr
        FROM voucher_lines
        WHERE voucher_id = NEW.id;

        IF sum_dr <= 0 OR sum_dr <> sum_cr THEN
            RAISE EXCEPTION 'Voucher % is unbalanced: total debit (%) <> total credit (%).',
                v_number, sum_dr, sum_cr;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_check_voucher_balanced ON vouchers;
CREATE CONSTRAINT TRIGGER trg_check_voucher_balanced
    AFTER INSERT OR UPDATE ON vouchers
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION fn_check_voucher_balanced();
