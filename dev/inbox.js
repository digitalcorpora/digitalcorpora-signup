// Filters captured inbox messages already loaded from the local test server.
// The search terms, message type and selected request view are applied together.
// Time windows use the local test clock and the associated request's submission.
// A single results panel updates as users type or move between keyboard-accessible tabs.
// The full-inbox download remains independent of the visible results.
(() => {
  const filters = document.getElementById("inbox-filters");
  const search = document.getElementById("inbox-search");
  const kind = document.getElementById("inbox-kind");
  const panel = document.getElementById("inbox-panel");
  const list = panel.querySelector("#inbox-messages");
  const tabs = [...filters.querySelectorAll('[role="tab"]')];
  const rows = [...list.children].map(el => ({
    el, text: (el.textContent + " " + el.dataset.search).toLowerCase(),
    created: el.dataset.created ? Number(el.dataset.created) : null
  }));
  const now = Number(list.dataset.now);
  // Clamp the day when the target month is shorter (e.g. August 31 to February).
  const sixMonths = new Date(now * 1000);
  const day = sixMonths.getUTCDate();
  sixMonths.setUTCMonth(sixMonths.getUTCMonth() - 5, 0);
  sixMonths.setUTCDate(Math.min(day, sixMonths.getUTCDate()));
  let view = "all";
  function apply() {
    const terms = search.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const since = view === "months" ? sixMonths.getTime() / 1000 : now - Number(view) * 86400;
    let count = 0;
    for (const {el, text, created} of rows) {
      const matchesView = view === "all" || (view === "open" ? el.dataset.status === "pending" :
        created !== null && created >= since && created <= now);
      el.hidden = !(matchesView && (kind.value === "all" || kind.value === el.dataset.kind) && terms.every(t => text.includes(t)));
      if (!el.hidden) count++;
    }
    document.getElementById("inbox-count").textContent = count ? count + (count === 1 ? " message" : " messages") : "No matching messages.";
  }
  function select(tab) {
    view = tab.dataset.view;
    for (const t of tabs) {
      t.setAttribute("aria-selected", String(t === tab));
      t.tabIndex = t === tab ? 0 : -1;
    }
    panel.setAttribute("aria-labelledby", tab.id);
    apply();
  }
  tabs.forEach((tab,i) => {
    tab.addEventListener("click", () => select(tab));
    tab.addEventListener("keydown", e => {
      const index = {ArrowLeft:(i+tabs.length-1)%tabs.length,ArrowRight:(i+1)%tabs.length,Home:0,End:tabs.length-1}[e.key];
      if (index === undefined) return;
      e.preventDefault(); tabs[index].focus(); select(tabs[index]);
    });
  });
  search.addEventListener("input", apply);
  kind.addEventListener("change", apply);
  filters.hidden = false;
  apply();
})();
