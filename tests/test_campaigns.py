import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from ws_analyst.analysis import (
    BriefProse,
    CitedProseText,
    merged_promotion_pushes,
    render_campaign_cap_allocation,
    render_campaign_product_summary,
    render_deterministic_brief,
    render_promotions_table,
)
from ws_analyst.campaigns import (
    annotate_campaign_products,
    parse_campaign_product_cards,
    product_key_from_url,
    select_campaign_targets,
    redirected_url_skip_reason,
)
from ws_analyst.fresh_pipeline import run_seasonal_baseline_excluded
from ws_analyst.db import (
    create_run,
    init_db,
    insert_campaign_page,
    insert_campaign_product_link,
    insert_page_visit,
    insert_promotion,
    upsert_retailers,
)

SITE = 'https://www.officemax.co.nz/'
PRODUCT_URL = 'https://www.officemax.co.nz/Office-Products/Clips/OfficeMax-Foldback-Clips-15mm-1294059'


def card_html(code='1294059', name='OfficeMax Foldback Clips 15mm', price='$1.94', href=None):
    href = href or f'/Office-Products/Clips/OfficeMax-Foldback-Clips-15mm-{code}?SearchID=99&SearchPos=1'
    return f'''
    <div class="product " data-role="product" data-product-code="{code}">
      <div class="widget-productlist-image"><a href="{href}" data-product-link="{code}"><img alt="{name}"></a></div>
      <aside class="product-ribbons"><img src="/Themes/OMX/img/ribbons/HotPrice-abc.png"></aside>
      <span class="widget-productlist-title"><a href="{href}">{name}</a></span>
      <span class="widget-productlist-code">{code}</span>
      <span class="widget-productlist-price-inc"><span class="item-price">{price}</span></span>
    </div>
    '''


