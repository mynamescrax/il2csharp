# il2csharp

`il2csharp` recovers C# from IL2CPP metadata and a native binary. It lifts
Windows x64 method bodies from `GameAssembly.dll`. With other supported
64-bit binaries, including `libil2cpp.so`, use `--probe` to inspect the
registrations or `--decls-only` to recover declarations.

**Historical fixture results (2026-11-26):** On the second *Shift At Midnight* v31 build,
the strict game-script rebuild lifted 6,791 bodies into 503 files with no
failures or fallbacks. All files passed the syntax gate. That census
still has **360 unresolved shared calls** and **3,125 `object objN`
declarations**. See [recovery notes and compiled behavior checks](docs/todo.md#shift-at-midnight-second-v31-build-2026-11-25).

**Promoted fixture: r11 (2026-10-01).** 1435 tests passed (1197 portable + 238 game
fixture-backed); the strict build covers 11,183 files / 114,458 bodies with
0 failures or structured fallbacks; the brace audit and the tree-sitter
parse gate are clean. The recovered game **does not yet compile** — clean
parsing and passing tests are not semantic equivalence. Current work and
the remaining compiler backlog live in [`docs/todo.md`](docs/todo.md).

## Example

Recovered calls retain their managed names when the target is known:

```csharp
public static void ResetSave(int saveSlot) // RVA: 0x1805adb30
{
    System.IO.File.Delete(System.String.Concat(t0, "/", saveSlot.ToString(), "save.data"));
    UnityEngine.Debug.Log(System.String.Concat("Save file deleted: ", saveSlot.ToString()));
    SaveSystem.SavePlayerPrefs();
}
```

## Quick start

Requires Python 3.9+ and [`iced-x86`](https://pypi.org/project/iced-x86/)
for body lifting. The probe and declaration modes work without `iced-x86`.

```text
pip install -r requirements.txt

python il2csharp.py --demo --strict
```

**No game needed:** `--demo` creates a small v31 metadata file and x64 PE in a
temporary directory and runs them through the normal decompiler. Open
`il2csharp_out_demo/Assembly-CSharp/Demo/ScoreRules.cs` to see the recovered
arithmetic, branch and byte-order conversion. A successful strict run reports
**3 type files, 9 lifted bodies, 0 failures** across two assemblies. Output
must be a new or empty directory. Use `-o` to pick another folder on a rerun.

For a game, run `python il2csharp.py <target> -o <outdir>`.
`<target>` is a game folder (containing `<Data>/il2cpp_data` and
`GameAssembly.dll`) or a direct path to `global-metadata.dat` / the binary.
If the folder contains multiple candidates, supply `--metadata FILE` and
`--binary FILE` explicitly. Renamed files are supported.

* `--only Assembly-CSharp` filters assemblies by case-insensitive substring.
  Each comma-separated filter must match. `--types NAME` filters by full
  type name; matching nested types keep their enclosing file.
* `--strict` makes a structured-lifting fallback fail the run. A failed
  body or type already returns a nonzero status. `--asm` includes reachable
  instructions as comments.
* `--workers N` assigns groups of type files to worker processes. The default
  is 1; 0 chooses half the CPUs, capped at 8. `--max-methods` and `--bodies`
  require serial emission.
* `--json` writes one machine-readable record to stdout and sends errors
  to stderr. `--manifest FILE` saves the summary to a new file. Both work
  with `--probe`, which reports metadata, method counts and modules without
  creating a source tree. `--probe` rejects `--asm`, `--bodies` and `--emit-h`.
  Both `--manifest` and `--bodies` reject existing files.

## Output

Each top-level type gets one `.cs` file. Nested types stay with their parent.
Names that collide after sanitizing receive deterministic suffixes. Open each
assembly through its generated `.csproj`:

```text
<out>/
  Assembly-CSharp/                 # one folder per assembly (+ .csproj)
    SaveSystem.cs                  # one file per type, nested types inside
    FIMSpace/ProceduralAnimation/...  # namespace folders
  mscorlib/
    System/Collections/Generic/List_1.cs
  script.json                      # Il2CppDumper-style address map
  stringliteral.json               # all strings in the metadata literal table
  il2cpp.h                         # optional: --emit-h
  bodies.json                      # optional: --bodies
```

The JSON maps and optional header cover the input binary, even in a
filtered build. `--bodies [FILE]` collects only the selected lifted bodies.
Relative body paths are under the output directory. If different bodies
share a native address, that address is omitted and the summary reports
`ambiguous_bodies`. The C11/C++ header uses registered instance offsets
and sizes; comments mark omitted fields when a layout is incomplete.

## Supported targets

* Metadata **v24.2 – v31 and v39** (Unity 2019 – Unity 6.4); primary testing
  on v31 (Unity 6000.0.69f1) and v39 (Unity 6000.3.10f1, Windows x64).
  Some Unity releases reuse a metadata version across incompatible native
  layouts. If the registration tables support conflicting interpretations,
  discovery stops with a diagnostic.
* **Windows x64 PE32+** `GameAssembly.dll` for symbolic body recovery.
* **Little-endian ELF64** `libil2cpp.so` and ARM64 PE for probing and
  declarations, subject to registration discovery. System V x64 and ARM64
  calling conventions are unsupported for symbolic lifting. The experimental
  Python ARM64 disassembly adapter uses `pip install -r requirements-arm64.txt`.

## What gets recovered

A short sample of the native-construct coverage:

* calls — direct, virtual, delegate and icall thunks render
  `Type.Method(args)` / `recv.Method(...)` with real metadata names;
* properties, indexers, events, generic variance (`in`/`out`) and `where`
  constraints, `ref` returns and `ref` locals, `lock`, `using`, `foreach`,
  `is`, null-conditional and ternary expressions. `String.Format` and
  `String.Concat` calls stay explicit to preserve overloads and evaluation order;
* object and array allocation, boxing and checked unboxing, field and
  element stores, array covariance checks, GC write barriers, checked span
  reads, Win64 struct copies and hidden return buffers;
* metadata usage slots (`typeof(X)`, string literals, static-field refs),
  jump tables, `try`/`catch`/`finally` (SEH), counting loops;
* constant typing/folding, precedence-aware parentheses, dead-local
  cleanup, type-derived local names.

Full mapping with ground-truth notes:
[`docs/construct-mapping.md`](docs/construct-mapping.md).

## How it works

1. **Metadata frontend** reads the versioned tables of `global-metadata.dat`.
2. **Binary frontend** locates the registration structs structurally, then
   decodes codegen modules, generic method tables, field offsets and
   vtables.
3. **Lifter** follows reachable x64 instructions with iced-x86. It analyzes
   each block once when its predecessors are already final. For loops it
   predicts incoming values, checks them against the completed back edges,
   and retries with explicit locals if those values disagree.
4. **Decompiler** builds a CFG, recovers loops/conditionals/SEH regions,
   then runs a fixed-order statement pipeline (`for`, `switch`, `lock`,
   `using`, `foreach`, dead-code elimination, renaming).
5. **Emitter** writes one file per type plus project files and JSON maps.

Architecture details: [`CLAUDE.md`](CLAUDE.md) and
[`docs/reference.md`](docs/reference.md).

## Project layout

```text
il2csharp.py        CLI launcher
il2cpp/             the package: metadata/binary frontends, runtime,
                    lifter/, dec/ pipeline, emitter/headers/cli
tests/              portable unit tests + fixture-backed regressions
tools/              inspect_methods.py, validate_corpus.py, validator kit
docs/               reference docs, review log, public-release checklist
validation_reports/ frozen gate evidence
```

`final_out/` (last promoted output), `testgame/` (licensed fixture) and
`work/` (probes and gates) are local-only and git-ignored; a fresh clone
contains the decompiler, tests, tools and docs. See
[`docs/public_release.md`](docs/public_release.md) for the fixture rules
and the 2026-09-28 history-scrub record.

## Testing

```text
python -m pip install -r requirements-dev.txt
python -m pytest -q tests/test_demo.py  # end-to-end, no game
python -m pytest -q -m "not game"   # portable
python -m pytest -q                 # + fixture-backed (needs testgame/)
```

The demo tests compare serial and parallel output byte-for-byte and check
the recovered bodies and address map. With a .NET 8+ SDK installed, they
also build both generated projects offline and run score and timer checks
against the emitted C#. Other behavior tests and `tools/compile_gate.py`
also use the SDK. Header layout tests use GCC and G++ when installed.
On Windows, see [the .NET test environment](docs/windows-dotnet-path.md)
before invoking the SDK.

Corpus gates on a built tree:

```text
python tools/validate_corpus.py parse  <built-tree> --report parse.json
python tools/validate_corpus.py sweep  --metadata <file> --binary <file> --report sweep.json
python tools/compile_gate.py --tree <assembly-folder>
python tools/compile_corpus.py <built-tree> --report compile.json
```

Set `PYTHONHASHSEED=0` before comparing sweeps. Choose fresh report paths:
the sweep also writes `.methods.jsonl.gz` and `.tail-args.jsonl.gz` beside
its report, and `compile_corpus.py` writes a `.log.gz` diagnostic log.
Keep these files local. A lift exception, unbalanced braces, a duplicate
or missing label, a jump into a nested block or an empty argument causes
the sweep to fail. The syntax gate runs the Roslyn parser without
building the generated projects. The compilation check combines sources
into one diagnostic assembly and never runs the recovered code.

Latest r11 evidence: `validation_reports/promotion_r11.json` (aggregate
`735f2e9a…1707f`, 0 mismatches); r10 audit evidence: `validation_reports/audit_batch3.json`.
Gate history and methodology: [`docs/reference.md`](docs/reference.md).

## Limitations

* A successful lift does not guarantee compilable or equivalent C#.
  See `docs/todo.md` for the remaining compiler errors on historical builds.
  The Roslyn gate reports syntax errors separately from binding diagnostics.
* A shared body can have several valid owners. Some complete leaf operations
  can be expressed directly. Other unresolved calls keep a
  `sub_x/*shared body, N candidates*/` marker.
* Some constructs are only partially recovered (multi-span SEH trys,
  enumerator-based `foreach`, unresolved stack-frame slots, scratch
  `data_`/`sub_` names).
* Mach-O and 32-bit binaries are unsupported; klass offsets are calibrated
  for Unity 6 / metadata v31; newer metadata layouts carry their own
  section table instead of the v24-v31 header.

Full list with evidence:
[`docs/construct-mapping.md#not-yet-done`](docs/construct-mapping.md#not-yet-done).

## License

MIT — see [`LICENSE`](LICENSE). It covers the decompiler source, tests,
tools and docs only; it does not cover any game data or decompiled output,
which must not be redistributed.

## Development

[`docs/README.md`](docs/README.md) maps every document,
[`CLAUDE.md`](CLAUDE.md) holds the architecture and validation guardrails,
and [`AGENTS.md`](AGENTS.md) is the new-session tutorial.
