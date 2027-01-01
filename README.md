# OmniMem

Un sistema privato e locale per catturare conversazioni da qualsiasi AI web, indicizzarle in un database vettoriale e iniettarle come contesto in qualsiasi altra chat — senza che i tuoi dati lascino mai il PC.

> 📦 **Installazione e avvio**: vedi [INSTALL.md](INSTALL.md) per la guida rapida a tutti i componenti (server, estensione Chrome, companion Android, MCP server).

---

## Architettura

```
Browser (Estensione Chrome)
    │
    │  HTTP a localhost:3000
    ▼
Server Node.js  ──►  Ollama (embedding locale)
    │
    ▼
ChromaDB (database vettoriale locale)
    ▲
    │
MCP Server (Claude Code — stdio locale)
```

| Componente | Tecnologia | Porta |
|---|---|---|
| Estensione | Chrome MV3 | — |
| Bridge server | Node.js + Express | 3000 |
| Database vettoriale | ChromaDB | 8000 |
| Embedding | Ollama `nomic-embed-text` | 11434 |
| MCP server | Node.js stdio | — |

---

## Prerequisiti

| Software | Download | Note |
|---|---|---|
| Docker Desktop | [docker.com](https://docker.com) | Necessario per containerizzare i servizi |
| Ollama (Opzionale) | [ollama.com](https://ollama.com) | Se installato sull'host, UKR lo userà per maggiore velocità (GPU) |
| Google Chrome | — | Per l'estensione |

---

## Avvio rapido (Docker)

Il modo più veloce per avviare UKR su Windows, Mac o Linux è usare Docker. Il sistema rileverà automaticamente se hai già Ollama installato sul PC per garantirti il massimo delle prestazioni.

### 1. Avvio dei servizi
Usa lo script corrispondente al tuo sistema operativo nella cartella principale:

**Su Windows:**
Doppio click su `start.bat` (o scrivi `start.bat` nel terminale).

**Su macOS / Linux:**
```bash
chmod +x start.sh
./start.sh
```

### 2. Cosa succede all'avvio?
- **Se Ollama è attivo sul tuo PC:** Lo script lo rileva e configura Docker per usare quello (sfruttando la tua scheda video).
- **Se Ollama NON è attivo:** Docker avvierà un'istanza interna di Ollama (modalità CPU/isolata) e scaricherà automaticamente il modello di embedding necessario.
- **ChromaDB e Bridge Server:** Vengono avviati automaticamente in container separati.

---

## Installazione estensione Chrome

1. Apri Chrome e vai su `chrome://extensions`
2. Attiva **Modalità sviluppatore** (toggle in alto a destra)
3. Clicca **Carica estensione non pacchettizzata**
4. Seleziona la cartella `extension/` di questo progetto
5. L'icona OmniMem apparirà nella barra degli strumenti di Chrome

### 3. Configura il MCP server in Claude Code (opzionale)

Il MCP server permette a Claude Code di accedere alla tua memoria OmniMem e generare briefing strutturati.

```bash
cd mcp && npm install
```

Aggiungi la configurazione al file `.mcp.json` nella root del progetto (condiviso col repo, raccomandato per il team) oppure a `C:\Users\<tuo-utente>\.claude.json` (globale, solo per te):

```json
{
  "mcpServers": {
    "omnimem": {
      "command": "node",
      "args": ["C:/percorso/assoluto/memory-ext-ai/mcp/omnimem-mcp.js"],
      "env": {
        "CHROMA_URL": "http://localhost:8000"
      }
    }
  }
}
```

---

## Utilizzo

### Registrare una conversazione (Rec)

1. Vai su una chat AI supportata (ChatGPT, Gemini, Claude, DeepSeek)
2. Clicca sull'icona OmniMem nella barra Chrome → **Apri pannello OmniMem**
3. Inserisci un **argomento** nel campo testo (es. `Coding Python`, `Salute`, `Fiscale 2024`)
4. Clicca **● Rec**

Il sistema estrae tutti i messaggi visibili nella pagina, li divide in chunk con overlap, li trasforma in vettori tramite Ollama e li salva in ChromaDB con i metadati `platform`, `topic`, `source_url`, `timestamp`.

### Iniettare il contesto RAG (Inject)

1. Su qualsiasi chat AI, scrivi la tua domanda nel campo testo
2. Apri il pannello OmniMem, seleziona lo stesso argomento usato in fase di Rec
3. Clicca **↑ Inject**

Il sistema cerca i chunk più simili alla tua domanda nel database e li prepende nel campo testo:

```
--- CONTESTO DALLA TUA MEMORIA PERSONALE ---
[1] [ChatGPT — Coding Python]
<testo del chunk recuperato>
[2] ...
--- FINE CONTESTO ---

<la tua domanda originale>
```

### Piattaforma non riconosciuta

Da quando l'estensione gira su `<all_urls>`, il pannello OmniMem appare su qualsiasi sito (devi ricaricare i tab già aperti dopo aver installato/aggiornato l'estensione). Sono disponibili due modalità di "target manuale":

- **✎ Target inject** — clicca sul campo testo della chat dove vuoi iniettare il contesto RAG. Il cursore diventa una croce: clicca su un `<textarea>` o su un elemento `contenteditable`.
- **🎯 Target estrazione** — clicca sul contenitore dei messaggi che vuoi registrare (es. il pannello messaggi di Google Chat, Slack, una thread di forum, ecc.). L'algoritmo sale nel DOM finché trova un contenitore con almeno 2 figli "ragionevoli" e ne usa i figli diretti come messaggi (`role: 'unknown'`, `platform: Manual:<hostname>`).

> **Limite della modalità manuale**: vengono estratti solo i messaggi presenti nel DOM al momento del Rec. Su siti con virtualizzazione aggressiva (es. Google Chat) significa solo i ~30-100 messaggi visibili. Per chat lunghe scrolla in cima prima di registrare, oppure premi Rec a porzioni mentre scrolli.

### Generare/aggiornare una LLM Wiki con Claude Code

Con il MCP server configurato, apri Claude Code in una directory dove vuoi che viva la wiki e chiedigli esplicitamente di usare il tool `omnimem`. Esempi di prompt che funzionano:

```
Genera la LLM Wiki per il topic "Coding Python" usando il tool omnimem
```

```
Aggiorna la wiki del topic "EVO" con i nuovi chunk arrivati dall'ultima sincronizzazione (usa omnimem)
```

```
Forza il re-import completo del topic "ST-923": chiama omnimem con full=true e ricostruisci la wiki da zero
```

Il tool si chiama letteralmente `omnimem` ed è l'unico esposto dal MCP. Accetta due parametri:
- `topic` (obbligatorio) — il nome del topic così come l'hai scritto in fase di Rec
- `full` (opzionale, default `false`) — se `true` ignora il cursore incrementale e restituisce tutti i chunk del topic

Il MCP non genera un singolo briefing: istruisce Claude Code a costruire e mantenere una **LLM Wiki** (pattern [Karpathy](https://karpathy.bearblog.dev/llm-wiki/)) nella directory di lavoro corrente — una collezione interlinkata di pagine markdown che si arricchisce nel tempo invece di essere ri-derivata a ogni query.

**Prima chiamata su un topic** (cursore vuoto):
- Claude Code crea `<topic>_Wiki/` nella CWD
- Inizializza `CLAUDE.md` (schema), `Index.md` (catalogo), `log.md` (cronologico), una pagina di overview, e una pagina markdown per ogni entità/concetto estratto dai chunk, con interlink `[[Nome_Pagina]]`
- Restituisce **tutti** i chunk del topic

**Chiamate successive** (modalità incrementale automatica):
- Il MCP mantiene un **cursore per topic** in `mcp/.omnimem-cursors.json` (timestamp dell'ultimo chunk consegnato)
- Ogni nuova chiamata restituisce **solo i chunk arrivati dopo l'ultima sincronizzazione**
- Claude Code legge la wiki esistente e integra i nuovi chunk in modo additivo: aggiorna le pagine impattate, ne crea di nuove se emergono entità inedite, appende una voce a `log.md`
- Zero token sprecati a rileggere ciò che è già stato sintetizzato

Per forzare il re-import completo (ignorando il cursore), chiama il tool con `full=true`.

Tutta l'elaborazione usa il tuo abbonamento Claude Team — nessuna chiamata a API esterne, nessun OpenAI key.

### Esportare la memoria (raw)

```bash
curl http://localhost:3000/api/export/Coding%20Python -o coding_python.md
```

Genera un file Markdown grezzo con tutti i chunk del topic, ordinati per timestamp.

### Dashboard web

Apri **http://localhost:3000** nel browser per un riepilogo visuale della memoria registrata:

- **Card riassuntive**: totale chunk e numero di argomenti
- **Tabella per topic** ordinata per ultimo aggiornamento, con: numero di chunk, badge piattaforme (con conteggio per ognuna), numero di fonti uniche, data dell'ultimo update e link diretto all'export Markdown
- **Browse per topic**: click su una riga per espandere e mostrare gli ultimi 20 chunk con timestamp, fonte e testo

---

## Piattaforme supportate

| Piattaforma | Estrazione messaggi | Iniezione prompt |
|---|---|---|
| ChatGPT (`chat.openai.com`) | ✓ auto | ✓ auto |
| Gemini (`gemini.google.com`) | ✓ auto | ✓ auto |
| Claude (`claude.ai`) | ✓ auto | ✓ auto |
| DeepSeek (`chat.deepseek.com`) | ✓ auto | ✓ auto |
| Qualsiasi altro sito | ✓ (🎯 Target estrazione) | ✓ (✎ Target inject) |

---

## API Server

| Endpoint | Metodo | Descrizione |
|---|---|---|
| `/` | GET | Dashboard HTML con riepilogo dei dati registrati |
| `/health` | GET | Stato del server |
| `/api/stats` | GET | Aggregato per topic: chunk, piattaforme, fonti, ultimo timestamp |
| `/api/browse?topic=&limit=&offset=` | GET | Sfoglia i chunk di un topic con metadati |
| `/api/record` | POST | Salva messaggi in ChromaDB (asincrono) |
| `/api/progress/:jobId` | GET | Stato di avanzamento di un job |
| `/api/query` | POST | Cerca chunk per similarità |
| `/api/topics` | GET | Lista tutti i topic salvati |
| `/api/export/:topic` | GET | Esporta memoria come Markdown |
| `/api/ingest-codebase` | POST | Indicizza un progetto locale (asincrono) |
| `/api/topics/:topic` | DELETE | Elimina tutti i chunk di un topic |
| `/api/graph/health` | GET | Stato di GraphRAG e connessione Neo4j (additivo, vedi sotto) |
| `/api/graph/metrics` | GET | Contatori/durate di osservabilità GraphRAG |
| `/api/graph/backfill` | POST | Avvia il backfill del grafo dai chunk già in ChromaDB |

**POST /api/record — body:**
```json
{
  "messages": [{"role": "user", "text": "..."}, {"role": "assistant", "text": "..."}],
  "topic": "Coding Python",
  "metadata": {
    "source_url": "https://chatgpt.com/...",
    "platform": "ChatGPT",
    "timestamp": 1700000000000
  }
}
```

**POST /api/query — body:**
```json
{
  "query": "come si fa un decorator in Python?",
  "topic": "Coding Python",
  "k": 12
}
```

**POST /api/ingest-codebase — body:**
```json
{
  "path": "C:/progetti/mio-progetto",
  "topic": "MioProgetto",
  "extensions": ["js", "ts", "md"]
}
```

---

## Hybrid GraphRAG (Neo4j) — opzionale

Oltre al RAG vettoriale (ChromaDB) descritto sopra, OmniMem supporta
un'architettura **Hybrid GraphRAG**: ChromaDB continua a rispondere "quali
memorie assomigliano semanticamente alla domanda?", mentre un knowledge
graph Neo4j risponde "come sono collegate queste memorie e quale
informazione è ancora valida?" (relazioni, dipendenze, decisioni superate,
contraddizioni).

**Di default è tutto disattivato**: senza configurazione, il comportamento è
identico al RAG vettoriale esistente, zero regressioni. Per abilitarlo:

```bash
cp .env.example .env
# imposta OMNIMEM_GRAPHRAG_ENABLED / OMNIMEM_GRAPH_INDEXING_ENABLED / OMNIMEM_GRAPH_SHADOW_MODE
docker compose --profile with-graphrag up -d neo4j
cd server && npm run graph:bootstrap   # constraint + indici
npm run graph:backfill                 # indicizza nel grafo i chunk già in ChromaDB
```

Documentazione completa (modello dati, retrieval ibrido, backfill, shadow
mode, rollback, troubleshooting):

- [`docs/graph-rag-architecture.md`](docs/graph-rag-architecture.md)
- [`docs/graph-rag-implementation-plan.md`](docs/graph-rag-implementation-plan.md)
- [`docs/graph-rag-operations.md`](docs/graph-rag-operations.md)
- [`docs/graph-rag-evaluation.md`](docs/graph-rag-evaluation.md)

---

## Struttura del progetto

```
memory-ext-ai/
├── extension/
│   ├── manifest.json       # Configurazione estensione Chrome MV3
│   ├── content_script.js   # Logica estrazione e iniezione
│   ├── popup.html          # UI popup toolbar
│   └── popup.js            # Toggle pannello
├── android/
│   ├── app/                # Companion Android: Accessibility Service + overlay
│   └── README.md           # Setup, limiti noti, prerequisiti (Tailscale, API_TOKEN)
├── mcp/
│   ├── omnimem-mcp.js      # MCP server stdio per Claude Code
│   └── package.json
├── server/
│   ├── server.js           # Express + ChromaDB + Ollama (+ hook GraphRAG additivi)
│   ├── src/
│   │   ├── config.js       # Feature flag e configurazione GraphRAG
│   │   ├── ids.js           # Chiavi canoniche / id stabili per idempotenza
│   │   ├── chroma.js, embeddings.js
│   │   ├── graph/           # Neo4j client, repository, extractor, entity resolution,
│   │   │                     dual write, coda di indicizzazione, backfill
│   │   ├── retrieval/        # Router, vector/graph retriever, hybrid retriever, scoring
│   │   ├── context/           # Context builder
│   │   ├── observability/     # Metriche strutturate
│   │   └── cli/                # CLI di backfill/bootstrap Neo4j
│   ├── test/                # Suite di test (node:test)
│   ├── Dockerfile
│   └── package.json
├── docs/
│   └── graph-rag-*.md       # Piano, architettura, operations, evaluation
├── docker-compose.yml        # chromadb, ollama, neo4j (profilo with-graphrag), server
├── .env.example
└── README.md
```

---

## Cosa aspettarsi

**Prima volta che clicchi Rec:**
- Il primo embedding richiede 2-4 secondi (il modello si carica in memoria)
- Le volte successive sono istantanee

**Qualità del RAG:**
- Funziona meglio con argomenti specifici: `React Hooks` è più preciso di `Coding`
- Usa lo stesso identico argomento sia in Rec che in Inject per ottenere i risultati migliori
- Il sistema filtra automaticamente i chunk con similarità troppo bassa

**Limiti attuali:**
- L'estrazione automatica (ChatGPT/Gemini/Claude/DeepSeek) prova a scrollare in cima per caricare la cronologia, ma su chat molto lunghe il loader può saltare alcuni messaggi: verifica nella dashboard
- Sui siti generici (modalità 🎯 Target estrazione) viene letto solo il DOM corrente — niente auto-scroll, niente role detection: piattaforme con virtualizzazione (Google Chat, Slack) vanno scrollate manualmente prima di Rec
- I selettori delle piattaforme native si rompono se la UI cambia: in quel caso il fallback è la modalità Target estrazione

---

## Privacy

Tutti i dati rimangono sul tuo PC:
- Gli embedding vengono calcolati da Ollama in locale (nessuna chiamata a API esterne)
- ChromaDB salva i dati in un volume Docker locale
- Il server Node non fa nessuna richiesta verso internet
- Il MCP server usa il tuo abbonamento Claude Team (claude.ai) — nessuna API key separata

### OM-SYNC-E2A: private cleanup authority (lab candidate)

The host supplies a released lease binding the native Core operation, release,
registered HistorySource and hash of the exact acquisition inventory.
`CleanupAuthority.verify` binds a fresh completed native snapshot and exact
publication ref/commit to the PostgreSQL archive, Chroma receipt and retained
artifact readback before each E1 removal. Source and durable proof roots must
not be inside a removed worktree. No active/suspended or ambiguous terminal
may authorize cleanup; no public endpoint or model payload grants authority.
E2A uses actual native SQLite/PG17/Chroma with synthetic evidence and vectors
and real Git/Podman cleanup, on a private host lab. The lease resolver and
acquisition in the fixture are host-supplied, not the production RunControl
lease lifecycle. E2B must wire those to the actual launcher, durable lease
ledger, failure/cancellation semantics and deployment. No production service
or automatically running scheduler is introduced here.

### OM-SYNC-E2B1: pre-cleanup native publication seal

The native Core ledger can project an execution-terminal publication seal
while capacity remains active and cleanup pending. The archive-ready seal
contains the exact lease and acquisition inventory identity. D2 retains this
pre-cleanup archive and subsequent completed revision; the final cleanup
receipt binds to the exact earlier archive digest. The E1 verifier accepts
publication_sealed only for an explicitly versioned manifest and validated
native seal, not an ordinary active or suspended run. Real Custody closes
only after E1's exact result. E2B1 lab used actual Core SQLite, host custody,
PostgreSQL17, Chroma, Git/Podman and synthetic proof/vector; no model.
Operational launcher invocation, resource acquisition/stop paths, failure and
cancellation handling remain E2B2, with no production rollout or default switch.
