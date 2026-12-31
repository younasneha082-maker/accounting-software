# Database Design — Integrated Motorcycle Accounting & Inventory Management System

**Target Engine:** PostgreSQL 15+ (via Django ORM + custom SQL constraints/triggers)  
**Version:** 1.0 (Draft for Review)  
**Currency:** PKR (`NUMERIC(18, 2)` for posted money; `NUMERIC(18, 4)` for FIFO unit costs)  
**Scope:** Single central location, single company, new motorcycles + spare parts

> [!IMPORTANT]
> **Confirmed Business Rules Reflected in This Schema**
> - **Brands/Models/Variants:** Maintained as normalized master data (`Brand → Model → Variant`).
> - **GRN & Supplier Bill are separate documents:** Stock posts on GRN against a **GRNI (Goods Received Not Invoiced)** clearing account; the Supplier Bill clears GRNI and posts AP, taxes, and any price variance.
> - **Reservation deposits:** Required (`deposit_amount > 0`) and refundable, tracked as a **Customer Advance / Liability** until applied to a sale invoice or refunded on cancellation.
> - **Freight, delivery & registration costs:** Treated as **separate expense/charge lines** — **not** capitalized into individual motorcycle `acquisition_cost`.
> - **Discounts:** Permitted with **Admin authorization** (`discount_approved_by` tracked and validated).
> - **Negative stock:** **Strictly prohibited** (DB `CHECK` constraints + row-level `FOR UPDATE` locking).
> - **Financial year:** **July – June** (12 monthly accounting periods per fiscal year).
> - **Deferred (configurable, no schema lock-in):** Tax rates/withholding rules (`tax_codes`) and document numbering formats (`document_sequences`).

---

## 1. Global Conventions

| Concern | Convention |
| --- | --- |
| Primary keys | `BIGINT` identity (`BIGSERIAL` / Django `BigAutoField`) |
| Money (ledger, invoices, payments, prices) | `NUMERIC(18, 2)` — never `FLOAT` or `DOUBLE PRECISION` (`NFR-03`) |
| Unit cost (FIFO layers & movement unit cost) | `NUMERIC(18, 4)` to avoid rounding drift on partial issues |
| Quantities (spare parts) | `NUMERIC(14, 3)` — supports whole units (`PCS`, `SET`) and fractional (`LTR`) |
| Timestamps | `TIMESTAMPTZ` (stored in UTC, displayed in `Asia/Karachi`) |
| Dates (accounting/document dates) | `DATE` |
| Identifiers (chassis, engine, SKU, codes) | Stored trimmed & uppercase via `CHECK (col = upper(btrim(col)))` |
| Soft-delete vs. immutability | Master data uses `is_active`; **posted** accounting & inventory records are **immutable** (`UPDATE`/`DELETE` blocked; corrections via reversal/adjustment) |
| Duplicate posting guard (`INT-07`) | `UNIQUE (source_type, source_id, posting_role)` on `vouchers` |
| Optimistic / pessimistic concurrency (`NFR-09`) | `SELECT ... FOR UPDATE` inside `transaction.atomic()` in deterministic ID order |

---

## 2. Django App / Domain Architecture

The schema maps cleanly onto 9 modular Django apps:

```mermaid
flowchart LR
    core["core (Auth, RBAC, Settings, Audit, Sequences)"]
    accounting["accounting (COA, Periods, Vouchers, GL, Tax, Bank)"]
    parties["parties (Customers, Suppliers)"]
    motorcycles["motorcycles (Catalog, Units, Reservations)"]
    spare_parts["spare_parts (Catalog, FIFO, Movements, Counts)"]
    purchasing["purchasing (PO, GRN, Bills, Debit Notes)"]
    sales["sales (Invoices, Credit Notes)"]
    settlements["settlements (Receipts, Payments, Allocations)"]
    opening["opening (Go-Live Opening Balances)"]

    core --> accounting
    core --> parties
    accounting --> motorcycles
    accounting --> spare_parts
    parties --> purchasing
    motorcycles --> purchasing
    spare_parts --> purchasing
    parties --> sales
    motorcycles --> sales
    spare_parts --> sales
    purchasing --> settlements
    sales --> settlements
    accounting --> settlements
    accounting --> opening
    motorcycles --> opening
    spare_parts --> opening
```

---

## 3. Entity Relationship Diagrams

### 3.1 Accounting Core & Periods

```mermaid
erDiagram
    FISCAL_YEARS ||--o{ ACCOUNTING_PERIODS : has_12
    ACCOUNTING_PERIODS ||--o{ PERIOD_EVENTS : logs
    ACCOUNTING_PERIODS ||--o{ VOUCHERS : scopes
    ACCOUNTS ||--o{ ACCOUNTS : parent_of
    ACCOUNTS ||--o{ VOUCHER_LINES : posted_to
    TAX_CODES ||--o{ VOUCHER_LINES : taxes
    VOUCHERS ||--|{ VOUCHER_LINES : contains
    VOUCHERS ||--o| VOUCHERS : reverses
    ACCOUNTS ||--o| CASH_BANK_ACCOUNTS : maps_to
    CASH_BANK_ACCOUNTS ||--o{ BANK_STATEMENTS : has
    BANK_STATEMENTS ||--|{ BANK_STATEMENT_LINES : contains
    VOUCHER_LINES ||--o| BANK_STATEMENT_LINES : reconciled_with
```

### 3.2 Motorcycles & Spare Parts Inventory

```mermaid
erDiagram
    MOTORCYCLE_BRANDS ||--o{ MOTORCYCLE_MODELS : has
    MOTORCYCLE_MODELS ||--o{ MOTORCYCLE_VARIANTS : has
    MOTORCYCLE_VARIANTS ||--o{ MOTORCYCLES : instantiates
    MOTORCYCLES ||--o{ MOTORCYCLE_EVENTS : logs
    MOTORCYCLES ||--o{ MOTORCYCLE_RESERVATIONS : reserved_by
    CUSTOMERS ||--o{ MOTORCYCLE_RESERVATIONS : makes

    PART_CATEGORIES ||--o{ SPARE_PARTS : classifies
    UNITS_OF_MEASURE ||--o{ SPARE_PARTS : measures
    SPARE_PARTS ||--o{ SPARE_PART_SUPPLIERS : supplied_by
    SUPPLIERS ||--o{ SPARE_PART_SUPPLIERS : supplies
    SPARE_PARTS ||--o{ SPARE_PART_COMPATIBILITY : fits
    MOTORCYCLE_MODELS ||--o{ SPARE_PART_COMPATIBILITY : compatible_with
    SPARE_PARTS ||--o{ FIFO_LAYERS : valued_by
    SPARE_PARTS ||--o{ STOCK_MOVEMENTS : tracks
    STOCK_MOVEMENTS ||--o{ FIFO_CONSUMPTIONS : consumes
    FIFO_LAYERS ||--o{ FIFO_CONSUMPTIONS : depleted_by
    STOCK_ADJUSTMENTS ||--|{ STOCK_ADJUSTMENT_LINES : contains
    SPARE_PARTS ||--o{ STOCK_ADJUSTMENT_LINES : adjusts
    PHYSICAL_STOCK_COUNTS ||--|{ PHYSICAL_STOCK_COUNT_LINES : contains
    SPARE_PARTS ||--o{ PHYSICAL_STOCK_COUNT_LINES : counts
```

