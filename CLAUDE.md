# CLAUDE.md

Guidance for working in `il2csharp`.

## What this is

`il2csharp` is a from-scratch IL2CPP → C# decompiler: `global-metadata.dat` +
`GameAssembly.dll` (or `libil2cpp.so`) in, a C# source tree out, lifting
Windows x64 method bodies directly from native code.

- `il2cpp/metadata.py`, `binary.py` — `global-metadata.dat` (v24–v31, v39) and PE/ELF frontends.
- `il2cpp/runtime/` — `Il2Cpp` registration, type, field, EH4, and runtime-helper decoding (`core.py`, `registration.py`, `types.py`, `fields.py`, `eh.py`, `helpers.py`, `meta.py`).
- `il2cpp/lifter/` — symbolic Windows x64 lifter over `iced-x86` (`state.py`, `values.py`, `insn.py`, `calls.py`, `render.py`, `integer.py`, `aggregates.py`).
- `il2cpp/dec/` — CFG construction and structured decompiler (`build.py`, `analyze.py`, `structure.py`, `sugar.py`, `seh.py`, `flow.py`, `dataflow.py`, `highlevel.py`, `textpass.py`, `emit.py`, `ifaceprune.py`, `typechecks.py`).
- `il2cpp/constructors.py`, `emitter.py`, `headers.py`, `cli.py`, `demo.py` — constructor recovery, C# emission, C11/C++17 header emission, CLI, and synthetic demo.
- `il2cpp/arm64.py`, `arm64_dec.py` — optional ARM64 disassembly scaffold (probe/decls only; symbolic body lifting is Windows x64 only).

Public names are re-exported from `il2cpp/__init__.py`. See
`docs/construct-mapping.md` for native-to-C# construct coverage and limits.

## Commands

```text
python il2csharp.py --demo --strict -o demo_out1
python il2csharp.py <game-dir-or-metadata> -o <outdir> [options]
  --only NAMES     comma-separated assembly substring filters
  --types NAME     filter by full type name
  --workers N      chunked parallel emission (0 = half cores, max 8)
  --decls-only     signatures only, skip body lifting
  --strict         fail on any structured-lifting fallback
  --probe          report registrations/modules without writing a tree
  --emit-h         also emit il2cpp.h (C11/C++17)
  --bodies [FILE]  write selected lifted bodies JSON to a new file
  --json           machine-readable summary on stdout
  --manifest FILE  save summary JSON to a new file
  --publicize      compile-gate mode: make members public, drop readonly
  --raw-addr       compile-gate mode: route raw pointers through __addr(E)
```

Testing and verification:
- `PYTHONHASHSEED=0 python -m pytest -q` (full portable suite; on Windows also set `DOTNET_ADD_GLOBAL_TOOLS_TO_PATH=false` — see `docs/windows-dotnet-path.md`).
- `python -m compileall -q il2cpp tools tests il2csharp.py` and `python -c "import il2cpp"`.
- `python tools/validate_corpus.py parse <tree> --report <file>` / `sweep --metadata ... --binary ... --report <file>`.
- `python tools/compile_gate.py --tree <assembly-folder>` and `python tools/compile_corpus.py <tree> --report <file>`.

## Source-format and safety contracts

- **Line endings & BOM** (enforced by `tests/test_source_format.py`):
  - Every `il2cpp/**/*.py` file is **CRLF with no BOM**. Edit via binary read/write and verify `d.count(b'\r\n') == d.count(b'\n')`.
  - `il2csharp.py` is **CRLF with UTF-8 BOM**.
  - `tests/**/*.py`, `tools/**/*`, and `*.md` are **LF with no BOM**.
- **Atomic writes**: build rewritten file contents in memory, run assertions, then write once.
- **Output safety**: CLI requires a new or empty output directory and refuses to overwrite existing `--manifest`, `--bodies`, or report files.
- **Public-repo hygiene**: never commit or redistribute licensed game binaries, metadata, or decompiled game output (`testgame/`, `final_out/`, `work/` are git-ignored).

## Core invariants

- **Decline by default**: every unproven native shape keeps an honest fallback (`sub_`, raw cast, or `IncompleteLift`). Never fabricate values, signatures, declarations, or stubs.
- **Per-instance caches only**: TypeDef, field, and VA maps (`_chain_cache`, `_bases_cache`, `_tn_cache`, `_slot_cache`, `_fo_cache`, `_sf_infl_cache`, `_mod_ptr_cache`, `_tdname_cache`, `_us_cache`, `_delegate_cache`, `_delegate_viable_cache`) must be per-instance via `self.__dict__.setdefault(...)`, never class-level shared state.
- **Shared-body discipline**: `shared_return_type`, `_shared_arity_cap`, and `_shared_slot_classes` require all-candidate structural agreement; return consensus never invents a MethodDef owner.
- **Soundness over cosmetics**:
  - Raise `IncompleteLift` on incomplete reachable code, overlapping instructions, unresolved stack depth, or unsupported memory effects; invalidate unsupported register writes.
  - Preserve evaluation order, allocation identity (`_alloc`), native widths, register lanes, signedness, floating-point NaN/-0 semantics, static-constructor triggers, and observable exceptions.
  - Do not mutate `b.term`/`b.ret` during provisional dry passes (`dry=True`); skip provisional passes only when every predecessor is already final.
  - Require structural proof for generic identities, runtime helpers, switches, constructors, SEH regions, class hierarchy checks, covariant array stores, checked `Span<T>`, boxing/unboxing, managed `ref` returns, and virtual dispatch/tail liveness.
  - Keep identifier escaping injective and consistent across declarations and references (`sanitize()` / `emit_ident()`); all text passes must remain literal- and comment-aware.