class CampaignCaptureTests(unittest.TestCase):
    def db(self):
        con = sqlite3.connect(':memory:')
        con.row_factory = sqlite3.Row
        init_db(con)
        return con

    def retailer(self, con):
        return upsert_retailers(con, {'officemax': {'name': 'OfficeMax', 'website': SITE, 'is_us': 0}})['officemax']

    def test_campaign_page_extraction_fixture(self):
        html = card_html() + card_html(
            code='1313835',
            name='OfficeMax Medium Duty Packaging Tape 48mm x 100m Clear',
            price='$5.62',
            href='/Packaging/Tape/OfficeMax-Medium-Duty-Packaging-Tape-48mm-x-100m-Clear-1313835?utm_source=x&SearchID=99',
        )
        rows = parse_campaign_product_cards(html, 'https://www.officemax.co.nz/promotions?cat=office-products', max_cards=24)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['product_name'], 'OfficeMax Foldback Clips 15mm')
        self.assertEqual(rows[0]['sale_price'], 1.94)
        self.assertEqual(rows[0]['promo_label'], 'HOT PRICE')
        self.assertEqual(rows[0]['surface'], 'category_promo')
        self.assertEqual(rows[0]['position_index'], 1)
        self.assertNotIn('SearchID', rows[0]['product_url'])
        self.assertNotIn('utm_source', rows[1]['product_url'])
        self.assertEqual(rows[1]['product_code'], '1313835')

    def test_campaign_target_selection_same_domain_and_cap(self):
        placements = []
        for index in range(10):
            placements.append({
                'surface': 'homepage_tile', 'position_index': index + 1, 'name': f'Deal {index}',
                'url': f'{SITE}promotions?cat=deal-{index}', 'target_type': 'promotion_category',
            })
        placements[0]['url'] = 'https://example.com/offsite-deal'
        placements[1]['url'] = PRODUCT_URL
        placements[1]['target_type'] = 'product'
        selected = select_campaign_targets(placements, SITE, max_pages=8)
        self.assertEqual(len(selected), 8)
        self.assertTrue(all(x['url'].startswith('https://www.officemax.co.nz/') for x in selected))
        self.assertEqual(selected[0]['campaign_name'], 'Deal 2')
        self.assertEqual(selected[0]['campaign_order'], 1)

    def test_redirected_final_url_robots_check(self):
        class Policy:
            def allowed(self, url):
                return 'Search' not in url

        original = 'https://www.officemax.co.nz/diary-specials'
        final = 'https://www.officemax.co.nz/Search?ProductSearch=specialsondiaries'
        self.assertEqual(
            redirected_url_skip_reason(Policy(), original, final, SITE),
            'robots_disallowed_final_url',
        )
        self.assertIsNone(redirected_url_skip_reason(Policy(), original, original, SITE))
        self.assertEqual(
            redirected_url_skip_reason(Policy(), original, 'https://example.com/Search', SITE),
            'redirected_off_domain',
        )

    def test_cross_page_dedupe_and_comparison_cap(self):
        key_a = product_key_from_url(PRODUCT_URL)
        card_a = {'product_name': 'Clip A', 'product_url': PRODUCT_URL, 'canonical_product_url': PRODUCT_URL, 'position_index': 1}
        card_b = {'product_name': 'Tape B', 'product_url': 'https://www.officemax.co.nz/Packaging/Tape-1313835', 'canonical_product_url': 'https://www.officemax.co.nz/Packaging/Tape-1313835', 'position_index': 2}
        card_c = {'product_name': 'Card C', 'product_url': 'https://www.officemax.co.nz/Paper/Card-2218550', 'canonical_product_url': 'https://www.officemax.co.nz/Paper/Card-2218550', 'position_index': 1}
        campaigns = [
            {'campaign_order': 1, 'campaign_page_id': 1, 'cards': [card_a, card_b]},
            {'campaign_order': 2, 'campaign_page_id': 2, 'cards': [dict(card_b, position_index=1), card_c]},
        ]
        rows, stats = annotate_campaign_products(campaigns, {key_a}, max_new_products=1)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0]['compare_status'], 'compared')  # already on /promotions: no extra cost
        self.assertEqual(rows[1]['compare_status'], 'compared')  # first new unique within cap
        self.assertEqual(rows[2]['compare_status'], 'compared')  # same product on second campaign keeps attribution/status
        self.assertEqual(rows[3]['compare_status'], 'captured_not_compared')  # overflow beyond one new product
        self.assertEqual(stats['new_unique'], 2)
        self.assertEqual(stats['captured_not_compared'], 1)
        self.assertEqual(stats['duplicate_occurrences'], 1)

    def test_round_robin_cap_allocates_early_positions_across_campaigns(self):
        def card(code, position):
            return {
                'product_name': code,
                'product_url': f'https://www.officemax.co.nz/Promo/{code}-10001',
                'canonical_product_url': f'https://www.officemax.co.nz/Promo/{code}-10001',
                'position_index': position,
                'sku': code,
            }

        campaigns = [
            {'campaign_order': 1, 'campaign_page_id': 1, 'cards': [card('A1', 1), card('A2', 2), card('A3', 3)]},
            {'campaign_order': 2, 'campaign_page_id': 2, 'cards': [card('B1', 1), card('B2', 2), card('B3', 3)]},
        ]
        rows, stats = annotate_campaign_products(campaigns, set(), max_new_products=4)
        selected = [row['product_name'] for row in rows if row['compare_status'] == 'compared']
        self.assertEqual(selected, ['A1', 'A2', 'B1', 'B2'])  # annotation order is campaign order
        ranks = {row['product_name']: row['round_robin_selection_rank'] for row in rows}
        self.assertEqual((ranks['A1'], ranks['B1'], ranks['A2'], ranks['B2']), (1, 2, 3, 4))
        self.assertIsNone(ranks['A3'])
        self.assertIsNone(ranks['B3'])
        self.assertEqual(stats['eligible_new_unique'], 6)
        self.assertEqual(stats['selected_new_unique'], 4)
        self.assertEqual(stats['new_unique_captured_not_compared'], 2)

    def test_cross_page_dedupe_uses_sku_alias_when_urls_differ(self):
        first = {
            'product_name': 'Tape', 'position_index': 1, 'product_code': '1313835', 'sku': '1313835',
            'product_url': 'https://www.officemax.co.nz/Packaging/Tape-1313835',
            'canonical_product_url': 'https://www.officemax.co.nz/Packaging/Tape-1313835',
        }
        second = dict(first)
        second.update({
            'position_index': 4,
            'product_url': 'https://www.officemax.co.nz/Alias-Path/Tape-1313835',
            'canonical_product_url': 'https://www.officemax.co.nz/Alias-Path/Tape-1313835',
        })
        rows, stats = annotate_campaign_products([
            {'campaign_order': 1, 'campaign_page_id': 1, 'cards': [first]},
            {'campaign_order': 2, 'campaign_page_id': 2, 'cards': [second]},
        ], set(), max_new_products=40)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]['dedupe_key'], rows[1]['dedupe_key'])
        self.assertEqual(rows[0]['is_new_unique'], 1)
        self.assertEqual(rows[1]['is_new_unique'], 0)
        self.assertEqual(stats['duplicate_occurrences'], 1)
        self.assertEqual(stats['new_unique'], 1)

    def test_seasonal_baseline_flag_follows_run_date(self):
        con = self.db()
        run_id = create_run(con, 'seasonal test')
        con.execute('UPDATE runs SET started_at=? WHERE id=?', ('2026-12-07T18:30:00+00:00', run_id))
        con.commit()
        self.assertTrue(run_seasonal_baseline_excluded(con, run_id))
        con.execute('UPDATE runs SET started_at=? WHERE id=?', ('2026-03-02T00:00:00+00:00', run_id))
        con.commit()
        self.assertFalse(run_seasonal_baseline_excluded(con, run_id))
        con.close()

    def test_report_campaign_attribution_and_overflow_rendering(self):
        con = self.db()
        retailer = self.retailer(con)
        run_id = create_run(con, 'campaign report test')
        page_id = insert_page_visit(con, run_id, retailer, 'https://www.officemax.co.nz/promotions', 200, None, None, False, None)
        item = {
            'source_page_url': 'https://www.officemax.co.nz/promotions',
            'product_name': 'OfficeMax Foldback Clips 15mm',
            'product_url': PRODUCT_URL,
            'sale_price': 1.94,
            'promo_label': 'HOT PRICE',
            'surface': 'promotions_page',
            'position_index': 1,
            'evidence_text': 'promotions evidence',
        }
        insert_promotion(con, run_id, retailer, page_id, item)
        campaign_page_id = insert_page_visit(con, run_id, retailer, 'https://www.officemax.co.nz/promotions?cat=office-products', 200, None, None, False, None)
        campaign_row_id = insert_campaign_page(con, run_id, retailer, campaign_page_id, {
            'url': 'https://www.officemax.co.nz/promotions?cat=office-products',
            'canonical_url': 'https://www.officemax.co.nz/promotions?cat=office-products',
            'campaign_name': 'Office Products Deals',
            'homepage_surface': 'homepage_tile',
            'homepage_position': 2,
            'campaign_order': 1,
        }, None, 'captured', None, 1)
        campaign_item = dict(item)
        campaign_item['product_name'] = 'Foldback Clips 15mm — campaign title'
        campaign_item.update({
            'source_page_url': 'https://www.officemax.co.nz/promotions?cat=office-products',
            'surface': 'category_promo',
            'position_index': 3,
            'promo_label': 'CAMPAIGN PLACEMENT',
        })
        promo_id = insert_promotion(con, run_id, retailer, campaign_page_id, campaign_item)
        insert_campaign_product_link(con, run_id, campaign_row_id, promo_id, {
            'canonical_product_url': PRODUCT_URL,
            'product_url': PRODUCT_URL,
            'product_name': 'OfficeMax Foldback Clips 15mm',
            'position_index': 3,
            'dedupe_key': product_key_from_url(PRODUCT_URL),
            'compare_status': 'captured_not_compared',
            'is_new_unique': 1,
        })
        pushes, _deepest = merged_promotion_pushes(con, run_id)
        product = next(x for x in pushes if 'Foldback Clips 15mm' in x['product'])
        self.assertEqual(product['item_type'], 'product')
        self.assertEqual(set(product['source_surfaces']), {'promotions_page', 'category_promo'})
        table = render_promotions_table([product])
        self.assertIn('promotions page + category promo', table)
        self.assertIn('Office Products Deals (homepage tile #2)', table)
        self.assertIn('| HOT PRICE |', table)

        summary = render_campaign_product_summary([{
            'campaign_name': 'Office Products Deals',
            'url': 'https://www.officemax.co.nz/promotions?cat=office-products',
            'capture_status': 'captured',
            'products_captured': 1,
            'new_unique': 1,
            'compared': 0,
            'captured_not_compared': 1,
            'selected_new_unique': 0,
            'new_unique_captured_not_compared': 1,
            'top_comparisons': [],
            'seasonal_baseline_excluded': True,
        }])
        self.assertIn('Captured, not compared', summary)
        self.assertIn('| 1 | 1 | 0 | 1 |', summary)
        self.assertIn('Seasonal flag inherited; excluded from future baseline windows', summary)
        allocation = render_campaign_cap_allocation([{
            'campaign_name': 'Office Products Deals',
            'url': 'https://www.officemax.co.nz/promotions?cat=office-products',
            'new_unique': 6,
            'selected_new_unique': 4,
            'new_unique_captured_not_compared': 2,
        }])
        self.assertIn('Eligible new unique', allocation)
        self.assertIn('| 6 | 4 | 2 |', allocation)

        prose = BriefProse(
            summary_sentences=[CitedProseText(text='Campaign products were captured.', fact_ids=['PC1'])],
            recommendations=[
                CitedProseText(text='Review campaign products.', fact_ids=['PC1']),
                CitedProseText(text='Check overflow items.', fact_ids=['PC1']),
                CitedProseText(text='Validate prices.', fact_ids=['PC1']),
            ],
        )
        analysis = {
            'run_id': run_id,
            'week_of_label': 'test week',
            'run_started_at_nz': '2026-12-07T07:30:00+13:00',
            'seasonal_flags': ['black_friday_christmas'],
            'promotion_pushes': pushes,
            'campaign_capture_summaries': [{
                'campaign_name': 'Office Products Deals',
                'url': 'https://www.officemax.co.nz/promotions?cat=office-products',
                'capture_status': 'captured',
                'products_captured': 1,
                'new_unique': 1,
                'compared': 0,
                'captured_not_compared': 1,
                'top_comparisons': [],
                'seasonal_baseline_excluded': True,
            }],
            'excluded_navigation_tile_count': 0,
            'price_gaps': [], 'needs_checking': [], 'gaps_confirmed': [], 'gaps_possible': [],
            'different_material_alternatives': [], 'accepted': 0,
            'categories': {}, 'trend_metrics': 'n/a', 'hit_score': 'n/a',
            'accepted_without_product_page_price': 0,
        }
        brief = render_deterministic_brief(analysis, prose)
        self.assertIn('### 1c. Campaign product capture', brief)
        self.assertIn('### 1d. Campaign comparison-cap allocation', brief)
        self.assertIn('captured, not compared overflow: 1', brief)
        self.assertIn('promotions page + category promo', brief)
        self.assertIn('Office Products Deals (homepage tile #2)', brief)
        con.close()


