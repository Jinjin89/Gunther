import { fireEvent } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { installImeGuards, isImeEvent } from "./ime";

function keyDown(target: EventTarget, key = "Enter", init: KeyboardEventInit = {}) {
  const event = new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true, composed: true, ...init });
  target.dispatchEvent(event);
  return event;
}

function commit(target: Element) {
  fireEvent.compositionStart(target);
  fireEvent.compositionEnd(target);
}

let root: HTMLDivElement;
let field: HTMLTextAreaElement;
beforeEach(() => {
  root = document.createElement("div");
  field = document.createElement("textarea");
  root.append(field);
  document.body.append(root);
});

afterEach(() => {
  root.remove();
  vi.useRealTimers();
});

describe("IME key classification", () => {
  it.each([
    { key: "Enter", isComposing: true },
    { key: "Escape", isComposing: true },
    { key: "Enter", isComposing: false, keyCode: 229 },
    { key: "Process", isComposing: false },
  ])("leaves native $key handling intact for $isComposing / $keyCode", (init) => {
    const event = keyDown(field, init.key, init);
    expect(isImeEvent(event)).toBe(true);
    expect(event.defaultPrevented).toBe(false);
    expect(isImeEvent(keyDown(field))).toBe(false);
  });

  it("classifies unmarked selection and navigation keys only on the composing field", () => {
    const other = root.appendChild(document.createElement("input"));
    fireEvent.compositionStart(field);
    for (const key of ["Enter", "Escape", "Tab", "ArrowDown", "ArrowUp", "Backspace"]) {
      const event = keyDown(field, key);
      expect(isImeEvent(event)).toBe(true);
      expect(event.defaultPrevented).toBe(false);
      expect(isImeEvent(keyDown(other, key))).toBe(false);
    }
    fireEvent.focusOut(field);
    expect(isImeEvent(keyDown(field))).toBe(false);
  });

  it.each(["Enter", "Escape"])("shares a single WebKit %s classification across handlers", (key) => {
    const seen: boolean[] = [];
    field.addEventListener("keydown", (event) => seen.push(isImeEvent({ nativeEvent: event })));
    root.addEventListener("keydown", (event) => seen.push(isImeEvent(event)));
    commit(field);
    const event = keyDown(field, key, { isComposing: false, keyCode: key === "Enter" ? 13 : 27 });
    expect(seen).toEqual([true, true]);
    expect(event.defaultPrevented).toBe(key === "Enter");
    expect(isImeEvent(keyDown(field, key))).toBe(false);
    expect(isImeEvent(event)).toBe(true);
  });

  it.each(["Enter", "Escape"])("keeps %s repeats local to the held key until release", (key) => {
    const other = root.appendChild(document.createElement("textarea"));
    commit(field);
    keyDown(field, key);
    expect(isImeEvent(keyDown(field, key, { repeat: true }))).toBe(true);
    expect(isImeEvent(keyDown(other, key, { repeat: true }))).toBe(false);
    fireEvent.keyUp(field, { key });
    expect(isImeEvent(keyDown(field, key, { repeat: true }))).toBe(false);
  });

  it("consumes a pending end even for 229 or another field's key", () => {
    const other = root.appendChild(document.createElement("textarea"));
    commit(field);
    const marked = keyDown(field, "Enter", { keyCode: 229 });
    expect(isImeEvent(marked)).toBe(true);
    expect(marked.defaultPrevented).toBe(false);
    expect(isImeEvent(keyDown(field))).toBe(false);
    commit(field);
    expect(isImeEvent(keyDown(other))).toBe(false);
    expect(isImeEvent(keyDown(field))).toBe(false);
  });

  it.each(["shiftKey", "altKey", "metaKey", "ctrlKey"])("preserves %s+Enter after composition", (modifier) => {
    commit(field);
    const event = keyDown(field, "Enter", { [modifier]: true });
    expect(isImeEvent(event)).toBe(false);
    expect(event.defaultPrevented).toBe(false);
    expect(isImeEvent(keyDown(field))).toBe(false);
  });

  it("accepts Enter immediately after Space commits a candidate", () => {
    commit(field);
    fireEvent.keyUp(field, { key: " ", code: "Space" });
    expect(isImeEvent(keyDown(field, "Enter", { keyCode: 13 }))).toBe(false);
  });

  it.each(["pointerdown", "focusout", "blur", "pagehide"])("disarms a pending end on %s", (type) => {
    commit(field);
    (type === "pagehide" || type === "blur" ? window : field).dispatchEvent(new Event(type));
    expect(isImeEvent(keyDown(field))).toBe(false);
  });

  it("expires a pending end at the next timer turn", async () => {
    vi.useFakeTimers();
    commit(field);
    await Promise.resolve();
    expect(isImeEvent(keyDown(field))).toBe(true);
    commit(field);
    vi.advanceTimersByTime(0);
    expect(isImeEvent(keyDown(field))).toBe(false);
  });

  it("uses the editing root for contenteditable descendants and exact fields in a shadow tree", () => {
    root.setAttribute("contenteditable", "true");
    const first = root.appendChild(document.createElement("span"));
    const second = root.appendChild(document.createElement("span"));
    fireEvent.compositionStart(first);
    expect(isImeEvent(keyDown(second, "ArrowDown"))).toBe(true);
    expect(isImeEvent(keyDown(field))).toBe(false);
    fireEvent.compositionEnd(second);
    expect(isImeEvent(keyDown(first))).toBe(true);

    const shadow = root.attachShadow({ mode: "open" });
    const input = shadow.appendChild(document.createElement("input"));
    const other = shadow.appendChild(document.createElement("input"));
    fireEvent.compositionStart(input, { composed: true });
    expect(isImeEvent(keyDown(input))).toBe(true);
    expect(isImeEvent(keyDown(other))).toBe(false);
  });

  it("deduplicates installations per window and tears down state and timers", () => {
    const frame = root.appendChild(document.createElement("iframe"));
    const win = frame.contentWindow!;
    const inner = win.document.body.appendChild(win.document.createElement("textarea"));
    const remove = installImeGuards(win);
    expect(installImeGuards(win)).toBe(remove);
    commit(inner);
    expect(keyDown(inner).defaultPrevented).toBe(true);
    commit(inner);
    remove();
    commit(inner);
    expect(isImeEvent(keyDown(inner))).toBe(false);
    const reinstall = installImeGuards(win);
    remove();
    expect(isImeEvent(keyDown(inner))).toBe(false);
    commit(inner);
    expect(isImeEvent(keyDown(inner))).toBe(true);
    reinstall();
    commit(field);
    expect(isImeEvent(keyDown(field))).toBe(true);
  });
});

