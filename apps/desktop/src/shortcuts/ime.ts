export type KeyboardEventLike = KeyboardEvent | { readonly nativeEvent: KeyboardEvent };

const installations = new WeakMap<Window, () => void>();
const imeKeys = new WeakSet<KeyboardEvent>();

/** React and native handlers can inspect the same key without consuming the next one. */
export function isImeEvent(event: KeyboardEventLike): boolean {
  return imeKeys.has("nativeEvent" in event ? event.nativeEvent : event);
}

// A microtask can run between native callbacks. Keep a token until the next
// timer turn, unless another interaction has already consumed or replaced it.
function turnToken<T>(win: Window) {
  let current: { value: T; timer: number } | undefined;
  function clear() {
    if (current) win.clearTimeout(current.timer);
    current = undefined;
  }
  return {
    get value() { return current?.value; },
    clear,
    set(value: T) {
      clear();
      const token = { value, timer: win.setTimeout(() => {
        if (current === token) current = undefined;
      }, 0) };
      current = token;
    },
  };
}

function editable(element: HTMLElement): boolean {
  if (typeof element.isContentEditable === "boolean") return element.isContentEditable;
  const value = element.closest("[contenteditable]")?.getAttribute("contenteditable")?.toLowerCase();
  return value === "" || value === "true" || value === "plaintext-only";
}

/** Classify each native key before document, React and window shortcut handlers run. */
export function installImeGuards(win: Window = window): () => void {
  const installed = installations.get(win);
  if (installed) return installed;

  const dom = win.document.defaultView!;
  const controller = new dom.AbortController();
  const capture = { capture: true, signal: controller.signal };
  const pendingEnd = turnToken<HTMLElement>(win);
  const blockedSubmit = turnToken<{ form: HTMLFormElement; input: HTMLInputElement }>(win);
  let composingHost: HTMLElement | null = null;
  let held: { host: HTMLElement; key: string } | null = null;

  function editingHost(event: Event): HTMLElement | null {
    const target = event.composedPath?.()[0] ?? event.target;
    if (!(target instanceof dom.Node)) return null;
    if (target instanceof dom.HTMLInputElement || target instanceof dom.HTMLTextAreaElement) return target;
    let host = target instanceof dom.HTMLElement ? target : target.parentElement;
    if (!host || !editable(host)) return null;
    while (host.parentElement && editable(host.parentElement)) host = host.parentElement;
    return host;
  }

  function clearPending() {
    pendingEnd.clear();
    blockedSubmit.clear();
  }
  function release() {
    clearPending();
    held = null;
  }
  function reset() {
    release();
    composingHost = null;
  }

  win.addEventListener("compositionstart", (event) => {
    pendingEnd.clear();
    composingHost = editingHost(event);
  }, capture);
  win.addEventListener("compositionend", (event) => {
    composingHost = null;
    const host = editingHost(event);
    if (host) pendingEnd.set(host);
    else pendingEnd.clear();
  }, capture);

  win.addEventListener("keydown", (event) => {
    // WebKit can dispatch compositionend before the confirming keydown. Even
    // a marked key (229) must use up this chance before a real second Enter.
    const ended = pendingEnd.value;
    pendingEnd.clear();
    const host = editingHost(event);
    const command = event.key === "Enter" || event.key === "Escape";
    const marked = event.isComposing || event.keyCode === 229 || event.key === "Process";
    const trailing = ended === host && command &&
      !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey;
    const repeating = event.repeat && held?.host === host && held.key === event.key;
    if (!marked && !(host && host === composingHost) && !trailing && !repeating) {
      blockedSubmit.clear();
      if (command && !event.repeat) held = null;
      return;
    }

    imeKeys.add(event);
    if (host && command) held = { host, key: event.key };

    const input = host instanceof dom.HTMLInputElement ? host : null;
    if (input?.form && (event.key === "Enter" || event.keyCode === 229)) {
      blockedSubmit.set({ form: input.form, input });
    }
    // Never cancel a marked key: the native IME still needs it. Only suppress
    // the unmarked trailing Enter's newline or implicit form submission.
    if (!marked && trailing && event.key === "Enter" && (input?.form || host instanceof dom.HTMLTextAreaElement)) {
      event.preventDefault();
    }
  }, capture);

  win.addEventListener("submit", (event) => {
    const blocked = blockedSubmit.value;
    if (!blocked || event.target !== blocked.form || win.document.activeElement !== blocked.input) return;
    blockedSubmit.clear();
    event.preventDefault();
    event.stopImmediatePropagation();
  }, capture);

  win.addEventListener("keyup", release, capture);
  win.addEventListener("pointerdown", clearPending, capture);
  win.addEventListener("focusout", reset, capture);
  win.addEventListener("blur", reset, capture);
  win.addEventListener("pagehide", reset, capture);

  const teardown = () => {
    if (controller.signal.aborted) return;
    controller.abort();
    reset();
    installations.delete(win);
  };
  installations.set(win, teardown);
  return teardown;
}
