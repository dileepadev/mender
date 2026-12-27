"use strict";

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const reduceMotion = matchMedia("(prefers-reduced-motion: reduce)");

/* Theme: the system's choice until someone picks one. */
$("#theme").addEventListener("click", () => {
  const root = document.documentElement;
  const system = matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  const next = (root.dataset.theme || system) === "dark" ? "light" : "dark";
  root.dataset.theme = next;
  try {
    localStorage.setItem("dileepa-theme", next);
  } catch {
    // Private windows can refuse storage. The theme still changes for this visit.
  }
});

/* Copy buttons */
for (const button of $$("[data-copy]")) {
  const label = $("span", button);
  button.setAttribute("aria-label", `Copy ${$("figcaption", button.closest("figure")).firstChild.textContent.trim()}`);
  button.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(document.getElementById(button.dataset.copy).textContent.trimEnd());
      label.textContent = "Copied";
    } catch {
      label.textContent = "Select it to copy";
    }
    setTimeout(() => (label.textContent = "Copy"), 1800);
  });
}

/* The two runs. Every step is in the HTML; this shows one at a time. */
const STEPS = ["Watch", "Classify", "Reproduce", "Diagnose", "Fix", "Prove", "Ship"];
const STEP_MS = 2800;
const rail = $("#rail");
const stage = $("#stage");
const play = $("#play");
const articles = $$("article", stage);

let current = "rename";
let step = 7;
let timer = 0;

const inCase = () => articles.filter((article) => article.dataset.case === current);

function icon(name) {
  return `<svg class="icon" aria-hidden="true"><use href="#i-${name}"/></svg>`;
}

function buildRail() {
  rail.replaceChildren(
    ...STEPS.map((name, index) => {
      const article = inCase().find((item) => Number(item.dataset.step) === index + 1);
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.disabled = !article;
      button.dataset.step = index + 1;
      button.dataset.state = article?.dataset.state || "";
      button.innerHTML = `<span class="dot">${icon(article?.dataset.state === "bad" ? "cross" : "check")}</span><span class="name"></span>`;
      $(".name", button).textContent = article?.dataset.name || name;
      if (!article) button.title = "Not reached in this run";
      button.addEventListener("click", () => {
        stop();
        show(index + 1);
      });
      item.append(button);
      return item;
    }),
  );
}

/* While playing, only the steps reached so far are marked. */
function show(next) {
  step = next;
  for (const article of articles) {
    article.hidden = article.dataset.case !== current;
    article.classList.toggle("on", !article.hidden && Number(article.dataset.step) === step);
  }
  for (const button of $$("button", rail)) {
    const number = Number(button.dataset.step);
    const reached = !button.disabled && (!timer || number <= step);
    button.className = reached ? `done ${button.dataset.state}` : "";
    if (number === step) button.setAttribute("aria-current", "step");
    else button.removeAttribute("aria-current");
  }
}

function setPlay(name, text) {
  $("use", play).setAttribute("href", `#i-${name}`);
  $("span", play).textContent = text;
}

function stop() {
  clearInterval(timer);
  timer = 0;
  setPlay("play", "Replay the run");
}

function start() {
  stop();
  const steps = inCase().map((article) => Number(article.dataset.step));
  let index = 0;
  timer = setInterval(() => {
    index += 1;
    if (index === steps.length - 1) stop();
    show(steps[index]);
  }, STEP_MS);
  setPlay("pause", "Pause");
  show(steps[0]);
}

play.addEventListener("click", () => {
  if (timer) {
    stop();
    show(step);
  } else {
    start();
  }
});

for (const button of $$(".cases button")) {
  button.addEventListener("click", () => {
    stop();
    current = button.dataset.case;
    for (const other of $$(".cases button")) other.setAttribute("aria-pressed", String(other === button));
    buildRail();
    show(1);
  });
}

buildRail();
show(1);

/* Play once, the first time the run is properly in view. */
if (!reduceMotion.matches) {
  const seen = new IntersectionObserver(
    (entries) => {
      if (!entries.some((entry) => entry.isIntersecting)) return;
      seen.disconnect();
      if (!timer && step === 1 && current === "rename") start();
    },
    { threshold: 0.6 },
  );
  seen.observe(rail);
}
