/** What a browser calls a key or a wheel turn, in Blender's words. */

const DIGITS = ["ZERO", "ONE", "TWO", "THREE", "FOUR", "FIVE", "SIX", "SEVEN", "EIGHT", "NINE"];

const NAMES: Record<string, string> = {
  Escape: "ESC", Enter: "RET", Tab: "TAB", Space: "SPACE", Backspace: "BACK_SPACE", Delete: "DEL", Insert: "INSERT",
  Home: "HOME", End: "END", PageUp: "PAGE_UP", PageDown: "PAGE_DOWN",
  ArrowLeft: "LEFT_ARROW", ArrowRight: "RIGHT_ARROW", ArrowUp: "UP_ARROW", ArrowDown: "DOWN_ARROW",
  Minus: "MINUS", Equal: "EQUAL", Comma: "COMMA", Period: "PERIOD", Slash: "SLASH", Semicolon: "SEMI_COLON", Quote: "QUOTE",
  BracketLeft: "LEFT_BRACKET", BracketRight: "RIGHT_BRACKET", Backslash: "BACK_SLASH", Backquote: "ACCENT_GRAVE",
  NumpadDecimal: "NUMPAD_PERIOD", NumpadAdd: "NUMPAD_PLUS", NumpadSubtract: "NUMPAD_MINUS", NumpadMultiply: "NUMPAD_ASTERIX",
  NumpadDivide: "NUMPAD_SLASH", NumpadEnter: "NUMPAD_ENTER",
};

/** Kept for the browser: reload, tabs, address bar, full screen, developer tools. */
const BROWSER_CTRL = ["KeyR", "KeyT", "KeyW", "KeyN", "KeyL"];

/** null = not Blender's. By the key's place, so a Ukrainian layout works too. */
export function blenderKey(e: KeyboardEvent): string | null {
  if (e.metaKey || /^F\d+$/.test(e.code) || (e.ctrlKey && BROWSER_CTRL.includes(e.code))) return null;
  const letter = /^Key([A-Z])$/.exec(e.code);
  if (letter) return letter[1];
  const digit = /^(Digit|Numpad)(\d)$/.exec(e.code);
  if (digit) return digit[1] === "Digit" ? DIGITS[Number(digit[2])] : `NUMPAD_${digit[2]}`;
  return NAMES[e.code] ?? null;
}

/** Whole notches turned (down is positive) and what is left for the next event:
 * a wheel gives 100-odd at once, a touchpad many small ones. */
export function wheelNotches(e: Pick<WheelEvent, "deltaX" | "deltaY" | "deltaMode">, left: number): [number, number] {
  const turned = (e.deltaY || e.deltaX) * (e.deltaMode === 1 ? 33 : e.deltaMode === 2 ? 100 : 1); // Shift makes it sideways
  if (Math.abs(turned) >= 50) return [Math.sign(turned) * Math.max(1, Math.round(Math.abs(turned) / 100)), 0];
  const sum = left + turned;
  const notches = Math.trunc(sum / 50);
  return [notches, sum - notches * 50];
}
