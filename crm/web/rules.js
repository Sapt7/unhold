/* Policies and Rules: two pages over one policy editor.
 *
 * Policies = the Core CMS policies the money engine runs on (fees, bills, billing
 * cycles, repayment, delinquency, loans). Rules = the agent-facing policies that
 * tell Unhold's agents what they may do (support, waivers, foreclosure,
 * cancellation). Both are versioned and maker-checked the same way, so this file
 * reuses the existing editor and only pins it to one family at a time.
 * Loaded after enhance.js; later files override earlier functions.
 */

const POLICY_MODES = {
  core: {
    view: "policies",
    title: "Policies",
    sub: "Core CMS policies the money engine runs on: fees, bills, billing cycles, rewards, repayment, delinquency and loans. Draft a version, compare it with the live one, and send it for approval.",
    setup: "DETERMINISTIC",
    categories: ["FEE", "LOAN", "BILL", "BILLING_CYCLE", "REWARDS", "REPAYMENT", "DELINQUENCY"],
    noun: "policy",
    nouns: "policies",
    createHint: "Set fixed parameters for fees, loans, bills or billing cycles. A new version goes live only after another approver activates it.",
  },
  rules: {
    view: "rules",
    title: "Rules",
    sub: "What Unhold's agents may do for a customer, per program: support requests, waivers, foreclosure and cancellation. Agents read the active version at the start of every session.",
    setup: "NON_DETERMINISTIC",
    categories: ["SUPPORT", "WAIVER", "FORECLOSURE", "CANCELLATION"],
    noun: "rule",
    nouns: "rules",
    createHint: "Write agent instructions for a support request, complaint or query. A rule tied to a Core CMS policy reaches agents only while both are active.",
  },
};

function policyMode() {
  return POLICY_MODES[state.policyMode === "rules" ? "rules" : "core"];
}

// Permissions: Rules uses the Policies module's permissions.
const _canModuleRules = canModule;
canModule = function canModuleRules(modKey) {
  return _canModuleRules(modKey === "rules" ? "policies" : modKey);
};

// Navigation: "rules" is the policies view pinned to agent rules.
const _setViewRules = setView;
setView = function setViewRules(view, opts = {}) {
  if (view !== "rules" && view !== "policies") return _setViewRules(view, opts);
  const mode = view === "rules" ? "rules" : "core";
  if (state.policyMode !== mode) {
    state.policyFilterCategory = "";
    state.selectedPolicyId = null;
    state.creatingPolicy = false;
    state.policyCopyDraft = null;
    state.policyDiffAgainst = null;
  }
  state.policyMode = mode;
  _setViewRules("policies", opts);
  markPolicyNav();
  applyPolicyHead();
  syncRoute();
};

function markPolicyNav() {
  if (state.view !== "policies") return;
  const target = policyMode().view;
  document.querySelectorAll('.nav-item[data-view="policies"], .nav-item[data-view="rules"]').forEach((b) => {
    const on = b.dataset.view === target;
    b.classList.toggle("is-active", on);
    if (on) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current");
  });
}

function applyPolicyHead() {
  const m = policyMode();
  const h = document.getElementById("policies-title");
  const p = document.getElementById("policies-sub");
  if (h) h.textContent = m.title;
  if (p) p.textContent = m.sub;
}

const _routeForRules = routeFor;
routeFor = function routeForRules(view) {
  if (view === "policies" && state.policyMode === "rules") return "#/rules";
  return _routeForRules(view);
};

const _viewMetaRules = viewMeta;
viewMeta = function viewMetaRules(view) {
  if (view === "policies" && state.policyMode === "rules") return _viewMetaRules("rules");
  return _viewMetaRules(view);
};

// Rendering: pin the shared editor to one family, then relabel it.
const _renderPoliciesRules = renderPolicies;
renderPolicies = async function renderPoliciesRules() {
  const m = policyMode();
  state.policyFilterSetup = m.setup;
  if (state.policyFilterCategory && !m.categories.includes(state.policyFilterCategory)) state.policyFilterCategory = "";
  if (state.creatingPolicy) state.policyCreateSetup = m.setup;
  await _renderPoliciesRules();
  decoratePolicyPage(m);
};

function decoratePolicyPage(m) {
  const body = document.getElementById("policies-body");
  if (!body) return;
  applyPolicyHead();
  markPolicyNav();

  // Filters: the family is fixed by the page, so hide that choice.
  const setupSel = body.querySelector("#policy-filter-setup");
  const setupField = setupSel?.closest(".field");
  if (setupField) {
    setupField.style.display = "none";
    const grid = setupField.parentElement;
    if (grid) grid.style.gridTemplateColumns = "repeat(2, minmax(0, 1fr))";
  }
  const catSel = body.querySelector("#policy-filter-category");
  if (catSel) {
    Array.from(catSel.options).forEach((o) => { if (o.value && !m.categories.includes(o.value)) o.remove(); });
  }
  body.querySelectorAll(".card-head h2").forEach((h) => {
    const t = h.textContent.trim();
    if (t === "Policy Filters") h.textContent = m.noun === "rule" ? "Rule Filters" : "Policy Filters";
    else if (t === "Policies" && m.noun === "rule") h.textContent = "Rules";
  });
  body.querySelectorAll(".card-head .muted.mono").forEach((s) => {
    s.textContent = s.textContent.replace(/\bpolicies\b/, m.nouns);
  });

  // Create form: the type is fixed by the page; only offer copies from the same family.
  const createSetup = body.querySelector("#policy-create-setup-type");
  const createField = createSetup?.closest(".field");
  if (createField) createField.style.display = "none";
  const copySel = body.querySelector("#policy-copy-from");
  if (copySel) {
    const byId = new Map((state.allPoliciesCatalog || []).map((p) => [p.policy_id, p]));
    Array.from(copySel.options).forEach((o) => {
      const p = byId.get(o.value);
      if (o.value && p && !m.categories.includes(p.policy_category)) o.remove();
    });
    const head = copySel.closest(".card")?.querySelector(".card-head");
    const h2 = head?.querySelector("h2");
    if (h2 && m.noun === "rule") h2.textContent = h2.textContent.replace("Policy", "Rule");
    const hint = head?.querySelector(".hint");
    if (hint) hint.textContent = m.createHint;
  }

  if (m.noun === "rule") {
    body.querySelectorAll("button").forEach((b) => {
      if (b.textContent.trim() === "+ New Policy") b.textContent = "+ New Rule";
      else if (b.textContent.trim() === "Copy as New Policy") b.textContent = "Copy as New Rule";
      else if (b.textContent.trim() === "Draft New Policy Version") b.textContent = "Draft New Rule Version";
      else if (b.textContent.trim().endsWith("Back to Policies")) b.textContent = "\u2190 Back to Rules";
    });
  }
  renderCrumbs();
}

const _renderCrumbsRules = renderCrumbs;
renderCrumbs = function renderCrumbsRules() {
  _renderCrumbsRules();
  if (state.view !== "policies" || state.policyMode !== "rules") return;
  const here = document.querySelector("#crumbs .here");
  if (here && here.textContent === "New Policy") here.textContent = "New Rule";
  if (here && here.textContent === "Policy Detail") here.textContent = "Rule Detail";
  document.title = document.title.replace(/^New Policy/, "New Rule").replace(/^Policy Detail/, "Rule Detail");
};
