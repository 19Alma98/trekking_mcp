# trekking-mcp

[![CI](https://github.com/19Alma98/trekking_mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/19Alma98/trekking_mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/trekking-mcp.svg)](https://pypi.org/project/trekking-mcp/)
[![MCP Registry](https://img.shields.io/badge/MCP-Registry-black)](https://registry.modelcontextprotocol.io/)

<!-- mcp-name: io.github.19Alma98/trekking-mcp -->

*[English](README.en.md)*

![Demo: ispezione del server MCP](docs/demo.gif)

Server [MCP](https://modelcontextprotocol.io) per l'escursionismo sul territorio italiano: sentieri numerati, rifugi e bivacchi, bollettini valanghe e meteo di quota, da usare con un assistente AI.

> **Avvertenza.** I bollettini valanghe sono documenti ufficiali di sicurezza. Quando li riporta, non li interpreta e non valuta il rischio. Non sostituisce il bollettino integrale, la formazione specifica, ne' il giudizio sul terreno. Usalo per preparare una gita, mai per decidere se farla.

## Cosa puoi fare

Chiedere all'assistente, ad esempio:

- dove sono i sentieri vicino a un paese o a una cima
- dettagli e profilo altimetrico di un percorso
- rifugi e bivacchi nella zona
- meteo in quota e bollettino valanghe per la data della gita

## Come usarlo

Serve [uv](https://docs.astral.sh/uv/). Nessuna API key.

```bash
uvx trekking-mcp
```

### Cursor / Claude Code

Aggiungi questo blocco alla configurazione MCP:

```json
{
  "mcpServers": {
    "trekking": {
      "command": "uvx",
      "args": ["trekking-mcp"]
    }
  }
}
```

Poi chiedi qualcosa come: *«Che sentieri ci sono verso il Monte Rosso partendo da Oropa?»*

### Ricerche piu' veloci con Supabase (facoltativo)

Sentieri, rifugi e luoghi italiani possono arrivare da un database Supabase
aggiornato ogni notte, invece che da Overpass: le ricerche passano da qualche
secondo a pochi decimi. Se il database non risponde, il server torna da solo a
Overpass. Basta aggiungere le due variabili al blocco sopra:

```json
"env": {
  "TREKKING_MCP_SUPABASE_URL": "https://<progetto>.supabase.co",
  "TREKKING_MCP_SUPABASE_KEY": "<chiave pubblica publishable/anon>"
}
```

Come creare e popolare il database: [supabase/README.md](supabase/README.md).

## Tool

| Tool | A cosa serve |
|---|---|
| `cerca_localita` | Trova le coordinate di un toponimo |
| `cerca_sentieri` | Sentieri numerati intorno a un punto |
| `esplora_zona` | Cime, sentieri e rifugi intorno a un punto o toponimo (esplorazione) |
| `sentieri_verso_localita` | Da un toponimo: geocoding, sentieri e rifugi (destinazione nominata) |
| `dettaglio_sentiero` | Dettagli di un sentiero |
| `profilo_altimetrico` | Lunghezza e dislivello |
| `cerca_ricoveri` | Rifugi, bivacchi e ripari |
| `zona_valanghe_da_coordinate` | Zona del bollettino valanghe da un punto |
| `bollettino_valanghe` | Bollettino corrente di una zona |
| `meteo_quota` | Previsione oraria in quota |
| `valuta_gita` | Riassume sentiero, meteo e valanghe per una data |

## Fonti

Dati da [OpenStreetMap](https://www.openstreetmap.org), [AINEVA](https://bollettini.aineva.it), [WSL-SLF](https://www.slf.ch) (Svizzera), [Open-Meteo](https://open-meteo.com), [EAWS Regions](https://regions.avalanches.org) e [Nominatim](https://nominatim.openstreetmap.org).

I sentieri numerati CAI sono quelli mappati dalla community OSM: la copertura non e' uniforme e un sentiero assente dalla mappa non significa che non esista.

## Licenza

MIT.

Per contribuire o dettagli di sviluppo: [DEVELOPMENT.md](DEVELOPMENT.md).
