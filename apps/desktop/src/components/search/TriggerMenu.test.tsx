import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { makeBase } from "../../test/fixtures";
import { type HomeComposerMode, SearchComposer } from "./SearchComposer";

vi.mock("../../api", () => ({
  knowledgeApi: { askSkills: async () => [
    { command: "compare", title: "Compare", description: "Contrast sources", budgets: [] },
    { command: "outline", title: "Outline", description: "Summarise sources", budgets: [] },
  ] },
}));

const bases = [
  makeBase({ id: "a", title: "Astronomy", sourceCount: 1 }),
  makeBase({ id: "b", title: "Botany", sourceCount: 2 }),
  makeBase({ id: "c", title: "Cartography", sourceCount: 3 }),
];

function Composer({ onEdit }: { onEdit?: (value: string) => void }) {
  const [mode, setMode] = useState<HomeComposerMode>("search");
  const [value, setValue] = useState("");
  const [mentions, setMentions] = useState<string[]>([]);
  const [skill, setSkill] = useState<string | null>(null);
  return <SearchComposer bases={bases} value={value} onValueChange={(next) => { onEdit?.(next); setValue(next); }} mentionIds={mentions}
    onMentionsChange={setMentions} skill={skill} onSkillChange={setSkill} web={false} mode={mode} onModeChange={setMode} busy={false}
    onWebChange={vi.fn()} onSubmit={vi.fn()} onClear={() => setValue("")} />;
}

describe("Composer option lists", () => {
  it("keeps the textbox focused and chooses the keyboard candidate after hovering", async () => {
    const user = userEvent.setup();
    render(<Composer />);
    const field = screen.getByRole("textbox");
    const trigger = screen.getByRole("button", { name: "Choose a library" });
    await user.click(trigger);
    const menu = screen.getByRole("listbox", { name: "Libraries" });
    expect(field).toHaveFocus();
    expect(screen.getByRole("button", { name: "Run search" })).toBeDisabled();
    expect(trigger).toHaveAttribute("aria-controls", menu.id);
    expect(menu).not.toContainElement(screen.getByText("Libraries"));
    expect(menu).not.toContainElement(screen.getByText("esc"));
    await user.click(trigger);
    expect(menu).not.toBeInTheDocument();
    expect(field).toHaveValue("");
    await user.click(trigger);
    expect(field).toHaveValue("@");
    const last = screen.getByRole("option", { name: "Cartography, 3 sources" });
    await user.hover(last);
    expect(field).toHaveAttribute("aria-activedescendant", last.id);
    await user.keyboard("{ArrowDown}");
    expect(field).toHaveAttribute("aria-activedescendant", screen.getByRole("option", { name: "Astronomy, 1 source" }).id);
    await user.keyboard("{Tab}");
    expect(screen.getByRole("button", { name: "Remove Astronomy" })).toBeVisible();
    expect(trigger).toHaveAttribute("aria-expanded", "false");
    expect(field).toHaveFocus();
    expect(field).toHaveValue("");
  });

  it("restores a draft and its caret on Escape, a second click or blur without editing the query", async () => {
    const user = userEvent.setup();
    const edit = vi.fn();
    render(<Composer onEdit={edit} />);
    const field = screen.getByRole<HTMLTextAreaElement>("textbox");
    const trigger = screen.getByRole("button", { name: "Choose a library" });
    await user.type(field, "field notes");
    field.setSelectionRange(3, 3);
    edit.mockClear();
    for (const cancel of [
      () => user.keyboard("{Escape}"),
      () => user.keyboard("{ArrowLeft}{Escape}"),
      () => user.keyboard("{Home}{Escape}"),
      () => user.click(trigger),
      () => user.click(document.body),
    ]) {
      await user.click(trigger);
      expect(screen.getByRole("listbox")).toBeVisible();
      await cancel();
      expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
      expect(field).toHaveValue("field notes");
      expect(field.selectionStart).toBe(3);
      expect(edit).not.toHaveBeenCalled();
    }
  });

  it("restores the original selection on Escape and keeps the preview out of edits elsewhere", async () => {
    const user = userEvent.setup();
    const edit = vi.fn();
    render(<Composer onEdit={edit} />);
    const field = screen.getByRole<HTMLTextAreaElement>("textbox");
    const trigger = screen.getByRole("button", { name: "Choose a library" });
    await user.type(field, "field notes");
    field.setSelectionRange(3, 7);
    edit.mockClear();
    await user.click(trigger);
    field.setSelectionRange(1, 1);
    fireEvent.select(field);
    await user.keyboard("{Escape}");
    expect(field).toHaveValue("field notes");
    expect([field.selectionStart, field.selectionEnd]).toEqual([3, 7]);
    expect(edit).not.toHaveBeenCalled();

    await user.click(trigger);
    await user.keyboard("{Home}x");
    expect(edit).toHaveBeenCalledExactlyOnceWith("xfield notes");
    expect(field).toHaveValue("xfield notes");
  });

  it("removes a typed mention selected after moving away from the Library preview", async () => {
    const user = userEvent.setup();
    render(<Composer />);
    const field = screen.getByRole<HTMLTextAreaElement>("textbox");
    await user.type(field, "@astro signals");
    await user.click(screen.getByRole("button", { name: "Choose a library" }));
    await user.keyboard("{Home}{ArrowRight>6/}{Enter}");
    expect(screen.getByRole("button", { name: "Remove Astronomy" })).toBeVisible();
    expect(field).toHaveValue("signals");
    await user.click(document.body);
    expect(field.selectionStart).toBe(0);
  });

  it("accepts a button choice by click and filters the next one for Enter", async () => {
    const user = userEvent.setup();
    render(<Composer />);
    const trigger = screen.getByRole("button", { name: "Choose a library" });
    await user.click(trigger);
    await user.click(screen.getByRole("option", { name: /Cartography/ }));
    expect(screen.getByRole("button", { name: "Remove Cartography" })).toBeVisible();
    await user.click(trigger);
    await user.keyboard("bot{Enter}");
    expect(screen.getByRole("button", { name: "Remove Botany" })).toBeVisible();
    expect(screen.getByRole("textbox")).toHaveValue("");
  });

  it("drops stale active IDs when filtering, then Escape dismisses only the menu", async () => {
    const user = userEvent.setup();
    render(<Composer />);
    const field = screen.getByRole("textbox");
    await user.type(field, "See @");
    await user.keyboard("{ArrowUp}bot");
    expect(field).toHaveAttribute("aria-activedescendant", screen.getByRole("option", { name: /Botany/ }).id);
    await user.keyboard("zzz{ArrowDown}");
    expect(screen.getByText(/No library matches/)).toBeVisible();
    expect(field).not.toHaveAttribute("aria-activedescendant");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(field).toHaveValue("See @botzzz");
    expect(field).toHaveFocus();
  });

  it("picks the clicked slash command even when the highlighted command differs", async () => {
    const user = userEvent.setup();
    render(<Composer />);
    const field = screen.getByRole("textbox");
    await user.type(field, "/");
    const outline = await screen.findByRole("option", { name: "Outline, /outline" });
    expect(field).not.toHaveAttribute("aria-activedescendant", outline.id);
    await act(async () => { fireEvent.click(outline); });
    expect(screen.getByRole("button", { name: "Remove /outline" })).toBeVisible();
    expect(field).toHaveAccessibleName("Ask Gunther");
    expect(field).toHaveFocus();
    expect(field).not.toHaveAttribute("aria-controls");
  });
});
