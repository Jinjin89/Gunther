import { fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { expect, it, vi } from "vitest";
import type { RecordingContent } from "../sourceContent";
import { RecordingBody } from "./RecordingView";

const recording: RecordingContent = {
  title: "Field recording",
  durationSeconds: 90,
  capturedLabel: null,
  recordingId: null,
  moments: [{ seconds: 30, label: "Rain starts" }],
  summary: "Weather changed during the session.",
  keyPoints: [],
  actions: [],
  openQuestions: [],
  terms: [],
  transcript: [{ startSeconds: 0, text: "Recording started." }],
  transcriptText: "Recording started.",
};

it("plays or seeks from the transport while leaving keyboard input on its controls and other tabs alone", async () => {
  const user = userEvent.setup();
  const play = vi.spyOn(HTMLMediaElement.prototype, "play").mockResolvedValue(undefined);
  const { container } = render(<RecordingBody parsed={recording} audioUrl="/recording.webm" downloadName="recording.webm" />);
  const audio = container.querySelector("audio")!;
  const player = screen.getByRole("group", { name: "Audio player" });
  expect(player).toHaveAttribute("aria-keyshortcuts", "Space ArrowLeft ArrowRight");
  await user.tab();
  expect(player).toHaveFocus();

  audio.currentTime = 20;
  fireEvent.timeUpdate(audio);
  await user.keyboard("{ArrowRight}");
  expect(audio.currentTime).toBe(25);
  await user.keyboard("{ArrowLeft}");
  expect(audio.currentTime).toBe(20);
  await user.keyboard(" ");
  expect(play).toHaveBeenCalledOnce();
  play.mockClear();

  const transcript = screen.getByRole("button", { name: "Transcript" });
  const slider = screen.getByRole("slider", { name: "Position" });
  const controls = [
    slider,
    screen.getByRole("button", { name: "Play" }),
    screen.getByRole("button", { name: /Jump to .*Rain starts/ }),
    within(screen.getByRole("group", { name: "Marked moments" })).getByRole("button", { name: /Rain starts/ }),
    screen.getByRole("link", { name: "Download the original audio" }),
    transcript,
  ];
  for (const control of controls) {
    control.focus();
    expect(fireEvent.keyDown(control, { key: " " })).toBe(true);
    expect(fireEvent.keyDown(control, { key: "ArrowRight" })).toBe(true);
  }
  expect(audio.currentTime).toBe(20);
  expect(play).not.toHaveBeenCalled();

  expect(transcript).toHaveFocus();
  await user.keyboard(" ");
  expect(transcript).toHaveAttribute("aria-pressed", "true");
  const search = screen.getByRole("textbox", { name: "Find in transcript" });
  await user.type(search, "Recording started");
  expect(search).toHaveValue("Recording started");
  fireEvent.change(slider, { target: { value: "42" } });
  expect(audio.currentTime).toBe(42);
  expect(play).not.toHaveBeenCalled();
});
