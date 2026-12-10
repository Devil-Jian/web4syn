const TOKEN_KEY = "web4syn_vtt_token";
let authToken = sessionStorage.getItem(TOKEN_KEY) || "";
let currentUser = null;
let currentTask = null;
let currentObjectUrl = null;
let zoomLevel = 0;

let formState = { source: null, quality: null, conf: null };

async function readJsonSafe(res) {
  try { return await res.json(); } catch (_) { return { detail: `HTTP ${res.status}` }; }
}

async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  if (authToken) headers["Authorization"] = "Bearer " + authToken;
  if (opts.body && !(opts.body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
  }
  const res = await fetch(path, Object.assign({ cache: "no-store" }, opts, { headers }));
  if (res.status === 401 && path !== "/api/vtt/auth/login") {
    clearSession();
    throw new Error("登录已过期，请重新登录");
  }
  return res;
}

let vttRegistrationOpen = true;
async function refreshVttQuota() {
  try {
    const res = await fetch("/api/vtt/auth/registration-info", { cache: "no-store" });
    if (!res.ok) return;
    const info = await res.json();
    vttRegistrationOpen = !!info.open;
    const regOpen = !document.getElementById("registerForm").classList.contains("hidden");
    document.getElementById("showRegisterBtn").classList.toggle("hidden", regOpen || !vttRegistrationOpen);
    const invWrap = document.getElementById("regInviteWrap");
    const invInput = document.getElementById("regInvite");
    invWrap.classList.toggle("hidden", !info.invite_code_required);
    invInput.required = !!info.invite_code_required;
  } catch (_) {}
}

function toggleRegister(open) {
  document.getElementById("authCardTitle").textContent = open ? "医生注册" : "医学视觉图灵测试平台";
  document.getElementById("loginForm").classList.toggle("hidden", open);
  document.getElementById("showRegisterBtn").classList.toggle("hidden", open || !vttRegistrationOpen);
  document.getElementById("registerForm").classList.toggle("hidden", !open);
  if (open) {
    document.getElementById("regMsg").textContent = "";
    refreshVttQuota();
  }
}

document.getElementById("registerForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const msgEl = document.getElementById("regMsg");
  msgEl.style.color = "var(--danger)";
  msgEl.textContent = "";
  const pw = document.getElementById("regPass").value;
  if (pw !== document.getElementById("regPass2").value) {
    msgEl.textContent = "两次输入的密码不一致";
    return;
  }
  const btn = document.getElementById("regSubmitBtn");
  btn.disabled = true;
  try {
    const payload = {
      username: document.getElementById("regUser").value.trim(),
      display_name: document.getElementById("regName").value.trim(),
      title: "",
      password: pw,
    };
    const inv = document.getElementById("regInvite").value.trim();
    if (inv) payload.invite_code = inv;
    const res = await fetch("/api/vtt/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      cache: "no-store",
      body: JSON.stringify(payload),
    });
    const data = await readJsonSafe(res);
    if (!res.ok) {
      msgEl.textContent = data.detail || "注册失败";
      return;
    }
    e.target.reset();
    msgEl.style.color = "var(--green)";
    msgEl.textContent = data.message || "注册成功，请返回登录";
    await refreshVttQuota();
  } catch (err) {
    msgEl.textContent = err.message || "网络错误";
  } finally {
    btn.disabled = false;
  }
});

function clearSession() {
  authToken = "";
  currentUser = null;
  currentTask = null;
  if (currentObjectUrl) {
    URL.revokeObjectURL(currentObjectUrl);
    currentObjectUrl = null;
  }
  const img = document.getElementById("vttImage");
  if (img) img.removeAttribute("src");
  sessionStorage.removeItem(TOKEN_KEY);
  toggleRegister(false);
  document.getElementById("loginView").classList.remove("hidden");
  document.getElementById("readerView").classList.add("hidden");
  document.getElementById("adminView").classList.add("hidden");
  refreshVttQuota();
}

async function logout() {
  try { await api("/api/vtt/auth/logout", { method: "POST" }); } catch (_) {}
  clearSession();
}

document.getElementById("loginForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const errEl = document.getElementById("loginErr");
  errEl.textContent = "";
  const username = document.getElementById("username").value.trim();
  const password = document.getElementById("password").value;
  try {
    const res = await api("/api/vtt/auth/login", {
      method: "POST",
      body: JSON.stringify({ username, password }),
    });
    const data = await readJsonSafe(res);
    if (!res.ok) {
      errEl.textContent = data.detail || "登录失败";
      return;
    }
    authToken = data.token;
    sessionStorage.setItem(TOKEN_KEY, authToken);
    currentUser = data.user;
    e.target.reset();
    enterApp();
  } catch (err) {
    errEl.textContent = err.message || "网络错误";
  }
});

