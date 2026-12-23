import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { makeBase } from "../test/fixtures";
import { LibraryPicker } from "./LibraryPicker";

const bases = Array.from({ length: 12 }, (_, i) =>
  makeBase({ id: `base-${i}`, title: `Library ${i}`, sourceCount: i }));

describe("LibraryPicker", () => {
  it("opens on the saved library and scrolls the candidate without moving the selection", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<LibraryPicker bases={bases} value="base-0" onChange={onChange} />);
    const trigger = screen.getByRole("button", { name: "Library: Library 0" });
    trigger.focus();
    await user.keyboard("{ArrowDown}");
    const list = screen.getByRole("listbox");
    const input = screen.getByRole("textbox", { name: "Find a library" });
    const saved = within(list).getByRole("option", { selected: true });
    const last = within(list).getByRole("option", { name: /Library 11/ });
    expect(input).toHaveFocus();
    expect(trigger).toHaveAttribute("aria-controls", list.id);
    expect(input).toHaveAttribute("aria-activedescendant", saved.id);

    // Give the list a two-row viewport in jsdom.
    Object.defineProperty(list, "clientHeight", { value: 80 });
    Object.defineProperties(last, { offsetTop: { value: 440 }, offsetHeight: { value: 40 } });
    await user.keyboard("{ArrowUp}");
    expect(list.scrollTop).toBe(400);
    expect(input).toHaveAttribute("aria-activedescendant", last.id);
    expect(last).toHaveAttribute("aria-selected", "false");
    expect(saved).toHaveAttribute("aria-selected", "true");
    await user.keyboard("{Enter}");
    expect(onChange).toHaveBeenCalledWith("base-11");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it("clears the active descendant on an empty filter and resets the query on dismissal", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<LibraryPicker bases={bases} value="base-9" onChange={onChange} />);
    const trigger = screen.getByRole("button");
    await user.click(trigger);
    const input = screen.getByRole("textbox");
    await user.keyboard("missing{ArrowDown}{Enter}");
    expect(input).not.toHaveAttribute("aria-activedescendant");
    expect(screen.queryByRole("option")).not.toBeInTheDocument();
    expect(onChange).not.toHaveBeenCalled();
    await user.keyboard("{Escape}");
    expect(trigger).toHaveFocus();
    await user.click(trigger);
    expect(screen.getByRole("textbox")).toHaveValue("");
    await user.keyboard("Library 4{Enter}");
    expect(onChange).toHaveBeenCalledWith("base-4");
  });

  it("keeps the create action reachable when filtering excludes all libraries", async () => {
    const user = userEvent.setup();
    const onCreate = vi.fn();
    const onChange = vi.fn();
    render(<LibraryPicker bases={bases} value="" onChange={onChange} onCreate={onCreate} />);
    await user.click(screen.getByRole("button"));
    await user.keyboard("missing");
    const create = screen.getByRole("option", { name: "New library…" });
    expect(screen.getByRole("textbox")).toHaveAttribute("aria-activedescendant", create.id);
    await user.keyboard("{Enter}");
    expect(onCreate).toHaveBeenCalledOnce();
    expect(onChange).not.toHaveBeenCalled();
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
  });

  it("hands focus to a short list and lets arrows take over from the pointer", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<LibraryPicker bases={bases.slice(0, 2)} value="base-0" noneLabel="Inbox" placement="above" onChange={onChange} />);
    await user.click(screen.getByRole("button"));
    const list = screen.getByRole("listbox");
    const row = screen.getByRole("option", { name: /Library 1/ });
    expect(list).toHaveFocus();
    const saved = within(list).getByRole("option", { selected: true });
    await user.hover(row);
    expect(list).toHaveAttribute("aria-activedescendant", row.id);
    expect(saved).toHaveAttribute("aria-selected", "true");
    expect(row).toHaveAttribute("aria-selected", "false");
    list.scrollTop = 40;
    await user.keyboard("{ArrowDown}");
    expect(list.scrollTop).toBe(0);
    expect(list).toHaveAttribute("aria-activedescendant", within(list).getByRole("option", { name: /Inbox/ }).id);
    await user.keyboard("{Enter}");
    expect(onChange).toHaveBeenCalledWith("");
  });
});