### 3.3 Purchasing, Sales & Settlements

```mermaid
erDiagram
    SUPPLIERS ||--o{ PURCHASE_ORDERS : receives
    PURCHASE_ORDERS ||--|{ PURCHASE_ORDER_LINES : contains
    PURCHASE_ORDERS ||--o{ GOODS_RECEIVED_NOTES : fulfilled_by
    GOODS_RECEIVED_NOTES ||--|{ GRN_LINES : contains
    PURCHASE_ORDER_LINES ||--o{ GRN_LINES : received_via
    GRN_LINES ||--o{ MOTORCYCLES : creates_unit
    SUPPLIERS ||--o{ SUPPLIER_BILLS : issues
    SUPPLIER_BILLS ||--|{ SUPPLIER_BILL_LINES : contains
    GRN_LINES ||--o{ SUPPLIER_BILL_LINES : billed_by
    SUPPLIERS ||--o{ PURCHASE_RETURNS : receives
    PURCHASE_RETURNS ||--|{ PURCHASE_RETURN_LINES : contains

    CUSTOMERS ||--o{ SALES_INVOICES : billed_to
    SALES_INVOICES ||--|{ SALES_INVOICE_LINES : contains
    MOTORCYCLES ||--o{ SALES_INVOICE_LINES : sold_on
    SPARE_PARTS ||--o{ SALES_INVOICE_LINES : sold_on
    MOTORCYCLE_RESERVATIONS ||--o| SALES_INVOICE_LINES : converted_to
    SALES_INVOICES ||--o{ SALES_RETURNS : returned_via
    SALES_RETURNS ||--|{ SALES_RETURN_LINES : contains
    SALES_INVOICE_LINES ||--o{ SALES_RETURN_LINES : reverses

    PARTY_PAYMENTS ||--o{ DOCUMENT_ALLOCATIONS : funds
    DOCUMENT_ALLOCATIONS }o--o| SALES_INVOICES : settles
    DOCUMENT_ALLOCATIONS }o--o| SUPPLIER_BILLS : settles
```

---

## 4. Detailed Table Specifications

### 4.1 `core` — Identity, RBAC, Settings, Numbering & Audit

#### `users`
Extends Django `AbstractUser` (`id`, `username` UNIQUE, `email` UNIQUE nullable, `password` hashed, `full_name`, `is_active`, `is_superuser`, `last_login`, `created_at`).

#### `roles`, `permissions`, `role_permissions`, `user_roles`
Uses Django's permission framework + explicit `roles` table for the 5 business roles:
- `ADMIN` — full access + discount approval + period reopening + user/settings management
- `ACCOUNTANT` — COA, vouchers, ledger, bills, invoices, payments, receipts, tax, reports
- `INVENTORY_MANAGER` — motorcycle & spare parts catalogs, GRNs, adjustments, counts
- `STAFF` — permitted purchase/sales/inventory draft & entry actions
- `AUDITOR` — read-only across permitted records & audit logs

#### `company_settings` (singleton row: `CHECK (id = 1)`)
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `SMALLINT` | PK, `CHECK (id = 1)` |
| `legal_name` | `VARCHAR(200)` | NOT NULL |
| `trade_name` | `VARCHAR(200)` | nullable |
| `address` | `TEXT` | nullable |
| `phone` | `VARCHAR(50)` | nullable |
| `email` | `VARCHAR(150)` | nullable |
| `ntn` / `strn` | `VARCHAR(50)` | nullable (Pakistani tax IDs, deferred) |
| `currency_code` | `CHAR(3)` | NOT NULL DEFAULT `'PKR'` |
| `fiscal_year_start_month` | `SMALLINT` | NOT NULL DEFAULT `7` (`CHECK 1..12`) |
| `allow_negative_stock` | `BOOLEAN` | NOT NULL DEFAULT `FALSE`, `CHECK (allow_negative_stock = FALSE)` in v1.0 |
| `require_discount_admin_approval` | `BOOLEAN` | NOT NULL DEFAULT `TRUE` |
| `require_reservation_deposit` | `BOOLEAN` | NOT NULL DEFAULT `TRUE` |
| `updated_at` / `updated_by` | `TIMESTAMPTZ` / FK | |

#### `document_sequences`
Configurable atomic sequence generator (exact formats deferred).
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `doc_type` | `VARCHAR(40)` | NOT NULL (`JV`, `PV`, `RV`, `CV`, `PO`, `GRN`, `BILL`, `PR`, `INV`, `SR`, `RES`, `ADJ`, `CNT`, `MC`) |
| `fiscal_year_id` | `BIGINT` | FK `fiscal_years` nullable (`NULL` for continuous sequences like `MC`) |
| `prefix` | `VARCHAR(20)` | NOT NULL |
| `padding` | `SMALLINT` | NOT NULL DEFAULT `6` |
| `pattern` | `VARCHAR(60)` | NOT NULL DEFAULT `'{prefix}-{fy}-{seq}'` |
| `next_number` | `BIGINT` | NOT NULL DEFAULT `1`, `CHECK (next_number >= 1)` |
| | | `UNIQUE (doc_type, fiscal_year_id)` (using `NULLS NOT DISTINCT`) |

#### `audit_logs` (append-only; `UPDATE`/`DELETE` blocked by trigger)
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `actor_id` | `BIGINT` | FK `users` nullable (system jobs) |
| `action` | `VARCHAR(40)` | NOT NULL (`CREATE`, `UPDATE`, `APPROVE`, `POST`, `REVERSE`, `CLOSE`, `REOPEN`, `EXPORT`, `LOGIN_FAIL`, etc.) |
| `entity_type` | `VARCHAR(60)` | NOT NULL |
| `entity_id` | `BIGINT` | nullable |
| `entity_ref` | `VARCHAR(80)` | nullable (human-readable number e.g. `INV-2627-000042`) |
| `old_values` | `JSONB` | nullable |
| `new_values` | `JSONB` | nullable |
| `reason` | `TEXT` | nullable |
| `ip_address` | `INET` | nullable |
| `created_at` | `TIMESTAMPTZ` | NOT NULL DEFAULT `now()` |

Index: `(entity_type, entity_id, created_at DESC)`, `(actor_id, created_at DESC)`.

#### `approval_requests`
Supports `FR-07` and Admin discount approvals (`discount_amount > 0`), adjustments, period reopenings.
| Column | Type | Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `entity_type` / `entity_id` | `VARCHAR(60)` / `BIGINT` | Target document |
| `approval_type` | `VARCHAR(40)` | `DISCOUNT`, `STOCK_ADJUSTMENT`, `PERIOD_REOPEN`, `VOUCHER`, `PURCHASE_ORDER` |
| `requested_by` | `BIGINT` | FK `users` NOT NULL |
| `requested_at` | `TIMESTAMPTZ` | NOT NULL |
| `status` | `VARCHAR(20)` | `PENDING`, `APPROVED`, `REJECTED` |
| `decided_by` | `BIGINT` | FK `users` nullable |
| `decided_at` | `TIMESTAMPTZ` | nullable |
| `decision_notes` | `TEXT` | nullable |
| `payload_snapshot` | `JSONB` | Values approved (e.g., discount %) to detect post-approval edits |