async function bootstrap() {
  if (!authToken) return;
  try {
    const res = await api("/api/vtt/me");
    if (!res.ok) { clearSession(); return; }
    currentUser = await res.json();
    enterApp();
  } catch (_) {
    clearSession();
  }
}

function enterApp() {
  document.getElementById("loginView").classList.add("hidden");
  if (currentUser.role === "admin") {
    document.getElementById("adminView").classList.remove("hidden");
    document.getElementById("readerView").classList.add("hidden");
    loadAdmin();
  } else {
    document.getElementById("readerView").classList.remove("hidden");
    document.getElementById("adminView").classList.add("hidden");
    const baseName = currentUser.display_name || currentUser.username;
    const label = currentUser.title ? `${baseName} (${currentUser.title})` : baseName;
    document.getElementById("readerNameBadge").textContent = label;
    loadReaderIntro();
  }
}

async function loadReaderIntro() {
  document.getElementById("readerIntro").classList.remove("hidden");
  document.getElementById("readerActive").classList.add("hidden");
  document.getElementById("readerDone").classList.add("hidden");
  document.getElementById("caseCodeBadge").textContent = "待开始";
  const res = await api("/api/vtt/tasks/summary");
  const data = await readJsonSafe(res);
  if (!res.ok) {
    document.getElementById("vttIntroSummary").textContent = data.detail || "读取任务数量失败";
    return;
  }
  const pct = data.total ? Math.round((data.submitted / data.total) * 100) : 0;
  document.getElementById("progressFill").style.width = `${pct}%`;
  document.getElementById("progressText").textContent = `已提交 ${data.submitted} / ${data.total}`;
  document.getElementById("vttIntroTotal").textContent = String(data.total);
  document.getElementById("vttIntroSubmitted").textContent = String(data.submitted);
  document.getElementById("vttIntroRemaining").textContent = String(data.remaining);
  const btn = document.getElementById("vttStartBtn");
  if (data.remaining === 0) {
    document.getElementById("vttIntroSummary").textContent = data.total
      ? `全部 ${data.total} 例盲法评估已完成，感谢您的参与。`
      : "当前暂无分配任务，请联系管理员。";
    btn.classList.add("hidden");
  } else {
    document.getElementById("vttIntroSummary").textContent =
      `总任务 ${data.total} 例 · 已评阅 ${data.submitted} 例 · 待评阅 ${data.remaining} 例`;
    btn.textContent = data.submitted > 0 ? "继续评阅" : "开始评阅";
    btn.classList.remove("hidden");
  }
}

function startVttReading() {
  document.getElementById("readerIntro").classList.add("hidden");
  loadNextTask();
}

/* -------------------- Reader Flow -------------------- */
function resetSelection() {
  formState = { source: null, quality: null, conf: null };
  document.querySelectorAll(".choice-btn").forEach((b) => {
    b.classList.remove("active", "active-real", "active-syn");
  });
  document.getElementById("submitBtn").disabled = true;
  document.getElementById("submitMsg").textContent = "";
}

function pick(group, val) {
  formState[group] = val;
  document.querySelectorAll(`.choice-btn[data-group="${group}"]`).forEach((b) => {
    b.classList.remove("active", "active-real", "active-syn");
    if (String(b.dataset.val) === String(val)) {
      if (group === "source") {
        b.classList.add(val === "real" ? "active-real" : "active-syn");
      } else {
        b.classList.add("active");
      }
    }
  });
  const ready = formState.source !== null && formState.quality !== null;
  document.getElementById("submitBtn").disabled = !ready;
}

function setZoom(level) {
  zoomLevel = level;
  const img = document.getElementById("vttImage");
  img.classList.remove("zoom-1", "zoom-2");
  if (level === 1) img.classList.add("zoom-1");
  else if (level === 2) img.classList.add("zoom-2");
}

function cycleZoom() {
  setZoom((zoomLevel + 1) % 3);
}

