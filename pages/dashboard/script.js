(function () {
  "use strict";

  const bridge = window.AstrBotPluginPage;
  const avatarCache = new Map();
  const state = {
    overview: null,
    selectedGroup: null,
    page: 1,
    sortBy: "vest",
  };

  function el(tag, attrs, children) {
    const node = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (k === "class") node.className = v;
        else if (k === "text") node.textContent = v;
        else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
        else node.setAttribute(k, v);
      }
    }
    if (children) {
      for (const ch of children) {
        if (ch == null) continue;
        node.appendChild(typeof ch === "string" ? document.createTextNode(ch) : ch);
      }
    }
    return node;
  }

  function fmtBytes(bytes) {
    let n = Number(bytes || 0);
    for (const u of ["B", "KB", "MB", "GB"]) {
      if (n < 1024) return u === "B" ? `${n} B` : `${n.toFixed(1)} ${u}`;
      n /= 1024;
    }
    return `${n.toFixed(2)} TB`;
  }

  function fmtTime(ts) {
    if (!ts) return "-";
    const d = new Date(Number(ts) * 1000);
    return d.toLocaleString("zh-CN", { hour12: false });
  }

  function showConfirm(title, message) {
    return new Promise((resolve) => {
      document.getElementById("confirm-title").textContent = title;
      document.getElementById("confirm-message").textContent = message;
      const backdrop = document.getElementById("confirm-dialog");
      backdrop.hidden = false;
      function done(ok) {
        backdrop.hidden = true;
        resolve(ok);
      }
      document.getElementById("btn-confirm-ok").onclick = () => done(true);
      document.getElementById("btn-confirm-cancel").onclick = () => done(false);
    });
  }

  async function loadAvatar(hash, imgEl) {
    if (!hash) return;
    if (avatarCache.has(hash)) {
      imgEl.src = avatarCache.get(hash);
      return;
    }
    try {
      const res = await bridge.apiGet("avatar/data", { hash });
      if (res && res.data_url) {
        avatarCache.set(hash, res.data_url);
        imgEl.src = res.data_url;
      }
    } catch (_e) {
      // keep blank circle fallback
    }
  }

  async function loadOverview() {
    const data = await bridge.apiGet("overview");
    state.overview = data;
    const grid = document.getElementById("stats-grid");
    grid.replaceChildren();
    const cards = [
      ["存档群数", String(data.group_count || 0)],
      ["存档人次", String(data.member_count || 0)],
      ["身份记录", String(data.record_count || 0)],
      ["发言指标", String(data.message_count || 0)],
      ["正文留存", data.fulltext_enabled ? `已授权 (${data.text_count})` : "未开启"],
      ["头像占用", `${data.avatar_count} 张 / ${fmtBytes(data.avatar_bytes)}`],
      ["数据库体积", fmtBytes(data.db_bytes)],
      ["群黑名单", `${data.blacklist_count} 个`],
    ];
    for (const [label, value] of cards) {
      grid.appendChild(
        el("div", { class: "stat-card" }, [
          el("div", { class: "stat-label", text: label }),
          el("div", { class: "stat-value", text: value }),
        ])
      );
    }

    const gl = document.getElementById("group-list");
    gl.replaceChildren();
    const groups = data.groups || [];
    if (!groups.length) {
      gl.appendChild(el("div", { class: "empty", text: "暂无存档群聊" }));
      return;
    }
    for (const g of groups) {
      const btn = el(
        "button",
        {
          type: "button",
          class: "group-item" + (state.selectedGroup === g.group_id ? " active" : ""),
          onclick: () => {
            state.selectedGroup = g.group_id;
            state.page = 1;
            loadOverview();
            loadMembers();
          },
        },
        [
          el("div", { class: "gname" }, [
            g.group_name || g.group_id,
            g.blacklisted ? el("span", { class: "badge", text: "静默" }) : null,
          ]),
          el("div", {
            class: "gmeta",
            text: `${g.group_id} · ${g.member_count} 人 · ${g.record_count} 条`,
          }),
        ]
      );
      gl.appendChild(btn);
    }
    if (!state.selectedGroup && groups.length) {
      state.selectedGroup = groups[0].group_id;
      loadMembers();
    }
  }

  async function loadMembers() {
    if (!state.selectedGroup) return;
    document.getElementById("selected-group-title").textContent = `群 ${state.selectedGroup} 成员列表`;
    const res = await bridge.apiGet("members", {
      group_id: state.selectedGroup,
      page: state.page,
      page_size: 20,
      sort_by: state.sortBy,
    });
    const wrap = document.getElementById("member-table-wrap");
    wrap.replaceChildren();
    const items = res.items || [];
    if (!items.length) {
      wrap.appendChild(el("div", { class: "empty", text: "无成员记录" }));
      return;
    }
    const tbody = el("tbody");
    for (const m of items) {
      const img = el("img", { class: "avatar-sm", alt: "" });
      loadAvatar(m.avatar_hash, img);
      const tr = el("tr", null, [
        el("td", null, [img, m.display_name]),
        el("td", { text: m.user_id }),
        el("td", { text: String(m.vest_count) }),
        el("td", { text: String(m.avatar_count) }),
        el("td", { text: fmtTime(m.last_sent_time) }),
        el("td", null, [
          el("button", {
            type: "button",
            class: "btn",
            text: "历史",
            onclick: () => openHistory(state.selectedGroup, m.user_id, m.display_name),
          }),
        ]),
      ]);
      tbody.appendChild(tr);
    }
    wrap.appendChild(
      el("table", { class: "table" }, [
        el("thead", null, [
          el("tr", null, [
            el("th", { text: "成员" }),
            el("th", { text: "QQ" }),
            el("th", { text: "马甲" }),
            el("th", { text: "换头" }),
            el("th", { text: "最后发言" }),
            el("th", { text: "操作" }),
          ]),
        ]),
        tbody,
      ])
    );

    const pager = document.getElementById("member-pager");
    pager.replaceChildren();
    const totalPages = Math.max(1, Math.ceil((res.total || 0) / (res.page_size || 20)));
    pager.appendChild(
      el("button", {
        type: "button",
        class: "btn",
        text: "上一页",
        onclick: () => {
          if (state.page > 1) {
            state.page -= 1;
            loadMembers();
          }
        },
      })
    );
    pager.appendChild(el("span", { text: `${state.page} / ${totalPages}（共 ${res.total} 人）` }));
    pager.appendChild(
      el("button", {
        type: "button",
        class: "btn",
        text: "下一页",
        onclick: () => {
          if (state.page < totalPages) {
            state.page += 1;
            loadMembers();
          }
        },
      })
    );
  }

  async function openHistory(gid, uid, name) {
    document.getElementById("history-title").textContent = `${name}（${uid}）· 群 ${gid}`;
    const body = document.getElementById("history-body");
    body.replaceChildren(el("div", { class: "empty", text: "加载中..." }));
    document.getElementById("history-modal").hidden = false;
    const res = await bridge.apiGet("history", { group_id: gid, user_id: uid });
    body.replaceChildren();
    if (res.remarks && res.remarks.length) {
      body.appendChild(
        el("div", { class: "bl-tag", text: `备注：${res.remarks.join(" | ")}` })
      );
    }
    const recs = res.records || [];
    if (!recs.length) {
      body.appendChild(el("div", { class: "empty", text: "无历史记录" }));
      return;
    }
    for (const r of recs) {
      const img = el("img", { alt: "" });
      loadAvatar(r.avatar_hash, img);
      body.appendChild(
        el("div", { class: "hist-row" }, [
          img,
          el("div", { class: "hist-meta" }, [
            el("div", { text: `昵称：${r.nickname || "-"} | 名片：${r.card || "-"}` }),
            el("div", { text: `头衔：${r.title || "无"} | 权限：${r.role || "member"}` }),
            el("div", { class: "hist-time", text: r.record_time || "" }),
          ]),
        ])
      );
    }
  }

  async function runSearch() {
    const q = document.getElementById("search-input").value.trim();
    const wrap = document.getElementById("search-results");
    if (!q) return;
    const res = await bridge.apiGet("search", { q });
    wrap.replaceChildren();
    const items = res.items || [];
    if (!items.length) {
      wrap.appendChild(el("div", { class: "empty", text: "未找到匹配成员" }));
      return;
    }
    const tbody = el("tbody");
    for (const it of items) {
      const img = el("img", { class: "avatar-sm", alt: "" });
      loadAvatar(it.avatar_hash, img);
      tbody.appendChild(
        el("tr", null, [
          el("td", null, [img, it.card || it.nickname || it.user_id]),
          el("td", { text: it.user_id }),
          el("td", { text: `${it.group_name} (${it.group_id})` }),
          el("td", { text: it.record_time || "-" }),
          el("td", null, [
            el("button", {
              type: "button",
              class: "btn",
              text: "查看",
              onclick: () => openHistory(it.group_id, it.user_id, it.card || it.nickname || it.user_id),
            }),
          ]),
        ])
      );
    }
    wrap.appendChild(
      el("table", { class: "table" }, [
        el("thead", null, [
          el("tr", null, [
            el("th", { text: "成员" }),
            el("th", { text: "QQ" }),
            el("th", { text: "群聊" }),
            el("th", { text: "最近记录" }),
            el("th", { text: "操作" }),
          ]),
        ]),
        tbody,
      ])
    );
  }

  async function loadBlacklist() {
    const res = await bridge.apiGet("blacklist");
    const box = document.getElementById("bl-list");
    box.replaceChildren();
    const list = res.group_blacklist || [];
    if (!list.length) {
      box.appendChild(el("div", { class: "empty", text: "暂无黑名单群" }));
      return;
    }
    for (const gid of list) {
      box.appendChild(
        el("span", { class: "bl-tag" }, [
          gid,
          el("button", {
            type: "button",
            class: "btn",
            text: "移除",
            onclick: async () => {
              const ok = await showConfirm("移除黑名单", `确定将群 ${gid} 移出黑名单吗？`);
              if (!ok) return;
              await bridge.apiPost("blacklist", { action: "remove", group_id: gid });
              loadBlacklist();
              loadOverview();
            },
          }),
        ])
      );
    }
  }

  function bindTabs() {
    const tabs = document.querySelectorAll(".tab");
    tabs.forEach((btn) => {
      btn.addEventListener("click", () => {
        tabs.forEach((t) => t.classList.remove("active"));
        btn.classList.add("active");
        const target = btn.getAttribute("data-tab");
        document.getElementById("panel-groups").hidden = target !== "groups";
        document.getElementById("panel-search").hidden = target !== "search";
        document.getElementById("panel-blacklist").hidden = target !== "blacklist";
        if (target === "blacklist") loadBlacklist();
      });
    });
  }

  async function init() {
    await bridge.ready();
    bindTabs();
    document.getElementById("btn-refresh").onclick = () => {
      loadOverview();
      loadMembers();
    };
    document.getElementById("sort-select").onchange = (e) => {
      state.sortBy = e.target.value;
      state.page = 1;
      loadMembers();
    };
    document.getElementById("btn-close-history").onclick = () => {
      document.getElementById("history-modal").hidden = true;
    };
    document.getElementById("btn-search").onclick = runSearch;
    document.getElementById("search-input").addEventListener("keydown", (e) => {
      if (e.key === "Enter") runSearch();
    });
    document.getElementById("btn-bl-add").onclick = async () => {
      const inp = document.getElementById("bl-input");
      const gid = inp.value.trim();
      if (!gid) return;
      await bridge.apiPost("blacklist", { action: "add", group_id: gid });
      inp.value = "";
      loadBlacklist();
      loadOverview();
    };
    await loadOverview();
  }

  init();
})();
