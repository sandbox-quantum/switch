import { Checkbox, FormControlLabel, Menu, MenuItem, Stack, Switch, TextField, ThemeProvider } from "@mui/material";
import { cleanup, render, screen } from "@testing-library/react";
import type { ReactElement } from "react";
import { afterEach, describe, expect, it, onTestFinished } from "vitest";
import { APP_THEME, ELEVATION } from "./theme";

const labelled = (control: ReactElement, labelPlacement?: "start") =>
  render(
    <ThemeProvider theme={APP_THEME()}>
      <FormControlLabel control={control} label="Show owners" labelPlacement={labelPlacement} />
    </ThemeProvider>,
  ).container.querySelector(".MuiFormControlLabel-root") as HTMLElement;

/** `value` as the browser computes it for `property`. */
function computed(property: string, value: string): string {
  const probe = document.createElement("div");
  probe.style.setProperty(property, value);
  document.body.append(probe);
  const out = getComputedStyle(probe).getPropertyValue(property);
  probe.remove();
  return out;
}

describe("theme", () => {
  afterEach(() => cleanup());

  it("keeps a switch in line and its label clear of it", () => {
    const end = getComputedStyle(labelled(<Switch />));
    expect([end.marginLeft, end.gap]).toEqual(["0px", "8px"]);
    cleanup();

    const start = getComputedStyle(labelled(<Switch />, "start"));
    expect([start.marginRight, start.gap]).toEqual(["0px", "8px"]);
  });

  it("leaves a Stack's spacing before a switch's label in place", () => {
    const { container } = render(
      <ThemeProvider theme={APP_THEME()}>
        <Stack direction="row" spacing={1}>
          <TextField label="Name" />
          <FormControlLabel control={<Switch />} label="Exclusive" />
        </Stack>
      </ThemeProvider>,
    );
    const label = container.querySelector(".MuiFormControlLabel-root") as HTMLElement;

    // The Stack's own margin (one spacing unit), not the 0 a switch's label
    // otherwise takes.
    expect(getComputedStyle(label).marginLeft).toBe("8px");
  });

  it("lifts a menu off the card it opens over", () => {
    // The palette comes from tokens.css, which a test doesn't load.
    document.documentElement.style.setProperty("--sw-popover", "rgb(1, 2, 3)");
    onTestFinished(() => {
      document.documentElement.style.removeProperty("--sw-popover");
    });
    render(
      <ThemeProvider theme={APP_THEME()}>
        <Menu open anchorEl={document.body}>
          <MenuItem>Rename</MenuItem>
        </Menu>
      </ThemeProvider>,
    );
    const paper = getComputedStyle(screen.getByRole("menu").closest(".MuiPaper-root") as HTMLElement);

    expect(paper.backgroundColor).toBe("rgb(1, 2, 3)");
    expect(paper.boxShadow).toBe(computed("box-shadow", ELEVATION.popover));
  });

  it("leaves a checkbox's label as MUI lays it out", () => {
    expect(getComputedStyle(labelled(<Checkbox />)).marginLeft).toBe("-11px");
  });
});
