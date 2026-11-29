#!/usr/bin/env python3
"""allegro-price-watch: alert o najtanszej ofercie sprzetu z oficjalnego REST API Allegro.

Skrypt tylko CZYTA publiczne oferty (GET /offers/listing) tokenem aplikacji
(client_credentials). Nie kupuje, nie dodaje do koszyka, nie loguje sie na konto
uzytkownika i nie pobiera stron allegro.pl.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

__version__ = "1.0.0"

ENVIRONMENTS = {
    "production": {
        "token_url": "https://allegro.pl/auth/oauth/token",
        "api": "https://api.allegro.pl",
        "offer_url": "https://allegro.pl/oferta/{id}",
    },
    "sandbox": {
        "token_url": "https://allegro.pl.allegrosandbox.pl/auth/oauth/token",
        "api": "https://api.allegro.pl.allegrosandbox.pl",
        "offer_url": "https://allegro.pl.allegrosandbox.pl/oferta/{id}",
    },
}
ACCEPT = "application/vnd.allegro.public.v1+json"
WEBHOOK_PREFIX = "https://discord.com/api/webhooks/"
# Identyfikator aplikacji zgloszony w Allegro; wysylany w kazdym zapytaniu.
USER_AGENT = f"MKBOOST/{__version__} (+https://github.com/userofpi/allegro-price-watch)"
TIMEOUT_S = 20
MAX_BYTES = 5_000_000
MIN_INTERVAL_S = 60
DEFAULT_INTERVAL_S = 300
THROTTLED_INTERVAL_S = 900
TRANSIENT_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})
# Parametry, ktore ustawia skrypt; w `filters` nie wolno ich nadpisac.
RESERVED_PARAMS = frozenset({
    "phrase", "sort", "limit", "offset", "fallback", "price.from", "price.to",
    "category.id", "include", "searchMode",
})
WATCH_KEYS = frozenset({
    "name", "phrase", "price_min", "price_max", "category_id", "require_words",
    "exclude_words", "filters", "seller_logins", "require_company", "require_super_seller",
})
TITLE_MAX = 150


class TransientError(Exception):
    """Chwilowy problem (timeout, 429, 5xx): sprobujemy w nastepnym cyklu."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class ApiError(Exception):
    """Trwaly blad (np. 403 bez weryfikacji aplikacji, 400 zle parametry)."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Zadnych przekierowan: adres koncowy = adres zadany."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), message, file=sys.stderr, flush=True)


def http_request(method: str, url: str, *, allowed_hosts: frozenset[str],
                 headers: dict[str, str] | None = None,
                 data: bytes | None = None) -> tuple[int, bytes]:
    """HTTPS tylko do przypietych hostow, bez przekierowan, z limitem czasu i rozmiaru."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in allowed_hosts:
        raise ValueError(f"niedozwolony adres: {parts.scheme}://{parts.hostname}")
    request = urllib.request.Request(
        url, data=data, method=method, headers={"User-Agent": USER_AGENT, **(headers or {})})
    try:
        with _OPENER.open(request, timeout=TIMEOUT_S) as response:
            status, body = response.status, response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as err:
        status, body = err.code, (err.read(MAX_BYTES + 1) if err.fp else b"")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
        raise TransientError(f"brak polaczenia ({type(err).__name__})") from None
    if len(body) > MAX_BYTES:
        raise ApiError("odpowiedz przekracza limit rozmiaru")
    return status, body


def _error_code(body: bytes) -> str:
    """Sam kod bledu z odpowiedzi Allegro, bez reszty tresci."""
    try:
        data = json.loads(body)
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    errors = data.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        return str(errors[0].get("code") or "")[:60]
    return str(data.get("error") or "")[:60]


