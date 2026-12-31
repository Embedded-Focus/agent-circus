// The page works without this file: the curtains are then open from the start,
// and the colors follow the system setting.

const stage = document.getElementById("stage");

// Open the curtains after the stage has been in view for a moment. The pause
// lets visitors see the closed curtains, also when the stage is already on
// the screen at page load. It starts again if they scroll past.
const CURTAIN_PAUSE_MS = 500;
const CURTAIN_MOVE_MS = 1600;

// Moves the curtains frame by frame instead of with a CSS transition. The
// curtains are meant to move also when the system turns animations off: it is
// one short movement, and nothing else on the page moves by itself.
function slideCurtains() {
  stage.classList.remove("closed");
  const curtains = stage.querySelectorAll(".curtain");
  // The style sheet knows the open width, which depends on the screen size.
  const openScale = new DOMMatrix(getComputedStyle(curtains[0]).transform).a;
  let start;
  const step = (now) => {
    start ??= now;
    const t = Math.min((now - start) / CURTAIN_MOVE_MS, 1);
    const eased = t < 0.5 ? 4 * t ** 3 : 1 - (2 - 2 * t) ** 3 / 2;
    const scale = 1 + (openScale - 1) * eased;
    for (const curtain of curtains) {
      curtain.style.transform = t < 1 ? `scaleX(${scale})` : "";
    }
    if (t < 1) requestAnimationFrame(step);
  };
  for (const curtain of curtains) curtain.style.transform = "scaleX(1)";
  requestAnimationFrame(step);
}

if (stage && "IntersectionObserver" in window) {
  let timer;
  let opened = false;
  const open = () => {
    if (opened) return;
    opened = true;
    clearTimeout(timer);
    observer.disconnect();
    slideCurtains();
  };
  const observer = new IntersectionObserver(
    (entries) => {
      const { intersectionRect, boundingClientRect, rootBounds } = entries.at(-1);
      // On a low screen, half of the stage may never fit. Half of the screen
      // is then enough.
      const needed = Math.min(boundingClientRect.height, rootBounds.height) / 2;
      clearTimeout(timer);
      if (intersectionRect.height >= needed) {
        timer = setTimeout(open, CURTAIN_PAUSE_MS);
      }
    },
    { threshold: [0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.55] },
  );
  stage.classList.add("closed");
  observer.observe(stage);
  // Do not make anyone wait who clicks the curtain or tabs to the video.
  stage.addEventListener("click", open, { once: true });
  stage.addEventListener("focusin", open, { once: true });
}

// Color scheme: follow the system until the visitor picks the other one. A
// choice that equals the system setting is not stored, so the page follows
// the system again.
const root = document.documentElement;
const systemDark = matchMedia("(prefers-color-scheme: dark)");
const themeButton = document.getElementById("theme");
const themeColors = document.querySelectorAll('meta[name="theme-color"]');
const pageColors = Array.from(themeColors, (meta) => meta.content); // light, dark
const systemTheme = () => (systemDark.matches ? "dark" : "light");
const currentTheme = () => root.dataset.theme ?? systemTheme();

function showTheme() {
  const other = currentTheme() === "dark" ? "light" : "dark";
  themeButton.setAttribute("aria-label", `Switch to ${other} colors`);
  themeButton.title = `Switch to ${other} colors`;
  // Both tags get the same color when the choice differs from the system.
  themeColors.forEach((meta, i) => {
    const chosen = root.dataset.theme;
    meta.content = chosen ? pageColors[chosen === "dark" ? 1 : 0] : pageColors[i];
  });
}

themeButton.addEventListener("click", () => {
  const next = currentTheme() === "dark" ? "light" : "dark";
  const followsSystem = next === systemTheme();
  if (followsSystem) delete root.dataset.theme;
  else root.dataset.theme = next;
  try {
    if (followsSystem) localStorage.removeItem("theme");
    else localStorage.setItem("theme", next);
  } catch {
    // Storage is blocked: the choice lasts until the page is left.
  }
  showTheme();
});
systemDark.addEventListener("change", showTheme);
showTheme();
themeButton.hidden = false;

for (const button of document.querySelectorAll("[data-copy]")) {
  const label = button.textContent;
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(button.dataset.copy);
      button.textContent = "Copied";
    } catch {
      // No clipboard access: select the command so that the user can copy it.
      getSelection().selectAllChildren(button.previousElementSibling);
      button.textContent = "Selected";
    }
    setTimeout(() => (button.textContent = label), 2000);
  });
}
