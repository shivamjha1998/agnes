// Runs before the page is drawn, so a dark-mode visitor never sees a flash of light
// and a collapsed sidebar never flashes open.
(() => {
  let theme = null;
  let side = null;
  try {
    theme = localStorage.getItem("agnes-theme");
    side = localStorage.getItem("agnes-side");
  } catch {
    // storage is unavailable in some private modes; follow the system setting
  }
  const dark = theme ? theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.dataset.theme = dark ? "dark" : "light";
  if (side === "closed") document.documentElement.dataset.side = "closed";
})();
