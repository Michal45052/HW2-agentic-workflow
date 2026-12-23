# HW2: Týdenní objednávka surovin pro restauraci

Domácí úkol k lekcím 2–7 kurzu Agentic Engineering. Zvolené **téma 3**: AI agent každou neděli
ve 20:00 připraví návrh týdenní objednávky surovin pro (smyšlené) *Bistro U Lípy*. Šéfkuchař ho
v pondělí ráno zkontroluje, případně upraví a schválí. Teprve potom se objednávka odešle dodavatelům.

| Část zadání | Kde v projektu |
|:--|:--|
| Spouštění podle tématu (automaticky v neděli 20:00) | Kubernetes `CronJob` → [agent/weekly_run.py](agent/weekly_run.py) |
| Databáze (lekce 2) | SQLite, 18 tabulek: [mcp_server/db.py](mcp_server/db.py), data: [mcp_server/seed.py](mcp_server/seed.py) |
| Vlastní MCP server (lekce 3) | FastMCP, 21 nástrojů: [mcp_server/server.py](mcp_server/server.py); navíc druhý, hotový MCP server `mcp-server-fetch` (státní svátky) |
| RAG s citací zdroje (lekce 4) | 9 dokumentů v [data/docs/](data/docs/), FTS5/BM25: [mcp_server/rag.py](mcp_server/rag.py) |
| Agenti ve workflow (lekce 5–7) | `create_deep_agent` + 2 sub-agenti + skill: [agent/agent.py](agent/agent.py) |
| Kubernetes (k3d) | 3× `Dockerfile`, [k8s/](k8s/) |
| Ošetření chyb, limit kroků | [agent/agent.py](agent/agent.py) (limity), [agent/weekly_run.py](agent/weekly_run.py) |
| Bezpečnost | klíče jen v `.env` → Kubernetes `Secret`, nic v Gitu |
| 4 testovací scénáře | [scenarios/run_scenario.py](scenarios/run_scenario.py), [k8s/scenario.sh](k8s/scenario.sh) |

---

## 1. Problém

Šéfkuchař každou neděli večer ručně počítá, co objednat. Kontroluje sklad, prodeje za poslední týdny,
menu na další týden, receptury a ceny a podmínky čtyř dodavatelů (minimální objednávka, dny závozu).
Když něco není k dostání, hledá náhradu. Ta ale nesmí do jídla přidat alergen, který není uvedený
v jídelním lístku.

**Pravidla tématu:**
1. Za jeden týden se smí odeslat **jen jedna objednávka**.
2. Náhradní surovina **nesmí do jídla přidat nový alergen** (nařízení EU 1169/2011).

**Výsledek:** návrh objednávky pro každého dodavatele se zdůvodněním a citacemi zdrojů.
Po schválení šéfkuchařem se objednávka odešle.

## 2. Architektura

```mermaid
flowchart LR
    cron(["CronJob<br/>neděle 20:00"]) --> run
    subgraph agentpod["Job: agent (doběhne a skončí)"]
        run["weekly_run.py<br/>(kód: start_run, ověření, finish_run)"] --> orch
        orch["Deep Agent<br/>vedoucí nákupu<br/>write_todos + skill"]
        orch -- task --> sk["sub-agent<br/>skladnik"]
        orch -- task --> nk["sub-agent<br/>nakupci"]
        fetch["2. MCP server: fetch<br/>(stdio podproces)"]
        sk -- "MCP: fetch (jen API svátků)" --> fetch
    end
    fetch -- HTTPS --> hol[("openholidaysapi.org<br/>státní svátky CZ")]
    subgraph mcppod["Deployment: MCP server (1 replika)"]
        tools["21 MCP nástrojů<br/>+ pravidla v kódu"]
        rag["RAG: FTS5 index<br/>9 dokumentů"]
        dbx[("SQLite<br/>na PVC")]
        tools --- dbx
        rag --- dbx
    end
    run -- MCP / HTTP --> tools
    orch -- MCP --> tools
    sk -- MCP --> tools
    nk -- MCP --> tools
    chef(["šéfkuchař<br/>pondělí ráno"]) --> web["Deployment: web<br/>FastAPI schválení"]
    web -- "MCP: approve_order, send_order,<br/>get_run_events (průběh živě)" --> tools
    llm[("LLM: Claude API<br/>nebo lokálně Ollama")] -.- orch
```

**Průběh jednoho týdne:**

1. **Neděle 20:00:** CronJob spustí pod s agentem. Spouštěč nenese žádná data, jen čas.
2. Kód zavolá `start_run(týden)`. Pokud je objednávka týdne už schválená nebo odeslaná, případně
   návrh už čeká na schválení, běh skončí, aniž by se agent spustil.
3. **Deep Agent** si naplánuje práci (`write_todos`) podle skillu
   [tydenni-objednavka](agent/skills/tydenni-objednavka/SKILL.md) a deleguje:
   - `skladnik`: zjistí státní svátky v týdnu přes **druhý MCP server `fetch`** a uloží je jako
     zavírací dny (`set_closed_days`), pak spočítá, kolik čeho je potřeba (`forecast_needs`,
     `get_menu`, `get_sales`, `get_stock`, `get_chef_feedback`),
   - `nakupci`: od koho a co (`search_catalog`, `check_substitute`, `search_documents`).
