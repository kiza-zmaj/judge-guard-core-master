# AGENTza1%bolji — Dnevni Audit & +1% Brainstorm (17.12.2026 22:06 CET)

- **Repozitorijum i grana:** `https://github.com/kiza-zmaj/judge-guard-core-master` (`master`, bazni commit `a545e2c`)
- **Način rada:** Strogo statički *read-only* check loop i analiza telemetrije (bez izvršavanja testova, bez Python importa nad produkcionim modulima i bez ikakve izmene koda).
- **Korišćene metodologije:** `anti-hallucination-guardian`, `advanced-evaluation`, `brainstorming`.

---

## 1. Check Loop — Trenutno stanje JudgeGuard-a i njegovih funkcija

### 1.1 Prethodni `*AGENTza1%bolji.md` izveštaji
- U root-u grane `master` nije postojao prethodni `AGENTza1%bolji.md` niti datirani `*-AGENTza1%bolji.md` fajl, pa je ovo bazni **Dan 1** zapis.

### 1.2 Aktivna arhitektura i poređenje lokalnog stanja sa `master` granom
- **Globalna aktivacija plugina (`/home/kizamladjanijebac/.gemini/config/config.json`, L297–302):**
  - `"judge-guard": {"enabled": true}`
  - `"judgeguard-hooks": {"enabled": true}`
  - `"judgeguard-verifier-plugin": {"enabled": false}`
- **Plugin `judgeguard-hooks` (`v1.0.0`, aktivni lifecycle hook-ovi):**
  - Instaliran u `/home/kizamladjanijebac/.gemini/config/plugins/judgeguard-hooks/` i **identičan po kodu** (`diff -rq` razlikuje samo `__pycache__`) sa `plugins/judgeguard-hooks/lib/` na `origin/master`.
  - Dispečer `bin/jg-hook` obrađuje `SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse` i `Stop`:
    - `lib/gate.py`: `classify_tool` (razdvaja `ui_meta`, `clarify`, `read_only`, `mutating` uključujući analizu složenih shell komandi u `_split_shell_segments`), `handle_session_start`, `handle_pre_invocation` (Pre-Task Question Gate), `handle_pre_tool_use` (Question Gate + delegiranje u `HookGuardian` + `HybridLLMJudge.evaluate_step`).
    - `lib/llm_judge.py`: `HybridLLMJudge` — `PreToolUse` ide direktno na Google Gemini (`gemini-3.5-flash-lite` po podrazumevanom `config.py`), dok `Stop` ide na izolovani Codex CLI sandbox (`http://127.0.0.1:8003`, `gpt-5.6-terra`, `--sandbox read-only`) bez tihog fallback-a.
    - `lib/supervisor.py`: deterministički watchdog (`MAX_RETRIES = 1`) koji na drugi neuspeh zaključava sesiju (`lock_workflow` -> `HARD HALT`).
    - `lib/state.py`: `NvmeStore` sa SQLite WAL bazom (`/mnt/nvme/workspaces/kizamladjanijebac/judgeguard/judgeguard_hooks.db`, tabele `verdicts`, `audit_log`, `turns`), per-session JSON fajlovima u `sessions/` i offline git sync redom (`pending_github_sync.jsonl`).
    - `lib/github_sync.py`: `handle_stop`, `sync_turn_to_git`, `replay_pending_sync` (`Stop` koherentnost -> `WORK_LOG.md` -> commit samo izmenjenih fajlova u turnu -> `git push` ako nije `master`/`main` ili je dozvoljeno).
    - `lib/guardian_bridge.py`: dinamički učitava `HookGuardian` iz `~/.gemini/config/plugins/judge-guard/hooks/hook_guardian.py` i prosleđuje `SessionStart`, `PreInvocation`, `PreToolUse`, `PostToolUse`, `Stop`.
