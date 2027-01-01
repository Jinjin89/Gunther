// @vitest-environment jsdom
import "../test/setup";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { DictationStatus } from "./Dictation";

describe("DictationStatus", () => {
  it("says what voice input is doing, and nothing when it is off", () => {
    const { rerender, container } = render(<DictationStatus state="idle" />);
    expect(container).toBeEmptyDOMElement();
    rerender(<DictationStatus state="starting" />);
    expect(screen.getByRole("status")).toHaveTextContent("Starting the microphone");
    rerender(<DictationStatus state="listening" />);
    expect(screen.getByRole("status")).toHaveTextContent("Listening — speak now");
    rerender(<DictationStatus state="finishing" />);
    expect(screen.getByRole("status")).toHaveTextContent("Finishing");
  });

  it.each([["MacIntel", "⌘⇧M"], ["Win32", "Ctrl+Shift+M"], ["Linux x86_64", "Ctrl+Shift+M"]])("labels the stop shortcut on %s", (platform, shortcut) => {
    vi.spyOn(navigator, "platform", "get").mockReturnValue(platform);
    render(<DictationStatus state="listening" />);
    expect(screen.getByRole("status")).toHaveTextContent(`${shortcut} to stop`);
  });

  it("updates --level imperatively via subscribeLevel and resets when leaving listening", () => {
    let listener: ((level: number) => void) | null = null;
    const unsubscribe = vi.fn(() => { listener = null; });
    const subscribeLevel = (fn: (level: number) => void) => {
      listener = fn;
      return unsubscribe;
    };
    const { container, rerender } = render(<DictationStatus state="listening" subscribeLevel={subscribeLevel} />);
    const bars = container.querySelector<HTMLElement>(".gx-dictation-bars")!;
    act(() => listener?.(0.75));
    expect(bars.style.getPropertyValue("--level")).toBe("0.750");
    rerender(<DictationStatus state="finishing" subscribeLevel={subscribeLevel} />);
    expect(unsubscribe).toHaveBeenCalledTimes(1);
    expect(bars.style.getPropertyValue("--level")).toBe("0");
  });

  it("shows an inline warning and offers Done after 1.2s while finishing", () => {
    vi.useFakeTimers();
    try {
      const onFinishNow = vi.fn();
      const { rerender } = render(<DictationStatus state="listening" warning="Brief gap." onFinishNow={onFinishNow} />);
      expect(screen.getByRole("status")).toHaveTextContent("Brief gap.");
      expect(screen.queryByRole("button", { name: "Done" })).not.toBeInTheDocument();

      rerender(<DictationStatus state="finishing" onFinishNow={onFinishNow} />);
      expect(screen.queryByRole("button", { name: "Done" })).not.toBeInTheDocument();
      act(() => vi.advanceTimersByTime(1_200));
      fireEvent.click(screen.getByRole("button", { name: "Done" }));
      expect(onFinishNow).toHaveBeenCalledTimes(1);
      rerender(<DictationStatus state="idle" />);
      expect(screen.queryByRole("button", { name: "Done" })).not.toBeInTheDocument();
      rerender(<DictationStatus state="finishing" onFinishNow={onFinishNow} />);
      expect(screen.queryByRole("button", { name: "Done" })).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });
});