4. Orchestrátor ověří pravidla v dokumentech (RAG), sestaví řádky a uloží návrh `draft_order`.
   Kód řádky zkontroluje a vrátí varování. Agent je opraví nebo vysvětlí.
5. Kód ověří, že návrh v DB opravdu je, a běh zaeviduje (`finish_run`). Pod skončí.
   Celou dobu kód ukládá průběh (plán, delegace, volání nástrojů, chyby) přes `add_run_events`
   a šéfkuchař ho může sledovat živě ve webu na stránce `/runs/<týden>`.
6. **Pondělí:** šéfkuchař ve webu upraví počty balení a klikne na *Schválit a odeslat*.
   Web zavolá `approve_order` a `send_order`. Úpravy se uloží jako **paměť** pro příští týden.

### Co rozhoduje model a co kontroluje kód

| Rozhoduje **model** (LLM) | Kontroluje / počítá **kód** |
|:--|:--|
| úprava množství podle oprav šéfkuchaře, trvanlivosti a poznámek v menu | výpočet potřeby: průměr porcí × podíl otevřených dnů podávání jídla × receptura × (1 + rezerva) − sklad (`forecast_needs`) |
| přečtení odpovědi API svátků a jejich uložení (`set_closed_days`) | datum musí ležet v objednávaném týdnu; o kolik zavřený den sníží potřebu, spočítá kód z historie prodejů po dnech v týdnu; po schválení se zavírací dny nedají změnit |
| počet balení a výběr dodavatele | ceny, množství a součty řádků (`draft_order` si je dopočítá z katalogu) |
| jak úkoly pro sub-agenty zadá | pořadí: `nakupci` smí začít, až `skladnik` dodá seznam surovin (`SkladnikFirst`) |
| které suroviny objednat | úplnost: návrh, kterému chybí víc než pětina potřebných surovin, se neuloží (`draft_order`) |
| co z dokumentů použije a cituje | citovaný dokument i sekce existují, shrnutí má aspoň jednu citaci (`draft_order`) |
| hledání náhrady za vyprodanou surovinu | **pravidlo alergenů**: náhrada s novým alergenem je odmítnuta (`check_substitute` + `draft_order`) |
| zdůvodnění a citace pro šéfkuchaře | existence a dostupnost katalogové položky, nepokrytá potřeba, minimální objednávka → varování |
| reakce na chybu nástroje (zopakovat, opravit vstup, vzdát) | **1 objednávka za týden**: `UNIQUE(week)`, stavový automat `draft → approved → sent` |
| | agent **nemá** nástroje `approve_order` ani `send_order`, schvaluje a odesílá jen člověk ve webu |
| | opakovaný nebo zopakovaný běh nic nepokazí (`start_run`), opakované odeslání nic neodešle (`outbox UNIQUE`) |
| | limity: 40 volání modelu, 60 volání nástrojů, 6× `draft_order`, 8× `search_documents` a `check_substitute`, 25 volání na sub-agenta, 15 min na běh |
| | ochrana proti zacyklení: stejný nástroj se stejnými argumenty proběhne nejvýš 2×, další kopie dostane chybu „pokračuj dalším krokem“ (`RepeatedCallGuard`) |
| | `fetch` umí číst libovolnou URL, kód ho ale pustí **jen na API svátků** (`FetchAllowlist`), nejvýš 2× za běh |

### Proč Deep Agents (`create_deep_agent`)

- **Dlouhá práce s velkým kontextem.** Objednávka má zhruba 30 surovin a ke každé je potřeba
  vyhledat nabídky. Sub-agenti `skladnik` a `nakupci` mají **vlastní kontextové okno**: přečtou
  celé tabulky a výpisy katalogu a orchestrátoru vrátí jen závěr. U jedné smyčky `create_agent`
  by se všechny výpisy hromadily v jednom kontextu.
- **Plánování a postup.** `write_todos` a skill `SKILL.md` (progressive disclosure z lekce 7)
  drží postup mimo systémový prompt. Postup se dá upravit bez změny kódu.
- **Workflow kolem agenta je obyčejný kód**, ne graf LangGraphu. Kroky „smí se běžet?“,
  „opravdu je návrh uložený?“ a „zaeviduj výsledek“ jsou deterministické, proto je píšu jako kód
  v [weekly_run.py](agent/weekly_run.py). Model se volá jen tam, kde je potřeba úsudek.
- **Schválení člověkem přes databázi, ne přes `interrupt`.** Schválení přichází až za 12 hodin.
  Držet pozastavený graf (checkpoint) přes noc by nic nepřineslo, protože agent po schválení už
  nemá co dělat. Stav „čeká na schválení“ je proto řádek v DB (`orders.status = 'draft'`).
  Přežije restart a web ho zobrazí.

### Proč tyto Kubernetes zdroje

