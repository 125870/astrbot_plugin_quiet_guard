/* 规则守卫 · 实时监控前端
 * 通过 AstrBot Plugin Page bridge 拉取插件 Web API 状态并渲染。
 * 数据源: GET /astrbot_plugin_quiet_guard/status（由框架自动加前缀代理）
 */
(() => {
  "use strict";

  const STATUS_API = "status";
  const REFRESH_INTERVAL_MS = 10000; // 自动刷新间隔
  const CLOCK_INTERVAL_MS = 1000;
  const APP_VERSION = "1.5.1"; // 修改后请同步更新 index.html 的 ?v= 参数，防止浏览器缓存旧版
  const RETRY_DELAYS_MS = [2000, 5000, 10000, 30000]; // 拉取失败后递增重试间隔（封顶 30s）

  const $ = (id) => document.getElementById(id);
  let currentBridge = null;
  let retryTimer = null; // 自动重试定时器
  let consecutiveFails = 0; // 连续失败计数，成功即清零
  const fmtPct = (v) => (v == null ? "--" : `${(v * 100).toFixed(1)}%`);
  const fmtTime = (iso) => {
    if (!iso) return "--";
    try {
      return new Date(iso).toLocaleString("zh-CN", { hour12: false });
    } catch {
      return "--";
    }
  };
  const fmtUptime = (sec) => {
    if (sec == null || sec < 0) return "--";
    const d = Math.floor(sec / 86400);
    const h = Math.floor((sec % 86400) / 3600);
    const m = Math.floor((sec % 3600) / 60);
    return d > 0 ? `${d}天${h}小时` : h > 0 ? `${h}小时${m}分` : `${m}分${sec % 60}秒`;
  };

  /* 等待 bridge SDK 注入完成（框架在 </body> 前自动注入） */
  function waitForBridge(timeoutMs = 10000) {
    return new Promise((resolve, reject) => {
      const started = Date.now();
      const poll = () => {
        if (window.AstrBotPluginPage && window.AstrBotPluginPage.apiGet) {
          resolve(window.AstrBotPluginPage);
          return;
        }
        if (Date.now() - started > timeoutMs) {
          reject(new Error("AstrBotPluginPage bridge 未就绪"));
          return;
        }
        setTimeout(poll, 100);
      };
      poll();
    });
  }

  function setBadge(el, text, cls) {
    if (!el) return;
    el.textContent = text;
    el.className = `badge ${cls}`;
  }

  function renderSwitchBadge(badgeId, cardId, enabled) {
    const badge = $(badgeId);
    const card = $(cardId);
    if (!badge) return;
    setBadge(badge, enabled ? "开启" : "关闭", enabled ? "badge-on" : "badge-off");
    if (card) {
      card.style.opacity = enabled ? "1" : ".6";
    }
  }

  function renderState(data) {
    if (!data) return;

    /* ---- 核心开关 ---- */
    renderSwitchBadge("totalSilenceBadge", "card-totalSilence", !!data.total_silence?.enabled);

    const qh = data.quiet_hours || {};
    renderSwitchBadge("quietHoursBadge", "card-quietHours", !!qh.enabled);
    const qhDesc = $("quietHoursDesc");
    if (qhDesc) qhDesc.textContent = `时段 ${qh.range_text || "--"}（${qh.start_hour ?? "--"}:00 ~ ${qh.end_hour ?? "--"}:00）`;
    const qhNow = $("quietHoursNow");
    if (qhNow) {
      if (!qh.enabled) {
        qhNow.textContent = "已禁用";
      } else if (qh.is_silent_now) {
        qhNow.textContent = `🔴 禁言生效中（下次切换 ${fmtTime(qh.next_change_estimate)}）`;
        qhNow.style.color = "var(--danger)";
      } else {
        qhNow.textContent = "🟢 正常时段";
        qhNow.style.color = "var(--ok)";
      }
    }

    const pc = data.passive_cutoff || {};
    renderSwitchBadge("passiveBadge", "card-passive", !!pc.enabled);
    const passiveDesc = $("passiveDesc");
    if (passiveDesc) passiveDesc.textContent = `截断 ${pc.cutoff_minutes ?? "--"} 分钟`;
    const passiveNow = $("passiveNow");
    if (passiveNow) passiveNow.textContent = pc.truncating?.length ? `${pc.truncating.length} 人截断中` : "无截断";

    const cc = data.criticism_cutoff || {};
    renderSwitchBadge("criticBadge", "card-critic", !!cc.enabled);
    const criticDesc = $("criticDesc");
    if (criticDesc) criticDesc.textContent = `截断 ${cc.cutoff_minutes ?? "--"} 分钟`;
    const criticNow = $("criticNow");
    if (criticNow) criticNow.textContent = cc.truncating?.length ? `${cc.truncating.length} 人截断中` : "无截断";

    /* ---- 主动回复概率 ---- */
    const prob = data.probability || {};
    const effProb = prob.effective_probability;
    const pValue = $("probValue");
    if (pValue) {
      pValue.textContent = prob.effective_enable ? fmtPct(effProb) : "已关闭";
      pValue.style.color = prob.effective_enable
        ? (effProb > 0.02 ? "var(--warn)" : "var(--info)")
        : "var(--off)";
    }
    const pRange = $("probRange");
    if (pRange) pRange.textContent = `范围 ${fmtPct(prob.p_min)} ~ ${fmtPct(prob.p_max)}`;

    const modeMap = { auto: "自动调控", preset: "预设档位", manual: "手动调控", off: "关闭" };
    const modeText = modeMap[prob.mode] || prob.mode || "--";
    setBadge($("probMode"), modeText, prob.mode === "off" ? "badge-off" : prob.mode === "manual" ? "badge-warn" : "badge-info");

    const presetText = prob.preset_level || "--";
    $("probPreset").textContent = presetText;
    $("probManual").textContent = fmtPct(prob.manual_value);
    $("probRevert").textContent = `${prob.manual_revert_minutes ?? "--"} 分钟后自动回退`;
    $("probUntil").textContent = fmtTime(prob.manual_until);
    $("probAutoState").textContent = prob.override?.active ? `外部接管 ${fmtPct(prob.override.probability)}` : "正常";

    const link = data.cmd_link || {};
    $("cmdLink").textContent = link.enable == null ? "--" : `${link.enable ? "已联动" : "未联动"}（${fmtPct(link.possibility_reply)}）`;

    /* ---- 截断进行中 ---- */
    renderTruncList(data);

    /* ---- 场景感知联动 ---- */
    renderSceneAware(data.scene_aware || {});

    /* ---- 关键词 ---- */
    renderKeywords("passiveKw", pc.extra_keywords || []);
    renderKeywords("criticKw", cc.extra_keywords || []);

    /* ---- 状态文件 ---- */
    renderStateFiles(data.state_files || {}, data.uptime_seconds);
  }

  function renderTruncList(data) {
    const wrap = $("truncBody");
    if (!wrap) return;
    const items = [];
    for (const kind of ["passive_cutoff", "criticism_cutoff"]) {
      const sec = data[kind] || {};
      const tag = kind === "passive_cutoff" ? "💤 被动" : "✂️ 批评";
      for (const t of sec.truncating || []) {
        items.push({ ...t, tag, kind: kind === "passive_cutoff" ? "passive" : "criticism" });
      }
    }
    items.sort((a, b) => a.remain_seconds - b.remain_seconds);
    if (!items.length) {
      wrap.innerHTML = '<div class="trunc-empty">暂无正在截断的用户</div>';
      return;
    }
    wrap.innerHTML = items
      .map(
        (t) => `
        <div class="trunc-item">
          <div class="trunc-main">
            <div class="trunc-user">${escapeHtml(t.tag)} ${escapeHtml(t.user_id)}</div>
            <div class="trunc-reason">${escapeHtml(t.reason || "未知")}${t.hits ? `（累计 ${t.hits} 次）` : ""}</div>
          </div>
          <div class="trunc-side">
            <span class="trunc-remain">剩余 ${escapeHtml(t.remain_text)}</span>
            <button type="button" class="trunc-del" data-uid="${escapeHtml(t.user_id)}" data-kind="${escapeHtml(t.kind)}">解除</button>
          </div>
        </div>`
      )
      .join("");
  }

  function renderSceneAware(sa) {
    if (!sa) return;
    const badge = $("sceneBadge");
    if (badge) setBadge(badge, sa.enabled ? "联动中" : "已关闭", sa.enabled ? "badge-live" : "badge-off");
    const stats = sa.stats || {};
    const strictText = sa.strict_unknown ? "未知保守（不触发）" : "未知放行（旧行为）";
    const fallbackText = sa.fallback_builtin ? "内置降级开" : "内置降级关";
    const statsEl = $("sceneStats");
    if (statsEl) {
      statsEl.textContent = `判定 ${stats.used ?? 0} 次 · 防误判放行 ${stats.blocked ?? 0} 次`;
    }
    const detailEl = $("sceneDetail");
    if (detailEl) {
      const last = stats.detail ? `${stats.source}：${stats.detail}` : "暂无判定记录";
      detailEl.textContent = `最近判定：${last}`;
    }
    const strictEl = $("sceneStrict");
    if (strictEl) strictEl.textContent = `${strictText}｜${fallbackText}`;
  }

  async function untruncate(uid, kind) {
    if (!currentBridge) return;
    const btn = document.querySelector(`.trunc-del[data-uid="${CSS.escape(uid)}"][data-kind="${kind}"]`);
    if (btn) { btn.disabled = true; btn.textContent = "…"; }
    try {
      const res = await currentBridge.apiPost("untruncate", { user_id: uid, kind });
      if (!res || res.success === false) {
        throw new Error((res && res.error) || "解除接口返回失败");
      }
      await load(currentBridge);
      if (btn) btn.textContent = "✓";
    } catch (err) {
      console.error("[quiet_guard] 解除失败:", err);
      if (btn) { btn.disabled = false; btn.textContent = "解除"; }
      alert(`解除失败：${err.message || err}`);
    }
  }

  function renderKeywords(elId, kws) {
    const el = $(elId);
    if (!el) return;
    if (!kws || !kws.length) {
      el.innerHTML = '<span class="kw-empty">无追加关键词</span>';
      return;
    }
    el.innerHTML = kws
      .map((k) => `<span class="kw-item">${escapeHtml(k)}</span>`)
      .join("");
  }

  function renderStateFiles(files, uptime) {
    const el = $("stateFiles");
    if (!el) return;
    const labels = {
      silence_state_mtime: "深夜禁言状态",
      passive_state_mtime: "被动截断状态",
      critic_state_mtime: "批评截断状态",
      runtime_mtime: "守卫运行时",
      override_mtime: "概率覆盖",
    };
    const rows = Object.entries(labels)
      .map(([k, label]) => {
        const m = files[k];
        return `<div class="file-row"><span class="file-key">${label}</span><span class="file-val">${m ? fmtTime(m) : "无"}</span></div>`;
      })
      .join("");
    el.innerHTML = rows + `<div class="file-row"><span class="file-key">运行时长</span><span class="file-val">${fmtUptime(uptime)}</span></div>`;
  }

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  async function load(bridge, manual = false) {
    const badge = $("connBadge");
    const btn = $("refreshBtn");
    // 本次加载已开始，若有待执行的重试则取消（避免与新请求叠加）
    if (retryTimer) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    if (badge) setBadge(badge, "连接中", "badge-loading");
    if (btn) btn.disabled = true;
    try {
      const res = await bridge.apiGet(STATUS_API);
      if (!res || res.success === false) {
        throw new Error((res && res.error) || "状态接口返回失败");
      }
      renderState(res.data || res);
      consecutiveFails = 0; // 拉取成功，重置连续失败计数
      if (badge) setBadge(badge, "● 实时", "badge-live");
      const info = $("refreshInfo");
      if (info) info.textContent = `上次刷新 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
    } catch (err) {
      console.error("[quiet_guard] 状态拉取失败:", err);
      if (badge) setBadge(badge, "连接异常", "badge-danger");
      const info = $("refreshInfo");
      if (info) info.textContent = `拉取失败：${escapeHtml(err.message || err)}（将自动重试）`;
      if (manual) alert(`状态拉取失败：${err.message || err}`);
      // 自动重试：连续失败计数递增，按递增间隔调度下一次拉取（2s→5s→10s→30s 封顶）
      consecutiveFails += 1;
      const delay = RETRY_DELAYS_MS[Math.min(consecutiveFails - 1, RETRY_DELAYS_MS.length - 1)];
      if (retryTimer) clearTimeout(retryTimer);
      retryTimer = setTimeout(() => load(bridge), delay);
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function init() {
    // 本地时钟（每秒）
    const clock = $("serverTime");
    if (clock) {
      const tick = () => {
        clock.textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });
      };
      tick();
      setInterval(tick, CLOCK_INTERVAL_MS);
    }

    let bridge;
    try {
      bridge = await waitForBridge();
    } catch (err) {
      console.error("[quiet_guard]", err);
      const badge = $("connBadge");
      if (badge) setBadge(badge, "桥接失败", "badge-danger");
      const info = $("refreshInfo");
      if (info) info.textContent = `无法连接 Dashboard 桥接 SDK：${escapeHtml(err.message || err)}`;
      return;
    }

    currentBridge = bridge;
    const btn = $("refreshBtn");
    if (btn) btn.addEventListener("click", () => load(bridge, true));

    const truncBody = $("truncBody");
    if (truncBody) {
      truncBody.addEventListener("click", (ev) => {
        const del = ev.target.closest(".trunc-del");
        if (!del) return;
        const uid = del.getAttribute("data-uid");
        const kind = del.getAttribute("data-kind");
        if (!uid || !kind) return;
        untruncate(uid, kind);
      });
    }

    await load(bridge);
    setInterval(() => load(bridge), REFRESH_INTERVAL_MS);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