---

### 4.2 `accounting` — COA, Periods, Vouchers, GL, Cash/Bank & Tax

#### `accounts`
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `code` | `VARCHAR(30)` | UNIQUE, NOT NULL, uppercase trimmed |
| `name` | `VARCHAR(150)` | NOT NULL |
| `parent_id` | `BIGINT` | FK `accounts` nullable (hierarchy for Balance Sheet / P&L grouping) |
| `account_type` | `VARCHAR(20)` | `ASSET`, `LIABILITY`, `EQUITY`, `INCOME`, `EXPENSE` |
| `normal_balance` | `CHAR(2)` | `DR` or `CR` |
| `system_role` | `VARCHAR(40)` | UNIQUE nullable — lets posting services resolve system accounts without hardcoding IDs (see list below) |
| `is_postable` | `BOOLEAN` | NOT NULL DEFAULT `TRUE` (`FALSE` for header/group accounts) |
| `is_control_account` | `BOOLEAN` | NOT NULL DEFAULT `FALSE` (AR, AP, MC Inventory, SP Inventory, Customer Advances) |
| `allow_manual_posting` | `BOOLEAN` | NOT NULL DEFAULT `TRUE` (`FALSE` on control accounts unless Admin override) |
| `is_active` | `BOOLEAN` | NOT NULL DEFAULT `TRUE` |

**Seeded `system_role` values required by posting logic:**
- Assets: `CASH`, `AR`, `MC_INVENTORY`, `SP_INVENTORY`, `SUPPLIER_ADVANCE`, `TAX_INPUT`
- Liabilities: `AP`, `GRNI` *(Goods Received Not Invoiced)*, `CUSTOMER_ADVANCE` *(incl. reservation deposits)*, `TAX_OUTPUT`, `REG_PAYABLE` *(optional pass-through registration fees)*
- Equity: `OPENING_EQUITY`, `RETAINED_EARNINGS`, `CURRENT_YEAR_PROFIT` *(closing target)*
- Income: `MC_SALES`, `SP_SALES`, `SALES_RETURNS_MC`, `SALES_RETURNS_SP` *(contra-income)*, `SERVICE_INCOME`
- Expenses / COGS: `MC_COGS`, `SP_COGS`, `DISCOUNT_ALLOWED`, `FREIGHT_IN_EXPENSE`, `DELIVERY_EXPENSE`, `REGISTRATION_EXPENSE`, `PURCHASE_PRICE_VARIANCE`, `STOCK_LOSS_EXPENSE`, `STOCK_GAIN_ADJUSTMENT`

#### `fiscal_years`
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `name` | `VARCHAR(20)` | UNIQUE, e.g. `'FY 2026-27'` |
| `start_date` | `DATE` | NOT NULL (e.g. `2026-07-01`) |
| `end_date` | `DATE` | NOT NULL (e.g. `2027-06-30`), `CHECK (end_date > start_date)` |
| `status` | `VARCHAR(15)` | `OPEN`, `CLOSED` |
| `closing_voucher_id` | `BIGINT` | FK `vouchers` nullable |
| `closed_at` / `closed_by` | `TIMESTAMPTZ` / FK | |

#### `accounting_periods` (12 monthly rows per fiscal year: Period 1 = July ... Period 12 = June)
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `fiscal_year_id` | `BIGINT` | FK `fiscal_years` NOT NULL |
| `period_number` | `SMALLINT` | `CHECK (period_number BETWEEN 1 AND 12)` |
| `name` | `VARCHAR(30)` | e.g. `'Jul 2026'` |
| `start_date` | `DATE` | NOT NULL |
| `end_date` | `DATE` | NOT NULL, `CHECK (end_date >= start_date)` |
| `status` | `VARCHAR(15)` | `OPEN`, `CLOSED` |
| `closed_at` / `closed_by` | `TIMESTAMPTZ` / FK | |
| | | `UNIQUE (fiscal_year_id, period_number)` |

*(PostgreSQL `EXCLUDE USING gist (daterange(start_date, end_date, '[]') WITH &&)` guarantees zero overlapping periods.)*

#### `period_events` (`FR-31` explicit audit of close/reopen)
| Column | Type | Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `period_id` | `BIGINT` | FK `accounting_periods` NOT NULL |
| `event_type` | `VARCHAR(20)` | `CLOSED`, `REOPENED` |
| `actor_id` | `BIGINT` | FK `users` NOT NULL |
| `reason` | `TEXT` | NOT NULL for `REOPENED` |
| `created_at` | `TIMESTAMPTZ` | NOT NULL DEFAULT `now()` |

#### `tax_codes` (flexible placeholder until Pakistani tax rules are confirmed)
| Column | Type | Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `code` | `VARCHAR(30)` | UNIQUE |
| `name` | `VARCHAR(120)` | NOT NULL |
| `tax_type` | `VARCHAR(30)` | `SALES_TAX`, `WITHHOLDING`, `EXEMPT`, `OTHER` |
| `rate` | `NUMERIC(7, 4)` | `CHECK (rate >= 0 AND rate <= 100)` (e.g. `18.0000`) |
| `is_inclusive` | `BOOLEAN` | DEFAULT `FALSE` |
| `output_account_id` | `BIGINT` | FK `accounts` nullable |
| `input_account_id` | `BIGINT` | FK `accounts` nullable |
| `is_active` | `BOOLEAN` | DEFAULT `TRUE` |

#### `vouchers`
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `voucher_number` | `VARCHAR(50)` | UNIQUE, NOT NULL (assigned at post or save per rule) |
| `voucher_type` | `VARCHAR(20)` | `JOURNAL`, `PAYMENT`, `RECEIPT`, `CONTRA`, `OPENING`, `CLOSING`, `REVERSAL`, `SYSTEM` |
| `voucher_date` | `DATE` | NOT NULL |
| `period_id` | `BIGINT` | FK `accounting_periods` NOT NULL |
| `status` | `VARCHAR(15)` | `DRAFT`, `APPROVED`, `POSTED`, `REVERSED` |
| `source_type` | `VARCHAR(40)` | nullable (`GRN`, `SUPPLIER_BILL`, `PURCHASE_RETURN`, `SALES_INVOICE`, `SALES_RETURN`, `RESERVATION`, `PAYMENT`, `STOCK_ADJUSTMENT`, `OPENING_BATCH`, `FISCAL_CLOSE`) |
| `source_id` | `BIGINT` | nullable |
| `posting_role` | `VARCHAR(30)` | NOT NULL DEFAULT `'MAIN'` (`MAIN`, `COGS`, `DEPOSIT`, `REFUND`, `REVERSAL`) |
| `reverses_voucher_id` | `BIGINT` | FK `vouchers` UNIQUE nullable |
| `narration` | `TEXT` | NOT NULL |
| `total_debit` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0` |
| `total_credit` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0` |
| `created_by` | `BIGINT` | FK `users` NOT NULL |
| `approved_by` / `approved_at` | FK / `TIMESTAMPTZ` | nullable |
| `posted_by` / `posted_at` | FK / `TIMESTAMPTZ` | nullable |