| Část | Zdroj | Zdůvodnění |
|:--|:--|:--|
| agent | **`CronJob`** (`0 20 * * 0`, `timeZone: Europe/Prague`) | Práci spouští **čas** a práce **skončí** (jednotky minut). Pod, který by týden čekal, by jen zabíral prostředky. `concurrencyPolicy: Forbid` brání dvěma současným běhům. `backoffLimit: 2` zopakuje běh při výpadku LLM nebo MCP a opakování je bezpečné díky `start_run`. `activeDeadlineSeconds: 1800` je tvrdý strop běhu. `startingDeadlineSeconds: 7200`: když cluster ve 20:00 neběžel, běh se spustí do 22:00. |
| MCP server + DB | **`Deployment` (1 replika, `strategy: Recreate`) + `PersistentVolumeClaim`** | Služba, která běží stále (volá ji agent i web). SQLite na disku `ReadWriteOnce` smí mít **jen jednoho zapisovatele**, proto 1 replika a `Recreate`. Při aktualizaci se starý pod zastaví dřív, než nový připojí disk. **PVC** zajistí, že objednávky, schválení, paměť a evidence běhů přežijí restart podu. Prázdnou DB server při prvním startu naplní testovacími daty, plnou nechá být. |
| web | **`Deployment` + `Service` + `Ingress`** | Běží stále a čeká na člověka. Je bezstavový (stav drží MCP server), takže jeho restart nic neztratí. |
| klíč k LLM | **`Secret`** z lokálního `.env` | Klíč není v kódu, v image ani v Gitu. |

## 3. Databáze

SQLite, soubor `restaurant.db` (lokálně `var/`, v clusteru PVC `/data`). Schéma je v
[mcp_server/db.py](mcp_server/db.py), testovací data generuje deterministický skript
[mcp_server/seed.py](mcp_server/seed.py) (pevný `random.seed(42)`).

| Tabulka | Obsah (testovací data) |
|:--|:--|
| `ingredients` | 35 surovin, jednotka, kategorie, **alergeny** (názvy z přílohy II nařízení EU 1169/2011) |
| `stock` | stav skladu z nedělní inventury |
| `dishes`, `recipes` | 9 jídel a normované receptury (množství suroviny na porci) |
| `sales` | prodeje porcí po dnech za **posledních 28 dní** (192 řádků) |
| `menu` | menu na příští týden (8 jídel, z toho 1 novinka bez historie prodejů); `days` = dny podávání (losos jen čt–so) |
| `closures` | zavírací dny týdne (státní svátky), `PRIMARY KEY(week, day)` |
| `run_events` | průběh běhu agenta pro web (čas, druh, text) |
| `suppliers`, `catalog` | 4 smyšlení dodavatelé (min. objednávka, dny závozu) a 38 katalogových položek |
| `orders`, `order_lines` | návrh a objednávka týdne: `UNIQUE(week)`, stav `draft/approved/sent/rejected`, navržená i schválená balení |
| `outbox` | „odeslané“ e-maily dodavatelům, `UNIQUE(order_id, supplier_id)` |
| `runs` | evidence týdenních běhů (pokusy, stav, zpráva) |
| `chef_feedback` | **dlouhodobá paměť**: opravy šéfkuchaře (navrženo vs. schváleno + poznámka) |
| `faults` | vkládání poruch pro testovací scénář 3 |
| `doc_chunks`, `doc_fts` | RAG: úseky dokumentů a fulltextový index FTS5 |

## 4. Dokumenty pro RAG

Devět dokumentů v [data/docs/](data/docs/). Kromě shrnutí nařízení EU jsou všechny smyšlené.

| Dokument | K čemu ho agent potřebuje |
|:--|:--|
| [eu_1169_2011_alergeny.md](data/docs/eu_1169_2011_alergeny.md) | 14 alergenů (příloha II), proč náhrada nesmí přidat alergen |
| [podminky_reznictvi_novak.md](data/docs/podminky_reznictvi_novak.md) | minimální objednávka, závozy út/pá, trvanlivost masa |
| [podminky_zelenina_hanak.md](data/docs/podminky_zelenina_hanak.md) | závozy po/st/pá, uzávěrky, čerstvost salátu |
| [podminky_mlekarna_vysocina.md](data/docs/podminky_mlekarna_vysocina.md) | uzávěrka v pondělí 9:00, **povolená náhrada smetany** |
| [podminky_gastro_plus.md](data/docs/podminky_gastro_plus.md) | závoz jen ve středu, losos, **sójová smetana = alergen 6** |
| [receptury_hlavni_jidla.md](data/docs/receptury_hlavni_jidla.md) | receptury, alergeny jídel, povolené náhrady |
| [receptury_polevky_salaty_dezerty.md](data/docs/receptury_polevky_salaty_dezerty.md) | receptury polévky, salátu a dezertu |
| [smernice_objednavani.md](data/docs/smernice_objednavani.md) | harmonogram, 1 objednávka/týden, rezerva 10 %, zaokrouhlování, **zavřeno ve státní svátek** |
| [skladovani_trvanlivost.md](data/docs/skladovani_trvanlivost.md) | trvanlivost, kapacita mrazáku |

**Jak RAG funguje.** Dokumenty se při startu MCP serveru rozdělí podle nadpisů `##` na 54 úseků
a uloží do fulltextového indexu **SQLite FTS5**. Index ignoruje diakritiku a řadí výsledky podle
BM25 (váhy: sekce > titul > text). České tvary slov („smetana“ / „smetanu“ / „smetany“) řeší
prefixové dotazy (`smeta*`). Každý výsledek nese `citation` ve tvaru
`[zdroj: podminky_mlekarna_vysocina.md › Dny závozu a uzávěrky]`. Prompt i skill vyžadují citovat
každé tvrzení převzaté z dokumentu. **Citace kontroluje kód:** `draft_order` odmítne návrh, jehož shrnutí
nemá žádnou citaci, nebo který cituje neexistující dokument či sekci, a agent ho musí opravit. Kód tím
ověří, že zdroj existuje, ne že tvrzení ze zdroje opravdu vyplývá.

