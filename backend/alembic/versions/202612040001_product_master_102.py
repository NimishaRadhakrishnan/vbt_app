"""Replace the product master with the 102-name list.

Revision ID: 202612040001
Revises: 202612030001

WHAT THIS DOES, AND WHY IT IS NOT A DELETE
------------------------------------------
The instruction was "delete everything and add the 102". A blanket DELETE is
not possible and would not be safe if it were:

* `stock_ledger`, `order_items`, `visit_sale_items`, `visit_trial_products`,
  `farmer_trial_products`, `stock_movements` and `focus_product_plan` all
  reference `products` with RESTRICT or NO ACTION. Any product that has ever
  been allocated, sold or trialled simply refuses to be deleted, so the
  migration would abort part-way.
* Where a delete DID succeed it would CASCADE into `product_price_tiers` and
  silently destroy the tiered dealer pricing.
* And it would take with it the allocation history that requirement 1 of the
  same specification asks to be kept.

So every existing product is DEACTIVATED instead. That is already what the
application means by delete - `DELETE /admin/products/{id}` sets
`is_active = false`, and the confirmation dialog says so. A deactivated
product disappears from every list, picker and dropdown, which is the
visible outcome asked for, while its sales and stock records stay intact.

The 102 names are then inserted as the only active products: one row per
name, enforced by the existing unique index on `products.name`.

CATEGORY AND PRICE
------------------
The list supplies neither, and both columns are NOT NULL.

* Category is INHERITED where an existing product clearly corresponds to one
  of the new names (39 of 102, matched on brand and form - "V-NITRO (Liquid
  5 Lit)" -> "V-Nitro Liquid"). The remaining 63 are set to
  'Uncategorised' rather than guessed at.
* Price is set to 0 for every new row, because there is no price in the
  list and inventing one risks a quote going out at the wrong figure. 0 is
  visible and obviously wrong, which is the point; see the query in the
  deployment notes for listing products that still need a price.

REVERSIBILITY
-------------
Which products were active before is recorded in
`_products_deactivated_202612040001` so `downgrade` can restore exactly that
set, rather than guessing. The table is dropped on downgrade.
"""

from __future__ import annotations

from alembic import op

revision = "202612040001"
down_revision = "202612030001"
branch_labels = None
depends_on = None

