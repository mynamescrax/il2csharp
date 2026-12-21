# Construct mapping and internals

`il2csharp` combines metadata declarations with evidence from native instructions.
This reference describes which evidence permits a C# rewrite and what remains
visible when evidence is missing. For commands and sample output, see the
[README](../README.md). The [architecture contracts](../CLAUDE.md) apply to
every recovery pass.

## What gets recovered

Symbolic body recovery targets **Windows x64 PE32+**. The metadata and binary
readers also support probing and declaration recovery on other supported
64-bit targets. The ARM64 disassembly adapter can describe instructions and
control flow through the Python API.

### Declarations and names

| Evidence | C# representation |
| --- | --- |
| Type and member attributes | Use the correct visibility table for each kind of declaration. Field attributes occupy the low 16 bits of the field's `Il2CppType` word and determine `static`, `readonly` and `const`. |
| Type flags and method rows | Interfaces can also be abstract. An abstract, sealed utility type with only static members can become a static class. A delegate needs a usable `Invoke` signature. |
| Method flags | Preserve instance, static, virtual, override, abstract and explicit interface declarations. Preserve default interface bodies when available. |
| Generic containers and constraints | Render variance on interfaces and delegates, and applicable `where` clauses for type and method parameters. Match the owner, arity and type arguments before substituting a parameter. |
| Nested types | Invert `nestedTypes` to find each owner. The declaring type index and a TypeDef row index can differ. Keep nested declarations in the top-level owner's file and distribute generic arguments across the chain. |
| Type and member names | Map exact framework names such as `System.Int32` to C# keywords. Preserve arity suffixes such as `List_1<T>`. Escape reserved identifiers and encode non-ASCII code points consistently at declarations and uses. |
| Namespaces | Collect referenced namespaces per file. Keep qualification when shortening could bind to a different type or namespace. Protect literals and comments during rewrites. |
| Parameter rows | Keep ABI order and the distinction between `ref` and `out`. Assign unique source names to repeated parameters and reserve generated result names. |
| Property and event rows | Recover accessor bodies, indexers, static modifiers, accessor visibility and add/remove operations. Keep separate backing storage when replacing it by a property would recurse or change behavior. |
| Constructor targets | Complete one fresh allocation as `new T(args)`. Move a verified chain to `: base(...)` or `: this(...)` only when argument types, order and prelude effects survive. |
| Repeated constructor writes | Promote parameter-independent field initializers in declaration order when all direct base constructors agree. A `this(...)` chain must run them once. |
| P/Invoke resolver stub | A complete `PInvokeArguments` setup and matching cache write can recover `[DllImport]`, entry point, calling convention, charset and exact spelling. The structure does not record `SetLastError`. |
| Serialization | `[Serializable]` comes from metadata. `[SerializeField]` on a non-public instance field of a `MonoBehaviour` or `ScriptableObject` descendant is a heuristic. |

The declaration logic lives in [emitter.py](../il2cpp/emitter.py),
[constructors.py](../il2cpp/constructors.py), [csharp.py](../il2cpp/csharp.py),
[names.py](../il2cpp/names.py) and [pinvoke.py](../il2cpp/pinvoke.py).

### Calls and returns

