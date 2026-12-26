const $ = (id) => document.getElementById(id);
const modes = {
  observe: ["只读观察", "观察模式只统计符合条件的城市选择，形成常用记录，不会改变城市选择。"],
  rank: ["确认偏爱排序", "仅当候选中恰好命中一项已确认偏爱（管理员指定）时，才向前移一位；常用记录不改变排序，本面板仅查看结果。"],
  paused: ["学习已暂停", "暂停模式冻结学习及确认修改；已有的已确认偏爱（管理员指定）仍按唯一命中规则参与排序。"],
  off: ["心智已关闭", "关闭模式不学习，也不参与排序。"]
};
const kinds = { food: "饮食", use: "休闲 / 用品" };
const sources = { free: "城市选择", guided: "推荐选择", forced: "受限选择" };
const datePattern = /^\d{4}-\d{2}-\d{2}$/;

function node(tag, className, text) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text !== undefined) el.textContent = text;
  return el;
}

function dateText(value) {
  if (typeof value !== "string" || !datePattern.test(value)) return null;
  const parsed = new Date(`${value}T00:00:00Z`);
  return Number.isFinite(parsed.getTime()) && parsed.toISOString().slice(0, 10) === value
    ? value : null;
}

function datesOf(value) {
  return Array.isArray(value)
    ? [...new Set(value.map(dateText).filter(Boolean))].sort()
    : [];
}

function renderPrefs(prefs, available) {
  $("prefs").replaceChildren();
  for (let i = 0; i < 3; i++) {
    const pref = prefs[i];
    const card = node("article", `pref-card${pref ? "" : " vacant"}`);
    card.append(node("span", "card-index", `0${i + 1}`));
    if (pref) {
      const category = pref.confirmed === true ? "已确认偏爱（管理员指定）" : "常用";
      card.append(node("p", "card-kind", `${kinds[pref.kind]} · ${category}`));
      card.append(node("h3", "pref-value", pref.value));
      const dates = datesOf(pref.days);
      const evidence = node("p", "evidence", dates.length ? "常用计票日期" : "常用计票日期暂缺");
      card.append(evidence);
      const dateList = node("div", "date-list");
      for (const day of dates) {
        const time = node("time", "date-chip", day);
        time.dateTime = day;
        time.title = day;
        dateList.append(time);
      }
      card.append(dateList);
      const actions = node("div", "card-actions");
      actions.append(actionButton(pref.confirmed ? "取消偏爱" : "设为偏爱", "pref", {
        action: pref.confirmed ? "unfavorite" : "favorite", index: i + 1
      }, currentMode === "off" || currentMode === "paused"));
      actions.append(actionButton("撤销", "pref", { action: "revoke", index: i + 1 }));
      card.append(actions);
    } else {
      card.append(node("span", "seed", "✧"));
      card.append(node("h3", "", available ? "留一点空间，慢慢了解" : "等待观察室的消息"));
      card.append(node("p", "evidence", available
        ? "尚无常用记录，日常重复选择只用于统计常用，不代表喜欢。"
        : "连接成功后，这里会展示常用记录与管理员确认状态。"));
    }
    $("prefs").append(card);
  }
  $("prefs-count").textContent = available ? `${prefs.length} / 3 条常用记录` : "等待观察记录";
  $("capacity-number").textContent = available ? `${prefs.length}/3` : "—";
  $("ring").setAttribute("stroke-dashoffset", String(100 - prefs.length / 3 * 100));
  document.querySelector(".capacity").setAttribute("aria-label",
    available ? `常用记录容量：已使用 ${prefs.length} 条，最多 3 条` : "常用记录容量尚未读取");
}

