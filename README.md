# allegro-price-watch

Prosty skrypt, który pilnuje ceny konkretnego sprzętu na Allegro i wysyła powiadomienie, gdy
pojawi się najtańsza oferta w zadanym przedziale cenowym. Korzysta wyłącznie z oficjalnego
[REST API Allegro](https://developer.allegro.pl/documentation).

**Skrypt niczego nie kupuje.** Nie dodaje do koszyka, nie loguje się na konto użytkownika, nie
korzysta z metod płatności i nie pobiera stron allegro.pl. Wysyła link do oferty, a decyzję
o zakupie podejmuje człowiek.

Projekt niezależny, niezwiązany z Allegro.pl sp. z o.o.

## Po co

Przy promocjach dobra oferta znika w kilka minut. Gdy sprzedana oferta wraca, sprzedawca może ją
wznowić pod tym samym numerem albo wystawić nową z nowym linkiem. Skrypt nie śledzi jednego
linku, tylko szuka po frazie i zawsze zgłasza najtańszą ofertę spełniającą warunki, więc nowy
link w tej samej albo niższej cenie też daje powiadomienie.

## Jak działa

1. Pobiera token aplikacji (OAuth 2.0 `client_credentials`) z `POST https://allegro.pl/auth/oauth/token`.
   Token jest trzymany w pamięci i odnawiany dopiero tuż przed wygaśnięciem.
2. Co `interval_seconds` (domyślnie 300 s, minimum 60 s) wykonuje dla każdego obserwowanego
   produktu jedno zapytanie `GET https://api.allegro.pl/offers/listing` z parametrami:
   `phrase`, `sort=+price`, `limit=60`, `fallback=false`, `price.from`, `price.to`
   oraz opcjonalnie `category.id` i filtry kategorii (np. stan: nowe).
3. Lokalnie odrzuca oferty, które nie spełniają warunków: licytacje, inna waluta, brak sztuk,
   cena poza zakresem, brak wymaganych słów w tytule, słowa wykluczone, sprzedawca spoza listy,
   konto prywatne (gdy wymagana firma), brak statusu Super Sprzedawcy (gdy wymagany).
4. Bierze najtańszą pozostałą ofertę. Przy równej cenie wygrywa tańsza dostawa.
5. Wysyła powiadomienie, gdy:
   - to pierwsza znaleziona oferta,
   - cena spadła,
   - w tej samej cenie pojawił się nowy link.

   Gdy najtańsza oferta podrożała albo zniknęła, skrypt po cichu podnosi próg, żeby następny
   spadek znowu dał powiadomienie.
6. Powiadomienie trafia na standardowe wyjście, a opcjonalnie na Discorda przez webhook.
   Stan zapisuje dopiero po potwierdzonej dostawie powiadomienia, więc nieudana wysyłka nie
   gubi alertu.

Przykład powiadomienia:

```
RX 9070 XT Pulse: najtansza oferta 3489.00 zl, dostawa od 0.00 zl
`Karta graficzna Sapphire Radeon RX 9070 XT Pulse 16 GB`
sprzedawca `przykladowy-sklep` (firma, Super Sprzedawca)
https://allegro.pl/oferta/1234567890
```

## Wykorzystanie API Allegro

| | |
|---|---|
| Zasoby | `POST /auth/oauth/token` (client_credentials), `GET /offers/listing` |
| User-Agent | `MKBOOST/1.0.0 (+https://github.com/userofpi/allegro-price-watch)` w każdym zapytaniu |
| Typ tokenu | token aplikacji (`bearer-token-for-application`); brak dostępu do danych żadnego konta |
| Częstotliwość | 1 zapytanie na obserwowany produkt na cykl; domyślnie co 5 min, czyli 288 zapytań na dobę na produkt |
| Ograniczenia ruchu | minimum 60 s między cyklami; po HTTP 429 przerwa co najmniej 15 min; jeden nowy token po HTTP 401 |
| Paginacja | brak: jedna strona wyników (60 ofert), posortowana od najtańszej |
| Przechowywane dane | lokalny plik `state.json`: nazwa obserwacji, numer oferty i cena ostatniego powiadomienia |
| Dane osobowe | żadne; login sprzedawcy pojawia się tylko w treści powiadomienia i nie jest zapisywany |
| Udostępnianie danych | brak; nic nie jest publikowane ani przekazywane dalej |
| Zastosowanie | prywatne, niekomercyjne powiadomienia dla jednej osoby |

Zasób `GET /offers/listing` jest
[dostępny tylko dla zweryfikowanych aplikacji](https://developer.allegro.pl/docs/offers-listing).
Bez weryfikacji API zwraca HTTP 403, a skrypt mówi to wprost w komunikacie.

## Wymagania

- Python 3.11 lub nowszy, bez dodatkowych bibliotek
- aplikacja zarejestrowana w [apps.developer.allegro.pl](https://apps.developer.allegro.pl)
  (wymaga konta Allegro z włączonym logowaniem dwuetapowym)
- weryfikacja aplikacji przez Allegro dla zasobu `GET /offers/listing`
- opcjonalnie: webhook kanału Discord

Do testów służy środowisko testowe Allegro (`ALLEGRO_ENV=sandbox`) z osobną aplikacją założoną
w [apps.developer.allegro.pl.allegrosandbox.pl](https://apps.developer.allegro.pl.allegrosandbox.pl).

## Instalacja i uruchomienie

```bash
git clone https://github.com/userofpi/allegro-price-watch.git
cd allegro-price-watch
cp config.example.toml config.toml   # dopasuj fraze, przedzial cenowy i filtry

export ALLEGRO_CLIENT_ID="..."
export ALLEGRO_CLIENT_SECRET="..."
export DISCORD_WEBHOOK_URL="https://discord.com/api/webhooks/..."   # opcjonalnie
# export ALLEGRO_ENV=sandbox                                          # srodowisko testowe

python3 allegro_price_watch.py --once --dry-run   # jeden przebieg, tylko wypisanie
python3 allegro_price_watch.py                    # praca ciagla
```

Opcje:

| Opcja | Znaczenie |
|---|---|
| `--config PLIK` | plik konfiguracji (domyślnie `config.toml`) |
| `--state PLIK` | plik stanu (domyślnie `state.json`) |
| `--once` | jeden przebieg i koniec, np. z crona |
| `--dry-run` | tylko wypisz wynik: bez Discorda i bez zapisu stanu |

## Konfiguracja

Pełny przykład z komentarzami: [`config.example.toml`](config.example.toml).

| Klucz w `[[watch]]` | Znaczenie |
|---|---|
| `name` | nazwa obserwacji (unikalna) |
| `phrase` | fraza wyszukiwania |
| `price_min`, `price_max` | przedział ceny w PLN (zakres jest sprawdzany też lokalnie) |
| `require_words` | słowa, które muszą być w tytule |
| `exclude_words` | słowa, których nie może być w tytule |
| `require_company` | tylko sprzedawcy-firmy |
| `require_super_seller` | tylko Super Sprzedawcy |
| `seller_logins` | tylko wymienieni sprzedawcy |
| `category_id` | id kategorii Allegro |
| `[watch.filters]` | dodatkowe filtry API danej kategorii, np. `"parameter.11323" = "11323_1"` (stan: nowe) |

Nieznany klucz w `[[watch]]` przerywa start, żeby literówka nie wyłączyła filtra po cichu.
Parametrów ustawianych przez skrypt (`phrase`, `sort`, `price.from`, `price.to` i podobnych)
nie da się nadpisać w `filters`.

## Bezpieczeństwo

- Sekrety (`ALLEGRO_CLIENT_SECRET`, adres webhooka) są tylko w zmiennych środowiskowych.
  Nie trafiają do konfiguracji, pliku stanu ani dziennika.
- Połączenia tylko po HTTPS i tylko do przypiętych hostów: `allegro.pl`, `api.allegro.pl`
  (albo ich odpowiedniki w środowisku testowym) i `discord.com`. Przekierowania są wyłączone.
  Każde zapytanie ma limit czasu i limit wielkości odpowiedzi.
- Tytuły ofert i loginy sprzedawców to tekst niezaufany. Są oczyszczane ze znaków sterujących
  i wstawiane jako kod. Webhook wysyła `allowed_mentions: {"parse": []}`, więc treść oferty
  nie może nikogo oznaczyć na Discordzie.
- Plik stanu jest zapisywany atomowo z uprawnieniami 0600.
- Skrypt nie ma kodu do logowania na konto, koszyka ani płatności, więc nie da się nim kupić
  przez pomyłkę.

## Ograniczenia

- Powiadomienie nie gwarantuje, że oferta będzie jeszcze dostępna w chwili kliknięcia.
- Filtry parametrów (`parameter.*`) zależą od kategorii. Ich identyfikatory i wartości zwraca
  pole `filters` w odpowiedzi API.
- Skrypt sprawdza tylko pierwszą stronę wyników (60 najtańszych ofert w przedziale), co przy
  wąskiej frazie i zakresie ceny w zupełności wystarcza.
- Ocena sprzedawcy opiera się na polach dostępnych w wynikach wyszukiwania (`company`,
  `superSeller`, login). Procent poleceń wymaga tokenu użytkownika i świadomie nie jest używany.

## Testy

```bash
python3 -m unittest discover -s tests
```

Testy nie łączą się z siecią.

## Licencja

[MIT](LICENSE)
