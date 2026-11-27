# Monitor — PC Monitor

Dashboard w przeglądarce: **pobór mocy na żywo**, **temperatura i obciążenie CPU/GPU** oraz **licznik energii i kosztów** (dziś / wczoraj / tydzień / miesiąc / prognoza miesiąca / rok). Można go też **odpytywać i oglądać z innego komputera w sieci LAN**.

- Python 3.9+ (tylko biblioteka standardowa, nic nie trzeba instalować przez `pip`)
- jeden plik serwera `pcmon.py` i jeden plik `static/index.html`, działa bez internetu
- dane zapisywane lokalnie w `data/energy.sqlite3` (minuta po minucie)

## Skąd biorą się dane

| Dane | Windows | Linux |
|---|---|---|
| Temp. / moc / obciążenie CPU | [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor) (Remote Web Server) | RAPL (`/sys/class/powercap`, wymaga root) + hwmon (`k10temp`, `coretemp`) |
| GPU NVIDIA | LibreHardwareMonitor lub `nvidia-smi` | `nvidia-smi` |
| GPU AMD | LibreHardwareMonitor | hwmon `amdgpu` |
| Obciążenie CPU (awaryjnie) | `GetSystemTimes` | `/proc/stat` |
| Rzeczywisty pobór z gniazdka (opcja) | gniazdko Shelly (Gen1 / Gen2+) | gniazdko Shelly |

> **Pobór „szacunek”** = (moc CPU + moc GPU + reszta zestawu) ÷ sprawność zasilacza (+ monitor, jeśli ustawisz).
> Żaden program nie zmierzy dokładnie poboru z gniazdka — czujniki widzą tylko CPU i GPU. Dokładny wynik daje miernik w gniazdku (np. Shelly Plug) — wtedy aplikacja liczy energię z pomiaru.

## Instalacja automatyczna (Windows) — zalecana

1. Pobierz projekt (GitHub → **Code → Download ZIP**) i rozpakuj.
2. Kliknij dwukrotnie **`INSTALUJ.bat`** i potwierdź okno UAC.
3. Na koniec w ⚙ Ustawieniach dashboardu wpisz **cenę za kWh** (brutto, z dystrybucją — z faktury).

Instalator sam:

| Krok | Szczegóły |
|---|---|
| Python | instaluje Python 3.13 przez `winget`, jeśli nie ma Pythona ≥ 3.9 |
| LibreHardwareMonitor | pobiera najnowsze wydanie z GitHub (awaryjnie `winget`) do `%LOCALAPPDATA%\PCMonitor\LibreHardwareMonitor` i włącza Remote Web Server (tylko `127.0.0.1:8085`), start zminimalizowany do zasobnika |
| Aplikacja | kopiuje do `%LOCALAPPDATA%\PCMonitor\app` |
| Autostart | zadania w Harmonogramie: LHM z uprawnieniami administratora (bez okna UAC), serwer bez okna (`pythonw`) |
| Zapora | port 8787, tylko profil prywatny i lokalna podsieć; jeśli sieć jest „Publiczna”, pyta czy zmienić |
| Skrót z ikoną | **„PC Monitor”** na pulpicie i w menu Start — jedno kliknięcie uruchamia LHM i serwer (jeśli nie działają) i otwiera dashboard, bez okna konsoli |
| Na pulpicie | dodatkowo plik z linkiem + tokenem do dostępu z innego komputera |

**Pobór obok zegara / baterii:** po starcie serwera przy zegarze pojawia się ikona z bieżącym poborem w W (liczba). Najechanie myszą: temperatury, obciążenie i dzisiejsze zużycie; podwójny klik: dashboard; prawy klik: **Zatrzymaj PC Monitor**. Windows 11 chowa nowe ikony pod strzałką **^** — żeby była zawsze widoczna: *Ustawienia → Personalizacja → Pasek zadań → Inne ikony zasobnika systemowego* → włącz pozycję PC Monitor / Windows PowerShell (albo przeciągnij ikonę spod strzałki na pasek).

**Działanie ciągłe i zamykanie:** program startuje po zalogowaniu do Windows i monitoruje do wyłączenia komputera. Zamknięty ręcznie (ikona przy zegarze → *Zatrzymaj PC Monitor* albo ⚙ Ustawienia → *Zatrzymaj PC Monitor*) **pozostaje zamknięty** — nic go samo nie wskrzesza; wraca po następnym zalogowaniu albo po kliknięciu ikony PC Monitor. Druga kopia programu nie wystartuje (port zajęty), więc energia nigdy nie liczy się podwójnie.

