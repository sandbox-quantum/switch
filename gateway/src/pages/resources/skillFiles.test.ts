import { describe, expect, it } from "vitest";
import { DEFAULT_SKILL_LIMITS, filterWebFolderFiles, validateCompanionFilePath } from "./skillFiles";

function makeWebFile(name: string, relPath: string, body: string): File {
  const f = new File([body], name, { type: "text/plain" });
  Object.defineProperty(f, "webkitRelativePath", { value: relPath });
  return f;
}

describe("filterWebFolderFiles", () => {
  it("allows runnable scripts and skips dot-folders and disallowed types locally before upload", () => {
    const result = filterWebFolderFiles([
      makeWebFile("SKILL.md", "my-skill/SKILL.md", "# Skill"),
      makeWebFile("notes.md", "my-skill/refs/notes.md", "# Notes"),
      makeWebFile("LICENSE", "my-skill/LICENSE", "MIT"),
      makeWebFile("config", "my-skill/.git/config", "[core]"),
      makeWebFile("ci.yml", "my-skill/.github/workflows/ci.yml", "name: ci"),
      makeWebFile("run.py", "my-skill/scripts/run.py", "print(1)"),
      makeWebFile("page.html", "my-skill/page.html", "<html></html>"),
    ]);

    expect(result.folderName).toBe("my-skill");
    expect(result.entries.map((e) => e.path)).toEqual([
      "SKILL.md",
      "refs/notes.md",
      "LICENSE",
      "scripts/run.py",
    ]);
    expect(result.skippedFiles).toEqual([
      { path: ".git/", reason: "hidden folder" },
      { path: ".github/", reason: "hidden folder" },
      { path: "page.html", reason: "not a text or script file type skills allow" },
    ]);
  });

  it("rejects folders with no allowed files with the right message", () => {
    expect(() =>
      filterWebFolderFiles([makeWebFile("photo.png", "empty/photo.png", "png")]),
    ).toThrow("There's no SKILL.md in that folder.");
  });

  it("enforces configurable uploadMaxBytes locally", () => {
    expect(() =>
      filterWebFolderFiles(
        [
          makeWebFile("SKILL.md", "big/SKILL.md", "# Big"),
          makeWebFile("huge.md", "big/huge.md", "x".repeat(2048)),
        ],
        undefined,
        { ...DEFAULT_SKILL_LIMITS, uploadMaxBytes: 1024 },
      ),
    ).toThrow(/1 KB/);
  });
});

describe("validateCompanionFilePath", () => {
  it("allows runnable scripts and catches disallowed types, case/Unicode collisions, reserved names, SKILL.md prefix, and dot prefixes", () => {
    expect(validateCompanionFilePath("deploy.sh", [])).toBeNull();
    expect(validateCompanionFilePath("scripts/run.py", [])).toBeNull();
    expect(validateCompanionFilePath("scripts/build.js", [])).toBeNull();
    expect(validateCompanionFilePath("scripts/setup.ps1", [])).toBeNull();
    expect(validateCompanionFilePath("page.html", [])).toContain("text and script files");
    expect(validateCompanionFilePath("SKILL.md/x.md", [])).toContain("can't also be a folder");
    expect(validateCompanionFilePath("References/Steps.md", ["references/steps.md"])).toContain(
      "capitals",
    );
    expect(
      validateCompanionFilePath("café.md".normalize("NFD"), ["café.md".normalize("NFC")]),
    ).toContain("capitals");
    expect(validateCompanionFilePath("STRASSE.md", ["straße.md"])).toContain("capitals");
    expect(validateCompanionFilePath("CON.txt", [])).toContain("reserved on Windows");
    expect(validateCompanionFilePath(".github/ci.yml", [])).toContain("start with a dot");
    expect(validateCompanionFilePath("references/steps.md", ["other.md"])).toBeNull();
  });

  it("accepts unchanged existing disallowed paths while still blocking traversal and new disallowed types", () => {
    expect(
      validateCompanionFilePath("pages/legacy.html", [], { allowExistingPath: true }),
    ).toBeNull();
    expect(
      validateCompanionFilePath("../escape.html", [], { allowExistingPath: true }),
    ).not.toBeNull();
    expect(
      validateCompanionFilePath("pages/new.html", [], { allowExistingPath: false }),
    ).toContain("text and script files");
  });
});