| Evidence | Recovery rule |
| --- | --- |
| Known direct or indirect target | Use metadata for the managed name, receiver, argument positions and result type. An unresolved native address can remain `sub_<va>`. |
| Shared native entry | A unique receiver, verified MethodSpec or agreement on a closed signature can resolve the call. Otherwise retain `sub_<va>/*shared body, N candidates*/`. |
| Shared return type | Agreement on a closed type and return convention can recover a void effect, Boolean test, floating-point result or buffer assignment independently of the owner's identity. |
| Shared leaf operations | A complete reference comparison can become `object.ReferenceEquals`. Operators and conversions additionally require compatible operand types and agreement on the operation. A caller-proven cast can select a unique conversion result. |
| Shared value-type reads | A typed private stack copy and matching layouts can establish simple loads and additions without attributing the body to one of its possible owners. |
| Generic calls | Check that the hidden `MethodInfo` identifies the native entry and occupies the expected ABI position. Class and method instantiation indices start at zero; `-1` means absent. |
| Tail calls | A terminal jump reuses the return address. Preserve stack arguments and hidden slots at their tail positions. In a void caller, a value-returning call can become a call followed by `return;`. |
| Virtual dispatch | Verify both pointers of `VirtualInvokeData`, the slot and the object that supplied the class pointer. A hidden return buffer can precede the receiver. Drop a stack `MethodInfo` only when its identity and position agree. |
| Interface dispatch | Match the interface table search, entry arithmetic and slow resolver. Prune an inlined fast path only when the two paths produce the same entry and discarded writes are dead. Use the first access to R9 to distinguish forwarded arguments from scratch values. |
| Delegates | Match the invocation and substitute the receiver's generic arguments before rendering `d.Invoke(...)`. Preserve the identity of cached delegate instances. |
| Internal calls | Track the resolver's signature and the cell that receives its result. Resolve overloads by arity and parameter types. An unresolved signature can retain a text annotation. |
| Accessor calls | Render property reads, assignments, indexed access or event subscription only for matching accessor rows. Temporary markers keep getter and setter effects visible through optimization. |
| Managed references | Emit `ref T`, `return ref` and `ref` locals only for verified types and storage whose lifetime permits the alias. A call returning a reference must execute once. |
| Unknown native signature | A bounded entry analysis checks register reads before writes on all paths. Stack arguments, partial writes, indirect transfers and unknown stack effects limit what can be inferred. |

Unresolved address references can require a generated `__SharedBodyStubs`
class in the assembly. Its methods throw. A known declaration, whole condition
or return position can establish a cast for the caller. Nested expressions
can remain `object`. A metadata method with a genuine `sub_<hex>` name keeps
its own identity.

### Memory, values and effects

| Native operation | C# representation and checks |
| --- | --- |
| Instance field read or store | Resolve offsets across the inheritance chain and qualify hidden fields through the declaring type. Keep class metadata, instance storage and static storage separate. |
| Static field access | A verified class pointer can lead to its static blob and a named field. Resolve an interior component only within a known unboxed value layout. For a closed generic, substitute type arguments before computing offsets and alignment. |
| Metadata usage | Recover `typeof(T)`, `typeof(T).TypeHandle`, string literals and field or method references. Taking the address of a usage cell and loading its contents have different meanings. |
| Runtime class cache | A zero-filled cell needs a verified lookup and writer. Conflicting stores, including partial writes, invalidate its identity. |
| Allocation | Verified object and array helpers produce distinct `new` expressions. Copies of a reference retain the original identity. |
| Arrays and strings | Match `.Length` or indexing against the header, element type, stride and access width. A scaled address may skip elements. A narrow load inside a struct element needs the exact field offset. |
| Array covariance | A fresh array can prove its exact element class. An `E[]` variable can hold a derived array. Match the checked reference, class comparison, mismatch exception and complete store before recovering a checked write. |
| Spans | Require a core-library `Span<T>` or `ReadOnlySpan<T>` with verified layout and accessor signatures. A checked read needs matching bounds, index, element stride and width. Preserve null behavior in array-to-span conversions. |
| Struct copies | Recover a whole assignment only with complete byte coverage and matching source and destination layouts. Include padding. Snapshot the old value before an aliasing write. |
| Struct initialization | Require complete writable fields and a compatible default constructor. A zero fill needs an exact destination and byte count. A recognized native fill helper also needs verified code, data references and jump tables. |
| Partial writes | Preserve surviving scalar or enum bytes. Reconstruct wider values only from complete coverage. An overlapping write can invalidate a saved address or stack home. |
| Read-modify-write | Group the original operands correctly. Preserve pre-write operands, the updated value and any carry input when flags are live. Unsupported atomic updates fail the lift. |
| Raw pointer access | Apply byte offsets before a width cast: `((int*)((byte*)p + 8))[0]`. Keep native widths for loads and stores. `iced-x86` reports a `MemorySize` enum; obtain bytes with `MemorySizeExt.size`. |
| Address arithmetic | Resolve the complete base, index, scale and signed displacement. For example, `lea r,[rax+rax*2]` can become an integer multiply by three. |
| GC write barriers | Recover a complete write, including a tail jump to the barrier helper. Match duplicate stores by their full address and value. Drop only proven unused card-mark bookkeeping. |
| Memory ordering | A verified fence can become `System.Threading.Thread.MemoryBarrier()` in a value-free position with discardable arguments. A compare-exchange requires matching location, value, comparand, observed result and barrier behavior. |
| Boxing | Snapshot a verified value type for each `il2cpp_value_box` call. Separate boxes remain distinct. Rebuilding private or readonly fields requires a proven accessible construction path. |
| Unboxing | Check the object, expected class, invalid-cast path and unbox call. Mutation through the original pointer can invalidate a value-only interpretation. |
| Scalar and vector constants | Use native load width and verified lane bytes. Preserve signed zero, float precision, NaN and infinity. Use `BitConverter` for bit transfers and numeric casts for conversions. |
| Floating-point tests and square roots | Preserve unordered results of scalar comparisons. Drop a NaN check only for a proven non-NaN literal. Recover scalar square roots and verified low-lane packed forms without treating arbitrary packed operations as scalars. |

