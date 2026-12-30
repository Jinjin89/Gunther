/**
 * Slide designs are validated through the shared passive static fragment validator (`"slide"` profile):
 * no scripts or event handlers, no external addresses, no pictures, frames, style sheets, or links.
 * Legacy `<a>` elements become inert `<span>` keeping their text; `<gunther-chart>` stays an empty slot.
 */
import { prepareStaticFragment, type PreparedStaticFragment } from "../../design/staticFragment";

/** Returns the prepared passive slide fragment, or null when empty or rejected. */
export function sanitizeDesign(html: string): PreparedStaticFragment | null {
  try {
    return prepareStaticFragment(html, "slide");
  } catch {
    return null;
  }
}