function renderRecent(records, available) {
  $("recent").replaceChildren();
  $("recent-empty").hidden = records.length > 0;
  $("recent-empty").textContent = available
    ? "这本手记还没有选择记录。等下一次日常发生，再来看看。"
    : "记录还在路上，连接后再来看看。";

  for (const item of [...records].reverse()) {
    const li = node("li", "record");
    const copy = node("div", "record-copy");
    copy.append(node("span", "record-kind", kinds[item.kind] || "其他选择"));
    copy.append(node("p", "selection", typeof item.selected === "string" ? item.selected : "选择内容暂缺"));
    const meta = node("p", "record-meta");
    const day = dateText(item.day);
    if (day) {
      const time = node("time", "", day);
      time.dateTime = day;
      time.title = day;
      meta.append(time);
    } else {
      meta.append(node("span", "", "日期暂缺"));
    }
    meta.append(node("span", "", sources[item.source] || "来源未知"));
    copy.append(meta);

    const learned = item.learned === 1;
    const details = node("details", "vote-detail");
    const summary = node("summary", learned ? "vote counted" : "vote", learned ? "已计票 ⓘ" : "未计票 ⓘ");
    details.append(summary);
    let explanation;
    if (learned) {
      explanation = item.source === "free"
        ? "这条城市选择已计入常用统计，以接口返回的计票结果为准；计票不代表喜欢，也不会自动确认偏爱。"
        : "接口标记为已计票，但来源不符合仅城市选择可计入常用统计的约定，请检查记录。";
    } else if (item.source === "guided") {
      explanation = "这是推荐选择，按约定不参与常用计票。";
    } else if (item.source === "forced") {
      explanation = "这是受限选择，按约定不参与常用计票。";
    } else if (item.source === "free") {
      explanation = "这条城市选择未计入常用统计；接口未提供具体原因。";
    } else {
      explanation = "来源或计票信息不完整，无法确认常用计票原因。";
    }
    details.append(node("p", "vote-explanation", explanation));
    li.append(copy, details);
    $("recent").append(li);
  }
}