# (name, category, sku_code) - category inherited where an existing product
# matched, 'Uncategorised' where it did not.
PRODUCTS: list[tuple[str, str, str]] = [
    ('Soil Biobooster', 'Bio-Fertilizers', 'SOIL-BIOBOOSTER'),
    ('Rot Arrest', 'Bio-Pesticides', 'ROT-ARREST'),
    ('Bio Defense', 'Bio-Pesticides', 'BIO-DEFENSE'),
    ('Paeciodine', 'Bio-Pesticides', 'PAECIODINE'),
    ('V-Zoot', 'Uncategorised', 'V-ZOOT'),
    ('Yielder Plus', 'Uncategorised', 'YIELDER-PLUS'),
    ('V-Nitro Liquid', 'Bio-Fertilizers', 'V-NITRO-LIQUID'),
    ('V-Nitro Powder', 'Bio-Fertilizers', 'V-NITRO-POWDER'),
    ('V-Rhizo Liquid', 'Uncategorised', 'V-RHIZO-LIQUID'),
    ('V-Rhizo Powder', 'Uncategorised', 'V-RHIZO-POWDER'),
    ('V-Azoto Liquid', 'Bio-Fertilizers', 'V-AZOTO-LIQUID'),
    ('V-Azoto Powder', 'Bio-Fertilizers', 'V-AZOTO-POWDER'),
    ('V-Phos Liquid', 'Bio-Fertilizers', 'V-PHOS-LIQUID'),
    ('V-Phos Powder', 'Bio-Fertilizers', 'V-PHOS-POWDER'),
    ('V-Sol-K Liquid', 'Bio-Fertilizers', 'V-SOL-K-LIQUID'),
    ('V-Sol-K Powder', 'Bio-Fertilizers', 'V-SOL-K-POWDER'),
    ('V-Zinc Liquid', 'Bio-Fertilizers', 'V-ZINC-LIQUID'),
    ('V-Zinc Powder', 'Bio-Fertilizers', 'V-ZINC-POWDER'),
    ('V-Rich Liquid', 'Bio-Fertilizers', 'V-RICH-LIQUID'),
    ('V-Methylo Liquid', 'Uncategorised', 'V-METHYLO-LIQUID'),
    ('Vishakan Bio NPK', 'Uncategorised', 'VISHAKAN-BIO-NPK'),
    ('Bio Phos', 'Uncategorised', 'BIO-PHOS'),
    ('Bio Potash', 'Uncategorised', 'BIO-POTASH'),
    ('Bio Potash R', 'Uncategorised', 'BIO-POTASH-R'),
    ('Bio Potash M', 'Uncategorised', 'BIO-POTASH-M'),
    ('Bio Jeevan', 'Uncategorised', 'BIO-JEEVAN'),
    ('Bio Jeevan Plus', 'Uncategorised', 'BIO-JEEVAN-PLUS'),
    ('Vermi Biojeevan', 'Uncategorised', 'VERMI-BIOJEEVAN'),
    ('V-Hume Liquid', 'Plant Growth Promoters', 'V-HUME-LIQUID'),
    ('V-Hume Granules', 'Uncategorised', 'V-HUME-GRANULES'),
    ('V-Hume 98', 'Uncategorised', 'V-HUME-98'),
    ('V-Fulvic', 'Uncategorised', 'V-FULVIC'),
    ('V-Mino', 'Uncategorised', 'V-MINO'),
    ('V-Zyme Liquid', 'Plant Growth Promoters', 'V-ZYME-LIQUID'),
    ('V-Zyme Gel', 'Plant Growth Promoters', 'V-ZYME-GEL'),
    ('V-Zyme Granules', 'Plant Growth Promoters', 'V-ZYME-GRANULES'),
    ('V-Combine', 'Plant Growth Promoters', 'V-COMBINE'),
    ('V-Combine Granules', 'Plant Growth Promoters', 'V-COMBINE-GRANULES'),
    ('V-Kitin', 'Bio-Fertilizers', 'V-KITIN'),
    ('V-Nutri Ferrous Sulphate', 'Uncategorised', 'V-NUTRI-FERROUS-SULPHATE'),
    ('V-Nutri Zinc', 'Uncategorised', 'V-NUTRI-ZINC'),
    ('V-Nutri Iron', 'Uncategorised', 'V-NUTRI-IRON'),
    ('V-Nutri Magnesium Sulphate', 'Uncategorised', 'V-NUTRI-MAGNESIUM-SULPHATE'),
    ('V-Nutri Liquid Calcium', 'Uncategorised', 'V-NUTRI-LIQUID-CALCIUM'),
    ('V-Nutri Manganese Sulphate', 'Uncategorised', 'V-NUTRI-MANGANESE-SULPHATE'),
    ('V-Nutri Boron Ethanolamine', 'Uncategorised', 'V-NUTRI-BORON-ETHANOLAMINE'),
    ('V-Nutri Disodium Octa Tetra Borate Tetra Hydrate', 'Uncategorised', 'V-NUTRI-DISODIUM-OCTA-TETRA-BORATE-TETRA-HYDRATE'),
    ('Manganix', 'Uncategorised', 'MANGANIX'),
    ('V-Nutri Calcium', 'Uncategorised', 'V-NUTRI-CALCIUM'),
    ('V-Nutri Zinc Sulphate', 'Uncategorised', 'V-NUTRI-ZINC-SULPHATE'),
    ('V-Nutri Ammonium Molybdate', 'Uncategorised', 'V-NUTRI-AMMONIUM-MOLYBDATE'),
    ('V-Nutri Zinc Sulphate Monohydrate', 'Uncategorised', 'V-NUTRI-ZINC-SULPHATE-MONOHYDRATE'),
    ('Cal Boronix', 'Uncategorised', 'CAL-BORONIX'),
    ('Zinconix', 'Uncategorised', 'ZINCONIX'),
    ('V-Nutri Copper Sulphate', 'Uncategorised', 'V-NUTRI-COPPER-SULPHATE'),
    ('V-Nutrinol Coconut Special', 'Uncategorised', 'V-NUTRINOL-COCONUT-SPECIAL'),
    ('V-Nutrinol Millet Special', 'Uncategorised', 'V-NUTRINOL-MILLET-SPECIAL'),
    ('V-Nutrinol Multinutrient Special Powder', 'Uncategorised', 'V-NUTRINOL-MULTINUTRIENT-SPECIAL-POWDER'),
    ('V-Nutrinol Multinutrient Special Liquid', 'Uncategorised', 'V-NUTRINOL-MULTINUTRIENT-SPECIAL-LIQUID'),
    ('V-Nutrinol Paddy Foliar Special', 'Uncategorised', 'V-NUTRINOL-PADDY-FOLIAR-SPECIAL'),
    ('V-Nutrinol Paddy Special', 'Uncategorised', 'V-NUTRINOL-PADDY-SPECIAL'),
    ('V-Nutrinol Banana Special', 'Uncategorised', 'V-NUTRINOL-BANANA-SPECIAL'),
    ('V-Nutrinol Groundnut Special', 'Uncategorised', 'V-NUTRINOL-GROUNDNUT-SPECIAL'),
    ('V-Nutrinol Cotton Special', 'Uncategorised', 'V-NUTRINOL-COTTON-SPECIAL'),
    ('V-Nutrinol Citrus Special', 'Uncategorised', 'V-NUTRINOL-CITRUS-SPECIAL'),
    ('V-Nutrinol Cotton Foliar Special', 'Uncategorised', 'V-NUTRINOL-COTTON-FOLIAR-SPECIAL'),
    ('V-Nutrinol Pulses Special', 'Uncategorised', 'V-NUTRINOL-PULSES-SPECIAL'),
    ('V-Nutrinol Sugarcane Special', 'Uncategorised', 'V-NUTRINOL-SUGARCANE-SPECIAL'),
    ('V-Nutrinol Chilly Special', 'Uncategorised', 'V-NUTRINOL-CHILLY-SPECIAL'),
    ('V-Nutrigain 6:0:18', 'Uncategorised', 'V-NUTRIGAIN-6-0-18'),
    ('V-Nutrigain 11:11:8', 'Uncategorised', 'V-NUTRIGAIN-11-11-8'),
    ('V-Nutrigain 5:15:20', 'Uncategorised', 'V-NUTRIGAIN-5-15-20'),
    ('V-Nutrigain 13:12:10', 'Uncategorised', 'V-NUTRIGAIN-13-12-10'),
    ('V-Nutrigain 19:19:19', 'Uncategorised', 'V-NUTRIGAIN-19-19-19'),
    ('V-Cide Powder', 'Bio-Pesticides', 'V-CIDE-POWDER'),
    ('V-Cide Liquid', 'Bio-Pesticides', 'V-CIDE-LIQUID'),
    ('V-Fight Powder', 'Bio-Pesticides', 'V-FIGHT-POWDER'),
    ('V-Fight Liquid', 'Bio-Pesticides', 'V-FIGHT-LIQUID'),
    ('V-Kill Powder', 'Bio-Pesticides', 'V-KILL-POWDER'),
    ('V-Kill Liquid', 'Bio-Pesticides', 'V-KILL-LIQUID'),
    ('V-Prime', 'Uncategorised', 'V-PRIME'),
    ('V-Attack', 'Uncategorised', 'V-ATTACK'),
    ('V-Miracle', 'Uncategorised', 'V-MIRACLE'),
    ('V-Nimbidine 0.03%', 'Uncategorised', 'V-NIMBIDINE-0-03'),
    ('V-Nimbidine 0.15%', 'Uncategorised', 'V-NIMBIDINE-0-15'),
    ('V-Nemato Powder', 'Bio-Pesticides', 'V-NEMATO-POWDER'),
    ('V-Nemato Liquid', 'Bio-Pesticides', 'V-NEMATO-LIQUID'),
    ('Viridine Powder', 'Bio-Pesticides', 'VIRIDINE-POWDER'),
    ('Viridine Liquid', 'Bio-Pesticides', 'VIRIDINE-LIQUID'),
    ('V-Cure Powder', 'Bio-Pesticides', 'V-CURE-POWDER'),
    ('V-Cure Liquid', 'Bio-Pesticides', 'V-CURE-LIQUID'),
    ('V-Bacili Powder', 'Bio-Pesticides', 'V-BACILI-POWDER'),
    ('V-Bacili Liquid', 'Bio-Pesticides', 'V-BACILI-LIQUID'),
    ('V-Krishonate', 'Uncategorised', 'V-KRISHONATE'),
    ('V-Chill', 'Uncategorised', 'V-CHILL'),
    ('V-Silica', 'Plant Growth Promoters', 'V-SILICA'),
    ('V-Trinol', 'Uncategorised', 'V-TRINOL'),
    ('V-Compost', 'Plant Growth Promoters', 'V-COMPOST'),
    ('BMC', 'Uncategorised', 'BMC'),
    ('V-Clean Plus', 'Uncategorised', 'V-CLEAN-PLUS'),
    ('V-Clean', 'Plant Growth Promoters', 'V-CLEAN'),
    ('Wet Spread', 'Uncategorised', 'WET-SPREAD')
]


