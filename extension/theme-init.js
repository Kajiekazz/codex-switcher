// MV3 extension pages cannot run inline scripts. Resolve before loading the CSS.
(() => {
  let theme = "dark";
  try {
    const cached = localStorage.getItem("codex-sidepanel-theme");
    if (cached === "light" || cached === "auto") theme = cached;
  } catch (_) { /* storage is optional */ }
  const root = document.documentElement;
  root.dataset.theme = theme;
  root.classList.toggle("dark", theme === "dark" ||
    (theme === "auto" && window.matchMedia("(prefers-color-scheme: dark)").matches));
})();