**Ikona na pasku zadań:** Windows nie pozwala programom przypinać się samodzielnie ([Microsoft Learn](https://learn.microsoft.com/windows/configuration/taskbar/pinned-apps)), więc zrób to raz ręcznie: **Start → wpisz „PC Monitor” → prawy klik → Przypnij do paska zadań**.

Instalacja bez dostępu z sieci: `powershell -ExecutionPolicy Bypass -File install.ps1 -LocalOnly`.
Deinstalacja: **`ODINSTALUJ.bat`** (pyta, czy usunąć historię).

## Aktualizacja

Pobierz nową wersję (Download ZIP), rozpakuj i uruchom **`INSTALUJ.bat`** jeszcze raz. Instalator zatrzyma starą wersję, podmieni pliki i uruchomi nową — **historia zużycia, ustawienia i token zostają** (`%LOCALAPPDATA%\PCMonitor\app\data`). Z gitem: `git pull`, potem `INSTALUJ.bat`.

## Uruchomienie ręczne (bez instalatora)

1. Zainstaluj Pythona 3 z python.org (zaznacz „Add python.exe to PATH”).
2. Pobierz i uruchom **LibreHardwareMonitor jako administrator** → `Options` → `Remote Web Server` → `Run` (port 8085).
3. Uruchom `start.bat` → otworzy się `http://127.0.0.1:8787`.
4. W **⚙ Ustawienia** wpisz swoją **cenę za kWh** i ewentualnie popraw „resztę zestawu” oraz sprawność zasilacza.

Tryb testowy bez czujników: `python pcmon.py --demo`.

## Monitorowanie z innego komputera

**Na komputerze monitorowanym** uruchom `start-remote.bat` (albo `python pcmon.py --remote`). W konsoli zobaczysz np.:

```
Dostęp z innego komputera w sieci (otwórz w przeglądarce):
   http://192.168.1.20:8787/?token=Abc123xyz
Token: Abc123xyz    (nowy: --new-token)
Konsola: python pcmon.py --query http://192.168.1.20:8787 --token Abc123xyz
```

Za pierwszym razem odblokuj port w zaporze Windows (PowerShell jako administrator; tylko sieć prywatna i lokalna podsieć):

```powershell
New-NetFirewallRule -DisplayName "PC Monitor 8787" -Direction Inbound -Protocol TCP -LocalPort 8787 -Action Allow -Profile Private -RemoteAddress LocalSubnet
```

**Na drugim komputerze** masz trzy sposoby:

| Sposób | Co trzeba mieć | Jak |
|---|---|---|
| Sama przeglądarka | nic | otwórz link `http://IP:8787/?token=...` (token zapamięta się, zniknie z paska adresu) |
| Własny dashboard z przełącznikiem komputerów | PC Monitor uruchomiony także tutaj | w nagłówku **＋** → adres `192.168.1.20` + token → lista rozwijana przełącza komputery |
| Konsola / skrypt | Python + `pcmon.py` | `python pcmon.py --query 192.168.1.20 --token Abc123xyz` |

Podsumowanie: do podglądu wystarczy przeglądarka; jeśli pilnujesz kilku komputerów — dodaj je w przełączniku; do automatyzacji użyj API poniżej.

### API (JSON)

Z sieci każde wywołanie wymaga `?token=...` albo nagłówka `X-Token`. Z tego samego komputera (127.0.0.1) token nie jest potrzebny.

| Endpoint | Zawartość |
|---|---|
| `GET /api/summary` | zwięzły stan: moc, CPU/GPU (obciążenie, temp., moc), kWh i koszty — do skryptów, Power Automate, Home Assistant |
| `GET /api/live` | ostatnia próbka + bufor 10 min (1 s) |
| `GET /api/stream` | Server-Sent Events, próbka co 1 s |
| `GET /api/energy` | energia/koszt/czas pracy dla wszystkich okresów + prognoza miesiąca |
| `GET /api/bars?mode=day\|month\|30d\|year` | energia w godzinach / dniach / miesiącach (z podziałem CPU/GPU) |
| `GET /api/history?range=1h\|6h\|24h\|7d\|30d` | uśrednione serie mocy, temperatur i obciążenia |
| `GET /api/ping` | bez tokenu — czy agent żyje |
| `POST /api/config` | zmiana ustawień (JSON) |

Przykład (PowerShell): `Invoke-RestMethod "http://192.168.1.20:8787/api/summary?token=Abc123xyz"`

### Bezpieczeństwo

- Domyślnie serwer słucha tylko na `127.0.0.1`. Sieć włącza dopiero `--remote`.
- Token jest losowy (`secrets.token_urlsafe`), zapisany w `data/config.json`, nigdy nie jest zwracany przez API. Nowy: `--new-token`.
- Ruch jest po zwykłym HTTP — przeznaczone do domowego LAN. **Nie wystawiaj portu do internetu**; zdalnie spoza domu używaj VPN (np. Tailscale/WireGuard).

## Autostart (Windows)

`INSTALUJ.bat` ustawia go sam. Ręcznie: `Win+R` → `shell:startup` → wklej skrót do `start-remote.bat` (lub `start.bat`); LibreHardwareMonitor musi wtedy startować osobno z włączonym Remote Web Server. Log serwera uruchomionego bez okna: `%LOCALAPPDATA%\PCMonitor\app\data\pcmon.log`.

## Jak liczona jest energia

- Próbka co 1 s, energia = moc × czas (całkowanie), zapis do SQLite co 10 s z agregacją minutową.
- Czas uśpienia/wyłączenia nie jest liczony (przerwa > 5 s pomijana); gdy aplikacja nie działa — energia nie jest liczona.
- Zmiana ceny działa wstecz (koszt = kWh × aktualna cena), zmiana „reszty zestawu” i sprawności — tylko od teraz.
- Prognoza miesiąca = zużycie do teraz + średnia na dobę × pozostałe doby (średnia od początku miesiąca albo od pierwszego pomiaru).

## Parametry

```
python pcmon.py [--remote] [--host IP] [--port 8787] [--demo] [--open] [--new-token]
python pcmon.py --query ADRES[:PORT] --token TOKEN
```
