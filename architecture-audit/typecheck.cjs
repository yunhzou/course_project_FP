// Retrospective source-only check. Run with TypeScript and @types/node installed.
const fs = require("node:fs");
const path = require("node:path");
const ts = require(process.env.TYPESCRIPT_JS || "typescript");
const nodeTypes = process.env.NODE_TYPES_PACKAGE || require.resolve("@types/node/package.json");
const root = path.resolve(__dirname, "..");
const options = {
  target: ts.ScriptTarget.ES2022,
  module: ts.ModuleKind.Node16,
  moduleResolution: ts.ModuleResolutionKind.Node16,
  strict: true,
  skipLibCheck: true,
  noEmit: true,
  types: ["node"],
  typeRoots: [path.dirname(path.dirname(nodeTypes))]
};
const snapshots = {};
for (const run of ["A1", "A2", "B1", "B2"]) {
  for (let stage = 1; stage <= 5; stage++) {
    const id = run + "/" + stage;
    const source = path.join(root, "runs", id, "source", "cli.ts");
    const program = ts.createProgram([source], options);
    snapshots[id] = ts.getPreEmitDiagnostics(program).map(d => ({
      code: d.code,
      file: d.file && path.basename(d.file.fileName),
      line: d.file && d.start !== undefined ? d.file.getLineAndCharacterOfPosition(d.start).line + 1 : undefined,
      message: ts.flattenDiagnosticMessageText(d.messageText, "\n")
    }));
  }
}
const result = {
  typescript: ts.version,
  nodeTypes: JSON.parse(fs.readFileSync(nodeTypes, "utf8")).version,
  options: "ES2022, Node16, strict, noEmit, skipLibCheck, types=[node]",
  snapshots
};
process.stdout.write(JSON.stringify(result, null, 2) + "\n");