### Control flow and exceptions

| Native shape | Recovery rule |
| --- | --- |
| Branches | Use the nearest common continuation to structure `if` and `else`. Keep a `goto` when scope, fall-through or exception boundaries prevent a safe rewrite. |
| Loops | Recover `while`, `do` and counting `for` loops. Replay nonempty headers on every iteration and emit back-edge copies even for a single-block loop. |
| Array iteration | A stable, typed single-dimensional array and an index used solely for the matching element read can become `foreach`. Repeated reads of a mutable source can prevent this fold. |
| Jump tables | Recover relative and absolute tables, including biased indices, shared targets and supported sparse maps. Preserve case numbers when removing unreachable targets. |
| Conditional expressions | Combine compatible assignments into `?:` and verified null guards into `?.`. Keep operand grouping and avoid evaluating an assignment destination before the condition. |
| Type tests | A non-null receiver, depth check and matching hierarchy lookup can prove `is T`. Narrow the original value on the successful path only. A verified `IsInst` helper can produce `as T`. |
| Class initialization | Separate lazy metadata setup from a static constructor. Preserve `RuntimeHelpers.RunClassConstructor(typeof(T).TypeHandle)` at the original use. A repeated check needs a dominating completed initialization of the same closed type. |
| Throw helpers | Verify exception lookup, allocation, initialization and transfer. A direct jump can retain the target identity. Calls inside wrappers require independent evidence. A reachable return contradicts a non-returning helper. |
| Windows exception handling | Decode unwind records and `__CxxFrameHandler4` data. Match protected ranges, filters and continuations. Merging duplicate cleanup requires equivalent operations, exit edges and saved return values. |
| Resource cleanup | A complete private `try`/`finally` can become `using` for the matching `Dispose` or `lock` for the corresponding `Monitor.Enter` and guarded `Monitor.Exit`. Outside jumps and receiver mutations prevent the rewrite. |

## How it works

### Metadata and native registration

[metadata.py](../il2cpp/metadata.py) reads the versioned tables, verifies
their bounds and builds type and member rows. Metadata v39 has section
descriptors with offsets, sizes and counts, and variable-width indices.
The earlier versions use offset and size pairs.

[binary.py](../il2cpp/binary.py) maps PE sections or ELF segments to virtual
addresses. The ELF reader applies relocations before registration discovery.
[registration.py](../il2cpp/runtime/registration.py) checks module names,
pointer counts, invokers, generic tables and field offsets. A method's token
row ID selects its module entry at `methodPointers[rid - 1]` when available.
Several methods can share one native address.

**Metadata version alone does not determine the ABI.** The supported
registration sizes below are in pointer-sized words on 64-bit targets.

