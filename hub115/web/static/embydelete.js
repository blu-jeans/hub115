/* hub115 Emby 删片联动：全局设置卡片（范围/批量勾选/动态启用态）与系统日志独立分页视图 */
(function () {
    "use strict";
    const H = window.Hub;
    if (!H) return;
    const {
        $, $$, esc, ic, api, toast, confirmDlg, copyText, fmtShortTs, go,
        syncPageSizeSelect, promptPageSize, renderPager: renderPagerBar, parseGoPage,
    } = H;

    const STATES = {
        held: ["待确认", "b-amber"],
        queued: ["排队中", "b-gray"],
        running: ["核对结果中", "b-blue"],
        done: ["已移入回收站", "b-green"],
        skipped: ["未删除", "b-gray"],
        dismissed: ["已忽略", "b-gray"],
    };
    const LOCAL = {
        queued: "本地联动排队中",
        applying: "本地联动中",
        applied: "本地已联动",
        needs_sync: "本地待全量同步",
        held: "本地联动被熔断暂停",
        failed: "本地联动失败",
    };
    const LIMIT_KEY = "hub115_edlog_limit";

    function loadSavedLimit() {
        const n = Number(localStorage.getItem(LIMIT_KEY) || 20);
        return (Number.isFinite(n) && n >= 1 && n <= 200) ? Math.floor(n) : 20;
    }

    let view = { records: [], used_today: 0, rejected: 0 };
    let allMappings = [];
    let draftScope = "selected";
    let draftSelected = new Set();
    let savedSnap = null;

    const LOG = {
        state: "all",
        query: "",
        page: 1,
        limit: loadSavedLimit(),
        loading: false,
    };

    function rowHtml(r) {
        const [label, cls] = STATES[r.state] || [r.state, "b-gray"];
        const list = (r.files || []).map((f) => esc(f.name) + (r.state !== "done" && f.status === "deleted" ? "（已删）" : "")).join("\n");
        const names = r.file_count > 5 ? `<details><summary>共 ${r.file_count} 个文件</summary>${list}</details>` : list;
        const notes = [r.reason, LOCAL[r.local_state] || r.local_state].filter(Boolean).join("；");
        const acts = r.state === "held"
            ? `<div style="margin-top:6px"><button class="btn btn-soft-danger btn-xs" type="button" data-edact="confirm" data-id="${r.id}">确认删除</button> <button class="btn btn-ghost btn-xs" type="button" data-edact="dismiss" data-id="${r.id}">忽略</button></div>`
            : "";
        return `<div class="log-row"><span class="t">${esc(fmtShortTs(r.at))}</span><span class="badge ${cls}">${esc(label)}</span>
            <div class="m"><b>${esc(r.title || r.rel)}</b>（${esc(r.type)} · ${esc(r.mapping)}）${names ? `\n${names}` : ""}${notes ? `\n${esc(notes)}` : ""}${acts}</div></div>`;
    }

    function updateHeldBadges() {
        const held = (view.records || []).filter((r) => r.state === "held").length;
        const navBadge = $("#logEdHeldBadge");
        if (navBadge) {
            navBadge.textContent = String(held);
            navBadge.style.display = held > 0 ? "" : "none";
        }
        return held;
    }

    // ------------------------------------------------------------ 设置页：范围与映射批量勾选 + 保存按钮动态态
    function sortedNames(iter) {
        return Array.from(iter).map((x) => String(x || "")).filter(Boolean).sort();
    }

    function sameStrArray(a, b) {
        return a.length === b.length && a.every((v, i) => v === b[i]);
    }

    function isCardDirty() {
        if (!savedSnap) return true;
        const enEl = $('[data-k="emby_delete.enabled"]');
        const tkEl = $('[data-k="emby_delete.token"]');
        const evEl = $('[data-k="emby_delete.max_files_per_event"]');
        const dyEl = $('[data-k="emby_delete.max_files_per_day"]');
        if (enEl && !!enEl.checked !== savedSnap.enabled) return true;
        if (tkEl && tkEl.value.trim() !== "") return true;
        if (evEl && Number(evEl.value || 0) !== savedSnap.maxEv) return true;
        if (dyEl && Number(dyEl.value || 0) !== savedSnap.maxDay) return true;
        if (draftScope !== savedSnap.scope) return true;
        if (draftScope === "selected" && !sameStrArray(sortedNames(draftSelected), savedSnap.selected)) return true;
        return false;
    }

    function syncSaveBtn() {
        const btn = $("#edSaveBtn");
        const badge = $("#edStatusBadge");
        const savedOn = !!(savedSnap && savedSnap.enabled);
        if (badge) {
            badge.innerHTML = savedOn
                ? '<span class="badge b-green"><span class="dot"></span>已启用</span>'
                : "";
        }
        if (!btn) return;
        const dirty = isCardDirty();
        if (savedOn && !dirty) {
            btn.className = "btn btn-soft-ok btn-block";
            btn.innerHTML = ic("check") + "<span>已启用</span>";
            btn.disabled = true;
        } else if (dirty) {
            btn.className = "btn btn-primary btn-block";
            btn.textContent = "保存删片联动设置";
            btn.disabled = false;
        } else {
            btn.className = "btn btn-ghost btn-block";
            btn.textContent = "保存删片联动设置";
            btn.disabled = false;
        }
    }

    function renderScopeUI() {
        $$("#edScopeSeg button").forEach((b) => b.classList.toggle("on", b.dataset.edscope === draftScope));
        const allHint = $("#edScopeAllHint");
        const picker = $("#edMapPicker");
        const enCount = allMappings.filter((m) => m.enabled !== false).length;
        if (allHint) {
            allHint.style.display = draftScope === "all" ? "" : "none";
            allHint.textContent = `当前全部已启用映射（共 ${enCount} 个，含后续新增映射）均自动参与 Emby 删片联动，无需逐个媒体库配置。`;
        }
        if (picker) picker.style.display = draftScope === "selected" ? "" : "none";

        const cntEl = $("#edMapCount");
        if (cntEl) cntEl.textContent = `${draftSelected.size} / ${allMappings.length}`;
        const grid = $("#edMapGrid");
        if (grid) {
            if (!allMappings.length) {
                grid.innerHTML = `<div class="hint">暂无已配置的 STRM 映射，请先在「STRM 同步」页添加映射。</div>`;
            } else {
                grid.innerHTML = allMappings.map((m) => {
                    const on = draftSelected.has(m.name);
                    const dis = m.enabled === false;
                    const title = m.display || m.label || m.name;
                    const tip = m.local_root ? `${m.name} · ${m.local_root}` : m.name;
                    return `<button type="button" class="ed-map-chip ${on ? "on" : ""} ${dis ? "off" : ""}" data-edmap="${esc(m.name)}" title="${esc(tip)}">
                        ${on ? ic("check") : ""}<span>${esc(title)}</span>${dis ? '<span class="ed-off-tag">已停用</span>' : ""}
                    </button>`;
                }).join("");
            }
        }
        syncSaveBtn();
    }

    function renderSettingsSummary() {
        const heldList = (view.records || []).filter((r) => r.state === "held");
        const held = updateHeldBadges();
        const sumEl = $("#edSummary");
        if (sumEl) {
            sumEl.textContent = `待确认 ${held} 条 · 24 小时内自动删除 ${view.used_today || 0} 个文件 · 共保留 ${(view.records || []).length} 条记录`
                + (view.rejected ? ` · 因积压过多拒收过 ${view.rejected} 个事件` : "");
        }
        const disAll = $("#edDismissAll");
        if (disAll) disAll.style.display = held > 1 ? "" : "none";
        const pBox = $("#edPendingBox");
        if (pBox) {
            if (heldList.length) {
                pBox.style.display = "";
                pBox.innerHTML = heldList.map(rowHtml).join("");
            } else {
                pBox.style.display = "none";
                pBox.innerHTML = "";
            }
        }
    }

    async function loadSettingsCard(st, ov) {
        try {
            const [edRes, ovRes] = await Promise.all([
                api("/api/emby-delete").catch(() => null),
                ov ? Promise.resolve(ov) : api("/api/overview").catch(() => null),
            ]);
            if (edRes) view = edRes;
            if (ovRes && Array.isArray(ovRes.mappings)) {
                allMappings = ovRes.mappings.slice();
            }
            const edCfg = (st && st.emby_delete) || {};
            draftScope = edCfg.scope === "all" ? "all" : "selected";
            draftSelected = new Set(allMappings.filter((m) => !!m.emby_delete).map((m) => m.name));
            savedSnap = {
                enabled: !!edCfg.enabled,
                scope: draftScope,
                maxEv: Number(edCfg.max_files_per_event || 100),
                maxDay: Number(edCfg.max_files_per_day || 300),
                selected: sortedNames(draftSelected),
            };
            renderScopeUI();
            renderSettingsSummary();
        } catch (e) {
            const sumEl = $("#edSummary");
            if (sumEl) sumEl.textContent = `状态读取失败：${e.message}`;
        }
    }

    function collectPatch() {
        const out = { scope: draftScope };
        if (draftScope === "selected") {
            out.mappings = sortedNames(draftSelected);
        }
        return out;
    }

    // ------------------------------------------------------------ 系统日志：删片联动独立分页视图
    function matchRecord(r, kw) {
        if (!kw) return true;
        const low = kw.toLowerCase();
        if (String(r.title || "").toLowerCase().includes(low)) return true;
        if (String(r.rel || "").toLowerCase().includes(low)) return true;
        if (String(r.mapping || "").toLowerCase().includes(low)) return true;
        if (String(r.type || "").toLowerCase().includes(low)) return true;
        if (String(r.reason || "").toLowerCase().includes(low)) return true;
        return (r.files || []).some((f) => String(f.name || "").toLowerCase().includes(low));
    }

    function renderLogPane() {
        const held = updateHeldBadges();
        const records = view.records || [];
        const filtered = records.filter((r) => {
            if (LOG.state !== "all" && r.state !== LOG.state) return false;
            return matchRecord(r, LOG.query);
        });
        const total = filtered.length;
        const totalPages = Math.max(1, Math.ceil(total / LOG.limit));
        if (LOG.page > totalPages) LOG.page = totalPages;
        if (LOG.page < 1) LOG.page = 1;
        const start = (LOG.page - 1) * LOG.limit;
        const slice = filtered.slice(start, start + LOG.limit);

        $$("#edLogStateSeg button").forEach((b) => {
            const st = b.dataset.edst;
            b.classList.toggle("on", st === LOG.state);
            if (st === "held") b.textContent = held > 0 ? `待确认 (${held})` : "待确认";
        });

        const sumEl = $("#edLogSummary");
        if (sumEl) {
            sumEl.textContent = `待确认 ${held} 条 · 24 小时内自动删除 ${view.used_today || 0} 个文件`
                + (view.rejected ? ` · 拒收 ${view.rejected} 条` : "");
        }
        const disAll = $("#edLogDismissAll");
        if (disAll) disAll.style.display = held > 1 ? "" : "none";

        const box = $("#edLogList");
        if (box) {
            box.innerHTML = slice.length
                ? slice.map(rowHtml).join("")
                : `<div class="empty">${LOG.query || LOG.state !== "all" ? "暂无匹配的删片记录" : "暂无删片联动记录"}</div>`;
        }

        const ps = $("#edLogPageSize");
        if (ps && syncPageSizeSelect) syncPageSizeSelect(ps, LOG.limit, (n) => `每页 ${n} 条`);
        else if (ps) ps.value = String(LOG.limit);

        const pagesEl = $("#edLogPages");
        const typingGo = !!(document.activeElement && document.activeElement.id === "edLogGoInp");
        if (pagesEl && renderPagerBar && !typingGo) {
            renderPagerBar(pagesEl, LOG.page, totalPages, "data-edpg", "edLogGoInp", { disabled: LOG.loading });
        }
        const totEl = $("#edLogTotal");
        if (totEl) totEl.textContent = `共 ${total} 条`;
    }

    async function loadLogPane(opts) {
        opts = opts || {};
        if (typeof opts.query === "string") {
            const nextQ = opts.query.trim();
            if (nextQ !== LOG.query) {
                LOG.query = nextQ;
                LOG.page = 1;
            }
        }
        if (opts.resetPage) LOG.page = 1;
        LOG.loading = true;
        try {
            view = await api("/api/emby-delete");
            LOG.loading = false;
            renderLogPane();
            renderSettingsSummary();
        } catch (e) {
            LOG.loading = false;
            const box = $("#edLogList");
            if (box) box.innerHTML = `<div class="empty">删片记录读取失败：${esc(e.message)}</div>`;
        }
    }

    async function decide(ids, action) {
        const files = (view.records || []).filter((r) => ids.includes(r.id)).reduce((n, r) => n + Number(r.todo || 0), 0);
        const text = action === "confirm"
            ? `将把 <b>${files}</b> 个文件移入 115 回收站（执行前仍会逐个核对）。`
            : `忽略 ${ids.length} 条记录，115 文件保持不动。`;
        if (!(await confirmDlg(action === "confirm" ? "确认删除" : "忽略", text, { ok: "确定", danger: action === "confirm" }))) return;
        try {
            await api("/api/emby-delete/decide", { body: { ids, action } });
            toast("已提交", "ok");
        } catch (e) {
            toast(e.message, "err");
        }
        await loadLogPane();
    }

    function hookUrl() {
        const tokenEl = $('[data-k="emby_delete.token"]');
        const urlEl = $("#edUrl");
        if (!tokenEl || !urlEl) return;
        const token = tokenEl.value.trim();
        urlEl.value = token ? `${location.origin}/api/emby/webhook?token=${token}` : "";
        syncSaveBtn();
    }

    // ------------------------------------------------------------ 事件绑定
    $("#edGenBtn")?.addEventListener("click", () => {
        const bytes = crypto.getRandomValues(new Uint8Array(24));
        const tkEl = $('[data-k="emby_delete.token"]');
        if (tkEl) tkEl.value = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
        hookUrl();
        toast("已生成，请复制地址后保存；保存后不再显示", "ok");
    });
    $('[data-k="emby_delete.token"]')?.addEventListener("input", hookUrl);
    $('[data-k="emby_delete.enabled"]')?.addEventListener("change", syncSaveBtn);
    $('[data-k="emby_delete.max_files_per_event"]')?.addEventListener("input", syncSaveBtn);
    $('[data-k="emby_delete.max_files_per_day"]')?.addEventListener("input", syncSaveBtn);

    $("#edCopyBtn")?.addEventListener("click", async () => {
        const urlEl = $("#edUrl");
        const url = urlEl ? urlEl.value : "";
        if (!url) { toast("令牌保存后不再显示，如需地址请重新生成", "err"); return; }
        toast((await copyText(url, urlEl)) ? "已复制" : "复制失败，请手动选择", "ok");
    });

    $("#edScopeSeg")?.addEventListener("click", (ev) => {
        const b = ev.target.closest("button[data-edscope]");
        if (!b) return;
        draftScope = b.dataset.edscope === "all" ? "all" : "selected";
        renderScopeUI();
    });
    $("#edMapGrid")?.addEventListener("click", (ev) => {
        const b = ev.target.closest("button[data-edmap]");
        if (!b) return;
        const name = b.dataset.edmap;
        if (draftSelected.has(name)) draftSelected.delete(name);
        else draftSelected.add(name);
        renderScopeUI();
    });
    $("#edMapAllBtn")?.addEventListener("click", () => {
        draftSelected = new Set(allMappings.map((m) => m.name));
        renderScopeUI();
    });
    $("#edMapEnBtn")?.addEventListener("click", () => {
        draftSelected = new Set(allMappings.filter((m) => m.enabled !== false).map((m) => m.name));
        renderScopeUI();
    });
    $("#edMapInvBtn")?.addEventListener("click", () => {
        const next = new Set();
        allMappings.forEach((m) => { if (!draftSelected.has(m.name)) next.add(m.name); });
        draftSelected = next;
        renderScopeUI();
    });
    $("#edMapNoneBtn")?.addEventListener("click", () => {
        draftSelected.clear();
        renderScopeUI();
    });

    $("#edGotoLogsBtn")?.addEventListener("click", () => go("logs", ["emby_delete"]));
    $("#edRefreshBtn")?.addEventListener("click", () => {
        api("/api/emby-delete").then((d) => { view = d; renderSettingsSummary(); toast("已刷新", "ok"); }).catch((e) => toast(e.message, "err"));
    });
    const dismissAllHeld = () => decide((view.records || []).filter((r) => r.state === "held").map((r) => r.id), "dismiss");
    $("#edDismissAll")?.addEventListener("click", dismissAllHeld);
    $("#edLogDismissAll")?.addEventListener("click", dismissAllHeld);

    const onActClick = (ev) => {
        const b = ev.target.closest("[data-edact]");
        if (b) decide([Number(b.dataset.id)], b.dataset.edact);
    };
    $("#edPendingBox")?.addEventListener("click", onActClick);
    $("#edLogList")?.addEventListener("click", onActClick);

    // 系统日志分栏筛选与分页交互
    $("#edLogStateSeg")?.addEventListener("click", (ev) => {
        const b = ev.target.closest("button[data-edst]");
        if (!b) return;
        LOG.state = b.dataset.edst || "all";
        LOG.page = 1;
        renderLogPane();
    });
    $("#edLogPages")?.addEventListener("click", (ev) => {
        const b = ev.target.closest("button[data-edpg]");
        if (!b || b.disabled) return;
        const p = Number(b.dataset.edpg || 1);
        if (Number.isFinite(p) && p >= 1 && p !== LOG.page) {
            LOG.page = p;
            renderLogPane();
        }
    });
    $("#edLogPages")?.addEventListener("keydown", (ev) => {
        if (ev.key !== "Enter" || !ev.target || ev.target.id !== "edLogGoInp") return;
        const records = (view.records || []).filter((r) => (LOG.state === "all" || r.state === LOG.state) && matchRecord(r, LOG.query));
        const totalPages = Math.max(1, Math.ceil(records.length / LOG.limit));
        const p = parseGoPage ? parseGoPage(ev.target.value, totalPages) : 0;
        if (p && p !== LOG.page) {
            LOG.page = p;
            renderLogPane();
        }
    });
    const psSel = $("#edLogPageSize");
    if (psSel) {
        if (syncPageSizeSelect) syncPageSizeSelect(psSel, LOG.limit, (n) => `每页 ${n} 条`);
        psSel.addEventListener("change", async (ev) => {
            const raw = ev.target.value;
            let lim = Number(raw);
            if (raw === "custom") {
                lim = await promptPageSize({ title: "删片日志每页条数", current: LOG.limit, min: 1, max: 200, unit: "条" });
                if (!lim) {
                    if (syncPageSizeSelect) syncPageSizeSelect(psSel, LOG.limit, (n) => `每页 ${n} 条`);
                    return;
                }
            }
            LOG.limit = (Number.isFinite(lim) && lim >= 1 && lim <= 200) ? Math.floor(lim) : 20;
            localStorage.setItem(LIMIT_KEY, String(LOG.limit));
            LOG.page = 1;
            renderLogPane();
        });
    }

    window.HubEmbyDelete = { loadSettingsCard, loadLogPane, collectPatch, syncSaveBtn };
})();