def _q(value: str) -> str:
    """Single-quote a literal for inline SQL, doubling any embedded quote."""
    return "'" + value.replace("'", "''") + "'"


def upgrade() -> None:
    # Remember exactly which products were active, so downgrade is exact.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS _products_deactivated_202612040001 AS
        SELECT id FROM products WHERE is_active = true
        """
    )

    op.execute("UPDATE products SET is_active = false, updated_at = now()")

    for name, category, sku in PRODUCTS:
        op.execute(
            "INSERT INTO products "
            "(id, name, category, sku_code, price, is_active, created_at, updated_at) "
            f"VALUES (gen_random_uuid(), {_q(name)}, {_q(category)}, {_q(sku)}, "
            "0, true, now(), now()) "
            "ON CONFLICT (name) DO UPDATE SET "
            "is_active = true, category = EXCLUDED.category, updated_at = now()"
        )


def downgrade() -> None:
    names = ", ".join(_q(name) for name, _, _ in PRODUCTS)
    op.execute(f"UPDATE products SET is_active = false WHERE name IN ({names})")
    op.execute(
        """
        UPDATE products SET is_active = true
        WHERE id IN (SELECT id FROM _products_deactivated_202612040001)
        """
    )
    op.execute("DROP TABLE IF EXISTS _products_deactivated_202612040001")


