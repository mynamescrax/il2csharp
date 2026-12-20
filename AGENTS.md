# AGENTS.md

`il2csharp` is an IL2CPP → C# decompiler: `global-metadata.dat` +
`GameAssembly.dll` in, a C# tree out, every body lifted from native x64.
Normative architecture and coding invariants live in `CLAUDE.md`.

## First reads

1. `CLAUDE.md` — architecture, mandatory invariants and contracts.
2. `docs/construct-mapping.md` — native-to-C# recovery mapping and limits.
3. `docs/windows-dotnet-path.md` — required .NET environment rule on Windows.

## Code map

- `il2csharp.py` — thin CLI launcher (CRLF **with** UTF-8 BOM).
- `il2cpp/` — the package (all CRLF, no BOM; public names re-exported from
  `il2cpp/__init__.py`):
  - `metadata.py`, `binary.py` — `global-metadata.dat` (v24–v31, v39) and PE/ELF frontends.
  - `runtime/` — `Il2Cpp`: registrations, usage slots, EH4, helper recognition (`core.py` holds the class; `registration`, `types`, `fields`, `eh`, `helpers`, `meta`).
  - `lifter/` — symbolic x64 over `iced-x86` (`state`, `values`, `insn`, `calls`, `render`, `integer`, `aggregates`).
  - `expr.py` — `Expr` values (text + il2cpp type tuple + kind).
  - `dec/` — CFG + structured decompiler (`build`, `analyze`, `structure`, `flow`, `highlevel`, `dataflow`, `seh`, `sugar`, `textpass`, `emit`, `ifaceprune`, `typechecks`).
  - `constructors.py`, `emitter.py`, `headers.py`, `cli.py`, `demo.py`, `arm64.py` scaffold.
- `tests/` — portable unit and compiled-behavior test suite (LF).
- `tools/` — `inspect_methods.py`, `validate_corpus.py`, `compile_gate.py`, `compile_corpus.py`, `roslyn_gate.cs`, `csharp_smoke.py`, `dump_decls.py`, `extract_decls.py`, `diff_decls.py`, `compare_outputs.py`, `make_goldens.py`, `goldens_hash_only.py`, `corpus_common.py`, `verify_release.py`.
- `work/`, `testgame/`, `final_out/` — local-only, git-ignored.

## Session setup (PowerShell)

For every .NET invocation, including `dotnet --version`, set
`DOTNET_ADD_GLOBAL_TOOLS_TO_PATH=false` in the **child process environment**
before launch. Use `tests/dotnet_case.py` for compiled behavior tests. Never
edit the permanent Windows user `Path`. See `docs/windows-dotnet-path.md`.

On this workstation run one build or test job at a time, with one worker.

```powershell
$env:PYTHONHASHSEED = '0'
$env:DOTNET_ADD_GLOBAL_TOOLS_TO_PATH = 'false'
```

## Common commands

- **Fast demo check:** `python -m pytest -q tests/test_demo.py`
- **Full test suite:** `python -m pytest -q`
- **Syntax / import check:** `python -m compileall -q il2cpp tools tests il2csharp.py` and `python -c "import il2cpp"`
- **CLI demo run:** `python il2csharp.py --demo --strict -o demo_out1`
- **Lift one method:** `python tools/inspect_methods.py --metadata <file> --binary <file> --mi <row>`

## Iron contracts

- **Line endings & BOM** (enforced by `tests/test_source_format.py`):
  - `il2cpp/**/*.py` are **CRLF, no BOM**. Edit via binary read/write and verify `d.count(b'\r\n') == d.count(b'\n')` after every touch.
  - `il2csharp.py` is **CRLF with UTF-8 BOM**.
  - `tests/**/*.py`, `tools/**/*`, and `*.md` are **LF, no BOM**.
- Never open a target file for writing until assertions pass in memory.
- Always set `PYTHONHASHSEED=0` when comparing outputs or running tests.
- Never track or publish licensed game data, decompiled output, or secrets.
- Decline-by-default: every unproven native shape keeps an honest fallback or raises `IncompleteLift`; never fabricate values, signatures, or stubs.