Constraints & Indexes:
- `UNIQUE (source_type, source_id, posting_role) WHERE source_type IS NOT NULL AND source_id IS NOT NULL` (`INT-07`)
- `CHECK (status NOT IN ('POSTED', 'REVERSED') OR (total_debit = total_credit AND total_debit > 0))`
- Index: `(voucher_date, status)`, `(period_id, status)`

#### `voucher_lines` (General Ledger entries when parent voucher is `POSTED`/`REVERSED`)
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `voucher_id` | `BIGINT` | FK `vouchers` NOT NULL (`ON DELETE CASCADE` only allowed while `DRAFT`) |
| `line_no` | `INTEGER` | NOT NULL, `UNIQUE (voucher_id, line_no)` |
| `account_id` | `BIGINT` | FK `accounts` NOT NULL |
| `party_type` | `VARCHAR(15)` | nullable (`CUSTOMER`, `SUPPLIER`) |
| `party_id` | `BIGINT` | nullable (`CHECK ((party_type IS NULL) = (party_id IS NULL))`) |
| `debit` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0`, `CHECK (debit >= 0)` |
| `credit` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0`, `CHECK (credit >= 0)` |
| `tax_code_id` | `BIGINT` | FK `tax_codes` nullable |
| `description` | `VARCHAR(255)` | nullable |
| `reconciled_at` | `TIMESTAMPTZ` | nullable (for bank reconciliation fast lookup) |

Constraints:
- `CHECK ((debit > 0 AND credit = 0) OR (credit > 0 AND debit = 0))`
- Indexes: `(account_id, voucher_id)`, `(party_type, party_id, account_id)`

#### `cash_bank_accounts`
| Column | Type | Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `account_id` | `BIGINT` | FK `accounts` UNIQUE NOT NULL |
| `kind` | `VARCHAR(10)` | `CASH`, `BANK` |
| `display_name` | `VARCHAR(120)` | NOT NULL |
| `bank_name` / `branch` | `VARCHAR(120)` | nullable |
| `account_number` / `iban` | `VARCHAR(60)` | nullable |
| `is_active` | `BOOLEAN` | DEFAULT `TRUE` |

#### `bank_statements` & `bank_statement_lines`
- `bank_statements`: `id`, `cash_bank_account_id`, `statement_date`, `opening_balance`, `closing_balance`, `reference`, `created_by`, `created_at`
- `bank_statement_lines`: `id`, `statement_id`, `txn_date`, `description`, `reference_no`, `amount` (signed: +deposit / -withdrawal), `status` (`UNMATCHED`, `MATCHED`), `matched_voucher_line_id` (FK `voucher_lines` UNIQUE nullable), `matched_by`, `matched_at`

---

### 4.3 `parties` — Customers & Suppliers