async function loadNextTask() {
  resetSelection();
  setZoom(0);
  const res = await api("/api/vtt/tasks/next");
  const data = await readJsonSafe(res);
  if (!res.ok) {
    document.getElementById("submitMsg").textContent = data.detail || "加载失败";
    return;
  }

  const pct = data.total ? Math.round((data.submitted / data.total) * 100) : 0;
  document.getElementById("progressFill").style.width = `${pct}%`;

  if (data.done || !data.task) {
    document.getElementById("progressText").textContent = `已完成 ${data.submitted} / ${data.total}`;
    document.getElementById("caseCodeBadge").textContent = "全部完成";
    const doneTitle = document.getElementById("readerDoneTitle");
    if (doneTitle) doneTitle.textContent = data.total ? `全部 ${data.total} 例盲法评估已完成！` : "当前暂无分配任务";
    document.getElementById("readerIntro").classList.add("hidden");
    document.getElementById("readerActive").classList.add("hidden");
    document.getElementById("readerDone").classList.remove("hidden");
    return;
  }

  currentTask = data.task;
  document.getElementById("readerIntro").classList.add("hidden");
  document.getElementById("readerActive").classList.remove("hidden");
  document.getElementById("readerDone").classList.add("hidden");
  document.getElementById("caseCodeBadge").textContent = `${currentTask.public_code} · ${currentTask.phase}`;
  document.getElementById("progressText").textContent = `第 ${currentTask.display_order} / ${data.total} 例（已提交 ${data.submitted}）`;

  // Fetch blinded PNG via authenticated header -> ObjectURL (token never in URL)
  const imgRes = await api(currentTask.image_url);
  if (!imgRes.ok) {
    document.getElementById("submitMsg").textContent = "图像加载失败";
    return;
  }
  const blob = await imgRes.blob();
  if (currentObjectUrl) URL.revokeObjectURL(currentObjectUrl);
  currentObjectUrl = URL.createObjectURL(blob);
  document.getElementById("vttImage").src = currentObjectUrl;
}

function makeSubmissionKey() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return `${window.crypto.randomUUID()}-${Date.now()}`;
  }
  const bytes = new Uint8Array(16);
  if (window.crypto && typeof window.crypto.getRandomValues === "function") {
    window.crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i++) bytes[i] = Math.floor(Math.random() * 256);
  }
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return `${hex}-${Date.now()}`;
}

