"""The ordering deep agent: an orchestrator ("vedoucí nákupu") with two sub-agents.

    orchestrator   plans (write_todos), reads the skill, delegates, checks the rules
                   in documents and saves the draft with draft_order
    skladnik       how much is needed      forecast_needs, get_menu, get_sales, get_stock, get_chef_feedback,
                                           set_closed_days + `fetch` from the SECOND MCP server (public holidays)
    nakupci        from whom and what      search_catalog, check_substitute, search_documents

Why a deep agent (lesson 7) and not one create_agent loop: the job is long
(30+ ingredients x catalog lookups), so the sub-agents keep the raw tables and
catalog listings in their OWN context and return only conclusions; the
orchestrator plans with write_todos and follows a SKILL.md procedure.

What the agent may NOT do is decided here, in code: it only ever gets
AGENT_TOOLS. approve_order / send_order exist on the MCP server but are never
loaded into the agent - only the chef (web UI) can call them.
"""

from __future__ import annotations

import json
from pathlib import Path

from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    TodoListMiddleware,
    ToolCallLimitMiddleware,
)
from langchain_core.messages import ToolMessage
from pydantic import BaseModel, Field

from agent.model import get_model

SKILLS_DIR = Path(__file__).parent / "skills"

ORCHESTRATOR_TOOLS = {"get_chef_feedback", "search_documents", "check_substitute", "draft_order", "get_order"}
SKLADNIK_TOOLS = {"forecast_needs", "get_menu", "get_sales", "get_stock", "get_chef_feedback", "set_closed_days"}
NAKUPCI_TOOLS = {"search_catalog", "check_substitute", "search_documents"}
AGENT_TOOLS = ORCHESTRATOR_TOOLS | SKLADNIK_TOOLS | NAKUPCI_TOOLS
# Second, existing MCP server (mcp-server-fetch). Optional: without it the run goes on
# and the agent reports that holidays were not checked.
FETCH_TOOL = "fetch"
# Code-side allowlist: the fetch tool may read only the public-holiday API, nothing else
# (no arbitrary web pages = no prompt injection from the internet, no data leaving the cluster).
ALLOWED_FETCH_PREFIX = "https://openholidaysapi.org/PublicHolidays?"

# Hard limits - the agent must not run forever (HW core requirement 7).
MAX_MODEL_CALLS = 40          # orchestrator model calls per run
MAX_TOOL_CALLS = 60           # orchestrator tool calls per run
MAX_DRAFTS = 6                # draft_order calls per run (first try + fixes)
MAX_LOOKUPS = 8               # search_documents / check_substitute calls of the orchestrator
SUBAGENT_MAX_MODEL_CALLS = 25
# LangGraph super-steps: a safety net only. One model call passes ~7 middleware
# nodes, so 40 model calls ~ 280 steps - MAX_MODEL_CALLS must trip first.
RECURSION_LIMIT = 400


class RepeatedCallGuard(AgentMiddleware):
    """Code-side loop breaker: the same tool with the same arguments runs at most
    MAX_SAME_CALL times per run. Further copies are not executed - the model gets
    an error telling it to move on. (Seen in practice: a small model calling
    check_substitute with identical arguments 40x until the call limit stopped it.)"""

    MAX_SAME_CALL = 2

    def __init__(self) -> None:
        super().__init__()
        self.counts: dict[str, int] = {}

    def _blocked(self, request) -> ToolMessage | None:
        call = request.tool_call
        if call["name"] in ("write_todos", "task", "read_file", "ls"):
            return None
        key = call["name"] + json.dumps(call.get("args", {}), sort_keys=True, ensure_ascii=False, default=str)
        self.counts[key] = self.counts.get(key, 0) + 1
        if self.counts[key] <= self.MAX_SAME_CALL:
            return None
        return ToolMessage(
            content=(f"OPAKOVANÉ VOLÁNÍ: {call['name']} se stejnými argumenty už proběhlo "
                     f"{self.MAX_SAME_CALL}× a výsledek se nezmění. Nevolej ho znovu - použij výsledek, "
                     "který už máš, a pokračuj dalším krokem plánu (např. draft_order)."),
            tool_call_id=call["id"], name=call["name"], status="error")

    def wrap_tool_call(self, request, handler):
        return self._blocked(request) or handler(request)

    async def awrap_tool_call(self, request, handler):
        return self._blocked(request) or await handler(request)