if __name__ == '__main__':
    unittest.main()

class Run46CardFixtureTests(unittest.TestCase):
    def test_override_ribbons_and_quantity_breaks(self):
        from ws_analyst.campaigns import parse_campaign_product_cards
        html = Path('data/manual/extraction_evidence/run_46/campaign_05_buy_2_identical_and_save_on_selected_diaries_cal.html').read_text(errors='ignore')
        rows = parse_campaign_product_cards(html, 'https://www.officemax.co.nz/Search?ProductSearch=specialsondiaries')
        row = rows[1]
        self.assertEqual(row['promo_label'], 'MULTI-BUY OFFER')
        self.assertIn('Multi Buy 2+', row['promo_text'])
        self.assertIn('Multi Buy 2+ $2.75 inc GST / $2.39 ex GST each', row['discount_text'])
        self.assertIsNone(row['regular_price'])

    def test_freebie_hotprice_and_promo_ribbon_labels(self):
        from ws_analyst.campaigns import parse_campaign_product_cards
        cafe = Path('data/manual/extraction_evidence/run_46/campaign_01_cafe_catering_deals.html').read_text(errors='ignore')
        rows = parse_campaign_product_cards(cafe, 'https://www.officemax.co.nz/promotions?cat=cafe-catering')
        self.assertEqual(rows[2]['promo_label'], 'FREEBIE')
        tableware = Path('data/manual/extraction_evidence/run_46/campaign_08_save_20_on_disposable_tableware_for_the_festive.html').read_text(errors='ignore')
        rows = parse_campaign_product_cards(tableware, 'https://www.officemax.co.nz/disposable-tableware-specials')
        self.assertEqual(rows[0]['promo_label'], 'HOT PRICE')
        self.assertEqual(rows[4]['promo_label'], 'PROMO')