function statCount(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function statText(value) {
  return typeof value === "string" ? value.trim() : "";
}

function evolutionText(value) {
  return statText(value).replace(/(\d+)\s*\/\s*(\d+)(?![\d/])/g, (original, actual, target) =>
    Number(actual) > Number(target) ? `已记录 ${actual}，目标 ${target}` : original);
}

function appendStatCounts(parent, entries) {
  const list = node("dl", "notebook-counts");
  for (const [label, raw] of entries) {
    const chip = node("div", "notebook-count");
    const count = statCount(raw);
    chip.append(node("dt", "", label), node("dd", "", count === null ? "未提供" : String(count)));
    list.append(chip);
  }
  parent.append(list);
}

function renderOverviewStats(data, evolution = {}) {
  const stats = $("overview-stats");
  const content = document.createDocumentFragment();
  const note = (parent, text) => parent.append(node("p", "notebook-note", text));
  const group = (title) => {
    const block = node("div", "notebook-group");
    block.append(node("h3", "", title));
    content.append(block);
    return block;
  };
  if (!data) {
    stats.replaceChildren(node("p", "notebook-note", "暂未读取到统计，重新连接后可查看。"));
    return;
  }
  if (!data.connected) note(content, "当前未连接，以下为已返回的记录，暂不能调整排序资格。");

  const progress = group("观察进度");
  const evolutionCounts = [
    ["已观察天数", evolution.observed_days], ["有效样本天数", evolution.active_sample_days],
    ["目标天数", evolution.target_days], ["稳定偏好", evolution.stable_pref_count],
    ["参与排序", evolution.active_rank_count]
  ];
  if (evolutionCounts.some(([, count]) => statCount(count) !== null)) {
    appendStatCounts(progress, evolutionCounts);
  } else {
    note(progress, "当前数据未提供进度计数。");
  }
  const reason = evolutionText(evolution.reason);
  const observed = statCount(evolution.observed_days);
  const target = statCount(evolution.target_days);
  if (reason) note(progress, reason);
  else if (observed !== null && target !== null && observed < target) {
    note(progress, "观察天数还未达到目标。");
  }

  const ranking = data.ranking;
  const overview = group("排序资格");
  note(overview, "观察候选不一定参与排序。取消偏爱星标不会拒绝参与，恢复资格也不代表立即参与排序。");
  const rankColumns = node("div", "notebook-rows");
  overview.append(rankColumns);
  const validKey = (kind, value) => Object.hasOwn(kinds, kind) && Boolean(statText(value));
  const keyedRows = (rows) => Array.isArray(rows) ? rows.filter((row) => row && validKey(row.kind, row.value)) : null;
  const active = keyedRows(ranking?.active_ranking_prefs);
  const rejected = keyedRows(ranking?.rejections);
  const candidates = Array.isArray(ranking?.auto_prefs)
    ? ranking.auto_prefs.filter((row) => row && statText(row.item)) : null;
  const hasKey = (rows, kind, value) => rows?.some((row) => row.kind === kind && row.value === value) === true;
  const actionDisabled = !data.connected || posting || currentMode === "off" || currentMode === "paused";
  const renderRows = (title, rows, empty, renderRow) => {
    const column = node("div", "notebook-column");
    column.append(node("h4", "", title));
    if (!rows?.length) {
      note(column, rows === null ? "当前数据未提供。" : empty);
    } else {
      const list = node("ul", "notebook-list");
      for (const row of rows) {
        const li = node("li", "notebook-row");
        renderRow(li, row);
        list.append(li);
      }
      column.append(list);
    }
    rankColumns.append(column);
  };
  const showRow = (li, value, detail) => {
    const copy = node("div", "notebook-row-copy");
    copy.append(node("strong", "", value), node("span", "", detail));
    li.append(copy);
  };
  const reject = (li, kind, value) => {
    if (!validKey(kind, value) || rejected === null || hasKey(rejected, kind, value)) return;
    li.append(actionButton("拒绝参与", "pref", { action: "reject", kind, value }, actionDisabled));
  };
  renderRows("实际参与排序", active, "目前没有条目参与排序。", (li, { kind, value, rank_source }) => {
    const source = rank_source === "manual_confirmed" ? "管理员确认"
      : rank_source === "auto_formed" ? "自动形成" : "来源未注明";
    showRow(li, value, `${kinds[kind]} · ${source}`);
    reject(li, kind, value);
  });
  renderRows("观察候选", candidates, "目前没有观察候选。", (li, { item, mapped_kind, rank_status_label }) => {
    const mapped = validKey(mapped_kind, item);
    const isActive = hasKey(active, mapped_kind, item);
    const isRejected = hasKey(rejected, mapped_kind, item);
    const label = statText(rank_status_label) || (isActive ? "已参与排序"
      : isRejected ? "已拒绝参与" : "排序状态未注明");
    showRow(li, item, mapped ? `${kinds[mapped_kind]} · ${label}` : label);
    if (!isActive) reject(li, mapped_kind, item);
  });
  renderRows("已拒绝参与", rejected, "目前没有被拒绝的条目。", (li, { kind, value }) => {
    showRow(li, value, kinds[kind]);
    li.append(actionButton("恢复资格", "pref", { action: "unreject", kind, value }, actionDisabled));
  });

  const ingest = group("入库统计");
  const info = data.ingest_stats;
  const totals = info?.totals;
  const breakdown = info?.breakdown;
  const ingestCounts = [
    ["候选", totals?.candidates], ["非自由选择", totals?.non_free], ["候选池过窄", totals?.narrow_pool],
    ["重复", totals?.duplicate], ["已收录", totals?.accepted], ["被拦截", totals?.blocked], ["出错", totals?.error]
  ];
  if (breakdown && (statCount(breakdown.base_learned) !== null || statCount(breakdown.auto_accepted) !== null)) {
    ingestCounts.push(
      ["基础学习收录", breakdown.base_learned],
      ["宽池自主收录", breakdown.auto_accepted]
    );
  }
  const ingestNote = statText(info?.note);
  if (ingestNote) note(ingest, ingestNote);
  if (info?.has_unrecorded_history === true) note(ingest, "部分历史未记录，不计入下方统计。");
  if (info?.recorded === false) note(ingest, "入库统计尚未记录。");
  else if (ingestCounts.some(([, count]) => statCount(count) !== null)) appendStatCounts(ingest, ingestCounts);
  else if (!ingestNote) note(ingest, "当前数据未提供入库计数。");

  stats.replaceChildren(content);
}

function render(data) {
  if (!data || typeof data !== "object" || Array.isArray(data)
      || !Object.hasOwn(modes, data.mode) || typeof data.connected !== "boolean") {
    throw new Error("运行状态返回格式不符合约定");
  }
  currentCid = data.cid || currentCid;
  currentMode = data.effective_mode || data.mode;
  $("policy-auto").setAttribute("aria-pressed", String(data.policy === "auto"));
  $("policy-manual").setAttribute("aria-pressed", String(data.policy === "manual"));
  $("manual-mode").value = currentMode;
  $("manual-mode").disabled = data.policy !== "manual";
  const evolution = data.auto_evolution || {};
  const observed = statCount(evolution.observed_days);
  const target = statCount(evolution.target_days);
  const hasProgress = data.policy === "auto" && observed !== null && target !== null && target > 0;
  $("evolution-hint").textContent = data.policy === "uninitialized"
    ? "尚未选择策略，沿用原设置。"
    : evolutionText(evolution.hint) || (data.policy === "manual" ? "当前使用手动策略。" : "当前数据未提供演进提示。");
  $("evolution-ring").hidden = !hasProgress;
  $("evolution-ring").style.setProperty("--progress", `${hasProgress ? Math.min(100, observed / target * 100) : 0}%`);
  renderOverviewStats(data, evolution);
  const connected = data.connected;
  const prefs = Array.isArray(data.prefs)
    ? data.prefs.filter((p) => p && Object.hasOwn(kinds, p.kind)
      && typeof p.value === "string" && p.value.trim()).slice(0, 3)
    : [];
  const recent = Array.isArray(data.recent)
    ? data.recent.filter((r) => r && typeof r === "object" && !Array.isArray(r)).slice(-10)
    : [];

  $("status-title").textContent = modes[data.mode][0];
  $("connection").textContent = connected ? "已连接" : "未连接";
  $("connection").className = `badge ${connected ? "online" : "offline"}`;
  $("state").textContent = typeof data.state === "string" && data.state.trim()
    ? data.state : connected ? "已读取当前运行状态。" : "城市连接尚未建立。";
  $("mode-note").textContent = modes[data.mode][1];
  if (!connected) {
    $("mode-note").textContent += " 当前未连接，以下为接口返回的记录，不代表实时运行状态。";
  }
  $("cid").textContent = typeof data.cid === "string" && data.cid.trim() ? data.cid : "未提供";
  const day = dateText(data.day);
  $("day").textContent = day || "未提供";
  $("day").removeAttribute("datetime");
  if (day) $("day").dateTime = day;
  $("topbar-summary").textContent = [
    `角色 ${$("cid").textContent}`, connected ? "已连接" : "未连接",
    modes[data.mode][0], `常用 ${prefs.length}/3`
  ].join(" · ");
  renderPrefs(prefs, true);
  renderRecent(recent, true);
  renderMoments(data.moments || null);
  renderAfterglow(data.afterglow || null);
  renderAutoPrefs(Array.isArray(data.auto_prefs) ? data.auto_prefs : []);
  renderImprints(data);
  renderWishes(Array.isArray(data.wishes) ? data.wishes : []);
  renderBonds(Array.isArray(data.bonds) ? data.bonds : []);
  renderHandoff(data.handoff || null, connected);
}

let cachedMoments = [];
let albumFilter = "all";

function placeholderSvg() {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 48 48");
  svg.setAttribute("width", "34");
  svg.setAttribute("height", "34");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.6");
  const rect = document.createElementNS(ns, "rect");
  rect.setAttribute("x", "6"); rect.setAttribute("y", "10");
  rect.setAttribute("width", "36"); rect.setAttribute("height", "28"); rect.setAttribute("rx", "5");
  const path = document.createElementNS(ns, "path");
  path.setAttribute("d", "M12 31l8-9 7 7 5-5 6 7");
  const dot = document.createElementNS(ns, "circle");
  dot.setAttribute("cx", "18"); dot.setAttribute("cy", "18"); dot.setAttribute("r", "2.5");
  svg.append(rect, path, dot);
  return svg;
}

function renderMoments(momentsPayload) {
  const counts = momentsPayload && momentsPayload.counts
    ? momentsPayload.counts : { active: 0, archived: 0, total: 0, limit: 20 };
  cachedMoments = momentsPayload && Array.isArray(momentsPayload.items) ? momentsPayload.items : [];
  if ($("album-badge")) $("album-badge").textContent = `${counts.active}/${counts.limit || 20}`;
  if ($("album-meta")) {
    $("album-meta").textContent = `活跃 ${counts.active} / ${counts.limit || 20} 条 · 归档 ${counts.archived} 条（无损保留，绝不静默删除）`;
  }
  const list = $("album-list");
  if (!list) return;
  list.replaceChildren();
  const filtered = cachedMoments.filter((m) => {
    if (albumFilter === "active") return !m.archived_at;
    if (albumFilter === "archived") return Boolean(m.archived_at);
    return true;
  });
  if ($("album-empty")) $("album-empty").hidden = filtered.length > 0;
  for (const m of filtered) {
    const isArch = Boolean(m.archived_at);
    const card = node("article", `moment-card${isArch ? " archived" : ""}`);
    const thumb = node("div", "moment-thumb");
    thumb.append(placeholderSvg());
    const body = node("div", "moment-body");
    body.append(node("p", "moment-summary", m.summary || ""));
    const foot = node("div", "moment-foot");
    const tags = node("span", "");
    tags.append(node("span", "src-badge", m.source_module || "manual"));
    if (isArch) tags.append(node("span", "arch-tag", "已归档"));
    foot.append(tags, node("span", "", `${m.local_date || ""}${m.city ? " · " + m.city : ""}`));
    body.append(foot);
    const actions = node("div", "card-actions");
    actions.append(actionButton(isArch ? "恢复" : "归档", "moment", {
      action: isArch ? "restore" : "archive", moment_id: m.id
    }));
    body.append(actions);
    card.append(thumb, body);
    list.append(card);
  }
}

function renderAfterglow(afterglow) {
  const list = $("afterglow-list");
  if (!list) return;
  list.replaceChildren();
  const items = afterglow && Array.isArray(afterglow.items) ? afterglow.items : [];
  if ($("afterglow-dominant")) {
    $("afterglow-dominant").textContent = afterglow && afterglow.dominant
      ? `主导余韵：${afterglow.dominant} (${Math.round((afterglow.effective_intensity || 0) * 100)}%)`
      : "平静";
  }
  if ($("afterglow-empty")) $("afterglow-empty").hidden = items.length > 0;
  for (const it of items) {
    const pct = Math.round((it.effective_intensity || 0) * 100);
    list.append(node("span", "glow-pill", `${it.mood_tag} · ${pct}%${it.note ? " · " + it.note : ""}`));
  }
}

function renderAutoPrefs(items) {
  const list = $("autopref-list");
  if (!list) return;
  list.replaceChildren();
  if ($("autopref-count")) $("autopref-count").textContent = `${items.length} 条`;
  if ($("autopref-empty")) $("autopref-empty").hidden = items.length > 0;
  const labels = { emerging: "萌芽", formed: "已形成", fading: "淡化中", shifted: "已转向" };
  for (const p of items) {
    const card = node("article", "auto-card");
    const head = node("div", "auto-head");
    const dot = node("span", `status-dot dot-${labels[p.status] ? p.status : "emerging"}`);
    head.append(dot, node("span", "", `${p.domain || "general"} · ${labels[p.status] || p.status}`));
    card.append(head);
    card.append(node("strong", "", p.item || ""));
    const extra = p.shifted_from ? `（由 ${p.shifted_from} 演变）` : "";
    card.append(node("p", "evidence", `置信度 ${Math.round((p.confidence || 0) * 100)}% ${extra}`));
    list.append(card);
  }
}

function renderImprints(data) {
  const items = data.imprints || [];
  const logs = data.whisper_history || [];
  const budget = data.whisper_budget || {};
  const labels = { milestone: "里程碑", promise: "核心约定", knot: "心结", pattern: "相处模式" };
  $("imprints-count").textContent = items.length + " / 25 条";
  $("whispers-budget").textContent = budget.limit == null ? "" : "今日 " + budget.used + " / " + budget.limit + " 次";
  function renderCards(list, rows, empty, describe) {
    list.replaceChildren();
    if (!rows.length) list.append(node("p", "empty", empty));
    for (const row of rows) {
      const [label, text] = describe(row);
      const card = node("article", "wish-card");
      card.append(node("p", "card-kind", label), node("strong", "", text));
      list.append(card);
    }
  }
  renderCards($("imprints-list"), items, "暂无印记", r => [
    [labels[r.category], r.pinned ? "置顶" : "", r.source_ref].filter(Boolean).join(" · "), r.summary
  ]);
  renderCards($("whispers-list"), logs, "暂无嘀咕", r => [
    [new Date(r.created_at).toLocaleString(), r.item_ref, r.trigger_reason].join(" · "), r.hint_text
  ]);
}

function renderWishes(items) {
  const list = $("wishes-list");
  if (!list) return;
  list.replaceChildren();
  if ($("wishes-count")) $("wishes-count").textContent = `${items.length} 条`;
  if ($("wishes-empty")) $("wishes-empty").hidden = items.length > 0;
  for (const w of items) {
    const card = node("article", "wish-card");
    card.append(node("p", "card-kind", `${w.category || "experience"} · ${w.status || "active"} (${w.progress || 0}%)`));
    card.append(node("strong", "", w.title || ""));
    const track = node("div", "progress-track");
    const fill = node("div", "progress-fill");
    fill.style.width = `${Math.max(0, Math.min(100, Number(w.progress) || 0))}%`;
    track.append(fill);
    card.append(track);
    list.append(card);
  }
}

function renderBonds(items) {
  const list = $("bonds-list");
  if (!list) return;
  list.replaceChildren();
  if ($("bonds-count")) $("bonds-count").textContent = `${items.length} 位伙伴`;
  if ($("bonds-empty")) $("bonds-empty").hidden = items.length > 0;
  const nowMs = Date.now();
  for (const b of items) {
    const inCooldown = b.cooldown_until && Date.parse(b.cooldown_until) > nowMs;
    const card = node("article", `bond-card${inCooldown ? " cooldown" : ""}`);
    card.append(node("p", "card-kind", `伙伴 ${b.partner_cid} · 共鸣分享 ${b.shared_moments_count || 0} 次${inCooldown ? " · 冷却中" : ""}`));
    card.append(node("p", "evidence", `${b.affinity_note || "保持温和联系"} · 分享欲 ${Math.round((b.share_urge || 0) * 100)}%`));
    list.append(card);
  }
}

function formatRemaining(sec) {
  const s = statCount(sec);
  if (s === null || s <= 0) return "即将过期";
  if (s < 3600) return `剩余 ${Math.max(1, Math.ceil(s / 60))} 分钟`;
  const hours = Math.floor(s / 3600);
  const mins = Math.floor((s % 3600) / 60);
  return mins > 0 && hours < 12 ? `剩余 ${hours} 小时 ${mins} 分` : `剩余 ${hours} 小时`;
}

function formatBytes(bytes) {
  const b = statCount(bytes);
  if (b === null) return "大小未知";
  if (b < 1024) return `${b} B`;
  return `${(b / 1024).toFixed(1)} KB`;
}

function shortenArchiveName(name) {
  if (typeof name !== "string") return "";
  return name.length > 34 ? `${name.slice(0, 18)}…${name.slice(-13)}` : name;
}

async function toggleHandoffPreview(name, btn, box) {
  if (!box.hidden && box.dataset.loaded === "1") {
    box.hidden = true;
    btn.textContent = "展开预览";
    btn.setAttribute("aria-expanded", "false");
    return;
  }
  if (box.dataset.loaded === "1") {
    box.hidden = false;
    btn.textContent = "收起预览";
    btn.setAttribute("aria-expanded", "true");
    return;
  }
  btn.disabled = true;
  btn.textContent = "读取中…";
  try {
    const bridge = window.AstrBotPluginView;
    await bridge.ready();
    const res = await bridge.apiPost("handoff_preview", { cid: currentCid, name });
    if (!res || res.ok !== true) throw new Error(res?.error || "预览读取失败");
    box.replaceChildren();
    const pre = node("pre", "handoff-preview-text", res.preview || "（空存档）");
    box.append(pre);
    if (res.truncated) {
      box.append(node("p", "handoff-preview-more", "仅展示前段只读摘录（完整内容请查看工作区存档）。"));
    }
    box.dataset.loaded = "1";
    box.hidden = false;
    btn.textContent = "收起预览";
    btn.setAttribute("aria-expanded", "true");
  } catch (err) {
    const msg = err instanceof Error ? err.message : "预览读取失败";
    toast(msg);
    box.replaceChildren(node("p", "handoff-preview-more", `读取失败：${msg}`));
    box.hidden = false;
    btn.textContent = "重试预览";
    btn.setAttribute("aria-expanded", "false");
  } finally {
    btn.disabled = false;
  }
}

function renderHandoff(handoff, connected) {
  const badge = $("handoff-badge");
  const pill = $("handoff-pill");
  const totalEl = $("handoff-total");
  const latestEl = $("handoff-latest");
  const degradedEl = $("handoff-degraded");
  const contList = $("continuity-list");
  const contEmpty = $("continuity-empty");
  const contCount = $("continuity-count");
  const timeline = $("handoff-timeline");
  const timelineEmpty = $("handoff-timeline-empty");
  if (!pill || !contList || !timeline) return;

  contList.replaceChildren();
  timeline.replaceChildren();

  if (!handoff || handoff.available !== true) {
    if (badge) badge.textContent = "0";
    pill.className = "handoff-pill ghost";
    pill.textContent = "未启用";
    if (totalEl) totalEl.textContent = "存档 · 0 份";
    if (latestEl) latestEl.textContent = "最近 · 暂无记录";
    if (degradedEl) {
      degradedEl.textContent = statText(handoff?.reason) || "未检测到交接插件或续接快照。";
      degradedEl.hidden = false;
    }
    if (contCount) contCount.textContent = "0 条";
    if (contEmpty) {
      contEmpty.textContent = "未检测到续接快照。";
      contEmpty.hidden = false;
    }
    if (timelineEmpty) timelineEmpty.hidden = false;
    return;
  }

  const total = statCount(handoff.total_archives) ?? 0;
  if (badge) badge.textContent = String(total);
  if (totalEl) totalEl.textContent = `存档 · ${total} 份`;
  if (latestEl) {
    latestEl.textContent = statText(handoff.latest_label)
      ? `最近 · ${handoff.latest_label}` : "最近 · 暂无记录";
  }
  const pilotOn = handoff.pilot_enabled === true;
  pill.className = `handoff-pill ${pilotOn ? "active" : "ghost"}`;
  pill.replaceChildren();
  if (pilotOn) {
    pill.append(node("span", "pill-dot"), document.createTextNode("续接增强已开启"));
  } else {
    pill.textContent = "续接增强未开启";
  }

  const cont = handoff.continuity || {};
  const items = Array.isArray(cont.items) ? cont.items.slice(0, 3) : [];
  if (degradedEl) {
    const showNote = !pilotOn || cont.snapshot_present !== true;
    degradedEl.textContent = statText(cont.note) || "未检测到续接快照。";
    degradedEl.hidden = !showNote;
  }
  if (contCount) contCount.textContent = `${items.length} 条`;
  if (contEmpty) {
    contEmpty.textContent = statText(cont.note) || "当前没有挂起的续接备忘，会话干净清爽。";
    contEmpty.hidden = items.length > 0;
  }
  for (const it of items) {
    const card = node("article", "continuity-card");
    const head = node("div", "continuity-head");
    head.append(node("span", "continuity-tag", it.label || it.kind || "续接"));
    const ttl = node("span", `continuity-ttl${it.expiring_soon ? " soon" : ""}`, formatRemaining(it.remaining_sec));
    head.append(ttl);
    card.append(head, node("p", "continuity-body", it.summary || ""));
    contList.append(card);
  }

  const archives = Array.isArray(handoff.archives) ? handoff.archives.slice(0, 10) : [];
  if (timelineEmpty) timelineEmpty.hidden = archives.length > 0;
  for (const arc of archives) {
    const li = node("li", "timeline-item");
    const row = node("div", "timeline-card");
    const top = node("div", "timeline-head");
    const nameEl = node("code", "timeline-name", shortenArchiveName(arc.name));
    nameEl.title = arc.name || "";
    top.append(nameEl, node("time", "timeline-date", arc.date_label || ""));
    const meta = node("div", "timeline-meta");
    const lineText = statCount(arc.lines) !== null ? `${arc.lines} 行` : "大文件";
    meta.append(node("span", "", `${formatBytes(arc.size_bytes)} · ${lineText}`));
    const btn = node("button", "preview-link", "展开预览");
    btn.type = "button";
    btn.disabled = !connected;
    btn.setAttribute("aria-expanded", "false");
    const previewBox = node("div", "handoff-preview");
    previewBox.hidden = true;
    btn.addEventListener("click", () => toggleHandoffPreview(arc.name, btn, previewBox));
    meta.append(btn);
    row.append(top, meta, previewBox);
    li.append(row);
    timeline.append(li);
  }
}

const innerSections = ["mind", "wishes", "imprints"];
let activeInner = "mind";

function showPane(target) {
  const isInner = innerSections.includes(target);
  for (const p of document.querySelectorAll(".tab-pane")) p.hidden = p.dataset.pane !== target;
  $("inner-seg").hidden = !isInner;
  for (const b of document.querySelectorAll(".tab-btn")) {
    const active = b.dataset.tab === (isInner ? "inner" : target);
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", String(active));
  }
  if (!isInner) return;
  activeInner = target;
  const innerTab = document.querySelector('.tab-btn[data-tab="inner"]');
  if (innerTab) innerTab.setAttribute("aria-controls", `pane-${target}`);
  for (const b of document.querySelectorAll(".seg-btn")) {
    const active = b.dataset.seg === target;
    b.classList.toggle("active", active);
    b.setAttribute("aria-selected", String(active));
  }
}

for (const btn of document.querySelectorAll(".tab-btn")) {
  btn.addEventListener("click", () => {
    const target = btn.dataset.tab;
    showPane(target === "inner" ? activeInner : target);
  });
}
for (const btn of document.querySelectorAll(".seg-btn")) {
  btn.addEventListener("click", () => showPane(btn.dataset.seg));
}

const storage = {
  get(key) { try { return localStorage.getItem(key); } catch { return null; } },
  set(key, value) { try { localStorage.setItem(key, value); } catch { /* sandboxed iframe */ } }
};

function setCollapsed(collapsed) {
  $("app-shell").classList.toggle("is-collapsed", collapsed);
  $("widget-content").hidden = collapsed;
  $("toggle-window").textContent = collapsed ? "展开面板" : "收起成一条";
  $("toggle-window").setAttribute("aria-expanded", String(!collapsed));
  storage.set("mind_panel.collapsed", collapsed ? "1" : "0");
}
$("toggle-window").addEventListener("click", () => setCollapsed(!$("widget-content").hidden));
setCollapsed(storage.get("mind_panel.collapsed") === "1");
for (const btn of document.querySelectorAll(".sub-tab")) {
  btn.addEventListener("click", () => {
    albumFilter = btn.dataset.filter || "all";
    for (const b of document.querySelectorAll(".sub-tab")) b.classList.toggle("active", b === btn);
    renderMoments({ counts: { active: cachedMoments.filter((m) => !m.archived_at).length, archived: cachedMoments.filter((m) => Boolean(m.archived_at)).length, total: cachedMoments.length, limit: 20 }, items: cachedMoments });
  });
}

let currentCid = "";
let currentMode = "off";
let posting = false;
let toastTimer;

function toast(message) {
  clearTimeout(toastTimer);
  $("toast").textContent = message;
  $("toast").hidden = false;
  toastTimer = setTimeout(() => { $("toast").hidden = true; }, 3500);
}

function actionButton(label, endpoint, body, disabled = false) {
  const button = node("button", "compact-action", label);
  button.type = "button";
  button.title = label;
  button.disabled = disabled;
  button.addEventListener("click", () => postAction(endpoint, body));
  return button;
}

async function postAction(endpoint, body) {
  if (posting) return;
  posting = true;
  document.querySelectorAll(".policy-bar button, .card-actions button, #collect-form button, #overview-stats button").forEach((b) => { b.disabled = true; });
  try {
    const bridge = window.AstrBotPluginView;
    await bridge.ready();
    const result = await bridge.apiPost(endpoint, { ...body, cid: currentCid });
    if (!result || result.ok !== true) throw new Error(result?.error || "操作失败");
    await refresh();
    toast("已更新");
    if (endpoint === "moment" && body.action === "collect") $("moment-summary").value = "";
  } catch (error) {
    toast(error instanceof Error ? error.message : "操作失败");
  } finally {
    posting = false;
    document.querySelectorAll(".policy-bar button, #collect-form button").forEach((b) => { b.disabled = false; });
    await refresh();
  }
}

$("policy-auto").addEventListener("click", () => postAction("mode", { policy: "auto", mode: "observe" }));
$("policy-manual").addEventListener("click", () => postAction("mode", { policy: "manual", mode: $("manual-mode").value }));
$("manual-mode").addEventListener("change", () => postAction("mode", { policy: "manual", mode: $("manual-mode").value }));
$("collect-form").addEventListener("submit", (event) => {
  event.preventDefault();
  postAction("moment", { action: "collect", summary: $("moment-summary").value.trim() });
});

async function refresh() {
  $("refresh").disabled = true;
  $("refresh-label").textContent = "连接中…";
  $("topbar-summary").textContent = "正在读取观察室…";
  document.querySelector(".status-box").setAttribute("aria-busy", "true");
  try {
    const bridge = window.AstrBotPluginView;
    if (!bridge || typeof bridge.ready !== "function" || typeof bridge.apiGet !== "function") {
      throw new Error("请在 AstrBot 插件主机内打开面板");
    }
    await bridge.ready();
    const result = await bridge.apiGet("overview");
    render(result);
  } catch (error) {
    $("status-title").textContent = "暂时未能读取观察室";
    $("connection").textContent = "未连接";
    $("connection").className = "badge offline";
    $("state").textContent = error instanceof Error ? error.message : "读取失败，请稍后重新连接。";
    $("mode-note").textContent = "只读面板 · 当前模式尚未确认，重新连接后查看。";
    $("policy-auto").setAttribute("aria-pressed", "false");
    $("policy-manual").setAttribute("aria-pressed", "false");
    $("manual-mode").disabled = true;
    $("evolution-ring").hidden = true;
    $("evolution-hint").textContent = "暂未读取到策略与进度。";
    renderOverviewStats(null);
    $("cid").textContent = "—";
    $("day").textContent = "—";
    $("day").removeAttribute("datetime");
    $("topbar-summary").textContent = "暂时没连上观察室，稍后刷新再试。";
    renderPrefs([], false);
    renderRecent([], false);
    renderHandoff(null, false);
  } finally {
    $("refresh").disabled = false;
    $("refresh-label").textContent = "刷新";
    document.querySelector(".status-box").setAttribute("aria-busy", "false");
  }
}

$("refresh").addEventListener("click", refresh);
renderPrefs([], false);
renderRecent([], false);
await refresh();