describe("implicit form submission", () => {
  function setupForm() {
    const form = root.appendChild(document.createElement("form"));
    const input = form.appendChild(document.createElement("input"));
    const button = form.appendChild(document.createElement("button"));
    const submit = vi.fn((event: Event) => event.preventDefault());
    form.addEventListener("submit", submit);
    input.focus();
    return { form, input, button, submit };
  }

  it.each([
    { isComposing: true, keyCode: 13 },
    { isComposing: false, keyCode: 229 },
    { isComposing: false, keyCode: 13 },
  ])("blocks only the implicit submit for composing=$isComposing / code=$keyCode", async (init) => {
    const user = userEvent.setup();
    const { form, input, button, submit } = setupForm();
    fireEvent.compositionStart(input);
    if (!init.isComposing) fireEvent.compositionEnd(input);
    const event = keyDown(input, "Enter", init);
    if (init.isComposing) fireEvent.compositionEnd(input);
    expect(event.defaultPrevented).toBe(!init.isComposing && init.keyCode === 13);
    // jsdom does not generate an implicit submit from a dispatched keydown.
    // Deliver the submit that would otherwise reach the form action.
    const implicit = new SubmitEvent("submit", { bubbles: true, cancelable: true, submitter: button });
    form.dispatchEvent(implicit);
    expect(implicit.defaultPrevented).toBe(true);
    expect(submit).not.toHaveBeenCalled();
    fireEvent.keyUp(input, { key: "Enter" });
    await user.keyboard("{Enter}");
    expect(submit).toHaveBeenCalledTimes(1);
    await user.click(button);
    expect(submit).toHaveBeenCalledTimes(2);
  });

  it("matches the focused input's form owner once, including externally associated inputs", () => {
    const { input, form, submit } = setupForm();
    form.id = "editor";
    input.setAttribute("form", form.id);
    root.append(input);
    input.focus();
    const other = root.appendChild(document.createElement("form"));
    const event = keyDown(input, "Process", { keyCode: 229 });
    expect(event.defaultPrevented).toBe(false);
    expect(fireEvent.submit(other)).toBe(true);
    fireEvent.submit(form);
    expect(submit).not.toHaveBeenCalled();
    fireEvent.submit(form);
    expect(submit).toHaveBeenCalledOnce();
  });

  it.each(["keyup", "pointerdown", "keydown", "focusout", "timer"])("allows a real submit after %s", (action) => {
    vi.useFakeTimers();
    const { form, input, submit } = setupForm();
    keyDown(input, "Enter", { keyCode: 229 });
    if (action === "timer") vi.advanceTimersByTime(0);
    else if (action === "keydown") keyDown(input);
    else input.dispatchEvent(new Event(action));
    form.requestSubmit();
    expect(submit).toHaveBeenCalledOnce();
  });
});
