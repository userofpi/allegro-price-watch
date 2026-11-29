"""Testy bez sieci: python -m unittest discover -s tests"""

import json
import os
import stat
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import allegro_price_watch as apw


def make_watch(**overrides):
    raw = {"name": "karta", "phrase": "rx 9070 xt pulse", "price_min": 2500,
           "price_max": 3600}
    raw.update(overrides)
    return apw.parse_watch(raw)


def offer(offer_id, price, *, name="Sapphire RX 9070 XT Pulse 16 GB", fmt="BUY_NOW",
          currency="PLN", company=True, super_seller=False, login="sklep", stock=3,
          delivery=None):
    data = {
        "id": offer_id,
        "name": name,
        "seller": {"id": "1", "login": login, "company": company, "superSeller": super_seller},
        "sellingMode": {"format": fmt, "price": {"amount": price, "currency": currency}},
        "stock": {"unit": "UNIT", "available": stock},
    }
    if delivery is not None:
        data["delivery"] = {"lowestPrice": {"amount": delivery, "currency": "PLN"}}
    return data


def listing(*regular, promoted=()):
    return {"items": {"promoted": list(promoted), "regular": list(regular)}}


class ConfigTests(unittest.TestCase):
    def test_build_params(self):
        watch = make_watch(category_id="260019", filters={"parameter.11323": "11323_1"})
        params = apw.build_params(watch)
        self.assertIn(("sort", "+price"), params)
        self.assertIn(("fallback", "false"), params)
        self.assertIn(("price.from", "2500"), params)
        self.assertIn(("price.to", "3600"), params)
        self.assertIn(("category.id", "260019"), params)
        self.assertIn(("parameter.11323", "11323_1"), params)

    def test_reserved_filter_rejected(self):
        with self.assertRaises(ValueError):
            make_watch(filters={"price.to": "99999"})

    def test_unknown_key_rejected(self):
        with self.assertRaises(ValueError):
            make_watch(price_maks=3000)

    def test_price_range_validated(self):
        with self.assertRaises(ValueError):
            make_watch(price_min=4000, price_max=3000)
        with self.assertRaises(ValueError):
            make_watch(price_max="duzo")
        with self.assertRaises(ValueError):
            make_watch(require_company="tak")

    def test_load_config_interval_minimum(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "c.toml"
            path.write_text('interval_seconds = 5\n[[watch]]\nname="a"\nphrase="b"\n'
                            'price_max=10\n', encoding="utf-8")
            with self.assertRaises(ValueError):
                apw.load_config(path)


class PickTests(unittest.TestCase):
    def test_filters_and_sorting(self):
        watch = make_watch(require_words=["9070 xt"], exclude_words=["uszkodz"],
                           require_company=True)
        data = listing(
            offer("11", "3400.00"),
            offer("12", "2999.99", name="RX 9070 XT USZKODZONA"),  # slowo wykluczone
            offer("13", "2800.00", fmt="AUCTION"),                 # licytacja
            offer("14", "2700.00", company=False),                 # konto prywatne
            offer("15", "2600.00", currency="EUR"),                # inna waluta
            offer("16", "2650.00", stock=0),                       # brak sztuk
            offer("17", "2400.00"),                                # ponizej zakresu
            offer("18", "3700.00"),                                # powyzej zakresu
            offer("19", "3100.00", name="RX 7900 XT"),             # brak wymaganych slow
            offer("abc", "3000.00"),                               # dziwne id
            offer("20", "3200.00", delivery="0.00"),
            promoted=[offer("20", "3200.00", delivery="0.00")],    # duplikat
        )
        picked = apw.pick_offers(data, watch)
        self.assertEqual([o.id for o in picked], ["20", "11"])
        self.assertEqual(picked[0].price, Decimal("3200.00"))

    def test_delivery_breaks_ties(self):
        watch = make_watch()
        data = listing(offer("1", "3000.00", delivery="20.00"),
                       offer("2", "3000.00", delivery="0.00"),
                       offer("3", "3000.00"))
        self.assertEqual([o.id for o in apw.pick_offers(data, watch)], ["2", "1", "3"])

    def test_seller_allowlist(self):
        watch = make_watch(seller_logins=["Oficjalny"])
        data = listing(offer("1", "3000.00", login="ktos"), offer("2", "3300.00",
                                                                 login="oficjalny"))
        self.assertEqual([o.id for o in apw.pick_offers(data, watch)], ["2"])

    def test_malformed_response(self):
        watch = make_watch()
        self.assertEqual(apw.pick_offers({"items": None}, watch), [])
        self.assertEqual(apw.pick_offers({"items": {"regular": [None, 5, "x"]}}, watch), [])


class DecideTests(unittest.TestCase):
    def best(self, offer_id="1", price="3000.00"):
        return apw.Offer(offer_id, "t", Decimal(price), None, "s", True, False)

    def test_first_time_alerts(self):
        alert, state = apw.decide(self.best(), None)
        self.assertTrue(alert)
        self.assertEqual(state, {"offer_id": "1", "price": "3000.00"})

    def test_cheaper_alerts(self):
        self.assertTrue(apw.decide(self.best(price="2900.00"),
                                   {"offer_id": "1", "price": "3000.00"})[0])

    def test_same_offer_same_price_silent(self):
        prev = {"offer_id": "1", "price": "3000.00"}
        self.assertEqual(apw.decide(self.best(), prev), (False, prev))

    def test_new_link_same_price_alerts(self):
        alert, state = apw.decide(self.best(offer_id="2"), {"offer_id": "1", "price": "3000"})
        self.assertTrue(alert)
        self.assertEqual(state["offer_id"], "2")

    def test_more_expensive_updates_silently(self):
        alert, state = apw.decide(self.best(offer_id="2", price="3300.00"),
                                  {"offer_id": "1", "price": "3000.00"})
        self.assertFalse(alert)
        self.assertEqual(state, {"offer_id": "2", "price": "3300.00"})


class MessageTests(unittest.TestCase):
    def test_untrusted_title_cleaned(self):
        watch = make_watch()
        best = apw.Offer("123", "Karta `kod`\n@everyone [link](https://x)", Decimal("3489.00"),
                         Decimal("0.00"), "sklep`x", True, True)
        message = apw.format_message(watch, best, apw.ENVIRONMENTS["production"]["offer_url"])
        lines = message.split("\n")
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[1].count("`"), 2)
        self.assertIn("3489.00 zl, dostawa od 0.00 zl", lines[0])
        self.assertEqual(lines[3], "https://allegro.pl/oferta/123")

    def test_webhook_validation(self):
        apw.validate_webhook("https://discord.com/api/webhooks/1/abc")
        for bad in ("http://discord.com/api/webhooks/1/abc",
                    "https://discord.com.evil.example/api/webhooks/1/abc",
                    "https://example.com/api/webhooks/1/abc",
                    "https://discord.com/api/webhooks/1/abc def"):
            with self.assertRaises(ValueError):
                apw.validate_webhook(bad)

    def test_webhook_payload_blocks_mentions(self):
        with mock.patch.object(apw, "http_request", return_value=(204, b"")) as req, \
                mock.patch("builtins.print"):
            self.assertTrue(apw.notify("@everyone", "https://discord.com/api/webhooks/1/a"))
        payload = json.loads(req.call_args.kwargs["data"])
        self.assertEqual(payload["allowed_mentions"], {"parse": []})


