import { useEffect, useState } from "react";
import { persistentStorage } from "../persistentStorage";

const SIDEBAR_LAYOUT_KEY = "gunther:sidebar-layout";
// Match the shell's compact rail breakpoint for automatic layout.
const isNarrowWindow = () => window.innerWidth <= 1080;

export function useSidebarLayout(inLibrary: boolean) {
  const [preference, setPreference] = useState<"auto" | "expanded" | "collapsed">(() => {
    try {
      const value = persistentStorage.getItem(SIDEBAR_LAYOUT_KEY);
      return value === "expanded" || value === "collapsed" ? value : "auto";
    } catch { return "auto"; }
  });
  const [narrow, setNarrow] = useState(isNarrowWindow);
  useEffect(() => {
    const resize = () => setNarrow(isNarrowWindow());
    window.addEventListener("resize", resize);
    return () => window.removeEventListener("resize", resize);
  }, []);
  useEffect(() => {
    try { persistentStorage.setItem(SIDEBAR_LAYOUT_KEY, preference); } catch { /* Current layout does not depend on storage. */ }
  }, [preference]);
  const collapsed = preference === "auto" ? inLibrary || narrow : preference === "collapsed";
  return { collapsed, automatic: preference === "auto", toggle: () => setPreference(collapsed ? "expanded" : "collapsed"), reset: () => setPreference("auto") };
}
