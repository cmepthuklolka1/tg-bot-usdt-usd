import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("BOT_TOKEN", "test-token")
os.environ.setdefault("ADMIN_ID", "1")

from src.domain.models import P2PItem
from src.services import bybit_p2p
from src.services.bybit_p2p import filter_bybit_offers
from src.services.bestchange import parse_bestchange_html
from src.services.reports import RateCollector
from src.utils.http import HTTPFailure


class ServiceContractTests(unittest.TestCase):
    def test_bybit_amount_must_fit_limits_and_available_volume(self):
        def offer(name, minimum=1000, maximum=100000, available=1000):
            return P2PItem(id=name, nickName=name, price=80, quantity=1000, lastQuantity=available,
                           minAmount=minimum, maxAmount=maximum, payments=["40"])
        items = [offer("ok"), offer("too_big_min", minimum=60000), offer("too_small_max", maximum=40000),
                 offer("no_volume", available=100), offer("banned")]
        self.assertEqual([x.nickName for x in filter_bybit_offers(items, 50000, {"BANNED"})], ["ok"])

    def test_bybit_cache_requires_remaining_quantity_and_keeps_other_sources(self):
        stamp = time.time()
        offer = dict(id="1", nickName="seller", price="80", quantity="2000",
                     minAmount="1000", maxAmount="150000", payments=["40"])
        saved = {"bybit": {"fetched_at": stamp, "value": [offer]},
                 "uniswap": {"fetched_at": stamp, "value": 0.1}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "rates.json"
            path.write_text(json.dumps(saved), encoding="utf-8")
            self.assertEqual(set(RateCollector(path).last_good), {"uniswap"})
            offer["lastQuantity"] = "1250"
            path.write_text(json.dumps(saved), encoding="utf-8")
            self.assertEqual(RateCollector(path).last_good["bybit"].value[0].lastQuantity, 1250)

    def test_bestchange_fixture_skips_zero_and_invalid_rows_before_dedup(self):
        html = '''<table id="content_table"><tbody>
        <tr><td></td><td><div class="bj"><a>A&amp;B</a></div></td><td>80 RUB</td><td>0 USDT</td></tr>
        <tr><td></td><td><div class="bj"><a>A&amp;B</a></div></td><td>81 RUB</td><td>1 USDT</td></tr>
        <tr><td></td><td><div class="bj"><a>C</a></div></td><td>NaN RUB</td><td>1 USDT</td></tr>
        </tbody></table>'''
        offers = parse_bestchange_html(html).offers
        self.assertEqual([(x.exchanger_name, x.rate) for x in offers], [("A&B", 81)])

    def test_bestchange_schema_drift_does_not_look_like_empty_market(self):
        with self.assertRaises(ValueError):
            parse_bestchange_html('<table id="content_table"><tbody><tr><td></td><td>Seller</td><td>new-format</td><td>1 USDT</td></tr></tbody></table>')
        with self.assertRaises(ValueError):
            parse_bestchange_html('<table id="content_table"><tbody><tr class="odd"><td><div class="bj"><a>Seller</a></div></td><td>81 RUB</td><td>1 USDT</td></tr></tbody></table>')


class BybitSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_authorized_request_uses_current_file_and_disallows_redirects(self):
        offer = dict(id="1", nickName="seller", price="80", quantity="2000", lastQuantity="1250",
                     minAmount="1000", maxAmount="150000", payments=["40"])
        data = {"ret_code": 0, "ret_msg": "SUCCESS", "result": {"count": 1, "items": [offer]}}
        post = AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: data))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bybit_session.json"
            with patch.object(bybit_p2p.config, "bybit_session_path", path), patch.object(
                bybit_p2p, "get_session", return_value=SimpleNamespace(post=post),
            ):
                path.write_text("curl 'https://www.bybit.com/ru-RU/p2p/buy/USDT/RUB' -b 'secure-token=first'", encoding="utf-8")
                self.assertEqual((await bybit_p2p.fetch_bybit_offers())[0].id, "1")
                path.write_text('{"cookie":"secure-token=second","user_agent":"example"}', encoding="utf-8")
                await bybit_p2p.fetch_bybit_offers()

        first, second = post.await_args_list
        self.assertEqual(first.args[0], "https://www.bybit.com/x-api/fiat/otc/item/online")
        self.assertFalse(first.kwargs["allow_redirects"])
        self.assertIs(first.kwargs["json"]["canTrade"], True)
        self.assertEqual(first.kwargs["json"]["payment"], ["14", "18", "40"])
        self.assertEqual(first.kwargs["headers"]["Cookie"], "secure-token=first")
        self.assertEqual(second.kwargs["headers"]["Cookie"], "secure-token=second")
        self.assertEqual(second.kwargs["headers"]["User-Agent"], "example")

    async def test_expired_session_is_rejected_before_network(self):
        with patch.object(bybit_p2p, "load_session", return_value=("secure-token=header.eyJleHAiOjF9.sig", "example")), patch.object(bybit_p2p, "get_session") as session:
            with self.assertRaises(HTTPFailure) as error:
                await bybit_p2p.fetch_bybit_offers()
        self.assertEqual(error.exception.status, 401)
        session.assert_not_called()

    async def test_empty_authorized_response_does_not_replace_good_data(self):
        data = {"ret_code": 0, "ret_msg": "SUCCESS", "result": {"count": 0, "items": []}}
        post = AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: data))
        with patch.object(bybit_p2p, "load_session", return_value=("secure-token=test", "example")), patch.object(
            bybit_p2p, "get_session", return_value=SimpleNamespace(post=post),
        ):
            with self.assertRaisesRegex(ValueError, "no RUB listings"):
                await bybit_p2p.fetch_bybit_offers()