#### `customers`
| Column | Type | Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `code` | `VARCHAR(30)` | UNIQUE, NOT NULL |
| `name` | `VARCHAR(200)` | NOT NULL |
| `cnic` | `VARCHAR(25)` | nullable (useful for motorcycle sales & registration records) |
| `phone` | `VARCHAR(40)` | NOT NULL |
| `email` | `VARCHAR(150)` | nullable |
| `address` | `TEXT` | nullable |
| `credit_limit` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0`, `CHECK (credit_limit >= 0)` |
| `credit_limit_mode` | `VARCHAR(10)` | `WARN`, `BLOCK` (`FR-24`) |
| `payment_terms_days` | `SMALLINT` | NOT NULL DEFAULT `0` |
| `is_active` | `BOOLEAN` | DEFAULT `TRUE` |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | |

#### `suppliers`
| Column | Type | Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `code` | `VARCHAR(30)` | UNIQUE, NOT NULL |
| `name` | `VARCHAR(200)` | NOT NULL |
| `contact_person` | `VARCHAR(120)` | nullable |
| `phone` | `VARCHAR(40)` | NOT NULL |
| `email` | `VARCHAR(150)` | nullable |
| `address` | `TEXT` | nullable |
| `ntn` / `strn` | `VARCHAR(50)` | nullable |
| `payment_terms_days` | `SMALLINT` | NOT NULL DEFAULT `0` |
| `is_active` | `BOOLEAN` | DEFAULT `TRUE` |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | |

> [!NOTE]
> Customer AR and Supplier AP balances are **never** stored as mutable columns — they are derived strictly from posted documents and allocations (`Section 11.4`), matching GL control accounts `AR` and `AP`.

---

### 4.4 `motorcycles` — Individual Unit Tracking (`Specific Identification`)

#### Catalog: `motorcycle_brands`, `motorcycle_models`, `motorcycle_variants`
- `motorcycle_brands`: `id`, `name` UNIQUE, `manufacturer`, `is_active`
- `motorcycle_models`: `id`, `brand_id` FK, `name`, `engine_cc`, `is_active`, `UNIQUE (brand_id, name)`
- `motorcycle_variants`: `id`, `model_id` FK, `name`, `model_year` (`SMALLINT`), `specs` (`JSONB`), `default_selling_price` (`NUMERIC(18,2)`), `is_active`, `UNIQUE (model_id, name, model_year)`

#### `motorcycles` (one row per physical motorcycle)
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `internal_id` | `VARCHAR(30)` | UNIQUE, NOT NULL (e.g. `MC-000001`) |
| `variant_id` | `BIGINT` | FK `motorcycle_variants` NOT NULL |
| `color` | `VARCHAR(50)` | NOT NULL |
| `chassis_number` | `VARCHAR(60)` | **UNIQUE**, NOT NULL, normalized uppercase trimmed (`MOT-05`) |
| `engine_number` | `VARCHAR(60)` | **UNIQUE**, NOT NULL, normalized uppercase trimmed (`MOT-05`) |
| `status` | `VARCHAR(15)` | `IN_STOCK`, `RESERVED`, `SOLD`, `RETURNED`, `DAMAGED` (`MOT-11`) |
| `supplier_id` | `BIGINT` | FK `suppliers` nullable (for opening stock) |
| `purchase_date` | `DATE` | NOT NULL |
| `grn_line_id` | `BIGINT` | FK `grn_lines` nullable (`NULL` for opening stock) |
| `opening_batch_id` | `BIGINT` | FK `opening_balance_batches` nullable |
| `acquisition_cost` | `NUMERIC(18, 2)` | NOT NULL, `CHECK (acquisition_cost >= 0)` (base purchase cost only — freight/delivery/registration excluded per confirmed rule!) |
| `sold_customer_id` | `BIGINT` | FK `customers` nullable |
| `sold_invoice_line_id` | `BIGINT` | FK `sales_invoice_lines` nullable |
| `sold_date` | `DATE` | nullable |
| `selling_price` | `NUMERIC(18, 2)` | nullable |
| `registration_number` | `VARCHAR(40)` | nullable |
| `registration_doc_ref` | `VARCHAR(120)` | nullable |
| `warranty_provider` | `VARCHAR(120)` | nullable |
| `warranty_start_date` | `DATE` | nullable |
| `warranty_end_date` | `DATE` | nullable (`CHECK (warranty_end_date IS NULL OR warranty_start_date IS NULL OR warranty_end_date >= warranty_start_date)`) |
| `notes` | `TEXT` | nullable |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | |

Indexes: `(status, variant_id)`, `(chassis_number)`, `(engine_number)`, `(warranty_end_date)` where not null.

#### `motorcycle_events` (append-only lifecycle history — `MOT-09`, `MOT-10`)
`id`, `motorcycle_id` FK, `event_type` (`OPENING`, `RECEIVED`, `RESERVED`, `RESERVATION_CANCELLED`, `SOLD`, `RETURNED_TO_STOCK`, `PURCHASE_RETURNED`, `MARKED_DAMAGED`, `RESTORED`, `INFO_UPDATED`), `from_status`, `to_status`, `source_type`, `source_id`, `voucher_id` FK nullable, `actor_id` FK, `notes`, `created_at`.

#### `motorcycle_reservations` (`MOT-13`, `MOT-14`)
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `reservation_number` | `VARCHAR(40)` | UNIQUE, NOT NULL |
| `motorcycle_id` | `BIGINT` | FK `motorcycles` NOT NULL |
| `customer_id` | `BIGINT` | FK `customers` NOT NULL |
| `reserved_at` | `TIMESTAMPTZ` | NOT NULL DEFAULT `now()` |
| `expires_at` | `DATE` | nullable |
| `deposit_amount` | `NUMERIC(18, 2)` | NOT NULL, **`CHECK (deposit_amount > 0)`** (confirmed: deposit required) |
| `deposit_remaining` | `NUMERIC(18, 2)` | NOT NULL, `CHECK (deposit_remaining >= 0 AND deposit_remaining <= deposit_amount)` |
| `receipt_voucher_id` | `BIGINT` | FK `vouchers` nullable (set when deposit receipt is posted) |
| `status` | `VARCHAR(15)` | `ACTIVE`, `CONVERTED`, `CANCELLED` |
| `converted_invoice_id` | `BIGINT` | FK `sales_invoices` nullable |
| `cancelled_at` / `cancelled_by` | `TIMESTAMPTZ` / FK | nullable |
| `cancel_reason` | `TEXT` | nullable |
| `refund_voucher_id` | `BIGINT` | FK `vouchers` nullable (refundable deposit payout on cancel) |

> [!TIP]
> **Concurrency-safe double-reservation lock:**  
> `CREATE UNIQUE INDEX uq_active_reservation_per_mc ON motorcycle_reservations (motorcycle_id) WHERE status = 'ACTIVE';`

---

### 4.5 `spare_parts` — Quantity Tracking & FIFO Valuation

#### `part_categories`, `units_of_measure`
- `part_categories`: `id`, `name`, `parent_id` FK nullable, `is_active`
- `units_of_measure`: `id`, `code` UNIQUE (`PCS`, `SET`, `LTR`, `PAIR`), `name`, `allow_decimal` (`BOOLEAN`)

#### `spare_parts`
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `item_code` | `VARCHAR(40)` | UNIQUE, NOT NULL, uppercase trimmed (`SP-01`) |
| `name` | `VARCHAR(200)` | NOT NULL |
| `description` | `TEXT` | nullable |
| `category_id` | `BIGINT` | FK `part_categories` NOT NULL |
| `uom_id` | `BIGINT` | FK `units_of_measure` NOT NULL |
| `default_purchase_price` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0` |
| `default_selling_price` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0` |
| `tax_code_id` | `BIGINT` | FK `tax_codes` nullable |
| `min_stock_level` | `NUMERIC(14, 3)` | NOT NULL DEFAULT `0` |
| `reorder_level` | `NUMERIC(14, 3)` | NOT NULL DEFAULT `0` |
| `quantity_on_hand` | `NUMERIC(14, 3)` | NOT NULL DEFAULT `0`, **`CHECK (quantity_on_hand >= 0)`** |
| `quantity_reserved` | `NUMERIC(14, 3)` | NOT NULL DEFAULT `0`, **`CHECK (quantity_reserved >= 0 AND quantity_reserved <= quantity_on_hand)`** |
| `is_active` | `BOOLEAN` | DEFAULT `TRUE` |

*(Cached `quantity_on_hand` is updated exclusively inside the same atomic transaction that inserts into `stock_movements` and updates `fifo_layers`, with `SELECT ... FROM spare_parts WHERE id = ... FOR UPDATE`.)*

#### `spare_part_suppliers` & `spare_part_compatibility`
- `spare_part_suppliers`: `spare_part_id` FK, `supplier_id` FK, `supplier_sku`, `last_purchase_price`, `is_preferred`, `UNIQUE (spare_part_id, supplier_id)`
- `spare_part_compatibility`: `id`, `spare_part_id` FK, `brand_id` FK, `model_id` FK nullable, `variant_id` FK nullable — lets a part fit an entire brand, a specific model, or a specific variant (`SP-15`, `SP-16`).

#### `fifo_layers` (`SP-12`, `SP-13`)
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `spare_part_id` | `BIGINT` | FK `spare_parts` NOT NULL |
| `source_type` | `VARCHAR(30)` | `OPENING`, `GRN`, `SALES_RETURN`, `STOCK_ADJUSTMENT` |
| `source_id` | `BIGINT` | NOT NULL |
| `received_at` | `TIMESTAMPTZ` | NOT NULL (FIFO ordering key) |
| `unit_cost` | `NUMERIC(18, 4)` | NOT NULL, `CHECK (unit_cost >= 0)` |
| `original_qty` | `NUMERIC(14, 3)` | NOT NULL, `CHECK (original_qty > 0)` |
| `remaining_qty` | `NUMERIC(14, 3)` | NOT NULL, **`CHECK (remaining_qty >= 0 AND remaining_qty <= original_qty)`** |

Index: `CREATE INDEX idx_fifo_open_layers ON fifo_layers (spare_part_id, received_at, id) WHERE remaining_qty > 0;`

#### `stock_movements` (immutable ledger — `SP-11`)
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `spare_part_id` | `BIGINT` | FK `spare_parts` NOT NULL |
| `movement_type` | `VARCHAR(25)` | `OPENING`, `PURCHASE_RECEIPT`, `SALE`, `PURCHASE_RETURN`, `SALES_RETURN`, `ADJ_IN`, `ADJ_OUT`, `DAMAGED`, `LOST` |
| `qty_change` | `NUMERIC(14, 3)` | NOT NULL (`+` in, `-` out, `CHECK (qty_change <> 0)`) |
| `unit_cost` | `NUMERIC(18, 4)` | NOT NULL (weighted effective cost for multi-layer outbound moves) |
| `total_cost` | `NUMERIC(18, 2)` | NOT NULL (`ABS(qty_change) * unit_cost` rounded to PKR 2dp; exact sum of `fifo_consumptions.cost_consumed` for outbound moves!) |
| `balance_after_qty` | `NUMERIC(14, 3)` | NOT NULL, `CHECK (balance_after_qty >= 0)` |
| `source_type` / `source_id` | `VARCHAR(30)` / `BIGINT` | NOT NULL |
| `voucher_id` | `BIGINT` | FK `vouchers` nullable |
| `actor_id` | `BIGINT` | FK `users` NOT NULL |
| `reason` | `TEXT` | nullable |
| `created_at` | `TIMESTAMPTZ` | NOT NULL DEFAULT `now()` |

#### `fifo_consumptions` (exact audit trail for COGS & sales returns!)
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `stock_movement_id` | `BIGINT` | FK `stock_movements` NOT NULL (the outbound move) |
| `fifo_layer_id` | `BIGINT` | FK `fifo_layers` NOT NULL |
| `qty_consumed` | `NUMERIC(14, 3)` | NOT NULL, `CHECK (qty_consumed > 0)` |
| `unit_cost` | `NUMERIC(18, 4)` | NOT NULL (copied from layer) |
| `cost_consumed` | `NUMERIC(18, 2)` | NOT NULL |

> [!TIP]
> **Why `fifo_consumptions` matters:**  
> 1. Guarantee exact reconciliation between `SUM(fifo_layers.remaining_qty * unit_cost)` and GL `SP_INVENTORY`.  
> 2. When a customer returns a spare part (`SALES_RETURN`), we know the **exact original COGS cost** to restore back into a new FIFO layer (or back to the original layer policy) so inventory value and GL never drift.

#### `stock_adjustments` & `stock_adjustment_lines` (`SP-09`, `INT-10`)
- `stock_adjustments`: `id`, `adjustment_number` UNIQUE, `adjustment_date`, `reason_type` (`DAMAGED`, `LOST`, `MISCOUNTED`, `FOUND`, `CORRECTION`), `status` (`DRAFT`, `APPROVED`, `POSTED`), `physical_count_id` FK nullable, `voucher_id` FK nullable, `notes` (NOT NULL), `created_by`, `approved_by`, `posted_by`, `posted_at`
- `stock_adjustment_lines`: `id`, `adjustment_id` FK, `item_type` (`MOTORCYCLE`, `SPARE_PART`), `motorcycle_id` FK nullable, `spare_part_id` FK nullable, `qty_change` (`NUMERIC(14,3)`), `unit_cost` (for positive adjustments), `line_reason`

#### `physical_stock_counts` & `physical_stock_count_lines` (`SP-10`)
- `physical_stock_counts`: `id`, `count_number` UNIQUE, `count_date`, `status` (`IN_PROGRESS`, `REVIEWED`, `POSTED`), `notes`, `created_by`, `reviewed_by`
- `physical_stock_count_lines`: `id`, `count_id` FK, `spare_part_id` FK, `system_qty`, `counted_qty`, `variance_qty` (generated: `counted_qty - system_qty`), `notes`

---

### 4.6 `purchasing` — Separate PO, GRN, Supplier Bill & Purchase Returns

#### `purchase_orders` & `purchase_order_lines` (`PUR-01`, `PUR-02`)
- `purchase_orders`: `id`, `po_number` UNIQUE, `supplier_id` FK, `order_date`, `expected_delivery_date`, `status` (`DRAFT`, `APPROVED`, `PARTIALLY_RECEIVED`, `COMPLETED`, `CANCELLED`), `notes`, `total_amount`, `created_by`, `approved_by`
- `purchase_order_lines`: `id`, `po_id` FK, `item_type` (`MOTORCYCLE_VARIANT`, `SPARE_PART`), `variant_id` FK nullable, `spare_part_id` FK nullable, `ordered_qty` (`> 0`), `received_qty` (`>= 0`, `<= ordered_qty` unless policy allows over-receipt), `unit_price`, `tax_code_id` nullable, `description`

#### `goods_received_notes` (GRN) & `grn_lines` (`PUR-03`–`PUR-05`)
*Physical receipt document — **separate** from Supplier Bill. Updates stock and posts `Dr Inventory / Cr GRNI`.*
- `goods_received_notes`: `id`, `grn_number` UNIQUE, `supplier_id` FK, `po_id` FK nullable, `receipt_date`, `delivery_note_ref` (supplier challan/DO #), `status` (`DRAFT`, `POSTED`, `REVERSED`), `voucher_id` FK nullable, `received_by`, `posted_by`, `posted_at`, `notes`
- `grn_lines`: `id`, `grn_id` FK, `po_line_id` FK nullable, `item_type` (`MOTORCYCLE_VARIANT`, `SPARE_PART`), `variant_id` FK nullable, `spare_part_id` FK nullable, `received_qty` (`> 0`), `accepted_qty` (`>= 0 AND <= received_qty`), `rejected_qty` (`received_qty - accepted_qty`), `provisional_unit_cost` (`NUMERIC(18, 4)` — from PO or entered at receipt; drives GRNI posting), `billed_qty` (`>= 0 AND <= accepted_qty` — tracks 3-way matching progress!)
  - For motorcycles: one `motorcycles` row is created per accepted unit with `grn_line_id` pointing here (chassis, engine, color captured at GRN entry).

#### `supplier_bills` & `supplier_bill_lines` (`PUR-06`, `PUR-08`, `PUR-09`)
*Financial invoice document — **separate** from GRN. Clears `GRNI`, posts `AP`, taxes, price variances, and **separate freight/delivery/registration expenses**.*
- `supplier_bills`:
  - `id`, `bill_number` UNIQUE (internal number)
  - `supplier_id` FK NOT NULL
  - `supplier_invoice_no` `VARCHAR(80)` NOT NULL — **`UNIQUE (supplier_id, supplier_invoice_no)`** (`PUR-09` prevents duplicate supplier bills!)
  - `bill_date`, `due_date`, `status` (`DRAFT`, `POSTED`, `REVERSED`), `payment_status` (`UNPAID`, `PARTIAL`, `PAID`)
  - `subtotal`, `tax_total`, `grand_total`
  - `voucher_id` FK nullable, `posted_by`, `posted_at`, `notes`
- `supplier_bill_lines`:
  - `id`, `bill_id` FK
  - `line_type`: `MOTORCYCLE_GRN`, `SPARE_PART_GRN`, `FREIGHT`, `DELIVERY`, `REGISTRATION`, `EXPENSE`
  - `grn_line_id` FK nullable (required for `*_GRN` lines)
  - `expense_account_id` FK `accounts` nullable (required for `FREIGHT`/`DELIVERY`/`REGISTRATION`/`EXPENSE` — kept separate from motorcycle cost!)
  - `description`, `qty`, `unit_price`, `tax_code_id`, `tax_amount`, `line_total`

#### `purchase_returns` (Supplier Debit Notes) & `purchase_return_lines` (`PUR-07`)
- `purchase_returns`: `id`, `debit_note_number` UNIQUE, `supplier_id` FK, `bill_id` FK nullable, `grn_id` FK nullable, `return_date`, `status` (`DRAFT`, `POSTED`, `REVERSED`), `reason`, `subtotal`, `tax_total`, `total_amount`, `voucher_id` FK nullable, `posted_by`, `posted_at`
- `purchase_return_lines`: `id`, `purchase_return_id` FK, `item_type` (`MOTORCYCLE`, `SPARE_PART`), `motorcycle_id` FK nullable (must be `IN_STOCK` or `DAMAGED`), `spare_part_id` FK nullable, `qty`, `unit_price`, `tax_code_id`, `tax_amount`, `line_total`

---

### 4.7 `sales` — Mixed Invoices, Admin Discounts & Credit Notes

#### `sales_invoices` (`SAL-01`–`SAL-10`)
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `invoice_number` | `VARCHAR(40)` | UNIQUE, NOT NULL |
| `customer_id` | `BIGINT` | FK `customers` NOT NULL |
| `invoice_date` | `DATE` | NOT NULL |
| `due_date` | `DATE` | NOT NULL |
| `sale_type` | `VARCHAR(10)` | `CASH`, `CREDIT` |
| `status` | `VARCHAR(15)` | `DRAFT`, `POSTED`, `REVERSED` |
| `payment_status` | `VARCHAR(10)` | `UNPAID`, `PARTIAL`, `PAID` (maintained atomically on allocation updates) |
| `subtotal` | `NUMERIC(18, 2)` | NOT NULL |
| `item_discount_total` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0` |
| `invoice_discount_amount` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0`, `CHECK (invoice_discount_amount >= 0)` |
| `discount_approved_by` | `BIGINT` | FK `users` nullable (**required if any discount > 0; must hold `ADMIN` role!**) |
| `discount_approved_at` | `TIMESTAMPTZ` | nullable |
| `tax_total` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0` |
| `grand_total` | `NUMERIC(18, 2)` | NOT NULL |
| `voucher_id` | `BIGINT` | FK `vouchers` nullable |
| `created_by` / `posted_by` / `posted_at` | FK / FK / `TIMESTAMPTZ` | |
| `notes` | `TEXT` | nullable |