| Metadata | Candidate `Il2CppCodeRegistration` sizes |
| --- | --- |
| v24 | 14, 16 or 17, depending on the assembly and adjustor-thunk layout |
| v27 | 14 or 15 |
| v29 | 15 or 17 |
| v31 and v39 | 17 |

Adjustor thunks also affect the native generic method table stride (12 or
16 bytes). The byref bit can move from bit 30 to bit 29 even within v27.
The runtime checks the registered types. See the [registration tests](../tests/test_legacy_registration.py)
and [versioned Unity headers](https://github.com/MlgmXyysd/libil2cpp/tree/master/libil2cpp).

Pre-v27 usage lists refer to registered destination indices. Later lazy
usage cells encode a kind and index as `(kind << 29) | (index << 1) | 1`.
Vtable MethodRef rows lead to MethodSpecs. Empty rows cannot supply an
argument count.

### Windows x64 call and memory layout

* Arguments use one positional counter. Slots zero through three use RCX,
  RDX, R8 and R9, or the corresponding XMM register for by-value floating
  arguments. The fifth slot is at caller RSP + 32 before `call` and entry
  RSP + 40 after the return address is pushed. A tail jump reuses that address.
* A hidden structure return buffer occupies the first slot when required.
  Known struct sizes 1, 2, 4 and 8 return directly. For a closed generic
  result, verify the substituted layout. A buffer-returning callee can echo
  the buffer pointer in RAX. Large by-value arguments also travel by address;
  the declared byref bit distinguishes them from managed references.
* By-value `float` and `double` results use XMM0. References, integer and
  pointer results use RAX, including `ref float` and `ref double`.
* On the tested Unity 6 v31 class layout the static blob is at `+0xB8`,
  the element class at `+0x40`, the hierarchy table at `+0xC8`, depth at
  `+0x130`, and the vtable at `+0x138`. Each `VirtualInvokeData` occupies
  16 bytes. Both `+0xE0` and `+0xE4` occur for initialization flags.
  Conflicting wrapper evidence disables that recognition.
* The supported single-dimensional array layout places the length at
  `+0x18` and data at `+0x20`. Instance field offsets include a `0x10`
  object header. Unboxed struct data starts at the value itself.

### From instructions to statements

1. [Decode](../il2cpp/dec/build.py) from method entries and exception pads.
   A jump can skip embedded data. Widen the read window when the trace
   reaches its boundary. Reject reachable gaps, overlapping instructions,
   incomplete control flow or oversized graphs with `IncompleteLift`.
2. [Seed the register file](../il2cpp/lifter/state.py) for each method
   and pass. Track stack offsets relative to the entry frame, including
   proven frame-pointer aliases. Dispatch memory destinations before
   register moves. Invalidate unsupported register writes and reject
   unmodeled memory effects.
3. [Analyze blocks](../il2cpp/dec/analyze.py) in reverse postorder. A merge
   variable represents different values arriving at the same location.
   Provisional loop inputs are checked against completed back edges. If
   they disagree, retry with explicit variables. A provisional pass cannot
   change a block's final terminator or return value.
4. [Structure control flow](../il2cpp/dec/structure.py) with dominators,
   postdominators and natural loops. Preserve edge assignments. A shared
   tail can move outside a branch only when every path that will reach
   the moved code already executed it. Respect loop and exception boundaries.
5. [Simplify statements](../il2cpp/dec/highlevel.py) and [render C#](../il2cpp/dec/textpass.py).
   Protect literals and comments. Keep `String.Concat` and `String.Format`
   calls explicit because overload selection, culture, null handling and
   evaluation order can change the result. Hoist declarations only as far
   as their uses require. Leave unassigned paths visible.

### Preserving evaluation order

An [expression](../il2cpp/expr.py) carries text, an optional IL2CPP type
and a value kind. Rendering the same expression twice can repeat a call or
read a changed field. Bind repeated effects at their definition. Preserve
separate evaluations even when their text is identical.

A read can throw even when its result is discarded. For example, in the
following sequence, a null `timer` must leave `score` untouched:

```csharp
RoundTimer saved = timer.remaining;
this.score = 9;
return 0;
```

The [instruction lifter](../il2cpp/lifter/insn.py) accounts for memory
operands of moves, comparisons and conditional moves. A memory-source
conditional move reads its source even when the destination keeps its old
value. Live `this.field` paths can also supply receiver evidence for a
shared call. The [compiled regression tests](../tests/test_computed_values.py)
exercise both situations.

Before a store or call, save any still-live value that could change through
an alias. This includes saved comparisons, byref arguments and upper SIMD
lanes. [Data flow](../il2cpp/dec/dataflow.py) applies the same constraint to
merge copies. Remove only assignments whose evaluation is safe to discard.

Use deterministic traversal for anything that allocates temporary names.
Reset type hints, stack homes, register state and local numbering per method.
Keep type, field and address caches on their owning runtime instance.

## Validation

Use the [testing commands](../README.md#testing) and the
[Windows .NET environment rules](windows-dotnet-path.md). Use fresh output
paths and keep game inputs, recovered code and reports local.

| Check | What it establishes |
| --- | --- |
| `--demo --strict` | Exercises the normal CLI with synthetic metadata and a PE. The demo contains three emitted types and nine native methods. |
| `--strict --verbose` | Fails on structured fallback and reports method rows and addresses. Inspect `failed`, `fallbacks` and `emit_failed` separately. A successful linear fallback increments both `lifted` and `fallbacks`. |
| `tools/validate_corpus.py sweep` | Calls the structured decompiler directly. Checks exceptions, braces, duplicate or missing labels, jumps into nested scopes and empty arguments. |
| `tools/validate_corpus.py parse` | Parses an emitted tree with tree-sitter and reports syntax recovery. |
| `tools/validate_corpus.py compare` | Compares matching reports and their method manifests, including new failures. Use `PYTHONHASHSEED=0`. |
| `tools/compare_outputs.py` | Compares relative paths and exact file contents between output trees. |
| `tools/compile_gate.py` | Reports Roslyn syntax and binding diagnostics separately for one assembly. |
| `tools/compile_corpus.py` | Compiles a temporary combined diagnostic assembly. Merges identical generated helpers and leaves the source tree untouched. |
| `tools/compile_boundary.py` | Compares merged declarations with a base assembly and a separately compiled derived assembly. |
| `tools/csharp_smoke.py` | Builds and runs synthetic C# fragments and builds an emitted unsafe project with a local SDK. |

The syntax and compilation checks do not run recovered game code. Use
`tools/inspect_methods.py` to examine selected native methods and
`tools/scan_stale.py` to find possible repeated reads after stores.
`tools/dump_decls.py`, `tools/extract_decls.py` and `tools/diff_decls.py`
compare metadata declarations with emitted C#.

To freeze a verified sample, `tools/make_goldens.py` requires clean parse
and sweep reports from the current inputs and source. A new sample spreads
the requested count across available native methods. `--focus-indices`
includes specific rows. Replacing a sample preserves its focus rows by
default. Store full bodies only in an ignored local path.

## Not (yet) done

* A successful lift can still contain unresolved calls, raw memory accesses,
  invalid scopes or type errors. Compilation alone cannot prove equivalent
  behavior. An unavailable concrete method body throws explicitly.
* Anonymous function pointers, shared implementations, missing arguments,
  path-dependent aliases and reused or dynamic stack storage can obscure
  the original value or owner.
* Disjoint protected ranges, shared exception handlers, complex interface
  dispatch and enumerator state machines have partial coverage. Recovery
  retains lower-level control flow when a source construct is uncertain.
* Custom-attribute blobs remain incomplete. Original LINQ syntax, tuple
  deconstruction, local names and uses of `nameof` can be indistinguishable
  from other source expressions after compilation.
* Native class offsets depend on the Unity build. Metadata support alone
  does not establish a compatible runtime layout. System V x64 and ARM64
  lack symbolic body recovery. Mach-O and 32-bit inputs are unsupported.