class Run46PromotionsQuantityBreakTests(unittest.TestCase):
    def test_tape_quantity_breaks_are_multibuy_not_was_now(self):
        from ws_analyst.extraction import ExtractionResult, PromotionRecord, apply_card_quantity_breaks
        html = Path('data/manual/extraction_evidence/run_46/promotions_page.html').read_text(errors='ignore')
        result = ExtractionResult(retailer='OfficeMax', source_page_url='https://www.officemax.co.nz/promotions', promotions=[
            PromotionRecord(product_name='Tape', product_url='https://www.officemax.co.nz/Packaging-Mailing/Packaging-Tapes-Dispensers/Medium-Duty-Tape-Clear/OfficeMax-Medium-Duty-Packaging-Tape-48mm-x-100m-Clear-1313835', sale_price=5.62, promo_label='PROMO', promo_text='PROMO', evidence_text='card')
        ])
        apply_card_quantity_breaks(result, html)
        item = result.promotions[0]
        self.assertIn('Multi Buy 6+ $4.01 inc GST / $3.49 ex GST each', item.discount_text)
        self.assertIsNone(item.regular_price)
        self.assertIsNone(item.discount_percent)

class Run46ComplianceExclusionTests(unittest.TestCase):
    def test_diaries_campaign_is_disclosed_and_excluded(self):
        con = sqlite3.connect(':memory:')
        con.row_factory = sqlite3.Row
        init_db(con)
        run_id = create_run(con, 'fixture')
        retailer = upsert_retailers(con, {'officemax': {'name': 'OfficeMax', 'website': SITE, 'is_us': 0}})['officemax']
        target = {
            'url': 'https://www.officemax.co.nz/Search?ProductSearch=specialsondiaries',
            'canonical_url': 'https://www.officemax.co.nz/Search?ProductSearch=specialsondiaries',
            'name': 'Diaries campaign', 'surface': 'homepage_tile', 'position': 5, 'campaign_order': 5,
        }
        insert_campaign_page(con, run_id, retailer, None, target, target['url'], 'captured', None, 24)
        from ws_analyst.analysis import campaign_capture_summaries
        row = campaign_capture_summaries(con, run_id, [])[0]
        self.assertEqual(row['capture_status'], 'skipped')
        self.assertIn('compliance incident', row['skip_reason'])
        self.assertEqual(row['products_captured'], 0)

    def test_save_percent_ribbon_is_canonical(self):
        from ws_analyst.extraction import canonical_ribbon_label
        self.assertEqual(canonical_ribbon_label('/Themes/OMX/theme-client-updates/img/ribbons/Overrides_25_/Save25-ca1bf4f0-2109-47a0-afbf-c201671916ab.png'), 'SAVE 25%')

