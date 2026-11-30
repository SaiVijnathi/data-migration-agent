# Supermarket SAP S/4HANA Migration Test Dataset

All records are synthetic and generated for software testing. No real customer or supplier personal data is included.

## Dataset size
- customer_master.csv: 5,500 source rows representing 5,000 underlying customer entities (500 extra legacy records are deliberate duplicate/name-variant candidates).
- product_master.csv: 1,200 materials/products.
- supplier_master.csv: 250 suppliers.
- sales_order_header.csv: 6,000 sales order headers.
- sales_order_items.csv: 15,000 sales order line items.
- inventory_stock.csv: 3,000 inventory snapshot rows.
- Total: 30,950 data rows (excluding headers).

## Files and suggested migration sequence
1. customer_master.csv — customer/business partner migration and deduplication.
2. supplier_master.csv — supplier/business partner migration.
3. product_master.csv — material master migration.
4. inventory_stock.csv — stock balances by material, plant and storage location.
5. sales_order_header.csv and sales_order_items.csv — transactional migration; header/item relationship uses sales_order_id.

## Deliberate data-quality scenarios
- Customer duplicates and name variants: case changes, extra spaces, hyphens, abbreviations and concatenated names.
- Some customer records have missing phone, postal code or inconsistent city casing.
- Mixed source systems and account-group conventions.
- Different units of measure, material types, tax codes, payment terms and status values.
- Some blocked/deleted/inactive records for validation and transformation rules.

## Important keys
- customer_master.customer_id: source customer record key.
- customer_master.legacy_reference_id: populated only for the 500 intentionally added duplicate variants; points to the underlying customer_id for validation.
- sales_order_header.customer_id: references a customer_master.customer_id source record.
- sales_order_items.sales_order_id: references sales_order_header.sales_order_id.
- sales_order_items.product_id and inventory_stock.material_id: reference product_master.product_id.

## Notes
This is a realistic-shaped demo dataset, not an official SAP extract and not a production-ready migration template. SAP field mappings, mandatory fields, code lists, tax logic, partner functions and S/4HANA Business Partner/CVI rules must be defined for the target system.