Constraint: `CHECK (status <> 'POSTED' OR ((item_discount_total + invoice_discount_amount = 0) OR discount_approved_by IS NOT NULL))`

#### `sales_invoice_lines`
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `invoice_id` | `BIGINT` | FK `sales_invoices` NOT NULL |
| `line_type` | `VARCHAR(20)` | `MOTORCYCLE`, `SPARE_PART`, `DELIVERY_FEE`, `REGISTRATION_FEE`, `SERVICE_FEE` |
| `motorcycle_id` | `BIGINT` | FK `motorcycles` nullable |
| `reservation_id` | `BIGINT` | FK `motorcycle_reservations` nullable (if converting a reservation) |
| `spare_part_id` | `BIGINT` | FK `spare_parts` nullable |
| `description` | `VARCHAR(255)` | NOT NULL (captures chassis/engine snapshot for motorcycles — `MOT-16`) |
| `qty` | `NUMERIC(14, 3)` | NOT NULL, `CHECK (qty > 0)` (must be `1` for `MOTORCYCLE`) |
| `unit_price` | `NUMERIC(18, 2)` | NOT NULL, `CHECK (unit_price >= 0)` |
| `discount_amount` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0`, `CHECK (discount_amount >= 0)` |
| `tax_code_id` | `BIGINT` | FK `tax_codes` nullable |
| `tax_amount` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0` |
| `line_total` | `NUMERIC(18, 2)` | NOT NULL |
| `cogs_amount` | `NUMERIC(18, 2)` | NOT NULL DEFAULT `0` (set at posting: `acquisition_cost` for MC; sum of `fifo_consumptions` for SP) |

