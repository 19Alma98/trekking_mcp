# Dati OSM su Supabase

Sentieri, ricoveri e luoghi OpenStreetMap in un database Supabase (Postgres +
PostGIS), aggiornati ogni giorno, interrogabili con funzioni RPC in sola lettura.
Le risposte hanno la stessa forma di Overpass (`{"elements": [...]}`).

Dati (c) contributori OpenStreetMap, licenza [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/).

## Com'e' fatto

| Pezzo | Dove | Cosa fa |
|---|---|---|
| Funzioni RPC | `supabase/migrations/*_osm_api.sql`, `*_osm_cache_profilo.sql`, `*_osm_cime_nel_riquadro.sql` | API pubblica in `public`: `osm_cerca_sentieri`, `osm_cerca_ricoveri`, `osm_luoghi_nel_riquadro`, `osm_cime_nel_riquadro`, `osm_leggi_sentiero`, `osm_leggi_geometria`, `osm_leggi_profilo`, `osm_info` |
| Tabelle OSM | schema `osm` (non esposto da PostgREST) | create dal caricatore, che ogni giorno scrive solo le righe diverse |
| Cache profili | schema `osm_cache` (non esposto da PostgREST) | tabella `sentieri_profilo`: aggregati DEM e punti diradati; sopravvive allo swap `osm` / `osm_nuovo` |
| Registro caricamenti | `osm_cache.caricamenti` (la crea il caricatore) | una riga per caricamento riuscito: sequenza e data dell'estratto, modo, righe nuove/modificate/eliminate |
| Ultimo controllo | `osm_cache.controlli` (la crea `novita_osm.py`) | `ultimo_controllo` si aggiorna a ogni giro, anche senza novita' o se il download fallisce |
| Caricatore | `scripts/carica_osm.py` | confronta le impronte e applica a `osm` le sole differenze; se serve ricarica tutto in `osm_nuovo` e lo scambia con `osm`. Sempre in una transazione |
| Batch profili | `scripts/profilo_batch.py` (dopo il caricatore) | upsert in `osm_cache.sentieri_profilo`; usa il ruolo DB diretto, non l'API anon |
| Pianificazione | `.github/workflows/carica-osm.yml` | ogni notte, se c'e' un estratto nuovo: diff Geofabrik → osmium → Supabase → batch profili DEM (`continue-on-error`), poi release `osm-estratto` |

Il client anonimo puo' solo chiamare le funzioni: gli schemi `osm` e
`osm_cache` non sono raggiungibili via REST (salvo `SELECT` sulla cache per i
ruoli interni; PostgREST espone i profili solo tramite `osm_leggi_profilo` e il
blocco `profilo_aggregato` nelle liste). La copia completa dei dati OSM, dovuta
per la licenza ODbL, e' negli asset della release `osm-estratto`.

### Caricamento incrementale

1. `scripts/novita_osm.py` confronta la sequenza pubblicata da Geofabrik con l'ultima
   in `osm_cache.caricamenti`: se non c'e' nulla di nuovo il run salta download,
   caricamento e release. Un lancio a mano carica sempre.
2. L'estratto intero resta nella cache di GitHub Actions e si aggiorna con i diff
   giornalieri (`pyosmium-up-to-date`). Senza cache si riscarica intero.
3. `carica_osm.py` confronta l'`impronta` (hash) di ogni riga con quella nel database
   e scrive solo righe nuove, cambiate o sparite.

Il caricamento torna completo da solo al primo giro, se cambiano regione, tolleranza
o `VERSIONE_DATI`, o se oltre il 30% delle righe di una tabella e' diverso. Per
forzarlo: opzione `completo` del workflow, o `--completo` in locale.

Ultimo controllo e ultimi caricamenti (SQL Editor):

```sql
select * from osm_cache.controlli;
select caricato_il, estratto_del, sequenza, modo, differenze
from osm_cache.caricamenti order by id desc limit 10;
```

### Profili altimetrici

- Migrazione `20261211000001_osm_cache_profilo.sql`: crea `osm_cache.sentieri_profilo`
  e arricchisce `osm_cerca_sentieri` / `osm_leggi_sentiero` con un oggetto opzionale
  `profilo_aggregato` (`lunghezza_km`, dislivelli, quote min/max) quando esiste una
  riga in cache e/o `osm.sentieri.lunghezza_m` e' valorizzata.
- `lunghezza_km` nel blocco: prima `sentieri_profilo.lunghezza_km`, altrimenti
  `round(lunghezza_m / 1000, 2)` dalla geometria caricata.
- `osm_leggi_profilo(relation_id)` restituisce aggregati completi + array `punti`
  (diradati); `null` se non c'e' cache per quel sentiero.
- La stessa migrazione aggiunge `lunghezza_m` a `osm.sentieri` se manca, così le RPC
  non falliscono tra `db push` e il prossimo caricamento notturno che ricrea le tabelle.
- Dopo il deploy serve comunque almeno un **nuovo caricamento OSM** (workflow o
  `carica_osm.py`) per valorizzare `lunghezza_m` sulle relation; i profili DEM compaiono
  quando gira il batch `profilo_batch.py`.

Spazio atteso (misura del 10/12/2026, tracciati semplificati a 5 m): circa
160 MB, che con 10 m scende ancora. Durante un caricamento completo convivono la copia
nuova e quella in uso, quindi il picco e' circa il doppio: resta dentro i 500 MB
del piano gratuito.

## 1. Creare il progetto

