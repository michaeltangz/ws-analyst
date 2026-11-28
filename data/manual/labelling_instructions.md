# Milestone 6 labelling instructions

The CSVs are pre-filled with machine output only. Leave machine columns unchanged; fill only columns beginning `label_`.

## `extraction_labelling_sample.csv`

One row is one extracted promotion observation. For each row, inspect the source page/product URL and correct the machine extraction.

Suggested values:

- `label_row_is_valid_promotion`: `yes`, `no`, or `unclear`
- price columns: numeric price including GST, blank if genuinely absent
- `label_verified_discount_percent`: numeric value only when explicit was/now or percentage evidence exists
- use `label_notes` for multi-buy, GST ambiguity, broken URLs, or extraction artefacts

## `matcher_truth_labelling_sample.csv`

One row is one competitor product. Review the competitor product and the pre-filled WS candidates; search WS manually if the listed candidates look incomplete.

Suggested `label_truth_class` values:

- `accepted_equivalent`
- `needs_checking`
- `confirmed_gap`
- `possible_gap`
- `different_material_alternative`

Fill `label_correct_ws_product_name`, `label_correct_ws_url`, and price only when a correct WS equivalent exists. Leave them blank for true gaps. Do not treat unrelated search results as confirmed-gap evidence.