- **Plugin `judge-guard` (`v2.3.0`, live monitor, MCP i Read-Before-Edit):**
  - Nalazi se u `/home/kizamladjanijebac/.gemini/config/plugins/judge-guard/` (sam `hooks.json` ima `"enabled": false` na L3 jer ga poziva `guardian_bridge.py`).
  - Sadrži `hooks/hook_guardian.py`, MCP server `scripts/model_mcp.mjs` (`get_model_config`, `list_models`, `select_model`, `get_guardian_status`, `get_guardian_events`, `verify_action`, `app_get_guardian_state`), sidecar server `sidecars/model_config/server.mjs` (SSE `/api/events`) i `scripts/telemetry_store.mjs`.
  - **Opaženi arhitekturni jaz:** `judge-guard` (`v2.3.0`) trenutno nije deo `kiza-zmaj/judge-guard-core-master` na `master` grani, dok se u repou na `master` grani nalaze i stariji/paralelni moduli (`judge_guard.py`, `src/antigravity_core/guardian_agent.py`, `src/antigravity_core/judge_flow.py`, `packages/judgeguard_mcp_server/server.py`).
- **Opažena telemetrija (`~/.gemini/antigravity/plugin_data/judge-guard/`):**
  - `sessions_index.json`: **24** indeksirane sesije; `live_events.jsonl`: **260** linija.
  - Zbirni ishodi u `sessions_index.json`: `ALLOW=1764`, `PASS=1763`, `TRACK_READ=1478`, `TOOL_OK=1122`, `TRACK_EDIT=264`, `TRACK_WRITE=68`, `VERIFY_CLEARED=128`, `COMPASS=156`, `ANCHOR=15`, `ERROR_STREAK=32`, `STOP_ALLOW=23`, `DENY=5`, `STOP_CONTINUE=2`, `LOOP_BREAKER=1`.

### 1.3 Statički uočeni defekti i slepe tačke u kodu
1. **`gate.py` odsecanje prompta na `[:400]` & gruba logika `is_trivial_prompt` (`plugins/judgeguard-hooks/lib/gate.py`, L203–211, L249–263, L562–572):**
   - `is_trivial_prompt` vraća `True` za **svaki** string koji počinje sa `/` (L206).
   - `resolve_effective_prompt` vraća `raw[:400]` (L254), a `build_judge_payload` (`plugins/judgeguard-hooks/lib/llm_judge.py`, L117) ponovo odseca `(user_prompt or "")[:400]`. Zbog toga dugi promptovi (uključujući `/skill ...` instrukcije ili zadatke sa ograničenjima i ciljnim putanjama pri dnu) gube ključne zahteve pre slanja u `HybridLLMJudge`.
   - Obrnuto, ako ne-interaktivni/zakazani prompt ne počinje sa `/`, `PreToolUse` (L562–572) ga trajno blokira tražeći `ask_question`.
2. **Split-brain telemetrije između `judgeguard-hooks` i `judge-guard` (`state.py` vs `telemetry_store.mjs`):**
   - `NvmeStore.record_verdict` upisuje `HybridLLMJudge` (`evaluate_step`, `evaluate_stop`, `PRIMARY_FAIL`, `HALT`) presude u `judgeguard_hooks.db`, dok `telemetry_store.mjs` čita isključivo `live_events.jsonl`, `sessions_index.json` i `.hook_state.json`. Live Sidecar i MCP App zato ne vide LLM Judge blokade i `HARD HALT` događaje.
3. **`github_sync.py` `STOP_AFTER_CONTINUE` preskakanje provere (`plugins/judgeguard-hooks/lib/github_sync.py`, L306–317):**
   - Čim je `continuation_count >= 1`, naredni `Stop` resetuje brojač i vraća `{}` (`STOP_AFTER_CONTINUE`) bez novog poziva `evaluate_stop` i bez `sync_turn_to_git`.
4. **Lažni `run_command` Loop Breaker u `hook_guardian.py` (`~/.gemini/config/plugins/judge-guard/hooks/hook_guardian.py`, L640):**
   - `streak_key = f"{tool_name}:{raw_path or ''}"` — za `run_command` je `raw_path` uvek `None`, pa dve potpuno nepovezane komande koje pogreše dele isti ključ `"run_command:"` i okidaju `[JudgeGuard Loop Breaker]`.
