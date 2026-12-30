"""Multi-layout subagent actual-model badge patcher for Antigravity Web Hub bundles.

Ported from the code-selected renderer profile design (r40 / r41 / r42) without any
Electron IPC dependency. Uses GetCascadeTrajectoryGeneratorMetadata and streamed
generatorMetadatasInSlice to display the real model that executed each subagent.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Iterable, Tuple

logger = logging.getLogger("agy-proxy")

MARKER = "/* agy-local-ui:model-badges:v2 */"

# Pure browser runtime (no window.electronNative dependency).
MODEL_RUNTIME_JS = r'''/* agy-local-ui:model-runtime:v2 */
function agyModelFamily(modelName) {
  const model = String(modelName || "").toLowerCase();
  if (/claude/.test(model)) return "claude";
  if (/gemini/.test(model)) return "gemini";
  if (/(?:gpt|openai|o[1-9])/.test(model)) return "openai";
  if (/(?:qwen|alibaba)/.test(model)) return "qwen";
  if (/(?:llama|meta)/.test(model)) return "meta";
  return undefined;
}

function agyEnumModelName(rawModel, configs = []) {
  const code = typeof rawModel === "string" ? rawModel.trim().replace(/^MODEL_/i, "") : H.Model[rawModel];
  if (!rawModel || !code || /^(UNSPECIFIED|inherit|flash|auto)$/i.test(code)) return undefined;
  const value = typeof rawModel === "number" ? rawModel : H.Model[code];
  const config = configs.find(row => row.modelOrAlias?.choice?.case === "model" && row.modelOrAlias.choice.value === value);
  if (config?.label) return config.label;
  if (!/^PLACEHOLDER[ _]|^\d+$/i.test(code)) return code.replace(/^MODEL_/, "").replace(/_/g, " ");
  return undefined;
}

function agyActualModelFromStep(step, configs) {
  const metadata = step?.metadata;
  return agyEnumModelName(metadata?.model, configs) ||
    agyEnumModelName(metadata?.generatorModel, configs) ||
    agyEnumModelName(metadata?.modelInfo?.modelId, configs);
}

function agyActualModelFromGenerator(metadata) {
  const chat = metadata?.metadata?.case === "chatModel" ? metadata.metadata.value : metadata?.chatModel;
  const providerName = chat?.responseModelFull || chat?.responseModel;
  const display = chat?.modelDisplayName?.trim();
  const provider = agyModelFamily(providerName), label = agyModelFamily(display);
  return (display && (!provider || provider === label) ? display : providerName) || agyEnumModelName(chat?.model);
}

function agyModelTimeline(agentState, configs = [], extra = []) {
  const slice = agentState?.trajectorySlice;
  const generators = slice?.generatorMetadatasInSlice || [];
  const modelForStep = new Map();
  for (const row of extra) for (const index of row.indices) modelForStep.set(index, row.model);
  for (const generator of generators) {
    const model = agyActualModelFromGenerator(generator);
    for (const index of generator?.stepIndices || []) if (model) modelForStep.set(Number(index), model);
  }
  const startIndex = Ud(slice?.stepsSlice, slice?.totalStepsLength ?? slice?.stepsInSlice?.length ?? 0).startIndex;
  const events = (slice?.stepsInSlice || []).map((step, order) => {
    if (step?.step?.case !== "plannerResponse") return undefined;
    const index = Number(step?.stepIndex ?? startIndex + order);
    return { model: modelForStep.get(index) || agyActualModelFromStep(step, configs), index, order };
  }).filter(Boolean);
  if (!events.length) {
    for (const [index, model] of modelForStep) events.push({model, index, order: index});
  }
  events.sort((left, right) => left.index - right.index || left.order - right.order);
  return events.filter((event, index) => index === 0 || events[index - 1].model !== event.model);
}

function agyModelBadgeDetails(childState, parentState, configs = [], childRows = [], parentRows = []) {
  const childTimeline = agyModelTimeline(childState, configs, childRows);
  const parentTimeline = agyModelTimeline(parentState, configs, parentRows);
  const actual = childTimeline.at(-1)?.model;
  const primary = parentTimeline.at(-1)?.model;
  if (!actual) return undefined;
  const actualFamily = agyModelFamily(actual), primaryFamily = agyModelFamily(primary);
  const history = childTimeline.map(event => event.model).filter(Boolean);
  return {
    actual,
    primary,
    changed: new Set(history).size > 1,
    familyMismatch: Boolean(actualFamily && primaryFamily && actualFamily !== primaryFamily),
    history,
  };
}

const agyModelReads = new WeakMap();
function agyReadModels(service, id, index, total) {
  let cache = agyModelReads.get(service);
  if (!cache) { cache = new Map(); agyModelReads.set(service, cache); }
  const key = JSON.stringify([id, index, total]);
  if (cache.has(key)) return cache.get(key);
  const pending = (async () => {
    let offset = Math.max(0, total - 32);
    const rows = [];
    do {
      const page = await service.agyGeneratorModels(id, offset);
      rows.push(...page.rows);
      offset += page.count;
      if (!page.count || rows.some(row => row.indices.includes(index))) break;
    } while (!total || offset < total);
    return rows;
  })();
  cache.set(key, pending);
  if (cache.size > 96) cache.delete(cache.keys().next().value);
  pending.catch(() => cache.delete(key));
  return pending;
}

function agyUseMissingModels(service, id, state, includeUnopened = false) {
  const slice = state?.trajectorySlice;
  const steps = slice?.stepsInSlice || [];
  const pos = steps.findLastIndex(step => step?.step?.case === "plannerResponse");
  const index = pos < 0 ? -1 : steps[pos].stepIndex ?? Ud(slice.stepsSlice, slice.totalStepsLength ?? steps.length).startIndex + pos;
  const total = slice?.totalGeneratorMetadataLength || 0;
  const missing = !slice?.generatorMetadatasInSlice?.some(row => (index < 0 || row.stepIndices?.includes(index)) && agyActualModelFromGenerator(row));
  const [result, setResult] = F.useState(null);
  F.useEffect(() => {
    if (!id || !missing || (index < 0 && !includeUnopened) || !service?.agyGeneratorModels) return;
    let mounted = true, retry, failures = 0;
    function load() {
      agyReadModels(service, id, index, total).then(rows => {
        if (mounted) setResult({ service, id, rows });
      }).catch(() => {
        if (mounted && ++failures <= 2) retry = setTimeout(load, failures * 800);
      });
    }
    load();
    return () => { mounted = false; clearTimeout(retry); };
  }, [service, id, missing, index, total, includeUnopened]);
  return result?.service === service && result?.id === id ? result.rows : [];
}

function agyActualModelBadge({ conversationId }) {
  const childProvider = bI(conversationId);
  const childState = sm(childProvider ?? tj, {selector: zj});
  const parentId = g8b(conversationId)?.parentId;
  const parentProvider = bI(parentId);
  const parentState = sm(parentProvider ?? tj, {selector: zj});
  const service = F.useContext(Nz);
  const configs = rm(Ubb)?.clientModelConfigs || [];
  const childRows = agyUseMissingModels(service, conversationId, childState, true);
  const parentRows = agyUseMissingModels(service, parentId, parentState);
  const details = agyModelBadgeDetails(childState, parentState, configs, childRows, parentRows);
  if (!details) {
    return F.createElement("span", {
      className: "agy-actual-model-badge",
      title: "Actual model has not been reported",
      "data-testid": "subagent-model-pending",
    }, "Model not reported");
  }
  const title = `Actual model: ${details.actual}` +
    (details.familyMismatch ? `. Model family differs from parent (${details.primary}).` : "") +
    (details.changed ? `. This subagent changed model: ${details.history.join(" -> ")}.` : "");
  return F.createElement("span", {
    className: "agy-actual-model-badge",
    title,
    "data-testid": "subagent-actual-model-badge",
    "data-model-family-mismatch": details.familyMismatch ? "true" : undefined,
    "data-model-changed": details.changed ? "true" : undefined,
  }, F.createElement("span", null, `${details.changed ? "↻ " : ""}${details.familyMismatch ? "≠ " : ""}${details.actual}`));
}

;(() => {
  const style = document.createElement("style");
  style.textContent = ".agy-actual-model-badge{display:inline-flex;align-items:center;gap:4px;max-width:15rem;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;border:1px solid color-mix(in srgb,var(--border) 82%,transparent);border-radius:999px;padding:1px 6px;font-size:11px;line-height:16px;color:var(--foreground);background:var(--secondary)}.agy-actual-model-badge>span:first-child{min-width:0;overflow:hidden;text-overflow:ellipsis}.agy-actual-model-badge[data-model-family-mismatch=true]{border-color:var(--warning,#d97706);color:var(--warning,#d97706)}.agy-actual-model-badge[data-model-changed=true]{border-style:dashed}";
  document.head?.append(style);
})();
'''

_R40_CARD = "function tId({conversationId:a,title:b,subtitle:c,loading:d,canceled:f})"
_R41_CARD = "function MQd({conversationId:a,title:b,subtitle:c,loading:d,canceled:f})"
_R42_CARD = "function RJe({conversationId:a,title:b,subtitle:c,loading:d,canceled:f})"

_RPC_TEMPLATE = '''agyGeneratorModels:async(id,offset)=>g(async client=>{
      const page=await client.getCascadeTrajectoryGeneratorMetadata(zc(Yfa,{cascadeId:id,generatorMetadataOffset:offset,includeMessages:false}));
      const records=page.generatorMetadata||[];
      return {count:records.length, rows:records.map(row=>({indices:row.stepIndices.map(Number),model:agyActualModelFromGenerator(row)})).filter(row=>row.model)};
    }),'''


def rename_identifiers(src: str, names: dict[str, str]) -> str:
    """Simultaneous JS identifier substitution (safe when names swap)."""
    if not names:
        return src
    return re.sub(r"(?<![\w$])[\w$]+(?![\w$])", lambda m: names.get(m[0], m[0]), src)


def _r40_rules() -> Iterable[Tuple[str, str, str, int]]:
    yield _R40_CARD, MARKER + "\n" + MODEL_RUNTIME_JS + "\n" + _R40_CARD, "model badge runtime insertion", 1
    yield (
        'F.createElement("span",{"data-testid":"coordinator-card-title",title:z,className:"text-base truncate flex-1 min-w-0"},z)),t&&',
        'F.createElement("span",{"data-testid":"coordinator-card-title",title:z,className:"text-base truncate flex-1 min-w-0"},z),F.createElement(agyActualModelBadge,{conversationId:a})),t&&',
        "coordinator subagent card",
        1,
    )
    yield (
        'F.createElement("span",{className:C},z),l&&F.createElement(gtd,{neon:v,running:d})',
        'F.createElement("span",{className:C},z),F.createElement(agyActualModelBadge,{conversationId:a,compact:!0}),l&&F.createElement(gtd,{neon:v,running:d})',
        "regular invoke-subagent reference",
        1,
    )
    yield (
        'gde=({panelScope:a,tabId:b})=>{a=bde(a,b);b=a?.title;a=g8b(a?.childCascadeId)?.toolSummary||b||"Subagent";return F.createElement("span",{"data-testid":"subagent-tab-header-title",title:a,className:"min-w-0 truncate font-medium"},a)};',
        'gde=({panelScope:a,tabId:b})=>{var c=bde(a,b);b=c?.title;a=g8b(c?.childCascadeId)?.toolSummary||b||"Subagent";return F.createElement("span",{"data-testid":"subagent-tab-header-title",title:a,className:"min-w-0 truncate font-medium flex items-center gap-1"},F.createElement("span",{className:"truncate"},a),F.createElement(agyActualModelBadge,{conversationId:c?.childCascadeId,compact:!0}))};',
        "subagent tab header",
        1,
    )
    yield (
        "getCascadeTrajectory:async u=>g(x=>mma(",
        _RPC_TEMPLATE + "getCascadeTrajectory:async u=>g(x=>mma(",
        "generator metadata service",
        1,
    )
    yield (
        'a.isPreview&&"italic")},u),\nr&&!q&&t&&F.createElement',
        'a.isPreview&&"italic")},u),!p&&a.content.type==="subagentView"&&F.createElement(agyActualModelBadge,{conversationId:a.content.subagentView.childCascadeId,compact:!0}),r&&!q&&t&&F.createElement',
        "visible tab strip",
        1,
    )


def _r42_rules() -> Iterable[Tuple[str, str, str, int]]:
    runtime = rename_identifiers(
        MODEL_RUNTIME_JS,
        dict(H="J", F="H", Ud="Sd", bI="WI", sm="Gl", tj="Ii", zj="Li", g8b="rgc", Nz="Iz", rm="Fl", Ubb="Efb"),
    )
    yield _R42_CARD, MARKER + "\n" + runtime + "\n" + _R42_CARD, "model badge runtime insertion", 1
    card = 'H.createElement("span",{"data-testid":"coordinator-card-title",title:z,className:"text-base truncate flex-1 min-w-0"},z)'
    yield card, card + ",H.createElement(agyActualModelBadge,{conversationId:a})", "coordinator subagent card", 1
    ref = 'H.createElement("span",{className:B},y),l&&H.createElement(KZd,{neon:u,running:d})'
    yield ref, ref.replace(",l&&", ",H.createElement(agyActualModelBadge,{conversationId:a,compact:!0}),l&&"), "regular subagent", 1
    header = "Pue=({panelScope:a,tabId:b})=>{b=Kue(a,b);a=b?.title;b=rgc(b?.childCascadeId)?.toolSummary;"
    yield header, header.replace("a=b?.title;", "var agyChild=b?.childCascadeId;a=b?.title;"), "subagent id", 1
    title = 'H.createElement("span",{"data-testid":"subagent-tab-header-title",title:a,className:"min-w-0 truncate font-medium"},a)'
    yield (
        title,
        title.replace(
            'font-medium"},a)',
            'font-medium flex items-center gap-1"},H.createElement("span",{className:"truncate"},a),H.createElement(agyActualModelBadge,{conversationId:agyChild,compact:!0}))',
        ),
        "subagent tab header",
        1,
    )
    target = "getCascadeTrajectory:async z=>\nn(B=>zna("
    yield target, rename_identifiers(_RPC_TEMPLATE, dict(g="n", zc="Ec", Yfa="Oga")) + target, "generator metadata service", 1
    tab = 'a.isPreview&&"italic")},v),r&&!q&&t&&H.createElement'
    yield (
        tab,
        tab.replace(
            ",r&&",
            ',!p&&a.content.type==="subagentView"&&H.createElement(agyActualModelBadge,{conversationId:a.content.subagentView.childCascadeId,compact:!0}),r&&',
        ),
        "tab strip",
        1,
    )


def _r41_rules() -> Iterable[Tuple[str, str, str, int]]:
    mapping = {
        "model badge runtime insertion": dict(RJe="MQd", J="I", WI="MH", Gl="wl", Ii="Mi", Li="Pi", rgc="Occ", Iz="Yy", Fl="vl", Efb="Oeb"),
        "coordinator subagent card": dict(z="A"),
        "regular subagent": dict(B="C", KZd="gBd"),
        "subagent id": dict(Pue="Vme", Kue="Qme", rgc="Occ"),
        "subagent tab header": {},
        "generator metadata service": dict(n="g", z="v", B="x", zna="lna", Ec="Ac", Oga="Dga"),
        "tab strip": {},
    }
    for before, after, label, count in _r42_rules():
        names = mapping[label]
        if label == "generator metadata service":
            before, after = (s.replace("async z=>\nn(", "async z=>n(") for s in (before, after))
        yield rename_identifiers(before, names), rename_identifiers(after, names), label, count


PROFILES = (
    (
        "r40",
        _R40_CARD,
        (
            "H.Model[H.Model.UNSPECIFIED]",
            "function Ud(a,b){if(!a)return{startIndex:",
            "bI=a=>{var b=(0,F.useContext)($H)",
            "zj=a=>a;",
            "var tj={getState:",
            "var sm=(a,b,...c)=>{var d=b.selector",
            ("Ubb=a=>a.userStatus?.cascadeModelConfigData", "Ubb=a=>__enhanceUserStatus(a.userStatus)?.cascadeModelConfigData"),
            "getCascadeTrajectoryGeneratorMetadata(zc(Yfa,",
            "g8b=a=>rm(b=>",
            'useContext)(Nz);if(!a)throw Error("useAgentServiceContext',
        ),
        _r40_rules,
    ),
    (
        "r41",
        _R41_CARD,
        (
            "I.Model[I.Model.UNSPECIFIED]",
            "function Sd(a,b){if(!a)return{startIndex:",
            "MH=a=>{var b=(0,H.useContext)(KH)",
            "Pi=a=>a;",
            "var Mi={getState:",
            "var wl=(a,b,...c)=>{var d=b.selector",
            ("Oeb=a=>a.userStatus?.cascadeModelConfigData", "Oeb=a=>__enhanceUserStatus(a.userStatus)?.cascadeModelConfigData"),
            "getCascadeTrajectoryGeneratorMetadata(Ac(Dga,",
            "Occ=a=>vl(b=>",
            'useContext)(Yy);if(!a)throw Error("useAgentServiceContext',
        ),
        _r41_rules,
    ),
    (
        "r42",
        _R42_CARD,
        (
            "J.Model[J.Model.UNSPECIFIED]",
            "function Sd(a,b){if(!a)return{startIndex:",
            "a=>{var b=(0,H.useContext)(UI)",
            "WI=\na=>",
            "Li=a=>a;",
            "var Ii={getState:",
            "var Gl=(a,b,...c)=>{var d=b.selector",
            ("Efb=a=>a.userStatus?.cascadeModelConfigData", "Efb=a=>__enhanceUserStatus(a.userStatus)?.cascadeModelConfigData"),
            "getCascadeTrajectoryGeneratorMetadata(Ec(Oga,",
            "rgc=a=>Fl(b=>",
            'useContext)(Iz);if(!a)throw Error("useAgentServiceContext',
        ),
        _r42_rules,
    ),
)


def _check_dependency(src: str, dep) -> bool:
    if isinstance(dep, tuple):
        return any(item in src for item in dep)
    return dep in src


def apply_model_badges(js: str) -> Tuple[str, str]:
    """Patch main.js with subagent actual-model badges by detecting layout via code.

    Returns (patched_js, status) where status is one of:
    'applied:<profile>', 'already_patched', 'unknown_layout', 'ambiguous_layout',
    or 'skipped:<reason>'. Never raises on layout drift.
    """
    if MARKER in js or "function agyActualModelBadge(" in js:
        return js, "already_patched"

    matches = [p for p in PROFILES if p[1] in js]
    if len(matches) == 0:
        logger.info("Subagent model badges: unknown renderer layout, skipping safely")
        return js, "unknown_layout"
    if len(matches) > 1:
        logger.warning("Subagent model badges: ambiguous renderer layout (%s), skipping", [m[0] for m in matches])
        return js, "ambiguous_layout"

    name, _, deps, rules_fn = matches[0]
    for dep in deps:
        if not _check_dependency(js, dep):
            logger.warning("Subagent model badges (%s): missing dependency %r, skipping", name, dep)
            return js, f"skipped:missing_dep:{name}"

    rules = list(rules_fn())
    for before, _, label, count in rules:
        if js.count(before) != count:
            logger.warning("Subagent model badges (%s): anchor %r count=%d expected=%d, skipping", name, label, js.count(before), count)
            return js, f"skipped:bad_anchor:{name}:{label}"

    for before, after, _, _ in rules:
        js = js.replace(before, after, 1)

    logger.info("Patched main.js: Added subagent actual-model badges (layout=%s)", name)
    return js, f"applied:{name}"


def patch_bundle_file(main_js_path: Path) -> str:
    """Apply model badges in-place to a bundle's main.js file."""
    src = main_js_path.read_text(encoding="utf-8")
    patched, status = apply_model_badges(src)
    if status.startswith("applied:"):
        main_js_path.write_text(patched, encoding="utf-8")
    return status


if __name__ == "__main__":
    import sys

    if len(sys.argv) < 2:
        print("Usage: python3 -m agy_proxy.subagent_badges <path/to/main.js> [...]")
        raise SystemExit(2)
    for arg in sys.argv[1:]:
        p = Path(arg)
        print(f"{p}: {patch_bundle_file(p)}")