class Run46FreebieDetailTests(unittest.TestCase):
    def test_freebie_offer_text_and_script_end_date_extraction(self):
        from ws_analyst.extraction import freebie_script_details
        html = Path('data/manual/extraction_evidence/run_46/campaign_01_cafe_catering_deals.html').read_text(errors='ignore')
        details = freebie_script_details(html)
        self.assertEqual(details['offer_text'], 'Free gift')
        self.assertEqual(details['end_date'], '2027-01-06')
        self.assertIn('12593047', details['target_codes'])
        rows = parse_campaign_product_cards(html, 'https://www.officemax.co.nz/promotions?cat=cafe-catering')
        self.assertEqual(rows[2]['promo_label'], 'FREEBIE')
        self.assertEqual(rows[2]['promo_text'], 'Free gift')
        self.assertIsNone(rows[2]['end_date'])  # Moccona is not one of the scripted target products

    def test_product_page_freebie_offer_and_date_range_extraction(self):
        from ws_analyst.extraction import product_page_promotion_details
        html = Path('data/run_46/officemax/27_https-www.officemax.co.nz-Cafe-Catering-Supplies-Coffee-Instant-Coffee-Moccona-Classic-Freeze-Dried-Instant-Coffee-Mediu.html').read_text(errors='ignore')
        details = product_page_promotion_details(html)
        self.assertEqual(details['offer_text'], "Free Griffin's Toffee Pops Original 200g with purchase.")
        self.assertEqual(details['start_date'], '2026-10-24')
        self.assertEqual(details['end_date'], '2027-01-06')