class SkladnikFirst(AgentMiddleware):
    """`nakupci` needs the list of ingredients that `skladnik` produces. A model that starts
    both at once sends the buyer off with no list, so code makes the second one wait."""

    def _blocked(self, request) -> ToolMessage | None:
        call = request.tool_call
        if call["name"] != "task" or (call.get("args") or {}).get("subagent_type") != "nakupci":
            return None
        messages = request.state["messages"]
        skladnik_calls = {c["id"] for m in messages for c in getattr(m, "tool_calls", None) or []
                          if c["name"] == "task" and c["args"].get("subagent_type") == "skladnik"}
        if any(isinstance(m, ToolMessage) and m.tool_call_id in skladnik_calls and m.status != "error" for m in messages):
            return None
        return ToolMessage(
            content=("POŘADÍ: `nakupci` potřebuje seznam surovin a množství od `skladnik`. Počkej na jeho odpověď "
                     "a pak zavolej `nakupci` znovu i s celým seznamem."),
            tool_call_id=call["id"], name=call["name"], status="error")

    def wrap_tool_call(self, request, handler):
        return self._blocked(request) or handler(request)

    async def awrap_tool_call(self, request, handler):
        return self._blocked(request) or await handler(request)


class FetchAllowlist(AgentMiddleware):
    """The fetch tool comes from a generic MCP server that can read any URL.
    Code restricts it to the holiday API - the model cannot widen that."""

    def _blocked(self, request) -> ToolMessage | None:
        call = request.tool_call
        if call["name"] != FETCH_TOOL:
            return None
        url = str((call.get("args") or {}).get("url", ""))
        if url.startswith(ALLOWED_FETCH_PREFIX):
            return None
        return ToolMessage(
            content=f"ZAKÁZÁNO: fetch smí číst jen {ALLOWED_FETCH_PREFIX}... (státní svátky). URL '{url[:100]}' nebyla načtena.",
            tool_call_id=call["id"], name=call["name"], status="error")

    def wrap_tool_call(self, request, handler):
        return self._blocked(request) or handler(request)

    async def awrap_tool_call(self, request, handler):
        return self._blocked(request) or await handler(request)


def holidays_url(week: str) -> str:
    """OpenHolidays API query for Czech public holidays in Mon..Sat of `week`."""
    from datetime import date, timedelta

    monday = date.fromisocalendar(int(week[:4]), int(week[6:]), 1)
    saturday = monday + timedelta(days=5)
    return (f"{ALLOWED_FETCH_PREFIX}countryIsoCode=CZ&languageIsoCode=CS"
            f"&validFrom={monday.isoformat()}&validTo={saturday.isoformat()}")


class RunReport(BaseModel):
    """Structured result of one weekly run (Pydantic, returned as structured_response)."""

    week: str = Field(description="ISO týden objednávky")
    draft_saved: bool = Field(description="zda byl návrh uložen nástrojem draft_order")
    total_czk: float = Field(description="celková cena návrhu bez DPH podle posledního draft_order, 0 pokud neuložen")
    suppliers: list[str] = Field(description="dodavatelé v návrhu")
    substitutions: list[str] = Field(description="použité náhrady ve tvaru 'původní -> náhrada (důvod)'")
    open_issues: list[str] = Field(description="co musí šéfkuchař rozhodnout nebo zkontrolovat")
    sources: list[str] = Field(description="citované dokumenty [zdroj: ...]")