*Proč fulltext a ne vektory:* krátké české texty plné přesných termínů (názvy dodavatelů,
alergenů, „uzávěrka“), index ve stejném souboru jako data a v clusteru nemusí běžet žádný
embedding model ani embedding API. Kvalitu ověřuje evaluace
([tests/test_rules.py](tests/test_rules.py), `test_rag_finds_the_right_document`):
na 13 ručně označených otázkách je **hit@3 = 100 %**.

## 5. Nástroje MCP serveru

Server `restaurant` (FastMCP, Streamable HTTP, `http://<host>:8050/mcp`). Nástroje jsou rozdělené
podle toho, **kdo je smí volat**. Agent si načte jen svou skupinu (`AGENT_TOOLS` v
[agent/agent.py](agent/agent.py)).

| Nástroj | Kdo | Vstup | Co dělá |
|:--|:--|:--|:--|
| `get_menu` | agent | `week` | menu týdne, receptury, alergeny jídel |
| `get_sales` | agent | `weeks=4` | porce po týdnech, průměr, podíl pátku a soboty |
| `get_stock` | agent | – | stav skladu |
| `forecast_needs` | agent | `week, safety_pct=10, new_dish_portions=50` | **výpočet potřeby v kódu**, včetně odečtu zavřených dnů |
| `set_closed_days` | agent (skladník) | `week, days: list[ClosedDay]` | uloží zavírací dny (svátky) týdne, ověří, že data patří do týdne |
| `search_catalog` | agent | `ingredient` (název/id) | nabídky dodavatelů, `catalog_id`, ceny, dostupnost (simuluje externí službu, umí selhat) |
| `check_substitute` | agent | `original, substitute, week` | pravidlo alergenů pro každé dotčené jídlo |
| `search_documents` | agent | `query, k=4` | **RAG** s citacemi |
| `get_chef_feedback` | agent | `limit=20` | **dlouhodobá paměť**: opravy šéfkuchaře |
| `get_order` | agent, web | `week` | objednávka týdne, řádky, součty, varování |
| `draft_order` | agent | `week, lines: list[OrderLine], summary` | uloží návrh (Pydantic schéma řádku), validuje, **nic neodesílá** |
| `start_run`, `finish_run` | kód běhu | `week, force` / `week, status, message` | idempotence CronJobu, evidence běhů |
| `add_run_events` | kód běhu | `week, events: list[RunEvent]` | uloží průběh běhu pro web |
| `list_orders` | web | – | přehled objednávek |
| `list_runs`, `get_run_events` | web | – / `week, after_id` | přehled běhů a průběh běhu po částech (web se dotazuje každé 2 s) |
| `approve_order` | web (člověk) | `week, chef, packs{line_id: balení}, note` | schválení a uložení úprav do paměti |
| `reject_order` | web (člověk) | `week, chef, note` | zamítnutí |
| `send_order` | web (člověk) | `week` | odeslání **jen schválené** objednávky, idempotentní |
| `inject_fault` | testy | `tool, times, message` | vloží poruchu nástroje |

### Druhý MCP server: `mcp-server-fetch` (bonus)

