import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from scripts.scrapers.usf.jobs import refresh_sounds_listing_prices as sounds


def pagination(section, page, last=False):
    next_control = ('<li class="unavailable"><a href="javascript:void(0)">Volgende »</a></li>' if last
                    else f'<li><a href="/{section}/{page + 1}/lp/all">Volgende »</a></li>')
    return f'<div class="pagination-box"><ul class="pagination"><li class="current"><a>{page}</a></li>{next_control}</ul></div>'


def response(url, status, html):
    result = requests.Response()
    result.status_code = status
    result.url = url
    result._content = html.encode()
    result.encoding = 'utf-8'
    return result


def parsed(_html, *, listing_url, **_kwargs):
    link = SimpleNamespace(source_url=listing_url + '/product')
    offer = SimpleNamespace(source_url=link.source_url, price='24.99', availability='unknown')
    return [link], [offer]


class SoundsPaginationTests(unittest.TestCase):
    def test_explicit_last_and_valid_next(self):
        self.assertTrue(sounds.listing_is_last_page(pagination('bestsellers', 3, last=True), section='bestsellers', page=3))
        self.assertFalse(sounds.listing_is_last_page(pagination('nieuw', 1), section='nieuw', page=1))
        self.assertFalse(sounds.listing_is_last_page('<main>geen paginering</main>', section='nieuw', page=1))

    def test_invalid_page_and_unexpected_next_fail_closed(self):
        with self.assertRaises(ValueError):
            sounds.listing_is_last_page(pagination('nieuw', 2, last=True), section='nieuw', page=1)
        with self.assertRaises(ValueError):
            sounds.listing_is_last_page(pagination('bestsellers', 1), section='nieuw', page=1)
        with self.assertRaises(ValueError):
            sounds.listing_is_last_page('<div class="pagination-box"><ul class="pagination"><li class="current">1</li></ul></div>', section='nieuw', page=1)

    def test_last_bestseller_page_continues_to_new_catalogue(self):
        session = Mock()
        session.headers = {}
        def get(url, timeout):
            if '/bestsellers/1/' in url: return response(url, 200, pagination('bestsellers', 1))
            if '/bestsellers/2/' in url: return response(url, 200, pagination('bestsellers', 2, last=True))
            if '/nieuw/1/' in url: return response(url, 200, pagination('nieuw', 1, last=True))
            raise AssertionError(f'Unexpected request: {url}')
        session.get.side_effect = get
        with patch.object(sounds.requests, 'Session', return_value=session), patch.object(sounds, 'parse_listing_page', side_effect=parsed), patch.object(sys, 'argv', ['sounds', '--max-pages', '0', '--sleep', '0']):
            self.assertEqual(sounds.main(), 0)
        self.assertEqual(session.get.call_count, 3)

    def test_unexpected_404_does_not_become_success(self):
        session = Mock()
        session.headers = {}
        session.get.side_effect = lambda url, timeout: response(url, 200, pagination('bestsellers', 1)) if '/bestsellers/1/' in url else response(url, 404, 'not found')
        with patch.object(sounds.requests, 'Session', return_value=session), patch.object(sounds, 'parse_listing_page', side_effect=parsed), patch.object(sys, 'argv', ['sounds', '--max-pages', '0', '--sleep', '0']):
            with self.assertRaises(requests.HTTPError): sounds.main()


if __name__ == '__main__': unittest.main()
