(function () {
  "use strict";

  const TYPE_LABELS = {
    character: "角色三视图",
    scene: "场景锚点",
    shot_image: "分镜首帧",
    shot_video: "视频片段",
    audio: "角色配音",
    compose: "成片合成",
    local_media: "本地素材",
    script: "脚本",
  };

  let state = {
    projects: [],
    canvas: null,
    voices: [],
    selectedNodeId: null,
    mentions: [],
    activeSkill: "auto",
    pan: { x: 40, y: 40 },
    zoom: 1,
    evtSource: null,
    saveTimer: null,
    connecting: null, // { sourceId, x, y }
  };

  const $ = (id) => document.getElementById(id);

  function toast(msg, ms = 2600) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hide");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.add("hide"), ms);
  }

  async function api(method, url, body) {
    const opts = { method, headers: {} };
    if (body !== undefined) {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const r = await fetch(url, opts);
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
    return data;
  }

  function applyTransform() {
    $("canvasWorld").style.transform = `translate(${state.pan.x}px, ${state.pan.y}px) scale(${state.zoom})`;
    $("zoomPct").textContent = Math.round(state.zoom * 100) + "%";
  }

  function screenToWorld(clientX, clientY) {
    const rect = $("canvasViewport").getBoundingClientRect();
    return {
      x: (clientX - rect.left - state.pan.x) / state.zoom,
      y: (clientY - rect.top - state.pan.y) / state.zoom,
    };
  }

  function scheduleSave() {
    if (!state.canvas) return;
    clearTimeout(state.saveTimer);
    state.saveTimer = setTimeout(() => {
      if (!state.canvas) return;
      api("PUT", `/api/studio/projects/${state.canvas.id}`, state.canvas).catch(() => {});
    }, 350);
  }

  // ─────────────────────────── Projects & SSE ───────────────────────────
  async function loadHealth() {
    try {
      const h = await api("GET", "/api/studio/health");
      state.voices = h.voices || [];
      const dot = $("apiDot");
      dot.className = "dot " + (h.has_gemini_key || h.has_openai_key ? "ok" : "warn");
    } catch (_) {}
  }

  async function initProjects() {
    const res = await api("GET", "/api/studio/projects");
    state.projects = res.projects || [];
    renderProjectSelect();
    if (res.active) {
      setActiveCanvas(res.active);
    } else if (state.projects.length > 0) {
      await openProject(state.projects[0].id);
    }
  }

  function renderProjectSelect() {
    const sel = $("projSelect");
    sel.innerHTML = "";
    state.projects.forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = `${p.title} (${p.node_count})`;
      if (state.canvas && state.canvas.id === p.id) opt.selected = true;
      sel.appendChild(opt);
    });
  }

  async function openProject(pid) {
    const c = await api("GET", `/api/studio/projects/${pid}`);
    setActiveCanvas(c);
  }

  function setActiveCanvas(canvas) {
    state.canvas = canvas;
    state.selectedNodeId = null;
    state.mentions = [];
    $("projTitle").value = canvas.title || "";
    $("selAspect").value = canvas.aspect_ratio || "16:9";
    $("selBackend").value = canvas.video_backend || "gemini-omni";
    $("inpGlobalStyle").value = canvas.global_style || "";
    renderProjectSelect();
    renderChat();
    renderMentions();
    renderCanvas();
    renderInspector();
    connectSSE(canvas.id);
    if ((canvas.nodes || []).length > 0) fitView();
  }

  function connectSSE(pid) {
    if (state.evtSource) {
      state.evtSource.close();
      state.evtSource = null;
    }
    const es = new EventSource(`/api/studio/projects/${pid}/events`);
    es.addEventListener("node_update", (ev) => {
      if (!state.canvas) return;
      const updated = JSON.parse(ev.data);
      const idx = (state.canvas.nodes || []).findIndex((n) => n.id === updated.id);
      if (idx >= 0) {
        state.canvas.nodes[idx] = updated;
        renderNodes();
        renderEdges();
        if (state.selectedNodeId === updated.id) renderInspector();
      }
    });
    es.addEventListener("canvas_sync", (ev) => {
      const full = JSON.parse(ev.data);
      if (state.canvas && full.id === state.canvas.id) {
        state.canvas = full;
        renderChat();
        renderCanvas();
        if (state.selectedNodeId) renderInspector();
      }
    });
    es.addEventListener("run_done", () => toast("画布任务队列执行完成"));
    state.evtSource = es;
  }

  // ─────────────────────────── Canvas Rendering ───────────────────────────
  function renderCanvas() {
    const hasNodes = state.canvas && (state.canvas.nodes || []).length > 0;
    $("welcomeHub").classList.toggle("hide", hasNodes);
    renderNodes();
    renderEdges();
  }

  function nodeCardHtml(n) {
    const d = n.data || {};
    const typeLabel = TYPE_LABELS[n.type] || n.type;
    let previewHtml = `<div class="n-empty">点击 ▶ 生成或上传素材</div>`;
    if (d.asset_url) {
      const ext = (d.ext || d.asset_rel || "").toLowerCase();
      if (n.type === "audio" || ext.endsWith(".mp3") || ext.endsWith(".wav")) {
        previewHtml = `<audio controls src="${d.asset_url}"></audio>`;
      } else if (n.type === "shot_video" || n.type === "compose" || ext.endsWith(".mp4") || ext.endsWith(".mov") || ext.endsWith(".webm")) {
        previewHtml = `<video src="${d.asset_url}" muted loop playsinline onmouseenter="this.play()" onmouseleave="this.pause()"></video>`;
      } else {
        previewHtml = `<img src="${d.asset_url}" alt="" />`;
      }
    }
    const qcHtml = typeof d.qc_score === "number"
      ? `<span class="qc-tag ${d.qc_score < 75 ? "warn" : ""}" title="${escapeAttr(d.qc_notes || "一致性评分")}">QC ${d.qc_score}</span>`
      : "";
    const promptTxt = d.prompt || d.text || "";
    const statusText = d.status === "running" ? `生成中 ${d.progress || 0}%` : (d.meta || (d.status === "done" ? "已完成" : "待运行"));
    const progHtml = d.status === "running" ? `<div class="n-prog"><div style="width:${d.progress || 15}%"></div></div>` : "";
    const errHtml = d.error ? `<div class="n-err">${escapeHtml(d.error.slice(0, 120))}</div>` : "";
    const canRun = n.type !== "local_media" && n.type !== "script";

    return `
      <div class="port in" data-port="in" data-node="${n.id}" title="拖入连线作为参考输入"></div>
      <div class="port out" data-port="out" data-node="${n.id}" title="拖出连线到下游节点"></div>
      <div class="node-hdr">
        <div class="node-hdr-l">
          <span class="n-type">${typeLabel}</span>
          <span class="n-title" title="${escapeAttr(d.label || n.id)}">${escapeHtml(d.label || n.id)}</span>
        </div>
        ${canRun ? `<button class="n-run-mini" data-run="${n.id}" title="运行此节点">▶</button>` : ""}
      </div>
      <div class="node-body">
        <div class="n-preview ${n.type === "audio" ? "audio-prev" : ""}" data-preview="${n.id}">
          ${previewHtml}${qcHtml}
        </div>
        ${promptTxt ? `<div class="n-prompt">${escapeHtml(promptTxt)}</div>` : ""}
        ${progHtml}
        ${errHtml}
        <div class="n-meta"><span>${escapeHtml(statusText)}</span><span>${n.id}</span></div>
      </div>
    `;
  }

  function renderNodes() {
    const layer = $("nodesLayer");
    layer.innerHTML = "";
    if (!state.canvas) return;
    (state.canvas.nodes || []).forEach((n) => {
      const el = document.createElement("div");
      el.className = "node-card"
        + (state.selectedNodeId === n.id ? " selected" : "")
        + ((n.data || {}).status === "running" ? " running" : "")
        + ((n.data || {}).status === "error" ? " error" : "");
      el.dataset.id = n.id;
      el.dataset.type = n.type;
      el.style.left = (n.position?.x || 0) + "px";
      el.style.top = (n.position?.y || 0) + "px";
      el.innerHTML = nodeCardHtml(n);

      // Click select
      el.addEventListener("mousedown", (ev) => {
        if (ev.target.closest("[data-port]") || ev.target.closest("[data-run]")) return;
        state.selectedNodeId = n.id;
        document.querySelectorAll(".node-card.selected").forEach((x) => x.classList.remove("selected"));
        el.classList.add("selected");
        renderInspector();
      });

      // Drag node via header
      const hdr = el.querySelector(".node-hdr");
      hdr.addEventListener("mousedown", (ev) => {
        if (ev.target.closest("[data-run]")) return;
        ev.stopPropagation();
        const startX = ev.clientX, startY = ev.clientY;
        const origX = n.position.x, origY = n.position.y;
        const onMove = (me) => {
          n.position.x = Math.round(origX + (me.clientX - startX) / state.zoom);
          n.position.y = Math.round(origY + (me.clientY - startY) / state.zoom);
          el.style.left = n.position.x + "px";
          el.style.top = n.position.y + "px";
          renderEdges();
        };
        const onUp = () => {
          window.removeEventListener("mousemove", onMove);
          window.removeEventListener("mouseup", onUp);
          scheduleSave();
        };
        window.addEventListener("mousemove", onMove);
        window.addEventListener("mouseup", onUp);
      });

      // Run button
      const runBtn = el.querySelector("[data-run]");
      if (runBtn) {
        runBtn.addEventListener("click", (ev) => {
          ev.stopPropagation();
          runNodes([n.id], false);
        });
      }

      // Lightbox preview on double click
      const prev = el.querySelector("[data-preview]");
      if (prev) {
        prev.addEventListener("dblclick", (ev) => {
          ev.stopPropagation();
          openLightbox(n);
        });
      }

      // Port drag to connect
      const outPort = el.querySelector('.port.out');
      outPort.addEventListener("mousedown", (ev) => {
        ev.stopPropagation();
        const wp = screenToWorld(ev.clientX, ev.clientY);
        state.connecting = { sourceId: n.id, x: wp.x, y: wp.y };
        renderEdges();
      });

      const inPort = el.querySelector('.port.in');
      inPort.addEventListener("mouseup", (ev) => {
        if (!state.connecting) return;
        ev.stopPropagation();
        const srcId = state.connecting.sourceId;
        state.connecting = null;
        if (srcId && srcId !== n.id) {
          addEdge(srcId, n.id);
        }
        renderEdges();
      });

      layer.appendChild(el);
    });
  }

  function getPortPos(nodeId, side) {
    const el = document.querySelector(`.node-card[data-id="${nodeId}"]`);
    const n = (state.canvas?.nodes || []).find((x) => x.id === nodeId);
    if (!n) return null;
    const w = el ? el.offsetWidth : 256;
    const h = el ? el.offsetHeight : 180;
    return {
      x: (n.position?.x || 0) + (side === "out" ? w : 0),
      y: (n.position?.y || 0) + h / 2,
    };
  }

  function bezierPath(x1, y1, x2, y2) {
    const dx = Math.max(60, Math.abs(x2 - x1) * 0.45);
    return `M ${x1 + 4000} ${y1 + 4000} C ${x1 + dx + 4000} ${y1 + 4000}, ${x2 - dx + 4000} ${y2 + 4000}, ${x2 + 4000} ${y2 + 4000}`;
  }

  function renderEdges() {
    const svg = $("edgesLayer");
    svg.innerHTML = "";
    if (!state.canvas) return;
    (state.canvas.edges || []).forEach((e) => {
      const p1 = getPortPos(e.source, "out");
      const p2 = getPortPos(e.target, "in");
      if (!p1 || !p2) return;
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("d", bezierPath(p1.x, p1.y, p2.x, p2.y));
      path.setAttribute("class", `edge-path ${e.kind || ""}`);
      path.innerHTML = `<title>点击删除连线 (${e.kind || "ref"})</title>`;
      path.addEventListener("click", () => {
        state.canvas.edges = state.canvas.edges.filter((x) => x.id !== e.id);
        renderEdges();
        scheduleSave();
        toast("已移除连线");
      });
      svg.appendChild(path);
    });

    if (state.connecting) {
      const p1 = getPortPos(state.connecting.sourceId, "out");
      if (p1) {
        const tmp = document.createElementNS("http://www.w3.org/2000/svg", "path");
        tmp.setAttribute("d", bezierPath(p1.x, p1.y, state.connecting.x, state.connecting.y));
        tmp.setAttribute("class", "edge-temp");
        svg.appendChild(tmp);
      }
    }
  }

  function addEdge(srcId, dstId) {
    const src = state.canvas.nodes.find((n) => n.id === srcId);
    const kind = src?.type === "character" ? "ref_cast"
      : src?.type === "scene" ? "ref_scene"
      : src?.type === "shot_image" ? "first_frame"
      : src?.type === "audio" ? "audio_track" : "video_clip";
    const eid = `e_${srcId}__${dstId}`;
    if (state.canvas.edges.some((e) => e.id === eid)) return;
    state.canvas.edges.push({ id: eid, source: srcId, target: dstId, kind });
    renderEdges();
    scheduleSave();
    toast(`已连线：${src?.data?.label || srcId} → 下游节点`);
  }

  function addNode(type) {
    if (!state.canvas) return;
    const id = `${type.slice(0, 4)}_${Math.random().toString(36).slice(2, 6)}`;
    const rect = $("canvasViewport").getBoundingClientRect();
    const cx = (rect.width / 2 - state.pan.x) / state.zoom - 120 + (Math.random() * 60 - 30);
    const cy = (rect.height / 2 - state.pan.y) / state.zoom - 90 + (Math.random() * 60 - 30);
    const data = { label: TYPE_LABELS[type] || type, status: "idle", progress: 0, prompt: "" };
    if (type === "character") {
      data.three_view = true;
      data.voice_id = (state.voices[0] && state.voices[0].id) || "zh-CN-YunxiNeural";
    } else if (type === "shot_video") {
      data.mode = "reference";
      data.seconds = 5;
    } else if (type === "audio") {
      data.voice_id = (state.voices[0] && state.voices[0].id) || "zh-CN-YunxiNeural";
      data.text = "";
    }
    state.canvas.nodes.push({ id, type, position: { x: Math.round(cx), y: Math.round(cy) }, data });
    state.selectedNodeId = id;
    renderCanvas();
    renderInspector();
    scheduleSave();
  }

  function autoLayout() {
    if (!state.canvas) return;
    const cols = { character: 0, scene: 0, local_media: 0, script: 0, shot_image: 1, shot_video: 2, audio: 2, compose: 3 };
    const colY = [40, 40, 40, 40];
    state.canvas.nodes.forEach((n) => {
      const c = cols[n.type] ?? 1;
      n.position = { x: 40 + c * 330, y: colY[c] };
      colY[c] += n.type === "audio" ? 175 : 265;
    });
    renderCanvas();
    fitView();
    scheduleSave();
  }

  function fitView() {
    const nodes = state.canvas?.nodes || [];
    if (!nodes.length) {
      state.pan = { x: 40, y: 40 };
      state.zoom = 1;
      applyTransform();
      return;
    }
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    nodes.forEach((n) => {
      minX = Math.min(minX, n.position.x);
      minY = Math.min(minY, n.position.y);
      maxX = Math.max(maxX, n.position.x + 270);
      maxY = Math.max(maxY, n.position.y + 230);
    });
    const rect = $("canvasViewport").getBoundingClientRect();
    const pad = 60;
    const zx = (rect.width - pad * 2) / Math.max(300, maxX - minX);
    const zy = (rect.height - pad * 2 - 48) / Math.max(240, maxY - minY);
    state.zoom = Math.max(0.35, Math.min(1.05, Math.min(zx, zy)));
    state.pan.x = Math.round((rect.width - (maxX - minX) * state.zoom) / 2 - minX * state.zoom);
    state.pan.y = Math.round((rect.height - 48 - (maxY - minY) * state.zoom) / 2 - minY * state.zoom);
    applyTransform();
  }

  // ─────────────────────────── Inspector ───────────────────────────
  function renderInspector() {
    const panel = $("inspector");
    const n = (state.canvas?.nodes || []).find((x) => x.id === state.selectedNodeId);
    if (!n) {
      panel.classList.add("hide");
      return;
    }
    panel.classList.remove("hide");
    $("inspType").textContent = `${TYPE_LABELS[n.type] || n.type} · ${n.id}`;
    const d = n.data || {};
    const voiceOpts = state.voices.map((v) => `<option value="${v.id}" ${d.voice_id === v.id ? "selected" : ""}>${v.name}</option>`).join("");

    let fields = `
      <div><label>节点名称</label><input type="text" id="inLabel" value="${escapeAttr(d.label || "")}" /></div>
    `;
    if (n.type === "audio") {
      fields += `
        <div><label>配音台词 / 旁白</label><textarea id="inText">${escapeHtml(d.text || "")}</textarea></div>
        <div><label>绑定音色</label><select id="inVoice">${voiceOpts}</select></div>
      `;
    } else if (n.type !== "compose" && n.type !== "local_media") {
      fields += `<div><label>画面 / 外观 / 运镜 Prompt</label><textarea id="inPrompt">${escapeHtml(d.prompt || "")}</textarea></div>`;
    }
    if (n.type === "character") {
      fields += `
        <div><label>角色固定音色（下游配音自动继承）</label><select id="inVoice">${voiceOpts}</select></div>
        <label style="display:flex;align-items:center;gap:6px"><input type="checkbox" id="inThreeView" ${d.three_view !== false ? "checked" : ""} /> 生成正/侧/背标准三视图</label>
        <button class="mini-pill" id="btnUploadRef">↑ 上传本地图片锁定为角色参考图</button>
      `;
    }
    if (n.type === "shot_video") {
      fields += `
        <div><label>生成模式</label>
          <select id="inMode">
            <option value="reference" ${d.mode === "reference" ? "selected" : ""}>多参考图一致性 (推荐)</option>
            <option value="image" ${d.mode === "image" ? "selected" : ""}>单首帧图生视频</option>
            <option value="keyframe" ${d.mode === "keyframe" ? "selected" : ""}>首尾帧过渡</option>
            <option value="text" ${d.mode === "text" ? "selected" : ""}>纯文生视频</option>
          </select>
        </div>
        <div><label>视频时长 (秒, 3~15)</label><input type="number" id="inSec" min="3" max="15" value="${d.seconds || 5}" /></div>
      `;
    }
    fields += `
      <label style="display:flex;align-items:center;gap:6px"><input type="checkbox" id="inLock" ${d.locked ? "checked" : ""} /> 锁定节点（批量重跑时跳过不覆盖）</label>
      <button class="mini-pill" id="btnMentionThis">＠ 引用到左侧对话框修改</button>
    `;
    if (d.asset_url) {
      fields += `<button class="mini-pill" id="btnOpenPreview">🔍 放大查看 / 播放产物</button>`;
    }

    $("inspBody").innerHTML = fields;

    const bind = (id, key, isCheck = false, isNum = false) => {
      const el = $(id);
      if (!el) return;
      el.addEventListener("input", () => {
        n.data[key] = isCheck ? el.checked : (isNum ? Number(el.value) : el.value);
        renderNodes();
        scheduleSave();
      });
    };
    bind("inLabel", "label");
    bind("inPrompt", "prompt");
    bind("inText", "text");
    bind("inVoice", "voice_id");
    bind("inMode", "mode");
    bind("inSec", "seconds", false, true);
    bind("inThreeView", "three_view", true);
    bind("inLock", "locked", true);

    if ($("btnMentionThis")) {
      $("btnMentionThis").onclick = () => {
        if (!state.mentions.includes(n.id)) {
          state.mentions.push(n.id);
          renderMentions();
        }
        $("chatInput").focus();
      };
    }
    if ($("btnOpenPreview")) $("btnOpenPreview").onclick = () => openLightbox(n);
    if ($("btnUploadRef")) {
      $("btnUploadRef").onclick = () => triggerUpload(n.id);
    }
  }

  // ─────────────────────────── Run & Agent Chat ───────────────────────────
  async function runNodes(nodeIds, includeDownstream) {
    if (!state.canvas) return;
    try {
      await api("PUT", `/api/studio/projects/${state.canvas.id}`, state.canvas);
      const res = await api("POST", `/api/studio/projects/${state.canvas.id}/run`, {
        node_ids: nodeIds,
        include_downstream: includeDownstream,
      });
      toast(`已启动 ${res.scheduled.length} 个节点渲染任务`);
    } catch (e) {
      toast("运行失败: " + e.message, 4000);
    }
  }

  function renderChat() {
    const list = $("chatList");
    list.innerHTML = "";
    ((state.canvas && state.canvas.chat) || []).forEach((m) => {
      const div = document.createElement("div");
      div.className = "msg " + (m.role === "user" ? "user" : "assistant");
      let tags = "";
      if (m.mentions && m.mentions.length) {
        tags = `<div class="m-tags">${m.mentions.map((id) => `<span class="m-tag">@${id}</span>`).join("")}</div>`;
      }
      div.innerHTML = tags + escapeHtml(m.text || "");
      list.appendChild(div);
    });
    list.scrollTop = list.scrollHeight;
  }

  function renderMentions() {
    const bar = $("mentionBar");
    bar.innerHTML = "";
    state.mentions.forEach((id) => {
      const n = (state.canvas?.nodes || []).find((x) => x.id === id);
      const sp = document.createElement("span");
      sp.className = "mention-pill";
      sp.textContent = `@${n?.data?.label || id} ✕`;
      sp.onclick = () => {
        state.mentions = state.mentions.filter((x) => x !== id);
        renderMentions();
      };
      bar.appendChild(sp);
    });
  }

  async function sendChat(overrideMsg, overrideSkill) {
    if (!state.canvas) return;
    const msg = (overrideMsg !== undefined ? overrideMsg : $("chatInput").value).trim();
    if (!msg) return;
    const btn = $("btnSendChat");
    btn.disabled = true;
    $("chatInput").value = "";
    try {
      const res = await api("POST", `/api/studio/projects/${state.canvas.id}/agent`, {
        message: msg,
        skill: overrideSkill || state.activeSkill || "auto",
        mentions: state.mentions,
        auto_run: $("chkAutoRun").checked,
      });
      state.canvas = res.canvas;
      state.mentions = [];
      renderMentions();
      renderChat();
      renderCanvas();
      fitView();
      renderProjectSelect();
    } catch (e) {
      toast("助手响应失败: " + e.message, 4000);
    } finally {
      btn.disabled = false;
    }
  }

  // ─────────────────────────── Upload & Local Media ───────────────────────────
  let uploadTargetNodeId = null;
  function triggerUpload(targetNodeId = null) {
    uploadTargetNodeId = targetNodeId;
    $("hiddenUpload").value = "";
    $("hiddenUpload").click();
  }

  $("hiddenUpload").addEventListener("change", async (ev) => {
    const file = ev.target.files && ev.target.files[0];
    if (!file || !state.canvas) return;
    const fd = new FormData();
    fd.append("file", file);
    if (uploadTargetNodeId) fd.append("node_id", uploadTargetNodeId);
    try {
      const r = await fetch(`/api/studio/projects/${state.canvas.id}/upload`, { method: "POST", body: fd });
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || "上传失败");
      if (uploadTargetNodeId) {
        const n = state.canvas.nodes.find((x) => x.id === uploadTargetNodeId);
        if (n) {
          Object.assign(n.data, { asset_rel: data.asset_rel, asset_path: data.asset_path, asset_url: data.asset_url, ext: data.ext, status: "done", meta: "本地上传锚定" });
        }
      } else {
        const nid = `local_${Math.random().toString(36).slice(2, 6)}`;
        state.canvas.nodes.push({
          id: nid, type: "local_media", position: { x: 60, y: 80 + state.canvas.nodes.length * 40 },
          data: { label: data.filename.slice(0, 22), asset_rel: data.asset_rel, asset_path: data.asset_path, asset_url: data.asset_url, ext: data.ext, status: "done", meta: "本地上传" },
        });
      }
      renderCanvas();
      renderInspector();
      scheduleSave();
      toast("素材已载入画布");
    } catch (e) {
      toast(e.message, 3500);
    }
  });

  async function openLocalMediaModal() {
    $("localModal").classList.remove("hide");
    $("localList").innerHTML = `<div class="muted">正在扫描「下载」目录…</div>`;
    try {
      const res = await api("GET", "/api/studio/local-media");
      const items = res.items || [];
      if (!items.length) {
        $("localList").innerHTML = `<div class="muted">下载目录暂无视频或图片，可先去「首页 / 内置浏览器 / B站&去水印」采集素材。</div>`;
        return;
      }
      $("localList").innerHTML = "";
      items.forEach((it) => {
        const row = document.createElement("div");
        row.className = "local-item";
        row.innerHTML = `
          <div>
            <div class="local-item-name">${escapeHtml(it.name)}</div>
            <div class="muted">${it.size_mb} MB · ${escapeHtml(it.dir)}</div>
          </div>
          <button class="mini-pill primary">导入画布</button>
        `;
        row.querySelector("button").onclick = async () => {
          const r = await api("POST", `/api/studio/projects/${state.canvas.id}/import-local`, { path: it.path });
          state.canvas = r.canvas;
          renderCanvas();
          $("localModal").classList.add("hide");
          toast("已导入画布节点");
        };
        $("localList").appendChild(row);
      });
    } catch (e) {
      $("localList").innerHTML = `<div class="n-err">${escapeHtml(e.message)}</div>`;
    }
  }

  // ─────────────────────────── API Settings Modal ───────────────────────────
  async function openApiModal() {
    $("apiModal").classList.remove("hide");
    $("testGmMsg").textContent = "";
    $("testOcMsg").textContent = "";
    try {
      const s = await api("GET", "/api/studio/settings");
      $("cfgGmKey").value = "";
      $("gmKeyStatus").textContent = s.gemini.has_key ? `(已保存: ${s.gemini.api_key_masked})` : "(未配置)";
      $("cfgGmUrl").value = s.gemini.base_url || "";
      $("cfgGmLlm").value = s.gemini.llm_model || "gemini-3.8-flash";
      $("cfgGmImg").value = s.gemini.image_model || "gemini-3.1-flash-image";
      $("cfgGmVid").value = s.gemini.video_model || "gemini-omni-1.2-flash";
      $("cfgGmQc").value = s.gemini.qc_model || "gemini-3.8-flash";

      $("cfgProvider").value = s.provider || "gemini";
      $("cfgOcKey").value = "";
      $("ocKeyStatus").textContent = s.openai_compat.has_key ? `(已保存: ${s.openai_compat.api_key_masked})` : "(未配置)";
      $("cfgOcUrl").value = s.openai_compat.base_url || "";
      $("cfgOcModel").value = s.openai_compat.llm_model || "qwen-plus";

      $("cfgRes").value = (s.defaults && s.defaults.resolution) || "720P";
      $("cfgSec").value = (s.defaults && s.defaults.shot_seconds) || 5;
      $("cfgQcThresh").value = (s.defaults && s.defaults.qc_threshold) || 75;
      $("cfgThreeView").checked = s.defaults ? s.defaults.three_view_sheet !== false : true;
      $("cfgEnableQc").checked = s.defaults ? s.defaults.enable_qc !== false : true;
    } catch (e) {
      toast("加载设置失败: " + e.message);
    }
  }

  function collectApiForm() {
    return {
      provider: $("cfgProvider").value,
      gemini: {
        api_key: $("cfgGmKey").value.trim(),
        base_url: $("cfgGmUrl").value.trim(),
        llm_model: $("cfgGmLlm").value.trim(),
        image_model: $("cfgGmImg").value.trim(),
        video_model: $("cfgGmVid").value.trim(),
        qc_model: $("cfgGmQc").value.trim(),
      },
      openai_compat: {
        api_key: $("cfgOcKey").value.trim(),
        base_url: $("cfgOcUrl").value.trim(),
        llm_model: $("cfgOcModel").value.trim(),
      },
      defaults: {
        resolution: $("cfgRes").value,
        shot_seconds: Number($("cfgSec").value || 5),
        qc_threshold: Number($("cfgQcThresh").value || 75),
        three_view_sheet: $("cfgThreeView").checked,
        enable_qc: $("cfgEnableQc").checked,
      },
    };
  }

  async function saveApiSettings() {
    try {
      await api("POST", "/api/studio/settings", collectApiForm());
      $("apiModal").classList.add("hide");
      await loadHealth();
      toast("✓ API 设置已保存生效");
    } catch (e) {
      toast("保存失败: " + e.message, 4000);
    }
  }

  async function testApi(target) {
    const msgEl = target === "gemini" ? $("testGmMsg") : $("testOcMsg");
    msgEl.className = "test-msg muted";
    msgEl.textContent = "正在测试连通性…";
    try {
      const payload = Object.assign({ target }, collectApiForm());
      const r = await api("POST", "/api/studio/settings/test", payload);
      msgEl.className = "test-msg " + (r.ok ? "ok" : "err");
      msgEl.textContent = (r.ok ? "✓ " : "✗ ") + r.message;
    } catch (e) {
      msgEl.className = "test-msg err";
      msgEl.textContent = "✗ " + e.message;
    }
  }

  function openLightbox(n) {
    const d = n.data || {};
    if (!d.asset_url) return;
    const isVid = n.type === "shot_video" || n.type === "compose" || (d.ext || "").endsWith(".mp4");
    $("lightboxContent").innerHTML = isVid
      ? `<video src="${d.asset_url}" controls autoplay></video>`
      : `<img src="${d.asset_url}" alt="" />`;
    $("lightboxModal").classList.remove("hide");
  }

  function escapeHtml(s) {
    return String(s || "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  }
  function escapeAttr(s) { return escapeHtml(s).replace(/'/g, "&#39;"); }

  // ─────────────────────────── Pan / Zoom / Wiring ───────────────────────────
  const vp = $("canvasViewport");
  vp.addEventListener("mousedown", (ev) => {
    if (ev.target.closest(".node-card") || ev.target.closest(".hub-card")) return;
    state.selectedNodeId = null;
    document.querySelectorAll(".node-card.selected").forEach((x) => x.classList.remove("selected"));
    renderInspector();
    vp.classList.add("panning");
    const sx = ev.clientX - state.pan.x, sy = ev.clientY - state.pan.y;
    const onMove = (me) => {
      state.pan.x = me.clientX - sx;
      state.pan.y = me.clientY - sy;
      applyTransform();
    };
    const onUp = () => {
      vp.classList.remove("panning");
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  });

  vp.addEventListener("wheel", (ev) => {
    ev.preventDefault();
    const factor = ev.deltaY < 0 ? 1.1 : 0.9;
    const nextZ = Math.max(0.28, Math.min(1.8, state.zoom * factor));
    const rect = vp.getBoundingClientRect();
    const mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
    state.pan.x = mx - (mx - state.pan.x) * (nextZ / state.zoom);
    state.pan.y = my - (my - state.pan.y) * (nextZ / state.zoom);
    state.zoom = nextZ;
    applyTransform();
  }, { passive: false });

  window.addEventListener("mousemove", (ev) => {
    if (!state.connecting) return;
    const wp = screenToWorld(ev.clientX, ev.clientY);
    state.connecting.x = wp.x;
    state.connecting.y = wp.y;
    renderEdges();
  });
  window.addEventListener("mouseup", () => {
    if (state.connecting) {
      state.connecting = null;
      renderEdges();
    }
  });

  // Buttons & events
  $("projSelect").onchange = (e) => openProject(e.target.value);
  $("btnNewProj").onclick = async () => {
    const c = await api("POST", "/api/studio/projects", { title: "新创作 " + new Date().toTimeString().slice(0, 5) });
    state.projects.unshift({ id: c.id, title: c.title, node_count: 0 });
    setActiveCanvas(c);
  };
  $("projTitle").oninput = (e) => { if (state.canvas) { state.canvas.title = e.target.value; scheduleSave(); } };
  $("selAspect").onchange = (e) => { if (state.canvas) { state.canvas.aspect_ratio = e.target.value; scheduleSave(); } };
  $("selBackend").onchange = (e) => { if (state.canvas) { state.canvas.video_backend = e.target.value; scheduleSave(); } };
  $("btnStyleEdit").onclick = () => $("styleDrawer").classList.toggle("hide");
  $("btnSaveStyle").onclick = () => {
    if (state.canvas) {
      state.canvas.global_style = $("inpGlobalStyle").value.trim();
      scheduleSave();
      $("styleDrawer").classList.add("hide");
      toast("全局画风已更新");
    }
  };
  $("btnRunAll").onclick = () => runNodes(null, false);
  $("btnRunSingle").onclick = () => state.selectedNodeId && runNodes([state.selectedNodeId], false);
  $("btnRunDownstream").onclick = () => state.selectedNodeId && runNodes([state.selectedNodeId], true);
  $("btnDelNode").onclick = () => {
    if (!state.selectedNodeId || !state.canvas) return;
    const id = state.selectedNodeId;
    state.canvas.nodes = state.canvas.nodes.filter((n) => n.id !== id);
    state.canvas.edges = state.canvas.edges.filter((e) => e.source !== id && e.target !== id);
    state.selectedNodeId = null;
    renderCanvas();
    renderInspector();
    scheduleSave();
  };
  $("btnCloseInsp").onclick = () => { state.selectedNodeId = null; renderInspector(); };

  document.querySelectorAll("[data-add]").forEach((b) => { b.onclick = () => addNode(b.dataset.add); });
  $("btnUploadNode").onclick = () => triggerUpload(null);
  $("btnAutoLayout").onclick = autoLayout;
  $("btnZoomIn").onclick = () => { state.zoom = Math.min(1.8, state.zoom * 1.15); applyTransform(); };
  $("btnZoomOut").onclick = () => { state.zoom = Math.max(0.28, state.zoom / 1.15); applyTransform(); };
  $("btnZoomFit").onclick = fitView;

  document.querySelectorAll("[data-skill]").forEach((b) => {
    b.onclick = () => {
      document.querySelectorAll("[data-skill]").forEach((x) => x.classList.remove("active"));
      b.classList.add("active");
      state.activeSkill = b.dataset.skill;
      $("chatInput").focus();
    };
  });
  $("chipPickMention").onclick = () => {
    const nodes = state.canvas?.nodes || [];
    if (!nodes.length) return toast("画布上还没有节点");
    if (state.selectedNodeId && !state.mentions.includes(state.selectedNodeId)) {
      state.mentions.push(state.selectedNodeId);
    } else {
      const first = nodes.find((n) => !state.mentions.includes(n.id));
      if (first) state.mentions.push(first.id);
    }
    renderMentions();
    $("chatInput").focus();
  };

  document.querySelectorAll("[data-hub]").forEach((b) => {
    b.onclick = () => {
      const k = b.dataset.hub;
      if (k === "story") sendChat("一部暗黑赛博风格的短片：冷峻主角雨夜登上摩天楼天台，寻找神秘紫光信号", "story_full");
      else if (k === "character") addNode("character");
      else if (k === "shot_image") addNode("shot_image");
      else if (k === "shot_video") addNode("shot_video");
    };
  });

  $("btnSendChat").onclick = () => sendChat();
  $("chatInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.ctrlKey || !e.shiftKey)) {
      e.preventDefault();
      sendChat();
    }
  });

  $("btnApiSettings").onclick = openApiModal;
  $("btnCloseApi").onclick = () => $("apiModal").classList.add("hide");
  $("btnCancelApi").onclick = () => $("apiModal").classList.add("hide");
  $("btnSaveApi").onclick = saveApiSettings;
  $("btnTestGemini").onclick = () => testApi("gemini");
  $("btnTestOpenai").onclick = () => testApi("openai_compat");

  $("btnLocalMedia").onclick = openLocalMediaModal;
  $("btnCloseLocal").onclick = () => $("localModal").classList.add("hide");
  $("lightboxModal").onclick = () => $("lightboxModal").classList.add("hide");

  // Boot
  applyTransform();
  loadHealth();
  initProjects();
})();
