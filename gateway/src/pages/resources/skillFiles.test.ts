import { describe, expect, it, vi } from "vitest";
import type { Session } from "../../data/api";
import {
  MAX_FOLDER_UPLOAD_BYTES,
  prepareFolderUpload,
  serverSupportsSkillImport,
  serverSupportsSkillsRev17,
  serverSupportsSkillsRev18,
  validateCompanionFilePath,
} from "./skillFiles";

describe("validateCompanionFilePath", () => {
  it("accepts allowed text files and rejects scripts, hidden folders, reserved names, and collisions", () => {
    expect(validateCompanionFilePath("references/guide.md", [])).toBeNull();
    expect(validateCompanionFilePath("LICENSE", [])).toBeNull();
    expect(validateCompanionFilePath("SKILL.md", [])).toMatch(/main file/);
    expect(validateCompanionFilePath(".github/ci.yml", [])).toMatch(/dot/);
    expect(validateCompanionFilePath("CON.txt", [])).toMatch(/reserved on Windows/);
    expect(validateCompanionFilePath("scripts/run.py", [])).toMatch(/Scripts can't be added yet/);
    expect(validateCompanionFilePath("page.html", [])).toMatch(/only hold text files/);
    expect(validateCompanionFilePath("guide.md", ["Guide.md"])).toMatch(/already a file/);
    expect(validateCompanionFilePath("SS.md", ["ß.md"])).toMatch(/already a file/);
    expect(validateCompanionFilePath("cafe\u0301.md", ["caf\u00e9.md"])).toMatch(/already a file/);
    expect(validateCompanionFilePath("README", ["README/extra.md"])).toMatch(/already a folder/);
    expect(validateCompanionFilePath("README/extra.md", ["README"])).toMatch(/already a file/);
    expect(validateCompanionFilePath(`${"a".repeat(198)}.md`, [])).toMatch(/at most 200 characters/);
    expect(validateCompanionFilePath(`${"😀".repeat(64)}.md`, [])).toMatch(/at most 255 bytes/);
    expect(validateCompanionFilePath(`${"a".repeat(197)}.md`, [])).toBeNull();
  });
});

describe("prepareFolderUpload", () => {
  it("skips hidden folders and disallowed types without reading them, and strips shared root", async () => {
    const secretRead = vi.fn(async () => new TextEncoder().encode("SECRET"));
    const scriptRead = vi.fn(async () => new TextEncoder().encode("print(1)"));

    const prepared = await prepareFolderUpload([
      {
        relativePath: "my-skill/SKILL.md",
        size: 30,
        readBytes: async () => new TextEncoder().encode("---\nname: demo\n---\n# Demo\n"),
      },
      {
        relativePath: "my-skill/notes.md",
        size: 10,
        readBytes: async () => new TextEncoder().encode("# Notes\n"),
      },
      {
        relativePath: "my-skill/.git/config",
        size: 20,
        readBytes: secretRead,
      },
      {
        relativePath: "my-skill/scripts/run.sh",
        size: 20,
        readBytes: scriptRead,
      },
    ]);

    expect(prepared.folderName).toBe("my-skill");
    expect(Object.keys(prepared.files).sort()).toEqual(["SKILL.md", "notes.md"]);
    expect(secretRead).not.toHaveBeenCalled();
    expect(scriptRead).not.toHaveBeenCalled();
    expect(prepared.skippedFiles.map((s) => s.path)).toEqual([".git/config", "scripts/run.sh"]);
  });

  it("refuses folders over the 512 KB cap", async () => {
    await expect(
      prepareFolderUpload([
        {
          relativePath: "huge.md",
          size: MAX_FOLDER_UPLOAD_BYTES + 1,
          readBytes: async () => new Uint8Array(),
        },
      ]),
    ).rejects.toThrow(/512 KB/);
  });
});

describe("serverSupportsSkillImport", () => {
  function withRevision(speaks?: number, accepts = 2): Session {
    return {
      user: { id: "u1", name: "Ada", email: "ada@example.com", is_operator: false },
      tenant: null,
      tenants: [],
      state: "ready",
      can_create_workspace: false,
      can_add_workspace: false,
      invite_email_enabled: false,
      can_manage_connector_apps: false,
      server:
        speaks === undefined
          ? undefined
          : { version: "0.33.3", contracts: { "gateway-api": { speaks, accepts } } },
    };
  }

  it("returns false below revision 16 or when missing, and true at 16+", () => {
    expect(serverSupportsSkillImport(null)).toBe(false);
    expect(serverSupportsSkillImport(withRevision(undefined))).toBe(false);
    expect(serverSupportsSkillImport(withRevision(15))).toBe(false);
    expect(serverSupportsSkillImport(withRevision(16))).toBe(true);
    expect(serverSupportsSkillImport(withRevision(17))).toBe(true);
  });

  it("gates saved-by provenance on revision 17+", () => {
    expect(serverSupportsSkillsRev17(null)).toBe(false);
    expect(serverSupportsSkillsRev17(withRevision(undefined))).toBe(false);
    expect(serverSupportsSkillsRev17(withRevision(16))).toBe(false);
    expect(serverSupportsSkillsRev17(withRevision(17))).toBe(true);
    expect(serverSupportsSkillsRev17(withRevision(18))).toBe(true);
    expect(serverSupportsSkillsRev18(withRevision(17))).toBe(false);
    expect(serverSupportsSkillsRev18(withRevision(18))).toBe(true);
  });
});
