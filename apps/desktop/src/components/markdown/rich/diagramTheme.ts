export type DiagramTheme = "light" | "dark";

export interface DiagramPalette {
  bg: string;
  surface: string;
  card: string;
  line: string;
  ink: string;
  muted: string;
  edge: string;
  accent: string;
  accentSoft: string;
  blue: string;
  blueSoft: string;
  green: string;
  greenSoft: string;
}

// SVG images live in their own document. Carry opaque Margin colors into that document.
export const DIAGRAM_PALETTE: Record<DiagramTheme, DiagramPalette> = {
  light: {
    bg: "#fbfaf8",
    surface: "#f3f1ed",
    card: "#fffefd",
    line: "#c9c4be",
    ink: "#26262a",
    muted: "#595654",
    edge: "#78736e",
    accent: "#85564a",
    accentSoft: "#f6edea",
    blue: "#405f7b",
    blueSoft: "#edf2f7",
    green: "#3d6651",
    greenSoft: "#ebf3ee",
  },
  dark: {
    bg: "#202020",
    surface: "#262525",
    card: "#2d2c2c",
    line: "#4e4b49",
    ink: "#f4f2ef",
    muted: "#ccc9c5",
    edge: "#9e9a95",
    accent: "#e2b3a3",
    accentSoft: "#382b27",
    blue: "#a2bfdc",
    blueSoft: "#25313c",
    green: "#9fc8af",
    greenSoft: "#23332a",
  },
};

export const DIAGRAM_VAR_MAP: Readonly<Record<string, keyof DiagramPalette>> = {
  "--d-bg": "bg",
  "--d-surface": "surface",
  "--d-card": "card",
  "--d-line": "line",
  "--d-ink": "ink",
  "--d-muted": "muted",
  "--d-edge": "edge",
  "--d-accent": "accent",
  "--d-accent-soft": "accentSoft",
  "--d-blue": "blue",
  "--d-blue-soft": "blueSoft",
  "--d-green": "green",
  "--d-green-soft": "greenSoft",
};

export function currentDiagramTheme(): DiagramTheme {
  return typeof document !== "undefined" && document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}

export function diagramSystemFont(): string {
  return '-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", "Helvetica Neue", Arial, sans-serif';
}