*(Plus `CHECK` ensuring `line_type = 'MOTORCYCLE'` sets `motorcycle_id` and `qty = 1`, while `line_type = 'SPARE_PART'` sets `spare_part_id`.)*

#### `sales_returns` (Credit Notes) & `sales_return_lines` (`SAL-07`)
- `sales_returns`: `id`, `credit_note_number` UNIQUE, `invoice_id` FK, `customer_id` FK, `return_date`, `status` (`DRAFT`, `POSTED`, `REVERSED`), `reason`, `subtotal`, `tax_total`, `total_amount`, `voucher_id` FK nullable, `posted_by`, `posted_at`
- `sales_return_lines`: `id`, `sales_return_id` FK, `invoice_line_id` FK NOT NULL, `item_type` (`MOTORCYCLE`, `SPARE_PART`), `motorcycle_id` FK nullable, `spare_part_id` FK nullable, `condition` (`RESELLABLE`, `DAMAGED`), `qty`, `unit_price`, `tax_amount`, `line_total`, `restored_cost` (copied from original COGS / `fifo_consumptions`!)

---

### 4.8 `settlements` — Receipts, Payments & Multi-Document Allocations

#### `party_payments` (`FR-19`, `FR-20`, `FR-22`, `FR-25`)
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `payment_number` | `VARCHAR(40)` | UNIQUE, NOT NULL |
| `direction` | `VARCHAR(10)` | `RECEIPT` (Customer → Business), `PAYMENT` (Business → Supplier), `REFUND_OUT` (deposit/credit refund to Customer), `REFUND_IN` (refund from Supplier) |
| `party_type` | `VARCHAR(15)` | `CUSTOMER`, `SUPPLIER` |
| `party_id` | `BIGINT` | NOT NULL |
| `cash_bank_account_id` | `BIGINT` | FK `cash_bank_accounts` NOT NULL |
| `payment_date` | `DATE` | NOT NULL |
| `payment_method` | `VARCHAR(20)` | `CASH`, `BANK_TRANSFER`, `CHEQUE`, `ONLINE` |
| `reference_no` | `VARCHAR(80)` | nullable (cheque/IBFT ref) |
| `amount` | `NUMERIC(18, 2)` | NOT NULL, `CHECK (amount > 0)` |
| `status` | `VARCHAR(15)` | `DRAFT`, `POSTED`, `REVERSED` |
| `voucher_id` | `BIGINT` | FK `vouchers` nullable |
| `reverses_payment_id` | `BIGINT` | FK `party_payments` UNIQUE nullable |
| `notes` | `TEXT` | nullable |
| `created_by` / `posted_by` / `posted_at` | | |

#### `document_allocations` (Unified Settlement Engine)
Supports partial payments, multi-invoice receipts, reservation deposit applications, credit-note offsets, and debit-note offsets cleanly.
| Column | Type | Constraints / Notes |
| --- | --- | --- |
| `id` | `BIGINT` | PK |
| `source_type` | `VARCHAR(25)` | `PAYMENT`, `RESERVATION_DEPOSIT`, `SALES_RETURN`, `PURCHASE_RETURN` |
| `source_id` | `BIGINT` | NOT NULL |
| `target_type` | `VARCHAR(25)` | `SALES_INVOICE`, `SUPPLIER_BILL`, `OPENING_LINE` |
| `target_id` | `BIGINT` | NOT NULL |
| `allocated_amount` | `NUMERIC(18, 2)` | NOT NULL, `CHECK (allocated_amount > 0)` |
| `allocated_date` | `DATE` | NOT NULL |
| `voucher_id` | `BIGINT` | FK `vouchers` nullable (populated when clearing advances e.g. `Dr Customer Advance / Cr AR`) |
| `created_by` / `created_at` | FK / `TIMESTAMPTZ` | |

