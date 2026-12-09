import ts from "typescript";
import { describe, expect, it } from "vitest";

const SOURCES = import.meta.glob<string>(["../**/*.tsx", "!../**/*.test.tsx"], {
  query: "?raw",
  import: "default",
  eager: true,
});

/** A theme palette path such as "text.secondary" or "error.main". */
const PALETTE_PATH = /^[a-z]+\.[A-Za-z0-9]+$/;

/** String literals anywhere under `node`, not looking inside an `sx` object. */
function literalsOutsideSx(node: ts.Node): ts.StringLiteralLike[] {
  if (ts.isPropertyAssignment(node) && node.name.getText() === "sx") return [];
  if (ts.isStringLiteralLike(node)) return [node];
  return node.getChildren().flatMap(literalsOutsideSx);
}

/** `color="text.secondary"` as a prop, or `color: "text.secondary"` in a
 * component's slotProps, with the line it is on. */
function palettePathColors(source: string, fileName: string): string[] {
  const file = ts.createSourceFile(fileName, source, ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const found: string[] = [];
  const report = (literal: ts.StringLiteralLike) => {
    if (!PALETTE_PATH.test(literal.text)) return;
    const { line } = file.getLineAndCharacterOfPosition(literal.getStart());
    found.push(`${fileName}:${line + 1} ${literal.text}`);
  };
  const visit = (node: ts.Node) => {
    if (ts.isJsxAttribute(node) && node.initializer) {
      const name = node.name.getText();
      if (name === "color") literalsOutsideSx(node.initializer).forEach(report);
      if (name === "slotProps") {
        const colors = (inner: ts.Node): void => {
          if (ts.isPropertyAssignment(inner) && inner.name.getText() === "sx") return;
          if (ts.isPropertyAssignment(inner) && inner.name.getText() === "color") {
            literalsOutsideSx(inner.initializer).forEach(report);
            return;
          }
          inner.getChildren().forEach(colors);
        };
        colors(node.initializer);
      }
    }
    node.getChildren().forEach(visit);
  };
  visit(file);
  return found;
}

describe("palette colors", () => {
  // MUI 9 dropped the system props that read a palette path from `color`:
  // Typography takes "textSecondary" or "error" there, and anything else
  // silently renders in the default colour. A path belongs in `sx`.
  it("are given through sx, not as a component's color prop", () => {
    const misplaced = Object.entries(SOURCES).flatMap(([path, source]) => palettePathColors(source, path));
    expect(misplaced).toEqual([]);
  });

  it("catches a palette path in a prop, a ternary and slotProps, and leaves sx alone", () => {
    const source = [
      'const a = <Typography color="text.secondary" />;',
      'const b = <Typography color={ok ? "error" : "text.secondary"} />;',
      'const c = <ListItemText slotProps={{ secondary: { color: "text.disabled", sx: { color: "text.primary" } } }} />;',
      'const d = <Typography sx={{ color: "text.secondary" }} color="error" />;',
    ].join("\n");
    expect(palettePathColors(source, "example.tsx")).toEqual([
      "example.tsx:1 text.secondary",
      "example.tsx:2 text.secondary",
      "example.tsx:3 text.disabled",
    ]);
  });
});