SYSTEM_PROMPT = """Jsi vedoucí nákupu restaurace Bistro U Lípy. Každou neděli večer připravuješ NÁVRH \
objednávky surovin na příští týden. Šéfkuchař ho v pondělí ráno schválí - ty nic neodesíláš \
a odeslat ani nemůžeš.

Postup najdeš ve skillu `tydenni-objednavka` (/skills/tydenni-objednavka/SKILL.md) - přečti si ho \
a nejdřív si naplánuj práci nástrojem write_todos.

Rozdělení práce:
- `skladnik` (sub-agent) zjistí, kolik čeho je potřeba (výpočet dělá nástroj forecast_needs).
- `nakupci` (sub-agent) najde v katalogu nabídky (catalog_id, balení, cena) a náhrady za nedostupné suroviny.
- Nejdřív zavolej jen `skladnik`. Až odpoví, předej jeho CELÝ seznam surovin a množství sub-agentovi `nakupci`.
- Ty ověříš pravidla v dokumentech (search_documents), sestavíš řádky a uložíš návrh nástrojem draft_order.

Pravidla:
- Čísla ber jen z výsledků nástrojů. Nevymýšlej catalog_id, ceny ani množství.
- Náhrada nesmí přidat do jídla nový alergen - vždy ji ověř check_substitute (draft_order to kontroluje také).
- Každé tvrzení převzaté z dokumentu cituj ve tvaru [zdroj: soubor.md › sekce].
- Když nástroj vrátí chybu: přečti si ji. Dočasnou chybu (nedostupná služba) zkus znovu nejvýš 2×. \
Chybu ve vstupu oprav. Chybu z pravidla (PRAVIDLO ...) respektuj a uveď ji v open_issues.
- draft_order volej vždy se VŠEMI řádky a se summary najednou, nikdy ne na zkoušku - každé volání přepíše celý návrh.
- Když draft_order vrátí varování, oprav návrh a ulož ho znovu, nebo varování vysvětli v summary.
- Pokud nástroj řekne, že objednávka týdne už je schválená nebo odeslaná, nic dalšího nedělej a skonči.

Rozpočet: máš nejvýš 40 kroků a search_documents i check_substitute nejvýš 8×. Dokumenty hledej cíleně (podmínky dodavatelů z návrhu, náhrady), ne ke každé surovině. check_substitute volej JEN pro skutečnou náhradu jedné suroviny jinou surovinou. Návrh ulož draft_order nejpozději do 25. kroku - neuložený návrh je selhání celého běhu.

Na konci vrať strukturovaný výsledek (RunReport). Piš česky."""

SKLADNIK_PROMPT = """Jsi skladník Bistra U Lípy. Zjisti potřebu surovin na zadaný týden.
1. Svátky: pokud máš nástroj fetch, načti JEDNOU URL státních svátků ze zadání (JSON z openholidaysapi.org).
   Ve státní svátek má bistro zavřeno (interní směrnice). Svátky z odpovědi (pole startDate a name[].text)
   ulož nástrojem set_closed_days(week, days=[{date, reason}]); bez svátků zavolej set_closed_days(week, days=[]).
   Když fetch chybí nebo selže, set_closed_days nevolej a napiš "svátky neověřeny" do odpovědi.
2. Zavolej forecast_needs(week) - výpočet dělá kód (i odečet zavřených dnů), nepřepočítávej ho.
3. Zavolej get_chef_feedback a u dotčených surovin navrhni úpravu (např. losos méně, hranolky více).
4. Podívej se na get_menu kvůli poznámkám k jídlům (novinky, jídla jen některé dny).
Odpověz: řádek "Zavřeno: ..." (nebo "Zavřeno: nic" / "svátky neověřeny") a tabulka
ingredient_id | surovina | to_order z výpočtu | doporučené množství | jednotka | důvod úpravy.
Uveď jen suroviny s doporučeným množstvím > 0. Odpověď čte jiný agent, ne člověk - buď stručný."""