class HttpTests(unittest.TestCase):
    def test_user_agent_matches_registration(self):
        self.assertEqual(apw.USER_AGENT,
                         "MKBOOST/1.0.0 (+https://github.com/userofpi/allegro-price-watch)")

    def test_rejects_plain_http_and_foreign_hosts(self):
        hosts = frozenset({"api.allegro.pl"})
        for url in ("http://api.allegro.pl/offers/listing",
                    "https://evil.example/offers/listing",
                    "https://api.allegro.pl.evil.example/x"):
            with self.assertRaises(ValueError):
                apw.http_request("GET", url, allowed_hosts=hosts)

    def test_client_retries_once_after_401(self):
        client = apw.AllegroClient("id", "secret")
        token = (200, json.dumps({"access_token": "t", "expires_in": 43199}).encode())
        responses = [token, (401, b""), token, (200, b'{"items": {}}')]
        with mock.patch.object(apw, "http_request", side_effect=responses) as req:
            self.assertEqual(client.search([("phrase", "x")]), {"items": {}})
        self.assertEqual(req.call_count, 4)

    def test_client_403_explains_verification(self):
        client = apw.AllegroClient("id", "secret")
        token = (200, json.dumps({"access_token": "t", "expires_in": 43199}).encode())
        with mock.patch.object(apw, "http_request", side_effect=[token, (403, b"{}")]), \
                self.assertRaisesRegex(apw.ApiError, "weryfikacji"):
            client.search([("phrase", "x")])

    def test_client_429_is_transient(self):
        client = apw.AllegroClient("id", "secret")
        token = (200, json.dumps({"access_token": "t", "expires_in": 43199}).encode())
        with mock.patch.object(apw, "http_request", side_effect=[token, (429, b"")]), \
                self.assertRaises(apw.TransientError) as ctx:
            client.search([("phrase", "x")])
        self.assertEqual(ctx.exception.status, 429)

    def test_token_uses_basic_auth_and_form_body(self):
        client = apw.AllegroClient("id", "secret")
        token = (200, json.dumps({"access_token": "t", "expires_in": 43199}).encode())
        with mock.patch.object(apw, "http_request", side_effect=[token, (200, b"{}")]) as req:
            client.search([("phrase", "x")])
        first = req.call_args_list[0]
        self.assertEqual(first.args[:2], ("POST", "https://allegro.pl/auth/oauth/token"))
        self.assertEqual(first.kwargs["data"], b"grant_type=client_credentials")
        self.assertEqual(first.kwargs["headers"]["Authorization"], "Basic aWQ6c2VjcmV0")


class CycleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"
        self.client = mock.Mock(offer_url="https://allegro.pl/oferta/{id}")
        self.client.search.return_value = listing(offer("1", "3000.00"))
        self.watch = make_watch()

    def tearDown(self):
        self.tmp.cleanup()

    def test_state_written_only_after_delivery(self):
        with mock.patch.object(apw, "notify", return_value=False):
            apw.run_cycle(self.client, [self.watch], self.state, "")
        self.assertFalse(self.state.exists())
        with mock.patch.object(apw, "notify", return_value=True) as sent:
            apw.run_cycle(self.client, [self.watch], self.state, "")
            apw.run_cycle(self.client, [self.watch], self.state, "")
        self.assertEqual(sent.call_count, 1)
        self.assertEqual(json.loads(self.state.read_text())["karta"]["price"], "3000.00")
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(self.state.stat().st_mode), 0o600)

    def test_dry_run_writes_nothing(self):
        with mock.patch.object(apw, "notify") as sent, mock.patch("builtins.print"):
            apw.run_cycle(self.client, [self.watch], self.state, "", dry_run=True)
        sent.assert_not_called()
        self.assertFalse(self.state.exists())

    def test_429_reported_as_throttled(self):
        self.client.search.side_effect = apw.TransientError("listing: HTTP 429", 429)
        with mock.patch.object(apw, "log"):
            self.assertTrue(apw.run_cycle(self.client, [self.watch], self.state, ""))


if __name__ == "__main__":
    unittest.main()