class AllegroClient:
    """Token aplikacji (client_credentials) + wyszukiwanie ofert. Nic poza tym."""

    def __init__(self, client_id: str, client_secret: str, env: str = "production") -> None:
        if env not in ENVIRONMENTS:
            raise ValueError(f"ALLEGRO_ENV musi byc jednym z: {', '.join(ENVIRONMENTS)}")
        cfg = ENVIRONMENTS[env]
        self.token_url = cfg["token_url"]
        self.api = cfg["api"]
        self.offer_url = cfg["offer_url"]
        self.hosts = frozenset({urllib.parse.urlsplit(self.token_url).hostname,
                                urllib.parse.urlsplit(self.api).hostname})
        self._basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode("ascii")
        self._token: str | None = None
        self._expires_at = 0.0

    def _fetch_token(self) -> None:
        status, body = http_request(
            "POST", self.token_url, allowed_hosts=self.hosts,
            headers={"Authorization": f"Basic {self._basic}",
                     "Content-Type": "application/x-www-form-urlencoded"},
            data=b"grant_type=client_credentials")
        if status in TRANSIENT_STATUSES:
            raise TransientError(f"token: HTTP {status}", status)
        if status != 200:
            raise ApiError(f"token: HTTP {status} {_error_code(body)}".strip())
        try:
            data = json.loads(body)
            token = str(data["access_token"])
            ttl = int(data.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError):
            raise ApiError("token: nieoczekiwana odpowiedz") from None
        self._token = token
        self._expires_at = time.monotonic() + max(ttl - 60, 60)

    def search(self, params: list[tuple[str, str]]) -> dict:
        url = f"{self.api}/offers/listing?{urllib.parse.urlencode(params)}"
        status, body = 0, b""
        for attempt in (1, 2):
            if self._token is None or time.monotonic() >= self._expires_at:
                self._fetch_token()
            status, body = http_request(
                "GET", url, allowed_hosts=self.hosts,
                headers={"Authorization": f"Bearer {self._token}", "Accept": ACCEPT,
                         "Accept-Language": "pl-PL"})
            if status == 401 and attempt == 1:
                self._token = None  # token wygasl albo zostal uniewazniony: jeden nowy
                continue
            break
        if status == 200:
            try:
                data = json.loads(body)
            except ValueError:
                raise ApiError("listing: odpowiedz nie jest JSON-em") from None
            if not isinstance(data, dict):
                raise ApiError("listing: nieoczekiwana odpowiedz")
            return data
        if status in TRANSIENT_STATUSES:
            raise TransientError(f"listing: HTTP {status}", status)
        if status == 403:
            raise ApiError("listing: HTTP 403, aplikacja nie ma dostepu do GET /offers/listing "
                           "(dostep wymaga weryfikacji aplikacji przez Allegro)")
        raise ApiError(f"listing: HTTP {status} {_error_code(body)}".strip())


@dataclass(frozen=True)
class Watch:
    name: str
    phrase: str
    price_min: Decimal
    price_max: Decimal
    category_id: str = ""
    require_words: tuple[str, ...] = ()
    exclude_words: tuple[str, ...] = ()
    filters: tuple[tuple[str, str], ...] = ()
    seller_logins: tuple[str, ...] = ()
    require_company: bool = False
    require_super_seller: bool = False


@dataclass(frozen=True)
class Offer:
    id: str
    title: str
    price: Decimal
    delivery_from: Decimal | None
    seller_login: str
    company: bool
    super_seller: bool