5. **Kolizija po `basename` u `_transcript_mentions_read` (`hook_guardian.py`, L371–378) i neselektivno čišćenje `modified_unverified` (L692–695):**
   - Čitanje `app/config.py` može da propusti izmenu na `lib/config.py` pri fallback čitanju transkripta jer se poredi samo `basename`, a pokretanje bilo koje komande iz `VERIFY_COMMAND_RE` briše sve neproverene fajlove odjednom.

---

## 2. Evaluacija (`/advanced-evaluation` + `/anti-hallucination-guardian`)

Direktna rubrika na skali **1–5** (obrazloženje zasnovano na opaženom kodu i telemetriji dato je **pre** svake ocene, radi izbegavanja pristrasnosti i neosnovanog ocenjivanja):

| Kriterijum | Obrazloženje sa dokazima iz audita | Ocena (1–5) |
|---|---|---|
| **1. Path & Read-Before-Edit Grounding** | `hook_guardian.py` (L530–594) deterministički blokira nepostojeće putanje i nepročitane izmene/prepise, a `gate.py` `extract_grounding` (L342–360) prosleđuje stvarne `target_exists` i `is_new_file` činjenice u `HybridLLMJudge`. Umanjenje ocene zbog `basename` kolizije u `_transcript_mentions_read` (L371–378) i odsustva `judge-guard` izvora iz `master` repoa. | **4 / 5** |
| **2. PreToolUse & Stop-Gate Preciznost** | `classify_tool` (`gate.py` L155–175) precizno parsira složene read-only shell lance, a `evaluate_stop_codex` (`llm_judge.py` L307–427) radi u `--sandbox read-only` bez tihog fallback-a. Međutim, `[:400]` odsecanje prompta (`gate.py` L254, `llm_judge.py` L117), slepo propuštanje svih `/` promptova u `is_trivial_prompt` (L206) i `STOP_AFTER_CONTINUE` preskok ponovne provere (`github_sync.py` L306–317) smanjuju preciznost. | **3 / 5** |
| **3. Telemetrija i Sinhronizacija Plugina** | `live_events.jsonl` (260 linija) i `sessions_index.json` (24 sesije) pouzdano beleže `HookGuardian` tok. Ali SQLite `verdicts` i `HARD HALT` podaci iz `judgeguard_hooks.db` (`state.py`) uopšte ne stižu u `telemetry_store.mjs` / Live Monitor, a dva aktivna plugina žive u različitim repozitorijumskim granama/putanjama. | **2 / 5** |
| **4. Watchdog, Loop-Breaker & Drift Detekcija** | `supervisor.py` (L100–221) sprovodi strog `MAX_RETRIES = 1` + `HARD HALT` na NVMe, a `_step_trace_for_action` (`gate.py` L450–465) uspešno filtrira stare nevezane greške. Ipak, `calculate_local_drift` (`hook_guardian.py` L107–109) je ugašen na `0.0`, dok `streak_key` za `run_command` (L640) spaja nepovezane komande. | **3 / 5** |
| **5. Pokrivenost Testovima (Statički uvid)** | `plugins/judgeguard-hooks/tests/test_hooks_unit.py` (2051 linija) detaljno pokriva SSRF zaštitu, SQLite WAL konkurentnost, shell redirekcije, watchdog retry/halt i most ka `HookGuardian`. Nedostaju unit testovi za dugačke promptove preko 400 znakova, headless/non-interactive zadatke i `run_command` streak izolaciju. | **4 / 5** |

**Ukupni rezultat:** **16 / 25 (prosek 3.2 / 5)**.

---

## 3. Brainstorming — 2 Koraka za +1% Danas (`/brainstorming`)

### Korak 1: Divergencija (2–3 kandidata za +1% unapređenje)