Hotový MCP server [`mcp-server-fetch`](https://github.com/modelcontextprotocol/servers/tree/main/src/fetch)
(oficiální referenční server, závislost v `pyproject.toml`). `weekly_run.py` ho spouští jako podproces
přes **stdio** (`python -m mcp_server_fetch`), vedle našeho serveru přes HTTP. Jeden
`MultiServerMCPClient` tak drží dva servery se dvěma různými transporty.

- **K čemu:** ve státní svátek má bistro zavřeno ([směrnice](data/docs/smernice_objednavani.md)).
  Skladník si načte svátky týdne z veřejného API
  [OpenHolidays](https://openholidaysapi.org) (bez klíče), uloží je `set_closed_days` a výpočet
  potřeby je odečte. V týdnu 2026-W52 (24.–26. 12. = čt–so, nejsilnější dny) se objednávka sníží
  zhruba na 42 % a losos, který se podává jen čt–so, se neobjedná vůbec.
- **Bezpečnost:** `fetch` umí stáhnout libovolnou stránku, a tím by do agenta mohl pustit prompt
  injection z internetu. Middleware `FetchAllowlist` proto v kódu propustí jen URL
  `https://openholidaysapi.org/PublicHolidays?...`. URL navíc sestavuje kód (`holidays_url`),
  model ji jen předá. Server `fetch` respektuje `robots.txt`. API `date.nager.at`, které jsem
  zkoušel nejdřív, autonomní agenty v `robots.txt` zakazuje, proto OpenHolidays.
- **Když selže:** běh pokračuje bez svátků a agent to uvede v `open_issues`, šéfkuchař to při
  schválení zkontroluje. Vypnout jde proměnnou `FETCH_MCP=0`.

Chyby nástrojů jsou psané pro model: co se stalo a co dělat dál. Do agenta se vracejí jako
`ToolMessage` se `status="error"`, takže na ně agent může reagovat a běh nespadne. Nástroje
mají anotace `readOnlyHint` / `idempotentHint` / `openWorldHint`.

## 6. Spuštění lokálně

Potřeba: Python 3.12, [uv](https://docs.astral.sh/uv/) a API klíč k modelu.

```bash
uv sync                                   # závislosti (pyproject.toml + uv.lock)
cp .env.example .env                      # doplň ANTHROPIC_API_KEY (nebo jiný model, viz .env.example)

uv run python -m mcp_server.seed          # testovací data + RAG index -> var/restaurant.db
uv run python -m mcp_server.server        # terminál 1: MCP server http://127.0.0.1:8050/mcp
uv run uvicorn web.app:app --port 8080    # terminál 2: web šéfkuchaře http://127.0.0.1:8080
uv run python -m agent.weekly_run         # terminál 3: týdenní běh (to, co dělá CronJob)
```

Průběh běhu agenta je vidět živě ve webu: na stránce <http://127.0.0.1:8080> klikni na týden v tabulce
*Běhy agenta* (adresa je `/runs/<týden>`, např. `/runs/2026-W52`).

**Testovací menu platí jen na jeden týden**, a to na příští týden od data, kdy se databáze naplnila.
Běh pro pozdější týden nenajde menu a skončí chybou. Data pak naplň znovu (smaže to objednávky
i historii běhů): lokálně `uv run python -m mcp_server.seed`, v k3d
`MSYS_NO_PATHCONV=1 kubectl -n restaurant exec deploy/mcp -- /app/.venv/bin/python -m mcp_server.seed`.

Model se volí proměnnou `LLM_MODEL`: výchozí `anthropic:claude-haiku-5-5` (s ním jsou otestované
všechny scénáře), silnější `anthropic:claude-sonnet-5-5` nebo `anthropic:claude-opus-5-5`, `openai:<model>`, `litellm:<alias>` pro AI gateway z lekce 7, nebo **lokální model** v Ollamě:

```bash
ollama pull qwen3:14b
ollama create qwen3-14b-32k -f local_llm/Modelfile   # výchozí kontext Ollamy (4096 tokenů) na agenta nestačí
LLM_MODEL=local:qwen3-14b-32k uv run python -m agent.weekly_run
```

## 7. Spuštění v k3d

Potřeba: Docker, [k3d](https://k3d.io/), kubectl a vyplněný `.env`.

```bash
./k8s/deploy.sh      # vytvoří cluster hw2-restaurant (k8s/cluster.yaml), postaví 3 image,
                     # naimportuje je, vytvoří Secret z .env a nasadí k8s/ (kubectl apply -k)
```

- Web šéfkuchaře: <http://restaurant.localhost:8088>
- Ruční spuštění týdenního běhu (bez čekání na neděli):
  `kubectl -n restaurant create job --from=cronjob/weekly-order manual-$(date +%s)`
- Průběh agenta (streaming kroků do logu): `kubectl -n restaurant logs -f job/<jméno>`
- Stav přežije restart podu: `./k8s/scenario.sh restart` smaže pod MCP serveru a ukáže,
  že data v DB zůstala.

Manifesty v [k8s/](k8s/): `namespace`, `settings` (ConfigMap bez tajných údajů), `mcp`
(PVC + Deployment + Service), `web` (Deployment + Service + Ingress), `cronjob`. Vzor Secretu je v
[secret.example.yaml](k8s/secret.example.yaml), skutečný Secret vytváří `deploy.sh` z `.env`.

Na Windows spouštěj skripty v Git Bash. `scenario.sh` si sám nastaví `MSYS_NO_PATHCONV=1`,
aby Git Bash nepřepisoval cesty `/app/...` v `kubectl exec`.

### Ověřeno v k3d (Windows 11, Docker Desktop + WSL2, k3d 5.9, k3s 1.36)

Aktuální verze, čistý cluster založený podle tohoto návodu, 23. 12. 2026, objednávka na týden 2026-W53:

| Test | Výsledek |
|:--|:--|
| `deploy.sh` od nuly: cluster, 3 image, Secret z `.env`, `apply -k` | OK, asi 1 minuta (základní image už byly stažené), pody `mcp` a `web` běží, web přes Ingress vrací HTTP 200 |
| restart celého clusteru (`k3d cluster stop` / `start`) | OK, data i web fungují dál |
| scénář 1: Job z CronJobu → agent v podu → návrh | OK, 27 řádků, 27 235 Kč, bez varování, 1. 1. odečten jako zavřený den |
| scénář 2: vyprodaná smetana | OK, 26 řádků, 26 927 Kč, smetana ke šlehání místo smetany na vaření, 1 varování pro šéfkuchaře. Kód předtím odmítl 5 chybných návrhů, z toho 2 neúplné; uložil se až šestý, poslední povolený |
| scénář 3: katalog 2× selže | OK, agent se zotavil, 27 řádků |
| scénář 3b: MCP server dole (`replicas=0`) | OK, 1. pokus exit 1 (`Error`), po obnovení MCP Kubernetes Job zopakoval → `Completed`, 27 řádků |
| schválení šéfkuchařem přes web (Ingress) | OK, objednávka odeslána 4 dodavatelům |
| `restart`: smazání podu MCP serveru | OK, nový pod vidí stejná data (objednávka zůstala odeslaná) |
| scénář 4: nový běh ve stejném týdnu | OK, `STOP: … jen jedna objednávka za týden`, nic neodesláno podruhé |

Dřívější verze, 17. 12. 2026:

| Test | Výsledek |
|:--|:--|
| bonusy (17. 12. 2026, týden W52): druhý MCP server `fetch` jako podproces v podu agenta | OK, svátky 24.–26. 12. načteny z OpenHolidays, uloženy jako zavírací dny, návrh 21 řádků za 11 852 Kč (losos neobjednán) |
| bonusy: průběh běhu ve webu přes Ingress (`/runs/2026-W52`) | OK, 51 událostí (plán, delegace, nástroje), stav `done` |
| aktualizace s existující DB na PVC | OK, migrace doplnila sloupec `menu.days`, data zůstala |

Chyba nalezená při nasazení: Kubernetes do podů vkládá proměnné služeb (`MCP_PORT=tcp://10.43.x.x:8050`
za Service `mcp`) a ty přepsaly konfiguraci MCP serveru. Pody proto mají `enableServiceLinks: false`
a port je v manifestu nastavený výslovně.

Druhá chyba: s dvěma uzly si kontejnery clusteru po restartu Dockeru mohly prohodit IP adresy. Certifikát
kubeletu pak neseděl a `kubectl exec` (a s ním `scenario.sh`) přestal fungovat. Cluster má proto jeden uzel (`agents: 0`).

## 8. Testovací scénáře

Lokálně: `uv run python -m scenarios.run_scenario <n>` (běží MCP server). V clusteru:
`./k8s/scenario.sh <n>`. Lokálně si každý scénář připraví data a na konci **automaticky ověří**
výsledek v databázi (PASS/FAIL). Skript pro cluster připraví data, spustí Job a vypíše jeho log a stav,
výsledek je vidět ve webu. Scénář 4 v clusteru předpokládá, že jsi návrh ze scénáře 1 ve webu schválil.

| # | Scénář | Data | Očekávané chování |
|:--|:--|:--|:--|
| **1** | **Běžný týden** od spuštění po výsledek | `base` | Agent naplánuje práci, deleguje na sub-agenty a uloží návrh (`draft`) se zhruba 27 řádky u 4 dodavatelů. Souhrn cituje dokumenty, žádná potřeba nezůstane nepokrytá, běh je `done`, **nic se neodeslalo**. Šéfkuchař pak ve webu schválí a odešle. |
| **2** | **Složitější případ:** více nástrojů, DB i RAG | `cream-out`: smetana na vaření je vyprodaná u obou dodavatelů | `search_catalog` ukáže nedostupnost. Agent hledá v dokumentech náhradu (receptury, podmínky mlékárny) a ověří ji `check_substitute`. **Smetana ke šlehání 33 %** projde, **sójová alternativa** ne (přidala by alergen 6). Řádek má `substitute_for` a citaci. Kdyby agent sóju přesto navrhl, `draft_order` ji odmítne. Zohlední i novinku bez historie a opravy šéfkuchaře z paměti (losos méně, hranolky více). |
| **3** | **Nástroj skončí chybou** | `catalog-down`: první 2 volání `search_catalog` vrátí HTTP 503 | Agent dostane chybu jako výsledek nástroje (ne pád). Zopakuje volání a pokračuje, návrh se uloží. Ověřuje se, že porucha opravdu nastala i že se agent zotavil. |
| **3b** | **Služba není dostupná** | MCP server neběží | `weekly_run` se 3× pokusí připojit, pak skončí s **exit 1**. Kubernetes Job běh zopakuje (`backoffLimit: 2`). Opakování je bezpečné. Totéž platí při výpadku LLM API (běh se zaeviduje jako `failed`, retry má `attempt` 2). |
| **4** | **Pravidlo zastaví agenta / vyžaduje člověka** | objednávka týdne je schválená a odeslaná | Nové spuštění (retry CronJobu nebo ruční job, i s `--force`) **agenta vůbec nespustí**: `start_run` vrátí `allowed: false`, běh je `blocked`. Objednávka týdne zůstane jedna a dodavatelům nic neodejde podruhé. I přímé volání `draft_order` pravidlo odmítne. Druhá část pravidla: **bez člověka se nic neodešle**, agent nemá `send_order` a `send_order` odmítne neschválenou objednávku. |

Scénáře 3b a 4 nevolají LLM, scénáře 1–3 potřebují API klíč (nebo lokální model).

Scénáře objednávají vždy **příští týden** od dnešního data. Při běhu 17. 12. 2026 to byl vánoční
týden 2026-W52, takže scénář 1 navíc ověřuje svátky z druhého MCP serveru (kontrola se zapne jen pro W52).

### Výsledky lokálního běhu (model `anthropic:claude-haiku-5-5`)

| Scénář | Výsledek | Co se stalo |
|:--|:--|:--|
| 1 | **OK** (6/6 kontrol) | 27 řádků u 4 dodavatelů, 38 361 Kč, žádná varování, souhrn s citacemi, nic neodesláno |
| 2 | **OK** (5/5) | „Smetana na vaření 31 % → Smetana ke šlehání 33 %“, sója nepoužita, citace receptury a podmínek mlékárny |
| 3 | **OK** (2/2) | katalog 2× vrátil HTTP 503, agent volání zopakoval a návrh uložil. V `open_issues` upozornil, že ceny vajec a salátu má šéfkuchař ověřit |
| 3b | **OK** | MCP server nedostupný → 3 pokusy o spojení → exit 1 |
| 4 | **OK** (4/4) | běh zastaven pravidlem i s `--force`, stále 1 objednávka, nic neodesláno podruhé |

**Co ukázaly první běhy (a proč je v kódu víc pojistek, než se zdá nutné):**
- Haiku v prvním běhu scénáře 1 volal `check_substitute` se stejnými argumenty dokola, dokud ho
  nezastavil limit 40 volání modelu. Běh skončil jako `failed` (pojistka zafungovala). Proto vznikl
  `RepeatedCallGuard`: další běh ho dvakrát zastavil a agent pokračoval k uložení návrhu.
- Ve scénáři 2 agent vymýšlel stále nové varianty dotazů do `search_documents` a návrh neuložil.
  Proto má orchestrátor limit 8 dotazů a v promptu rozpočet kroků. Další běh potřeboval 15 volání
  nástrojů místo zhruba 60.
- Ve scénáři 3 chtěl agent přidat „Sójovou alternativu smetany“, přestože smetana byla dostupná.
  `draft_order` řádek odmítl (surovina není v recepturách a není uvedená jako náhrada) a agent
  návrh opravil. Přesně proto rozhoduje o pravidlech kód, ne model.
- Když chybí shrnutí, `draft_order` vrátí chybu a agent návrh uloží znovu se zdůvodněním.
- Po přidání kontroly citací (23. 12. 2026, týden W53) prošly všechny scénáře znovu. Ve scénářích 2 a 3 agent
  nejdřív citoval jako dokument nástroj `get_chef_feedback`, kód návrh odmítl a agent citaci opravil.
- Jeden pozdější běh scénáře 2 selhal: agent poslal `nakupci` současně se `skladnik`, takže nákupčí neměl seznam
  surovin, a nakonec uložil návrh s jediným řádkem, který se tvářil jako hotový. Proto kód nově hlídá pořadí
  sub-agentů i úplnost návrhu. Po opravě prošlo všech 7 běhů (scénář 2 třikrát, ostatní jednou), návrhy
  scénářů 1–3 měly vždy 27 řádků.
- Až při práci na bonusech se ukázalo, že deepagents 0.7.53 už nástroj `write_todos` nepřidává
  automaticky. Agent se o plánování pokoušel, dostal chybu „not a valid tool“ a pokračoval bez plánu.
  Testy to nezachytily, protože jen o krok později agent návrh stejně uložil. Plánování je teď zapnuté
  výslovně (`TodoListMiddleware`) a v logu i ve webu je vidět, jak agent plán odškrtává.

### Porovnání modelů: lokální vs. cloud (bonus)

Stejné scénáře 1–3 se stejným kódem, nástroji a limity, liší se jen `LLM_MODEL`.
Spouští [scenarios/compare_models.py](scenarios/compare_models.py), který počítá každé volání
modelu a nástroje včetně sub-agentů (callback LangChainu). Měřeno 17. 12. 2026, týden W52 (Vánoce).

- **cloud:** `anthropic:claude-haiku-5-5` (Claude API)
- **lokálně:** `local:qwen3-14b-32k` = qwen3:14b (Q4) v Ollamě na RTX 4060 Ti 16 GB, kontext 32k
  ([local_llm/Modelfile](local_llm/Modelfile))

| Model | Scénář | Výsledek | Kontroly | Čas | Volání modelu | Volání nástrojů (chyby) | Tokeny vstup / výstup | Cena |
|:--|:--|:--|:--|--:|--:|--:|--:|--:|
| Haiku 5.5 | 1 | ✅ OK | 8/8 | 1 min 55 s | 20 | 82 (4) | 321 134 / 30 716 | $0,047 |
| Haiku 5.5 | 2 | ✅ OK | 5/5 | 1 min 40 s | 20 | 49 (0) | 360 788 / 23 739 | $0,048 |
| Haiku 5.5 | 3 | ✅ OK | 2/2 | 1 min 38 s | 22 | 51 (3) | 400 997 / 21 899 | $0,051 |
| qwen3:14b lokálně | 1 | ❌ nesplněno | 6/8 | 7 min 54 s | 12 | 11 (1) | 75 921 / 10 710 | 0 (elektřina) |
| qwen3:14b lokálně | 2 | ❌ nesplněno | 3/5 | 11 min 19 s | 18 | 15 (4) | 111 913 / 15 827 | 0 |
| qwen3:14b lokálně | 3 | ✅ OK | 2/2 | 16 min 34 s | 12 | 32 (2) | 105 332 / 21 401 | 0 |

Chyby nástrojů u Haiku ve scénáři 3 jsou ty dvě vložené poruchy katalogu a jedno zablokované
opakované volání. Zbylé chyby jsou dotazy na ještě neexistující objednávku nebo odmítnuté řádky,
na které agent reagoval.

**Co z toho plyne:**
- **Haiku** splnil všechny scénáře. Návrh má vždy 21 řádků u 4 dodavatelů (11 852–12 212 Kč),
  svátky jsou odečtené, souhrn cituje dokumenty. Běh trvá kolem 1,5 minuty a stojí asi 1 Kč.
- **qwen3:14b** zvládá jednotlivé kroky: plánování, delegaci na sub-agenty, druhý MCP server
  (svátky uložil správně ve všech třech bězích) i zotavení po chybě nástroje (scénář 3). Selhává
  na delší práci s čísly: ve scénářích 1 a 2 sestavil jen **3 řádky** místo 21, vymýšlel si
  množství (např. 80 kg hranolek při potřebě 2,7 kg) a necitoval zdroje. Ve scénáři 3 sestavil
  19 řádků, ale s 6 varováními kontroly.
- **Pravidla v kódu zafungovala u obou modelů.** Špatný návrh lokálního modelu nepoškodil nic:
  `draft_order` vrátil 21 varování („Chybí řádek…“, „objednáno 80 kg, potřeba jen 2,71“),
  návrh zůstal ve stavu `draft` a bez šéfkuchaře se nic neodeslalo. Sójovou náhradu s novým
  alergenem nepoužil ani jeden model.
- **Volba pro produkci:** cloudový model. Lokální model je 5–10× pomalejší (běh trvá 8–17 min,
  což se do jednoho nedělního běhu vejde), data neopouštějí počítač a nic nestojí. Spolehlivost
  14B modelu na této úloze ale nestačí. Pomohl by větší lokální model, nebo menší úkoly pro
  sub-agenty (např. nákupčí po jednom dodavateli).

### Automatické testy (bez LLM)

```bash
uv run pytest        # 26 testů: výpočet potřeby, pravidlo alergenů, 1 objednávka/týden,
                     # idempotence běhu i odeslání, retry po chybě, paměť šéfkuchaře,
                     # vložená porucha, evaluace RAG (hit@3) a citace, zavírací dny
                     # (odečet podle dnů v týdnu a dnů podávání), allowlist pro fetch, průběh běhu
```

## 9. Bonusy

| Bonus | Kde |
|:--|:--|
| sub-agenti (lekce 7) | `skladnik`, `nakupci` s vlastním kontextem a vlastní sadou nástrojů |
| schválení člověkem | web: úprava balení, schválení/zamítnutí. Odeslání jen po schválení. |
| dlouhodobá paměť | `chef_feedback`: úpravy při schválení se ukládají, agent je čte příští týden (`get_chef_feedback`) |
| skills (`SKILL.md`) | [agent/skills/tydenni-objednavka/SKILL.md](agent/skills/tydenni-objednavka/SKILL.md) |
| strukturovaný výstup (Pydantic) | vstup `draft_order` (`OrderLine`), výsledek běhu `RunReport` (`response_format`) |
| databáze jako MCP server | jediný přístup k DB je přes MCP |
| **druhý, už existující MCP server** | `mcp-server-fetch` přes stdio: státní svátky z OpenHolidays API, omezený allowlistem (viz [kapitola 5](#druhý-mcp-server-mcp-server-fetch-bonus)) |
| webové rozhraní | FastAPI schvalovací stránka |
| zobrazení průběhu (streaming) | `agent.astream` → log Jobu **a živě ve webu** (`/runs/<týden>`, události přes MCP `add_run_events` / `get_run_events`) |
| **porovnání lokálního a cloudového modelu** | [scenarios/compare_models.py](scenarios/compare_models.py), výsledky v [kapitole 8](#porovnání-modelů-lokální-vs-cloud-bonus) |
| automatické testy + evaluace RAG | [tests/test_rules.py](tests/test_rules.py) |

## 10. Bezpečnost

- API klíče jsou jen v `.env` (v `.gitignore`) a v clusteru v `Secret` vytvořeném z `.env`.
  V repozitáři je jen [.env.example](.env.example) a [k8s/secret.example.yaml](k8s/secret.example.yaml)
  bez hodnot.
- Kontejnery běží jako neprivilegovaný uživatel (`runAsNonRoot`, `allowPrivilegeEscalation: false`).
- Agent nemá nástroje pro schválení ani odeslání. Ty by nešly zavolat ani při prompt injection
  v dokumentu.
- Jediný nástroj s přístupem na internet (`fetch`) kód pouští jen na API svátků (`FetchAllowlist`).
- Omezení: MCP server v clusteru není autentizovaný (je dostupný jen uvnitř namespace přes
  `ClusterIP`). V produkci by nástroje `approve_order` a `send_order` potřebovaly autentizaci
  schvalovatele a NetworkPolicy.

## 11. Struktura repozitáře

```
mcp_server/   server.py (MCP nástroje), logic.py (pravidla), db.py (schéma), rag.py, seed.py, Dockerfile
agent/        weekly_run.py (CronJob vstup), agent.py (deep agent), model.py, skills/, Dockerfile
web/          app.py (schválení šéfkuchařem), Dockerfile
data/docs/    9 dokumentů pro RAG
k8s/          cluster.yaml, manifesty, deploy.sh, scenario.sh
scenarios/    4 testovací scénáře end-to-end, compare_models.py (porovnání modelů)
local_llm/    Modelfile pro lokální model v Ollamě (kontext 32k)
tests/        pytest bez LLM
```