Indexes: `(source_type, source_id)`, `(target_type, target_id)`.

---

### 4.9 `opening` — Go-Live Opening Balances (`FR-05`)

- `opening_balance_batches`: `id`, `as_of_date`, `status` (`DRAFT`, `POSTED`), `voucher_id` FK nullable, `notes`, `posted_by`, `posted_at`
- `opening_account_lines`: `id`, `batch_id` FK, `account_id` FK, `party_type`, `party_id`, `ref_no`, `due_date`, `debit`, `credit`
  - **Pre-post check:** Sum of opening `motorcycles.acquisition_cost` == `MC_INVENTORY` opening debit; sum of opening spare-part `fifo_layers` == `SP_INVENTORY` opening debit; total debits == total credits.

---

## 5. Accounting Posting Matrix (Confirmed Rules)

| Event | Debit | Credit |
| --- | --- | --- |
| **GRN posted** (motorcycle) | `MC_INVENTORY` | `GRNI` |
| **GRN posted** (spare parts) | `SP_INVENTORY` | `GRNI` |
| **Supplier Bill posted** (matched to GRN) | `GRNI` *(at GRN cost)*, `FREIGHT_IN_EXPENSE` / `DELIVERY_EXPENSE` / `REGISTRATION_EXPENSE`, `TAX_INPUT` *(if any)*, `PURCHASE_PRICE_VARIANCE` *(if bill > GRN)* | `AP`, `PURCHASE_PRICE_VARIANCE` *(if bill < GRN)* |
| **Reservation deposit received** | `Cash / Bank` | `CUSTOMER_ADVANCE` |
| **Reservation cancelled & refunded** | `CUSTOMER_ADVANCE` | `Cash / Bank` |
| **Sales Invoice posted** (motorcycle) | `AR` *(or Cash/Bank)*, `DISCOUNT_ALLOWED` *(if Admin-approved)* | `MC_SALES`, `TAX_OUTPUT` *(if any)* |
| **Sales Invoice COGS** (motorcycle) | `MC_COGS` *(unit `acquisition_cost`)* | `MC_INVENTORY` |
| **Sales Invoice posted** (spare parts) | `AR` *(or Cash/Bank)*, `DISCOUNT_ALLOWED` *(if Admin-approved)* | `SP_SALES`, `TAX_OUTPUT` *(if any)* |
| **Sales Invoice COGS** (spare parts) | `SP_COGS` *(sum of FIFO layers)* | `SP_INVENTORY` |
| **Reservation deposit applied to invoice** | `CUSTOMER_ADVANCE` | `AR` |
| **Customer receipt / Supplier payment** | `Cash / Bank` / `AP` | `AR` / `Cash / Bank` |
| **Sales return** (accepted) | `SALES_RETURNS_*`, `TAX_OUTPUT` *(rev)* + relevant `Inventory` *(if resellable)* / `STOCK_LOSS_EXPENSE` *(if damaged)* | `AR` + relevant `COGS` |
| **Purchase return** (debit note) | `AP` *(or `GRNI` if unbilled)* | `MC_INVENTORY` / `SP_INVENTORY`, `TAX_INPUT` *(rev)* |
| **Damaged / lost spare parts** | `STOCK_LOSS_EXPENSE` | `SP_INVENTORY` |

---

## 6. Critical PostgreSQL Triggers & Concurrency Rules

1. **Immutability trigger (`vouchers` & `voucher_lines`):**
   - Reject `DELETE` on any `vouchers` row where `status IN ('POSTED', 'REVERSED')`.
   - Reject `UPDATE` on posted `vouchers` except transitioning `status: 'POSTED' → 'REVERSED'` (when a reversal voucher is posted).
   - Reject `INSERT`/`UPDATE`/`DELETE` on `voucher_lines` belonging to a `POSTED`/`REVERSED` voucher.
2. **Closed-period guard trigger (`vouchers`):**
   - Reject posting into any `accounting_periods` row where `status = 'CLOSED'` unless an explicit session flag is set by the authorized year-end closing job.
3. **Balanced-entry deferred constraint trigger (`vouchers`):**
   - `CONSTRAINT TRIGGER ... DEFERRABLE INITIALLY DEFERRED` verifies at `COMMIT` that for every `POSTED` voucher, `SUM(debit) = SUM(credit)` and `> 0`.
4. **Row-locking order during posting (`NFR-09` — prevents deadlocks & overselling):**
   - **Motorcycle sale/reserve:** `SELECT * FROM motorcycles WHERE id = %s FOR UPDATE` → verify `status` (`IN_STOCK`, or `RESERVED` by same customer via matching reservation).
   - **Spare parts sale/return/adjust:** `SELECT * FROM spare_parts WHERE id = ANY(%s) ORDER BY id FOR UPDATE` → then lock open `fifo_layers` `ORDER BY received_at, id FOR UPDATE` → verify `remaining_qty` covers requested `qty` → deplete layers & insert `stock_movements` + `fifo_consumptions`.
   - **Document numbering:** `SELECT * FROM document_sequences WHERE ... FOR UPDATE` inside the posting transaction so posted numbers are atomic and gap-free.
5. **Reconciliation queries (`INT-08` — run in automated tests & dashboard health check):**
   - `SUM(motorcycles.acquisition_cost) WHERE status IN ('IN_STOCK', 'RESERVED', 'RETURNED')` == GL balance of `MC_INVENTORY` *(excluding damaged bikes written off)*
   - `SUM(fifo_layers.remaining_qty * fifo_layers.unit_cost)` == GL balance of `SP_INVENTORY`
   - `SUM(fifo_layers.remaining_qty)` per part == `spare_parts.quantity_on_hand`
   - `SUM(unpaid AR invoice balances - unallocated customer advances)` == GL balance of `AR - CUSTOMER_ADVANCE`
   - `SUM(unpaid AP bill balances - unallocated supplier advances)` == GL balance of `AP - SUPPLIER_ADVANCE`
   - Every balance sheet period satisfies `Assets = Liabilities + Equity (incl. unclosed Income − Expense)`.

---

## 7. Next Steps for Review

Once you approve this design, please let me know:
1. Any adjustments (e.g., whether `DAMAGED` motorcycles should stay in `MC_INVENTORY` at reduced value or be written off to `STOCK_LOSS_EXPENSE`, and whether `spare_parts` ever needs reservation before invoicing).
2. Whether you want me to proceed with **Phase 2: Scaffolding the Django + PostgreSQL + HTMX + Bootstrap project** and generating the initial migrations, or first write this schema design into `d:\third year\accounting\docs\`.