1. **Kandidat A (Preporučeni): Pametno Head+Tail sažimanje korisničkog prompta umesto slepog `[:400]` odsecanja u `gate.py` i `llm_judge.py`**
   - **Dokaz iz audita:** `plugins/judgeguard-hooks/lib/gate.py` (L249–263, L298, L304, L309) i `plugins/judgeguard-hooks/lib/llm_judge.py` (L117) odsecaju `user_prompt` na fiksnih `[:400]` karaktera. Svaki složeniji zadatak koji počinje sa `/skill ...` ili listom fajlova gubi zadate putanje, zabrane i format izlaza pre nego što ga `evaluate_step` ili `evaluate_stop` vide.
   - **Složenost i rizik:** Vrlo mala — jedna čista helper funkcija `compact_prompt_window(text, max_chars=...)` (npr. `900` karaktera sa očuvanim početkom i krajem, uz normalizovane razmake), bez novih zavisnosti i bez promene šeme baze (`YAGNI`).
   - **Održavanje:** Visoka jasnoća, minimalan diff, pokriveno brzim unit testovima.

2. **Kandidat B: Jednosmerni telemetry bridge iz `NvmeStore.record_verdict` ka `judge-guard` `live_events.jsonl`**
   - **Dokaz iz audita:** `state.py` upisuje Gemini `DENY`, `PRIMARY_FAIL` i `HARD HALT` u SQLite `verdicts`, dok `telemetry_store.mjs` čita samo `live_events.jsonl`.
   - **Složenost i rizik:** Srednja — zahteva pažljivu izolaciju tokom testova da `JG_NVME_DIR` testovi nikada ne pišu u globalni `~/.gemini/antigravity/plugin_data/judge-guard/live_events.jsonl`. Bolji kandidat za **Dan 2**.

3. **Kandidat C: Izolacija `run_command` streak ključa po normalizovanoj komandi u `hook_guardian.py`**
   - **Dokaz iz audita:** `hook_guardian.py` L640 koristi `streak_key = f"{tool_name}:{raw_path or ''}"`, što spaja sve failing shell komande u isti streak.
   - **Složenost i rizik:** Mala izmena, ali `judge-guard` (`v2.3.0`) trenutno nije ni uključen u `kiza-zmaj/judge-guard-core-master` na `master` grani, pa bi izmena van repoa stvorila novi raskorak dok se plugin ne uveže u repozitorijum.

---

### Korak 2: Konvergencija — Izbor #1 i izvršni prompt za agenta

**Izabrano +1% unapređenje za danas:** **Kandidat A** — uvođenje determinističkog `head + tail` sažimanja prompta (umesto slepog `[:400]` odsecanja) u `plugins/judgeguard-hooks/lib/gate.py` i `plugins/judgeguard-hooks/lib/llm_judge.py`, uz očuvanje kompaktnosti tokena za sudiju i nove unit testove u `plugins/judgeguard-hooks/tests/test_hooks_unit.py`.

**Kriterijumi prihvatanja (Acceptance Criteria):**
1. Kratki promptovi (`<= max_chars`, npr. `<= 900` znakova) prolaze neizmenjeni (sa normalizovanim višestrukim belinama ili u originalnoj granici).
2. Dugački promptovi (`> 900` znakova, uključujući `/slash` promptove koji imaju putanje i zabrane na kraju teksta) čuvaju **i početak (nameru/komandu) i kraj (ograničenja, ciljni fajl, zabrane)** uz jasnu oznaku `...` u sredini, umesto tihog odsecanja nakon 400. karaktera.
3. Nijedna postojeća bezbednosna granica (`_sync_turn_state`, `NvmeStore`, `SYSTEM_PROMPT_STEP`, `SYSTEM_PROMPT_STOP`) nije oslabljena, `test_hooks_unit.py` i `test_plugin_validate.sh` prolaze 100%, a instalirani `~/.gemini/config/plugins/judgeguard-hooks/` ostaje usklađen ako se potvrdi sinhronizacija.

#### Gotov izvršni prompt za agenta (Copy-Paste Ready)

