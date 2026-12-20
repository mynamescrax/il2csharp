// Read syntax diagnostics directly. Never compile or run a recovered project.
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Text.Json;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;

var parse = new CSharpParseOptions(LanguageVersion.Latest);
var trees = File.ReadLines(args[0]).Select(path =>
    CSharpSyntaxTree.ParseText(File.ReadAllText(path), parse, path)).ToArray();
var options = new CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary,
    allowUnsafe: true, concurrentBuild: false);
var compilation = CSharpCompilation.Create("Recovered", trees, options: options);
var counts = new Dictionary<string, int>();
int CountErrors(IEnumerable<Diagnostic> diagnostics)
{
    int total = 0;
    foreach (var diagnostic in diagnostics)
    {
        if (diagnostic.Severity != DiagnosticSeverity.Error) continue;
        counts[diagnostic.Id] = counts.GetValueOrDefault(diagnostic.Id) + 1;
        total++;
    }
    return total;
}
int syntax = CountErrors(compilation.GetParseDiagnostics());
int binding = CountErrors(compilation.GetDeclarationDiagnostics())
            + CountErrors(compilation.GetMethodBodyDiagnostics());
Console.WriteLine(JsonSerializer.Serialize(new { files = trees.Length, syntax, binding, counts }));
