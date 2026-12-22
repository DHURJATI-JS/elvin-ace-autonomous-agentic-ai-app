/*! Elvin Ace - login.js: behaviour of the public pages (the sign-in showcase, /legal and /stress; templates/public/
    _layout.html loads it). For visitors: the theme button (light -> dark -> system, the same cookie and storage the
    app uses), sections that fade in once as they scroll into view (never with prefers-reduced-motion), and the
    "Sign in" links that jump to the form and focus it. For everyone: run dates shown in the viewer's time zone.
    Signed-in users see these pages inside the app shell, whose own scripts handle the theme. */
import { currentTheme, cycleTheme, THEMES } from "../core/shell.js";

const visitor = !document.body.dataset.user;
const reducedMotion = window.matchMedia ? matchMedia("(prefers-reduced-motion: reduce)") : { matches: true };

/* ------------------------------------------------------------------ theme (visitors) */
function initThemeButton() {
  const button = document.getElementById("pub-theme");
  if (!button || !visitor) return;
  const sync = () => {
    const theme = currentTheme();
    const next = THEMES[(THEMES.indexOf(theme) + 1) % THEMES.length];
    const label = theme === "system" ? "system (follows your device)" : theme;
    button.setAttribute("aria-label", `Theme: ${label}. Switch to ${next}`);
    button.title = `Theme: ${label} - click for ${next}`;
    button.dataset.themeMode = theme;
  };
  button.addEventListener("click", () => { cycleTheme(); sync(); });
  const darkQuery = window.matchMedia ? matchMedia("(prefers-color-scheme: dark)") : null;
  darkQuery?.addEventListener?.("change", () => {
    if (currentTheme() === "system") document.documentElement.classList.toggle("dark", darkQuery.matches);
  });
  sync();
}

/* ------------------------------------------------------------------ reveal on scroll (visitors) */
function initReveal() {
  if (!visitor || !document.body.classList.contains("pub-page") || reducedMotion.matches) return;
  if (!("IntersectionObserver" in window)) return;
  const observer = new IntersectionObserver((entries) => {
    for (const entry of entries) {
      if (!entry.isIntersecting) continue;
      entry.target.classList.remove("pub-pending");
      observer.unobserve(entry.target);
    }
  }, { rootMargin: "0px 0px -6% 0px", threshold: 0.05 });
  // Only what is still below the fold waits for its entrance; nothing already on screen ever blinks.
  for (const node of document.querySelectorAll("[data-reveal]")) {
    if (node.getBoundingClientRect().top < window.innerHeight * 0.94) continue;
    node.classList.add("pub-pending");
    observer.observe(node);
  }
}

/* ------------------------------------------------------------------ "Sign in" links on the sign-in page */
function initSignInLinks() {
  const field = document.querySelector('#signin input[name="username"]');
  if (!field) return;
  for (const link of document.querySelectorAll("[data-focus-signin]")) {
    link.addEventListener("click", (event) => {
      event.preventDefault();
      document.getElementById("signin")?.scrollIntoView({ behavior: reducedMotion.matches ? "auto" : "smooth", block: "center" });
      field.focus({ preventScroll: true });
    });
  }
}

/* ------------------------------------------------------------------ dates in the viewer's time zone */
function localTimes() {
  let format;
  try {
    format = new Intl.DateTimeFormat(undefined, { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" });
  } catch { return; }
  for (const node of document.querySelectorAll("time[data-local-time]")) {
    const when = new Date(node.getAttribute("datetime") || "");
    if (Number.isNaN(when.getTime())) continue;
    node.title = node.textContent.trim(); // the server's UTC text stays available on hover
    node.textContent = format.format(when);
  }
}

initThemeButton();
initReveal();
initSignInLinks();
localTimes();
