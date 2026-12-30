import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { StreamConfigFields } from "./StreamConfigFields";

function ControlledSecFields({ initialForms }: { initialForms: string[] }) {
  const [config, setConfig] = useState<Record<string, unknown>>({ cik: "0001045810", forms: initialForms });
  return (
    <>
      <StreamConfigFields adapter="sec_edgar" config={config} onChange={setConfig} />
      <output data-testid="forms">{JSON.stringify(config.forms)}</output>
    </>
  );
}

describe("StreamConfigFields (sec_edgar)", () => {
  it("renders imported custom forms alongside presets and preserves normalized internal spaces", async () => {
    const user = userEvent.setup();
    render(<ControlledSecFields initialForms={["10-K", "sc  13g"]} />);

    const group = within(screen.getByRole("group", { name: "Filing forms" }));
    expect(group.getByRole("button", { name: "10-K" })).toHaveAttribute("aria-pressed", "true");
    expect(group.getByRole("button", { name: "SC 13G" })).toHaveAttribute("aria-pressed", "true");
    expect(group.getByRole("button", { name: "8-K · Material Events" })).toHaveAttribute("aria-pressed", "false");

    const input = screen.getByLabelText("Add custom filing form");
    await user.type(input, "sc  13d/a");
    await user.click(screen.getByRole("button", { name: "Add form" }));

    expect(group.getByRole("button", { name: "SC 13D/A" })).toHaveAttribute("aria-pressed", "true");
    expect(JSON.parse(screen.getByTestId("forms").textContent!)).toEqual(["10-K", "SC 13G", "SC 13D/A"]);

    // Toggle off an imported custom form cleanly.
    await user.click(group.getByRole("button", { name: "SC 13G" }));
    expect(group.queryByRole("button", { name: "SC 13G" })).toBeNull();
    expect(JSON.parse(screen.getByTestId("forms").textContent!)).toEqual(["10-K", "SC 13D/A"]);
  });

  it("ignores duplicate or blank custom form entries", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<StreamConfigFields adapter="sec_edgar" config={{ cik: "0001045810", forms: ["10-K"] }} onChange={onChange} />);

    const input = screen.getByLabelText("Add custom filing form");
    const addBtn = screen.getByRole("button", { name: "Add form" });
    expect(addBtn).toBeDisabled();

    await user.type(input, "10-k");
    await user.keyboard("{Enter}");
    expect(onChange).not.toHaveBeenCalled();
    expect(input).toHaveValue("");
  });
});