def _decimal(value: object, what: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{what}: oczekiwano liczby")
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError(f"{what}: oczekiwano liczby") from None
    if not number.is_finite() or number < 0:
        raise ValueError(f"{what}: oczekiwano liczby nieujemnej")
    return number


def _words(value: object, what: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{what}: oczekiwano listy napisow")
    return tuple(v.strip().lower() for v in value if v.strip())


def _flag(value: object, what: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{what}: oczekiwano true albo false")
    return value


def parse_watch(raw: object) -> Watch:
    if not isinstance(raw, dict):
        raise ValueError("[[watch]]: oczekiwano tabeli")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("[[watch]]: brak name")
    unknown = set(raw) - WATCH_KEYS
    if unknown:
        raise ValueError(f"{name}: nieznane klucze {sorted(unknown)}")
    phrase = str(raw.get("phrase") or "").strip()
    if not phrase:
        raise ValueError(f"{name}: brak phrase")
    if "price_max" not in raw:
        raise ValueError(f"{name}: brak price_max")
    price_min = _decimal(raw.get("price_min", 0), f"{name}: price_min")
    price_max = _decimal(raw["price_max"], f"{name}: price_max")
    if price_max < price_min:
        raise ValueError(f"{name}: price_max mniejsze niz price_min")
    filters = raw.get("filters") or {}
    if not isinstance(filters, dict):
        raise ValueError(f"{name}: filters musi byc tabela")
    for key, value in filters.items():
        if key in RESERVED_PARAMS:
            raise ValueError(f"{name}: parametru {key} nie ustawia sie w filters")
        if not isinstance(value, str):
            raise ValueError(f"{name}: wartosc filtra {key} musi byc napisem")
    return Watch(
        name=name,
        phrase=phrase,
        price_min=price_min,
        price_max=price_max,
        category_id=str(raw.get("category_id") or "").strip(),
        require_words=_words(raw.get("require_words"), f"{name}: require_words"),
        exclude_words=_words(raw.get("exclude_words"), f"{name}: exclude_words"),
        filters=tuple(sorted(filters.items())),
        seller_logins=_words(raw.get("seller_logins"), f"{name}: seller_logins"),
        require_company=_flag(raw.get("require_company", False), f"{name}: require_company"),
        require_super_seller=_flag(raw.get("require_super_seller", False),
                                   f"{name}: require_super_seller"),
    )


def load_config(path: Path) -> tuple[int, list[Watch]]:
    with path.open("rb") as fh:
        cfg = tomllib.load(fh)
    interval = cfg.get("interval_seconds", DEFAULT_INTERVAL_S)
    if isinstance(interval, bool) or not isinstance(interval, int) or interval < MIN_INTERVAL_S:
        raise ValueError(f"interval_seconds: liczba calkowita, co najmniej {MIN_INTERVAL_S}")
    watches = [parse_watch(raw) for raw in cfg.get("watch", [])]
    if not watches:
        raise ValueError("brak sekcji [[watch]]")
    names = [w.name for w in watches]
    if len(set(names)) != len(names):
        raise ValueError("nazwy [[watch]] musza byc unikalne")
    return interval, watches


def build_params(watch: Watch) -> list[tuple[str, str]]:
    params = [
        ("phrase", watch.phrase),
        ("sort", "+price"),
        ("limit", "60"),
        ("fallback", "false"),
        ("price.from", f"{watch.price_min:f}"),
        ("price.to", f"{watch.price_max:f}"),
    ]
    if watch.category_id:
        params.append(("category.id", watch.category_id))
    params.extend(watch.filters)
    return params


def _amount(obj: object) -> Decimal | None:
    if not isinstance(obj, dict) or obj.get("currency", "PLN") != "PLN":
        return None
    try:
        number = Decimal(str(obj.get("amount")))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


def _raw_offers(data: dict) -> list[dict]:
    items = data.get("items")
    if not isinstance(items, dict):
        return []
    offers: list[dict] = []
    for key in ("promoted", "regular"):
        group = items.get(key)
        if isinstance(group, list):
            offers.extend(o for o in group if isinstance(o, dict))
    return offers


def pick_offers(data: dict, watch: Watch) -> list[Offer]:
    """Oferty spelniajace warunki, od najtanszej. Zakres ceny sprawdzamy tez lokalnie."""
    seen: set[str] = set()
    picked: list[Offer] = []
    for raw in _raw_offers(data):
        offer_id = str(raw.get("id") or "")
        if not offer_id.isdigit() or offer_id in seen:
            continue
        seen.add(offer_id)
        selling = raw.get("sellingMode") or {}
        if not isinstance(selling, dict) or selling.get("format") != "BUY_NOW":
            continue
        price = _amount(selling.get("price"))
        if price is None or not watch.price_min <= price <= watch.price_max:
            continue
        stock = raw.get("stock") or {}
        available = stock.get("available") if isinstance(stock, dict) else None
        if isinstance(available, int) and available < 1:
            continue
        title = str(raw.get("name") or "")
        lowered = title.lower()
        if any(word not in lowered for word in watch.require_words):
            continue
        if any(word in lowered for word in watch.exclude_words):
            continue
        seller = raw.get("seller") or {}
        if not isinstance(seller, dict):
            seller = {}
        login = str(seller.get("login") or "")
        company = seller.get("company") is True
        super_seller = seller.get("superSeller") is True
        if watch.seller_logins and login.lower() not in watch.seller_logins:
            continue
        if watch.require_company and not company:
            continue
        if watch.require_super_seller and not super_seller:
            continue
        delivery = raw.get("delivery") or {}
        delivery_from = _amount(delivery.get("lowestPrice")) if isinstance(delivery, dict) else None
        picked.append(Offer(offer_id, title, price, delivery_from, login, company, super_seller))
    picked.sort(key=lambda o: (o.price,
                               o.delivery_from if o.delivery_from is not None
                               else Decimal("Infinity"),
                               o.id))
    return picked


def decide(best: Offer, previous: dict | None) -> tuple[bool, dict]:
    """(czy wyslac alert, nowy stan) dla najtanszej oferty wzgledem poprzedniego stanu."""
    new_state = {"offer_id": best.id, "price": f"{best.price:f}"}
    if not isinstance(previous, dict):
        return True, new_state
    try:
        previous_price = Decimal(str(previous.get("price")))
    except InvalidOperation:
        return True, new_state
    if not previous_price.is_finite() or best.price < previous_price:
        return True, new_state
    if best.price > previous_price:
        # Najtansza oferta podrozala albo zniknela: podnosimy prog po cichu, zeby
        # nastepny spadek ceny znow dal alert.
        return False, new_state
    if best.id != previous.get("offer_id"):
        return True, new_state  # ta sama cena pod nowym linkiem
    return False, previous


def _clean(text: str, limit: int) -> str:
    """Tekst z ogloszenia jest niezaufany: bez znakow sterujacych i znacznikow kodu."""
    text = "".join(ch if ch.isprintable() else " " for ch in text).replace("`", "'")
    return " ".join(text.split())[:limit]


def format_message(watch: Watch, offer: Offer, offer_url: str) -> str:
    delivery = (f", dostawa od {offer.delivery_from:f} zl"
                if offer.delivery_from is not None else "")
    flags = ["firma" if offer.company else "konto prywatne"]
    if offer.super_seller:
        flags.append("Super Sprzedawca")
    return (f"{_clean(watch.name, 80)}: najtansza oferta {offer.price:f} zl{delivery}\n"
            f"`{_clean(offer.title, TITLE_MAX)}`\n"
            f"sprzedawca `{_clean(offer.seller_login, 60)}` ({', '.join(flags)})\n"
            f"{offer_url.format(id=offer.id)}")


def validate_webhook(url: str) -> str:
    if not url.startswith(WEBHOOK_PREFIX) or any(ch.isspace() for ch in url):
        raise ValueError(f"DISCORD_WEBHOOK_URL musi zaczynac sie od {WEBHOOK_PREFIX}")
    return url


def notify(message: str, webhook: str) -> bool:
    """True dopiero po potwierdzonej dostawie (bez webhooka: wypisanie na stdout)."""
    print(message, flush=True)
    if not webhook:
        return True
    payload = json.dumps({"content": message[:1900],
                          "allowed_mentions": {"parse": []}}).encode()
    try:
        status, _ = http_request("POST", webhook, allowed_hosts=frozenset({"discord.com"}),
                                 headers={"Content-Type": "application/json"}, data=payload)
    except (TransientError, ApiError) as err:
        log(f"Discord: nie wyslano ({err})")
        return False
    if status in (200, 204):
        return True
    log(f"Discord: HTTP {status}")
    return False


def load_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as err:
        log(f"Stan {path} nieczytelny ({type(err).__name__}), zaczynam od zera")
        return {}
    return data if isinstance(data, dict) else {}


def save_state(path: Path, state: dict) -> None:
    """Zapis atomowy, plik tylko dla wlasciciela (0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".state-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=1, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def run_cycle(client: AllegroClient, watches: list[Watch], state_path: Path,
              webhook: str, dry_run: bool = False) -> bool:
    """Jeden przebieg po wszystkich [[watch]]. Zwraca True, gdy API zwrocilo 429."""
    state = load_state(state_path)
    throttled = False
    for watch in watches:
        try:
            data = client.search(build_params(watch))
        except TransientError as err:
            throttled |= err.status == 429
            log(f"{watch.name}: chwilowy blad, sprobuje w nastepnym cyklu ({err})")
            continue
        except ApiError as err:
            log(f"{watch.name}: {err}")
            continue
        offers = pick_offers(data, watch)
        if not offers:
            log(f"{watch.name}: brak ofert spelniajacych warunki")
            continue
        best = offers[0]
        alert, new_state = decide(best, state.get(watch.name))
        if not alert and new_state == state.get(watch.name):
            log(f"{watch.name}: bez zmian ({best.price:f} zl)")
            continue
        if alert:
            message = format_message(watch, best, client.offer_url)
            if dry_run:
                print(message, flush=True)
                continue
            if not notify(message, webhook):
                continue  # stan zapisujemy dopiero po dostawie
        if not dry_run:
            state[watch.name] = new_state
            save_state(state_path, state)
    return throttled


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Alert o najtanszej ofercie z oficjalnego REST API Allegro (bez kupowania).")
    parser.add_argument("--config", default="config.toml", help="plik konfiguracji (TOML)")
    parser.add_argument("--state", default="state.json", help="plik stanu (ostatnie alerty)")
    parser.add_argument("--once", action="store_true", help="jeden przebieg i koniec")
    parser.add_argument("--dry-run", action="store_true",
                        help="tylko wypisz wynik: bez Discorda i bez zapisu stanu")
    args = parser.parse_args(argv)

    client_id = os.environ.get("ALLEGRO_CLIENT_ID", "").strip()
    client_secret = os.environ.get("ALLEGRO_CLIENT_SECRET", "").strip()
    if not client_id or not client_secret:
        log("Ustaw zmienne ALLEGRO_CLIENT_ID i ALLEGRO_CLIENT_SECRET")
        return 2
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    try:
        interval, watches = load_config(Path(args.config))
        if webhook:
            validate_webhook(webhook)
        client = AllegroClient(client_id, client_secret,
                               os.environ.get("ALLEGRO_ENV", "production").strip())
    except (OSError, ValueError) as err:
        log(f"Blad konfiguracji: {err}")
        return 2

    try:
        while True:
            throttled = run_cycle(client, watches, Path(args.state), webhook, args.dry_run)
            if args.once:
                return 0
            time.sleep(max(interval, THROTTLED_INTERVAL_S) if throttled else interval)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
