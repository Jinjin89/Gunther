import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useRef, useState, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { expect, it } from "vitest";
import { useModalFocusTrap } from "./useModalFocusTrap";

function Dialog({ label, open = true, initialField, children }: {
  label: string;
  open?: boolean;
  initialField?: boolean;
  children: ReactNode;
}) {
  const dialog = useRef<HTMLElement>(null);
  const initial = useRef<HTMLInputElement>(null);
  useModalFocusTrap(dialog, open, initial);
  return open ? <section ref={dialog} role="dialog" aria-modal="true" aria-label={label} tabIndex={-1}>
    {children}
    {initialField && <input ref={initial} aria-label="Filter choices" />}
  </section> : null;
}

it("keeps keyboard focus inside the modal and restores the opener and background on close", async () => {
  const user = userEvent.setup();
  function Example() {
    const [open, setOpen] = useState(false);
    return <>
      <aside data-testid="already-inert" inert />
      <main data-testid="workspace"><button type="button" onClick={() => setOpen(true)}>Open picker</button></main>
      <div>
        <Dialog label="Picker" open={open} initialField>
          <button type="button" onClick={() => setOpen(false)}>Close picker</button>
          <button type="button" disabled>Unavailable</button>
          <button type="button" tabIndex={-1}>Skip this tab stop</button>
          <div style={{ display: "none" }}><button type="button">Hidden</button></div>
        </Dialog>
        <button type="button" data-testid="beside-dialog">Beside picker</button>
      </div>
    </>;
  }

  render(<Example />);
  const opener = screen.getByRole("button", { name: "Open picker" });
  await user.click(opener);
  const filter = screen.getByRole("textbox", { name: "Filter choices" });
  const close = screen.getByRole("button", { name: "Close picker" });
  expect(filter).toHaveFocus();
  expect(screen.getByTestId("workspace")).toHaveAttribute("inert");
  expect(screen.getByTestId("beside-dialog")).toHaveAttribute("inert");

  await user.tab();
  expect(close).toHaveFocus();
  await user.tab({ shift: true });
  expect(filter).toHaveFocus();
  opener.focus();
  expect(close).toHaveFocus();
  await user.click(close);

  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  expect(opener).toHaveFocus();
  expect(screen.getByTestId("workspace")).not.toHaveAttribute("inert");
  expect(screen.getByTestId("beside-dialog")).not.toHaveAttribute("inert");
  expect(screen.getByTestId("already-inert")).toHaveAttribute("inert");
});

it("focuses the container when there are no available stops, and uses controls added later", async () => {
  const user = userEvent.setup();
  const view = render(<Dialog label="Updating"><input disabled aria-label="Unavailable" /></Dialog>);
  const dialog = screen.getByRole("dialog", { name: "Updating" });
  expect(dialog).toHaveFocus();
  await user.tab();
  expect(dialog).toHaveFocus();
  await user.tab({ shift: true });
  expect(dialog).toHaveFocus();

  view.rerender(<Dialog label="Updating"><button type="button">Ready</button></Dialog>);
  const ready = screen.getByRole("button", { name: "Ready" });
  await user.tab();
  expect(ready).toHaveFocus();
  await user.tab();
  expect(ready).toHaveFocus();
});

it("activates the topmost portal and makes newly added background siblings inert", async () => {
  const user = userEvent.setup();
  function Example() {
    const [open, setOpen] = useState(false);
    return <>
      <Dialog label="Parent">
        <button type="button" onClick={() => setOpen(true)}>Open confirmation</button>
      </Dialog>
      {open && createPortal(<Dialog label="Confirmation"><button type="button" onClick={() => setOpen(false)}>Cancel</button></Dialog>, document.body)}
    </>;
  }
  const { container } = render(<Example />);
  const opener = screen.getByRole("button", { name: "Open confirmation" });
  expect(opener).toHaveFocus();
  await user.click(opener);
  const cancel = screen.getByRole("button", { name: "Cancel" });
  expect(cancel).toHaveFocus();
  expect(container).toHaveAttribute("inert");

  const newSibling = document.createElement("aside");
  document.body.append(newSibling);
  try {
    await waitFor(() => expect(newSibling).toHaveAttribute("inert"));
    await user.click(cancel);
    expect(container).not.toHaveAttribute("inert");
    expect(opener).toHaveFocus();
    expect(newSibling).toHaveAttribute("inert");
  } finally {
    newSibling.remove();
  }
});