```text
Zadatak: Implementiraj +1% unapređenje tačnosti JudgeGuard sudija uklanjanjem slepog [:400] odsecanja prompta i zamenom determinističkim head+tail sažimanjem u `plugins/judgeguard-hooks/`.

Tačne putanje i fajlovi koje prvo MORAŠ pročitati (`read_file`) pre bilo kakve izmene:
1. Repozitorijum: `https://github.com/kiza-zmaj/judge-guard-core-master` (grana `master`; ako radiš lokalno u `/home/kizamladjanijebac/Documents/jude guard/judge-guard-core-master`, proveri trenutnu granu i status pre rada jer tamo postoje nekomitovane izmene na `feat/judgeguard-hooks` — najbolje izolovani worktree/grana od `master`).
2. `plugins/judgeguard-hooks/lib/gate.py` — posebno proveri:
   - `extract_prompt_fallback` (L214–246)
   - `resolve_effective_prompt` (L249–263)
   - `_sync_turn_state` (L266–313, linije sa `(prompt or "")[:400]`)
   - `handle_pre_tool_use` (L590–603)
3. `plugins/judgeguard-hooks/lib/llm_judge.py` — proveri `build_judge_payload` (L107–121).
4. `plugins/judgeguard-hooks/lib/github_sync.py` — proveri mesta gde se čita `active_topic_prompt` (L275–276, L336–356).
5. `plugins/judgeguard-hooks/tests/test_hooks_unit.py` — proveri postojeće testove za `resolve_effective_prompt`, `build_judge_payload` i `tail_transcript` (npr. L651–684, L891–950).
6. `plugins/judgeguard-hooks/tests/test_plugin_validate.sh` (L1–6).

Šta tačno treba da uradiš:
1. Dodaj jedan mali, čitljiv helper `bound_prompt_text(text: str | None, max_chars: int = 900) -> str` (u `lib/llm_judge.py` ili zajedničkom mestu bez cikličnih importa — proveri zavisnosti: `gate.py` importuje `lib.llm_judge`, a `llm_judge.py` importuje samo `lib.config`, pa je `lib/llm_judge.py` idealan za helper bez ciklusa!).
2. Helper treba da normalizuje suvišne nove redove/razmake (`" ".join((text or "").split())`):
   - Ako je dužina `<= max_chars`, vrati ceo string.
   - Ako je dužina `> max_chars`, sačuvaj početak (`head`) i kraj (`tail`) spojene markerom `" ... "` tako da ukupna dužina nikada ne pređe `max_chars` (slično postojećem stilu u `tail_transcript`, ali prilagođeno kompaktnom promptu).
   - Sačuvaj kompatibilnost ako se `bound_prompt_text` pozove sa manjim `max_chars` (npr. edge case `max_chars < 20`).
3. Zameni sirovo `[:400]` u:
   - `gate.py`: `extract_prompt_fallback`, `resolve_effective_prompt`, `_sync_turn_state`
   - `github_sync.py`: `handle_stop` (L276 `prompt[:400]` -> `bound_prompt_text(prompt)`)
   - `llm_judge.py`: `build_judge_payload` (`bound_prompt_text(user_prompt, max_chars=max_prompt_chars)` sa default `900`).
4. Nemoj menjati logiku `is_trivial_prompt`, `MAX_RETRIES = 1`, `HARD HALT` zaključavanja, SSRF allowlist-a niti dirati druge projekte u repozitorijumu.
5. U `plugins/judgeguard-hooks/tests/test_hooks_unit.py` dodaj unit testove koji dokazuju:
   - prompt dužine 1200+ znakova gde su na kraju ključna ograničenja (npr. `"DO NOT EDIT judge_guard.py; write only to /tmp/report.md"`) čuva i početnu nameru i završna ograničenja u `build_judge_payload` i `resolve_effective_prompt`;
   - kratki prompt ostaje netaknut;
   - granica dužine `<= 900` se uvek poštuje.

Obavezna verifikacija nakon izmene:
- `python3 -m unittest discover -s plugins/judgeguard-hooks/tests -p 'test_hooks_unit.py' -v`
- `bash plugins/judgeguard-hooks/tests/test_plugin_validate.sh`
- Prijavi tačan broj prošlih testova i `git diff --stat` pre završetka.
```
