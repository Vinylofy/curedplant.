import contextlib
import io
import unittest
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

from scripts.workers.run_ean_detail import command_for, preflight_command
from scripts.scrapers.usf.jobs import detail_shop3345, detail_soundsvenlo
from scripts.scrapers.usf.jobs.refresh_myrecordstore_listing_prices import extract_listing_card_prices
from scripts.scrapers.usf.jobs.live_detail_pilot import discover, parse
from scripts.workers.ean_sources import EanSource


class RedRepairsTests(unittest.TestCase):
    def test_shop3345_us_runner_uses_explicit_eur_presentment(self):
        session = Mock()
        def response(url, **kwargs):
            price = '27.99' if 'currency=EUR' in url else '33.00'
            result = Mock(status_code=200)
            result.json.return_value = {'products': [{'title': 'Album LP', 'handle': 'album',
                'variants': [{'available': True, 'price': price}]}]}
            return result
        session.get.side_effect = response
        row = discover('shop3345', session, 1)[0]
        self.assertEqual((row['payload']['price'], row['payload']['currency']), ('27.99', 'EUR'))

    def test_price_badge_stays_in_own_product_card(self):
        soup = BeautifulSoup('''<main><p>Verzending 4,99</p>
            <div><a href="/item/one">Album 1</a><p class="bg-(--secondary)">26,99</p></div>
            <div><a href="/item/two">Album 2</a><p class="bg-(--secondary)">31,99</p></div></main>''', 'html.parser')
        self.assertEqual(extract_listing_card_prices(soup.select_one('a')), ['26.99'])

    def test_dry_runs_fetch_live_sources_and_write_routes_use_native_cli(self):
        self.assertIn('live_detail_pilot', ' '.join(command_for('cdhal', 25)))
        self.assertIn('scripts.scrapers.usf.jobs.detail_cdhal', command_for('cdhal', 25, True))
        self.assertIn('scripts.scrapers.usf.jobs.detail_colouredvinyl', command_for('colouredvinyl', 25, True))
        self.assertIn('--skip-delist-missing', command_for('fiftiesstore', 25, True))
        self.assertIsNone(preflight_command('cdhal', 25, False))
        self.assertIn('--register-only', preflight_command('soundshaarlem', 25, True))

    def run_native(self, module, write=False):
        is_3345 = module is detail_shop3345
        path = '/products/album' if is_3345 else '/product/'
        row = {'id': 'link-1', 'source_url': module.BASE_URL + path,
               'payload': {'availability': 'in_stock', 'price': '27.99', 'title': 'Album'}}
        response = Mock(status_code=200, text='<h1>Album</h1><p>EAN 8719262044807</p>')
        response.raise_for_status.return_value = None
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(module, 'fetch_detail_queue', return_value=[row]))
            session = stack.enter_context(patch.object(module, 'SoundsVenloSession')) if module is detail_soundsvenlo else stack.enter_context(patch.object(module.requests, 'Session'))
            if module is detail_soundsvenlo:
                session.return_value.__enter__.return_value = session.return_value
            if is_3345:
                catalogue = Mock(url=module.BASE_URL + '/products/album.js')
                catalogue.json.return_value = {'handle': 'album', 'variants': [{'id': 42, 'barcode': '8719262044807'}]}
                session.return_value.get.side_effect = [response, catalogue]
            else:
                session.return_value.get.return_value = response
            insert = stack.enter_context(patch.object(module, 'insert_raw_shop_scrape', return_value='raw-1'))
            mark = stack.enter_context(patch.object(module, 'mark_detail_scraped'))
            if module is detail_shop3345:
                stack.enter_context(patch.object(module, 'mark_detail_ean_found'))
            stack.enter_context(patch('sys.argv', ['worker', '--limit', '1', '--sleep', '0'] + (['--write'] if write else [])))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(module.main(), 0)
            self.assertEqual(session.return_value.get.call_count, 2 if is_3345 else 1)
            if not write:
                insert.assert_not_called()
                mark.assert_not_called()
            return insert

    def test_venlo_dry_run_fetches_details_without_mutations(self):
        self.run_native(detail_soundsvenlo)

    def test_shop3345_dry_run_fetches_details_without_mutations(self):
        self.run_native(detail_shop3345)

    def test_shop3345_enrichment_cannot_publish_price_or_stock(self):
        insert = self.run_native(detail_shop3345, write=True)
        self.assertIsNone(insert.call_args.kwargs['price_raw'])
        self.assertIsNone(insert.call_args.kwargs['availability_raw'])
        self.assertEqual(insert.call_args.kwargs['ean_raw'], '08719262044807')

    def test_shop3345_only_reads_barcode_of_selected_variant(self):
        source_url = 'https://3345.nl/products/album'
        response = Mock(url=source_url + '.js')
        response.json.return_value = {
            'handle': 'album',
            'variants': [
                {'id': 40333361446971, 'barcode': None, 'sku': '8719262044807'},
                {'id': 42, 'barcode': '8719262044807'},
            ],
        }
        cases = [
            ('', {}, None),
            ('?variant=40333361446971', {}, None),
            ('?variant=42', {}, '08719262044807'),
            ('', {'variant_id': 42}, '08719262044807'),
            ('?variant=42', {'shopify_variant_id': 40333361446971}, None),
            ('?variant=999', {}, None),
            ('?variant=', {'variant_id': 42}, None),
        ]
        for suffix, payload, expected in cases:
            with self.subTest(suffix=suffix, payload=payload):
                self.assertEqual(detail_shop3345.extract_ean(response, source_url + suffix, payload), expected)

    def test_shop3345_rejects_bad_barcode_and_wrong_product(self):
        source_url = 'https://3345.nl/products/album'
        response = Mock(url=source_url + '.js')
        product = {'handle': 'album', 'variants': [{'id': 42, 'barcode': '8719262044808'}]}
        response.json.return_value = product
        self.assertIsNone(detail_shop3345.extract_ean(response, source_url, {}))
        product['variants'][0]['barcode'] = '8719262044807'
        product['handle'] = 'other-record'
        self.assertIsNone(detail_shop3345.extract_ean(response, source_url, {}))
        product['handle'] = 'album'
        response.url = 'https://example.org/products/album.js'
        self.assertIsNone(detail_shop3345.extract_ean(response, source_url, {}))

    def test_shop3345_detail_entrypoints_use_product_json(self):
        source_url = 'https://3345.nl/products/album'
        catalogue_url = source_url + '.js'
        response = Mock(url=catalogue_url, content=b'catalogue')
        response.json.return_value = {'handle': 'album', 'title': 'Album LP', 'variants': [
            {'id': 42, 'barcode': '8719262044807'},
            {'id': 43, 'barcode': '5055869552431'},
        ]}
        row = {'source_url': source_url + '?variant=42', 'payload': {}}
        with EanSource('shop3345').session as session:
            with patch('scripts.scrapers.usf.jobs.live_detail_pilot.get', return_value=response) as get:
                self.assertEqual(parse('shop3345', session, row), ('08719262044807', 'Album LP', None))
                get.assert_called_once_with(session, catalogue_url)
        source = EanSource('shop3345')
        self.addCleanup(source.close)
        with patch.object(source, 'get', return_value=response) as get:
            self.assertEqual(source.detail(row)['ean'], '08719262044807')
            get.assert_called_once_with(catalogue_url)


if __name__ == '__main__':
    unittest.main()
