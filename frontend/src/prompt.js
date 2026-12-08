// Go strings.TrimSpace uses Unicode White_Space (JS trim differs for U+0085/U+FEFF).
export const normalizePrompt = value => value.replace(/^\p{White_Space}+|\p{White_Space}+$/gu, '');
export const validPrompt = value => {
  const length = Array.from(normalizePrompt(value)).length;
  return length >= 3 && length <= 500;
};