Serve la [Supabase CLI](https://supabase.com/docs/guides/local-development/cli/getting-started)
(`brew install supabase/tap/supabase`, oppure `npx supabase ...` senza installarla).

```bash
supabase login
```

```bash
supabase orgs list
```

Regione europea, vicina ai server di Overpass e agli utenti:

```bash
supabase projects create trekking-mcp --org-id <ID_ORGANIZZAZIONE> --region eu-central-1 --db-password '<PASSWORD_DB>'
```

Il comando stampa il *project ref* (una stringa tipo `abcdefghijklmnopqrst`).
In alternativa si crea il progetto dalla dashboard (New project) e si copia il
ref dall'URL.

## 2. Applicare lo schema

Dalla radice del repository:

```bash
supabase init
```

```bash
supabase link --project-ref <PROJECT_REF>
```

```bash
supabase db push
```

`supabase init` crea `supabase/config.toml` (si puo' committare); se chiede di
generare impostazioni per VS Code, rispondere no. Senza CLI: aprire la
dashboard, SQL Editor, incollare il contenuto della migrazione ed eseguirlo.

Le funzioni esistono da subito, ma rispondono con errore finche' il primo
caricamento non crea lo schema `osm`.

## 3. Collegare GitHub Actions

1. Dashboard Supabase → pulsante **Connect** → **Session pooler**: copiare la
   stringa `postgresql://postgres.<PROJECT_REF>:[YOUR-PASSWORD]@...pooler.supabase.com:5432/postgres`
   e mettere la password al posto di `[YOUR-PASSWORD]`. La *Direct connection* non va:
   e' solo IPv6, e i runner GitHub non lo supportano.
2. GitHub → repository → Settings → Secrets and variables → Actions →
   **New repository secret**: nome `SUPABASE_DB_URL`, valore la stringa sopra.

Con la CLI di GitHub:

```bash
gh secret set SUPABASE_DB_URL --repo 19Alma98/trekking_mcp
```

## 4. Primo caricamento

Il workflow pianificato gira solo da `main`. Dopo il merge, il primo
caricamento si lancia a mano (Actions → *Carica dati OSM su Supabase* → Run
workflow), oppure:

```bash
gh workflow run carica-osm.yml --repo 19Alma98/trekking_mcp
```

Il primo dura circa mezz'ora: quasi tutta e' il download da Geofabrik. I successivi
scaricano solo i diff giornalieri.

## 5. Verificare

La chiave pubblica (`anon`) e l'URL del progetto sono in Project Settings → API.

```bash
curl -s "https://<PROJECT_REF>.supabase.co/rest/v1/rpc/osm_info" \
  -H "apikey: <ANON_KEY>" -H "Content-Type: application/json" -d '{}'
```

Sentieri attorno a Oropa:

```bash
curl -s "https://<PROJECT_REF>.supabase.co/rest/v1/rpc/osm_cerca_sentieri" \
  -H "apikey: <ANON_KEY>" -H "Content-Type: application/json" \
  -d '{"sud": 45.60, "ovest": 7.94, "nord": 45.66, "est": 8.02}'
```

Sentieri il cui tracciato passa entro 500 m dal Mucrone, con distanza dal
tracciato e dalla partenza (Oropa). La usano `esplora_zona`, `cerca_sentieri` e
`sentieri_verso_localita` (migrazione `20261215000000_osm_sentieri_attorno.sql`):

```bash
curl -s "https://<PROJECT_REF>.supabase.co/rest/v1/rpc/osm_sentieri_attorno" \
  -H "apikey: <ANON_KEY>" -H "Content-Type: application/json" \
  -d '{"lat": 45.635, "lon": 7.955, "raggio_m": 500, "partenza_lat": 45.628, "partenza_lon": 7.979}'
```

## 6. Collegare il server MCP

Il server prova Supabase prima di Overpass quando conosce URL e chiave
pubblica. Valori predefiniti in `src/trekking_mcp/constants.py`
(`SUPABASE_URL_DEFAULT`, `SUPABASE_CHIAVE_DEFAULT`), sovrascrivibili con:

```bash
export TREKKING_MCP_SUPABASE_URL=https://<PROJECT_REF>.supabase.co
export TREKKING_MCP_SUPABASE_KEY=<PUBLISHABLE_O_ANON_KEY>
```

Con una delle due vuota Supabase e' spento e il server usa solo Overpass. Se
Supabase non risponde, il server passa da solo a Overpass e lo riprova dopo 5
minuti. In `metriche://` la voce `supabase` dice quante chiamate ha servito.

## Caricare in locale

Con un Postgres + PostGIS qualsiasi (lo schema `extensions` e i ruoli `anon` e
`authenticated` devono esistere, come su Supabase):

```bash
DATABASE_URL=postgresql://... uv run scripts/carica_osm.py --sentieri sentieri.osm.pbf --punti punti.osm.pbf
```

Opzioni utili: `--senza-scambio` carica in `osm_nuovo` e si ferma; `--forza`
salta il controllo che blocca lo scambio se i sentieri nuovi sono meno del 90%
di quelli in uso.

## Limiti del piano gratuito

- 500 MB di database per progetto.
- Un progetto gratuito va in pausa dopo una settimana con poche query degli
  utenti: il caricamento notturno potrebbe non bastare a tenerlo sveglio. Il
  server MCP deve quindi poter tornare a Overpass quando Supabase non risponde.
- Il ruolo `anon` ha un timeout di 3 s per query: le funzioni usano indici
  spaziali e restano molto sotto, ma riquadri enormi (oltre i 50 km di raggio
  che il server ammette) potrebbero avvicinarsi.