async function submitCurrent() {
  if (!currentTask || formState.source === null || formState.quality === null) return;
  const btn = document.getElementById("submitBtn");
  btn.disabled = true;
  document.getElementById("submitMsg").textContent = "";
  const pendingKey = `vtt_pending_${currentTask.id}`;
  try {
    const freshPayload = {
      submission_key: makeSubmissionKey(),
      guessed_source: formState.source,
      quality_score: Number(formState.quality),
      confidence: formState.conf !== null ? Number(formState.conf) : null,
    };
    const saved = JSON.parse(sessionStorage.getItem(pendingKey) || "null");
    const payload = saved || freshPayload;
    sessionStorage.setItem(pendingKey, JSON.stringify(payload));
    const res = await api(`/api/vtt/tasks/${currentTask.id}/submit`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    const data = await readJsonSafe(res);
    if (!res.ok) {
      document.getElementById("submitMsg").textContent = data.detail || "提交失败";
      btn.disabled = false;
      return;
    }
    sessionStorage.removeItem(pendingKey);
    await loadNextTask();
  } catch (err) {
    document.getElementById("submitMsg").textContent = err.message || "提交异常，请重试";
    btn.disabled = false;
  }
}

/* -------------------- Admin Flow -------------------- */
function appendTextCell(tr, text, bold = false) {
  const td = document.createElement("td");
  if (bold) {
    const b = document.createElement("b");
    b.textContent = String(text ?? "—");
    td.appendChild(b);
  } else {
    td.textContent = String(text ?? "—");
  }
  tr.appendChild(td);
}

let editingReader = null;

function openEditUser(r) {
  editingReader = r;
  document.getElementById("editUserTitle").textContent = `编辑医生 · ${r.username}`;
  document.getElementById("editName").value = r.display_name || "";
  document.getElementById("editTitle").value = r.title || "";
  document.getElementById("editUserBox").classList.remove("hidden");
}

function closeEditUser() {
  editingReader = null;
  document.getElementById("editUserBox").classList.add("hidden");
}

async function loadAdmin() {
  const res = await api("/api/vtt/admin/overview");
  const data = await readJsonSafe(res);
  if (!res.ok) return;
  document.getElementById("adminPackBadge").textContent = `盲法包: ${data.pack_dir}`;
  document.getElementById("admCases").textContent = data.total_cases;
  document.getElementById("admReaders").textContent = data.readers.length;

  let totSub = 0, totAsg = 0;
  const tbody = document.getElementById("admTableBody");
  tbody.replaceChildren();
  data.readers.forEach((r) => {
    totSub += r.submitted;
    totAsg += r.assigned;
    const pct = r.assigned ? ((r.submitted / r.assigned) * 100).toFixed(1) + "%" : "0%";
    const ts = r.last_submitted_at ? new Date(r.last_submitted_at * 1000).toLocaleString() : "—";
    const tr = document.createElement("tr");
    appendTextCell(tr, r.slot_no ? `#${r.slot_no}` : "—");
    appendTextCell(tr, r.username, true);
    appendTextCell(tr, r.display_name || "—");
    appendTextCell(tr, r.title || "—");
    appendTextCell(tr, `${r.submitted} / ${r.assigned}`);
    appendTextCell(tr, pct);
    appendTextCell(tr, ts);
    const actTd = document.createElement("td");
    actTd.style.display = "flex";
    actTd.style.gap = "6px";
    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "btn btn-ghost";
    editBtn.style.padding = "4px 10px";
    editBtn.style.fontSize = "12px";
    editBtn.textContent = "编辑";
    editBtn.onclick = () => openEditUser(r);
    actTd.appendChild(editBtn);
    if (!r.opened && !r.submitted) {
      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn btn-ghost";
      delBtn.style.padding = "4px 10px";
      delBtn.style.fontSize = "12px";
      delBtn.style.color = "var(--danger)";
      delBtn.textContent = "删除释放";
      delBtn.onclick = () => deleteUntouchedReader(r);
      actTd.appendChild(delBtn);
    }
    tr.appendChild(actTd);
    tbody.appendChild(tr);
  });
  document.getElementById("admSubmitted").textContent = `${totSub} / ${totAsg}`;
}

async function deleteUntouchedReader(r) {
  if (!confirm(`确认删除 0 进度账号 ${r.username} 并释放槽位 #${r.slot_no || ""}？`)) return;
  const res = await api(`/api/vtt/admin/users/${r.id}`, { method: "DELETE" });
  const data = await readJsonSafe(res);
  document.getElementById("admMsg").textContent = res.ok
    ? `已删除账号 ${data.username}，槽位 #${data.freed_slot} 已释放`
    : `删除失败：${data.detail}`;
  loadAdmin();
}

document.getElementById("editUserForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!editingReader) return;
  const res = await api(`/api/vtt/admin/users/${editingReader.id}`, {
    method: "PATCH",
    body: JSON.stringify({
      display_name: document.getElementById("editName").value.trim(),
      title: document.getElementById("editTitle").value.trim(),
    }),
  });
  const data = await readJsonSafe(res);
  document.getElementById("admMsg").textContent = res.ok
    ? `已更新医生 ${data.username} 的姓名/职称`
    : `更新失败：${data.detail}`;
  if (res.ok) closeEditUser();
  loadAdmin();
});

async function adminImport() {
  const res = await api("/api/vtt/admin/import", { method: "POST" });
  const data = await readJsonSafe(res);
  document.getElementById("admMsg").textContent = res.ok
    ? `导入完成：新增 ${data.inserted} 例，已存在跳过 ${data.skipped} 例（共 ${data.total} 例）`
    : `导入失败：${data.detail}`;
  loadAdmin();
}

async function adminAssign() {
  const res = await api("/api/vtt/admin/assign", { method: "POST" });
  const data = await readJsonSafe(res);
  document.getElementById("admMsg").textContent = res.ok
    ? `分配完成：${data.readers} 位医生 × ${data.cases} 例，本次新生成 ${data.created} 条独立随机任务`
    : `分配失败：${data.detail}`;
  loadAdmin();
}

async function adminExport() {
  const res = await api("/api/vtt/admin/export.csv");
  if (!res.ok) { alert("导出失败"); return; }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "vtt_reviews_export.csv";
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

document.getElementById("createUserForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const res = await api("/api/vtt/admin/users", {
    method: "POST",
    body: JSON.stringify({
      username: document.getElementById("newUser").value.trim(),
      password: document.getElementById("newPass").value,
      display_name: document.getElementById("newName").value.trim(),
      title: document.getElementById("newTitle").value.trim(),
      role: "reader",
    }),
  });
  const data = await readJsonSafe(res);
  document.getElementById("admMsg").textContent = res.ok
    ? `已创建医生账号：${data.username}（槽位 #${data.slot_no}，已自动分配 ${data.assigned} 例固定任务）`
    : `创建失败：${data.detail}`;
  if (res.ok) e.target.reset();
  loadAdmin();
});

refreshVttQuota();
bootstrap();