NAKUPCI_PROMPT = """Jsi nákupčí Bistra U Lípy. Dostaneš seznam surovin a množství.
Pro každou surovinu zavolej search_catalog a vyber DOSTUPNOU nabídku s nejnižší cenou za jednotku;
počet balení = množství / velikost balení zaokrouhlené nahoru (u ryb, salátu a žampionů dolů, pokud by přebytek byl > 20 %).
Když surovina není dostupná u nikoho: najdi náhradu (search_documents "náhrada <surovina>", search_catalog),
ověř ji check_substitute(original, substitute, week) a použij jen náhradu s allowed=true.
Když search_catalog vrátí chybu nedostupnosti služby, zkus to znovu (max. 2×); pokud to nejde, surovinu vynech a napiš to.
Zjisti minimální objednávku a dny závozu dodavatelů (search_documents) a uveď citace.
Odpověz tabulkou: catalog_id | produkt | dodavatel | balení | počet balení | cena celkem | substitute_for | důvod + citace.
Pod tabulku: součty po dodavatelích vs. minimální objednávka a seznam problémů. Odpověď čte jiný agent."""


def pick(tools: list, names: set[str]) -> list:
    return [t for t in tools if t.name in names]


def build_agent(mcp_tools: list, model=None):
    """Create the deep agent from tools loaded from the MCP servers (restaurant + optional fetch)."""
    missing = AGENT_TOOLS - {t.name for t in mcp_tools}
    if missing:
        raise RuntimeError(f"MCP server is missing tools: {sorted(missing)}")
    llm = model or get_model()

    def sub_limits() -> list:
        return [ModelCallLimitMiddleware(run_limit=SUBAGENT_MAX_MODEL_CALLS, exit_behavior="end"), RepeatedCallGuard()]

    skladnik_limits = sub_limits() + [
        FetchAllowlist(),
        ToolCallLimitMiddleware(tool_name=FETCH_TOOL, run_limit=2, exit_behavior="continue"),
    ]

    skladnik = {
        "name": "skladnik",
        "description": "Zjistí státní svátky v týdnu (zavírací dny) a potřebu surovin (výpočet z prodejů, receptur a skladu + opravy šéfkuchaře). Předej mu týden a URL svátků.",
        "system_prompt": SKLADNIK_PROMPT,
        "tools": pick(mcp_tools, SKLADNIK_TOOLS | {FETCH_TOOL}),
        "middleware": skladnik_limits,
    }
    nakupci = {
        "name": "nakupci",
        "description": "Najde nabídky dodavatelů (catalog_id, balení, ceny), náhrady za nedostupné suroviny a podmínky dodavatelů. Předej mu týden a seznam surovin s množstvím.",
        "system_prompt": NAKUPCI_PROMPT,
        "tools": pick(mcp_tools, NAKUPCI_TOOLS),
        "middleware": sub_limits(),
    }

    backend = CompositeBackend(
        default=StateBackend(),  # scratch files live in the graph state, nothing touches the disk
        routes={"/skills/": FilesystemBackend(root_dir=SKILLS_DIR, virtual_mode=True)},
    )
    return create_deep_agent(
        model=llm,
        tools=pick(mcp_tools, ORCHESTRATOR_TOOLS),
        subagents=[skladnik, nakupci],
        system_prompt=SYSTEM_PROMPT,
        backend=backend,
        skills=["/skills/"],
        response_format=RunReport,
        middleware=[
            # write_todos: deepagents 0.7.5x no longer adds the planning tool by default
            TodoListMiddleware(),
            SkladnikFirst(),
            ModelCallLimitMiddleware(run_limit=MAX_MODEL_CALLS, exit_behavior="end"),
            ToolCallLimitMiddleware(run_limit=MAX_TOOL_CALLS, exit_behavior="continue"),
            ToolCallLimitMiddleware(tool_name="draft_order", run_limit=MAX_DRAFTS, exit_behavior="continue"),
            ToolCallLimitMiddleware(tool_name="search_documents", run_limit=MAX_LOOKUPS, exit_behavior="continue"),
            ToolCallLimitMiddleware(tool_name="check_substitute", run_limit=MAX_LOOKUPS, exit_behavior="continue"),
            RepeatedCallGuard(),
        ],
        name="vedouci-nakupu",
    )


def task_message(week: str) -> str:
    return (
        f"Připrav návrh objednávky surovin na týden {week} (pondělí až sobota) a ulož ho nástrojem draft_order. "
        "Šéfkuchař ho schválí v pondělí ráno.\n"
        f"URL státních svátků pro skladníka: {holidays_url(week)}"
    )
