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
  amber: string;
  amberSoft: string;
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
    amber: "#8a6121",
    amberSoft: "#f7f0e2",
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
    amber: "#e0b973",
    amberSoft: "#382f1e",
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

export const VISUAL_FONT_STACKS = {
  sans: '"Inter", -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", sans-serif',
  serif: '"Source Serif 4", "Songti SC", "Noto Serif CJK SC", Georgia, serif',
  mono: '"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace',
} as const;

export const VISUAL_PALETTE_VAR_MAP: Readonly<Record<string, keyof DiagramPalette>> = {
  "--bg": "bg",
  "--surface": "surface",
  "--card": "card",
  "--line": "line",
  "--ink": "ink",
  "--muted": "muted",
  "--edge": "edge",
  "--accent": "accent",
  "--accent-soft": "accentSoft",
  "--blue": "blue",
  "--blue-soft": "blueSoft",
  "--green": "green",
  "--green-soft": "greenSoft",
  "--amber": "amber",
  "--amber-soft": "amberSoft",
  ...DIAGRAM_VAR_MAP,
};

export const VISUAL_FONT_VAR_MAP: Readonly<Record<string, keyof typeof VISUAL_FONT_STACKS>> = {
  "--font-sans": "sans",
  "--font-serif": "serif",
  "--font-mono": "mono",
};

export function visualTokenMap(theme: DiagramTheme): Record<string, string> {
  const palette = DIAGRAM_PALETTE[theme];
  const tokens: Record<string, string> = {};
  for (const [name, key] of Object.entries(VISUAL_PALETTE_VAR_MAP)) {
    tokens[name] = palette[key];
  }
  for (const [name, key] of Object.entries(VISUAL_FONT_VAR_MAP)) {
    tokens[name] = VISUAL_FONT_STACKS[key];
  }
  return tokens;
}

export const VISUAL_TOKEN_MAP: Record<DiagramTheme, Readonly<Record<string, string>>> = {
  light: visualTokenMap("light"),
  dark: visualTokenMap("dark"),
};

export function currentDiagramTheme(): DiagramTheme {
  return typeof document !== "undefined" && document.documentElement.dataset.theme === "dark" ? "dark" : "light";
}

export function diagramSystemFont(): string {
  return '-apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Noto Sans CJK SC", "Helvetica Neue", Arial, sans-serif';
}
