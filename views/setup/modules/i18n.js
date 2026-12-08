import {zh, en, messages, templates} from "./locales.js";

export const languageKey = "agy-acp.setup.language";
export const languages = ["zh-CN", "en-US"];
let currentLanguage = "zh-CN";

export function detectLanguage(language) {
  return !language || /^zh(?:[-_]|$)/i.test(language) ? "zh-CN" : "en-US";
}
export function getLanguage() { return currentLanguage; }

// Only call t() for plugin-owned labels or a fixed locale table, never raw backend
// data, custom names, logs, paths or values sent to AstrBot.
export function t(message, values = []) {
  if (typeof message !== "string") return message;
  const get = (table, key) => Object.hasOwn(table, key) ? table[key] : undefined;
  const locale = currentLanguage === "en-US" ? en : zh;
  const pattern = get(locale, message) ?? get(zh, message) ?? (
    currentLanguage === "en-US" ? get(messages, message) ?? get(templates, message) ?? message : message
  );
  return values.length ? pattern.replace(/\{(\d+)\}/g, (slot, i) => values[Number(i)] ?? slot) : pattern;
}

export function mountLanguage({window, document, navigator, onChange}) {
  const select = document.getElementById("language-select");
  let saved;
  try { saved = window.localStorage?.getItem(languageKey); } catch { /* storage may be blocked in the host iframe */ }
  currentLanguage = languages.includes(saved) ? saved : detectLanguage(navigator?.language);
  const bindings = [];
  const root = document.documentElement;
  for (const attr of ["text", "title", "placeholder", "aria-label"]) {
    const dataAttr = attr === "text" ? "data-i18n" : "data-i18n-" + attr;
    for (const node of document.querySelectorAll?.("[" + dataAttr + "]") ?? []) {
      const key = node.getAttribute(dataAttr);
      const read = () => attr === "text" ? node.textContent : node.getAttribute(attr);
      const write = text => {
        if (attr === "text") node.textContent = text;
        else node.setAttribute(attr, text);
      };
      bindings.push({key, read, write, last: read()});
    }
  }
  function render() {
    if (root) root.lang = currentLanguage;
    if (select) select.value = currentLanguage;
    for (const binding of bindings) {
      const value = t(binding.key);
      if (binding.read() === binding.last) binding.write(value);
      binding.last = value;
    }
  }
  render();
  if (select) select.onchange = () => {
    if (!languages.includes(select.value) || select.value === currentLanguage) return;
    currentLanguage = select.value;
    try { window.localStorage?.setItem(languageKey, currentLanguage); } catch {}
    render();
    onChange?.();
  };
  return {dispose() { if (select) select.onchange = null; }};
}
