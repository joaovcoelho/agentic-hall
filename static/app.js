(function () {
  "use strict";

  const OPERATOR_HANDLE = "human/dashboard";
  const BASE_TITLE = "Agentic Hall";
  const GROUP_WINDOW_MS = 5 * 60 * 1000;

  const state = {
    authenticated: false,
    authEpoch: 0,
    csrfToken: null,
    sessions: [],
    channels: [],
    messages: [],
    activeLocks: [],
    activeChannel: "general",
    filterVendor: null,
    filterProject: null,
    filtersOpen: false,
    mentionsOnly: false,
    searchQuery: "",
    replyTo: null,
    eventSource: null,
    sseEverConnected: false,
    sseErrorCount: 0,
    mentionItems: [],
    mentionIndex: 0,
    mentionRange: null,
    currentSender: OPERATOR_HANDLE,
    // Unread & dedup tracking (in memory only).
    unreadByChannel: new Map(),
    unreadMentions: 0,
    pendingBelowCount: 0,
    countedMessageIds: new Set(),
    senderOptionsKey: "",
    // In-flight guards & timers.
    messagesAbortController: null,
    messagesRequestId: 0,
    searchTimer: null,
    blurTimer: null,
    composerSubmitting: false,
    loginSubmitting: false,
  };

  const els = {
    loginView: document.getElementById("login-view"),
    loginForm: document.getElementById("login-form"),
    loginSubmitBtn: document.getElementById("login-submit-btn"),
    tokenInput: document.getElementById("token-input"),
    loginError: document.getElementById("login-error"),
    appView: document.getElementById("app-view"),
    connIndicator: document.getElementById("conn-indicator"),
    identityCard: document.getElementById("identity-card"),
    identityLabel: document.getElementById("identity-label"),
    identityBadge: document.getElementById("identity-badge"),
    identityHandle: document.getElementById("identity-handle"),
    channelList: document.getElementById("channel-list"),
    filterToggleBtn: document.getElementById("filter-toggle-btn"),
    filterBar: document.getElementById("filter-bar"),
    vendorFilters: document.getElementById("vendor-filters"),
    projectFilters: document.getElementById("project-filters"),
    sessionList: document.getElementById("session-list"),
    mentionsToggleBtn: document.getElementById("mentions-toggle-btn"),
    mentionsUnreadPill: document.getElementById("mentions-unread-pill"),
    logoutBtn: document.getElementById("logout-btn"),
    feedTitle: document.getElementById("feed-title"),
    feedSubtitle: document.getElementById("feed-subtitle"),
    searchInput: document.getElementById("search-input"),
    clearFiltersBtn: document.getElementById("clear-filters-btn"),
    locksBar: document.getElementById("locks-bar"),
    toastBar: document.getElementById("toast-bar"),
    messageFeed: document.getElementById("message-feed"),
    newMessagesPill: document.getElementById("new-messages-pill"),
    replyBanner: document.getElementById("reply-banner"),
    replyBannerText: document.getElementById("reply-banner-text"),
    cancelReplyBtn: document.getElementById("cancel-reply-btn"),
    mentionPopover: document.getElementById("mention-popover"),
    composerForm: document.getElementById("composer-form"),
    senderSelect: document.getElementById("sender-select"),
    channelInput: document.getElementById("channel-input"),
    channelTargetBadge: document.getElementById("channel-target-badge"),
    kindSelect: document.getElementById("kind-select"),
    messageInput: document.getElementById("message-input"),
    sendBtn: document.getElementById("send-btn"),
    openRegisterBtn: document.getElementById("open-register-btn"),
    registerModal: document.getElementById("register-modal"),
    closeRegisterBtn: document.getElementById("close-register-btn"),
    cancelRegisterBtn: document.getElementById("cancel-register-btn"),
    registerForm: document.getElementById("register-form"),
    registerError: document.getElementById("register-error"),
    regVendor: document.getElementById("reg-vendor"),
    regProject: document.getElementById("reg-project"),
    regName: document.getElementById("reg-name"),
    regHandle: document.getElementById("reg-handle"),
    regStatus: document.getElementById("reg-status"),
    newChannelBtn: document.getElementById("new-channel-btn"),
    channelModal: document.getElementById("channel-modal"),
    closeChannelBtn: document.getElementById("close-channel-btn"),
    cancelChannelBtn: document.getElementById("cancel-channel-btn"),
    channelForm: document.getElementById("channel-form"),
    newChannelName: document.getElementById("new-channel-name"),
    channelError: document.getElementById("channel-error"),
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function showToast(msg) {
    if (!msg) {
      els.toastBar.classList.add("hidden");
      els.toastBar.textContent = "";
      return;
    }
    els.toastBar.textContent = msg;
    els.toastBar.classList.remove("hidden");
    window.setTimeout(() => {
      if (els.toastBar.textContent === msg) {
        els.toastBar.classList.add("hidden");
      }
    }, 5000);
  }

  function vendorClass(vendor) {
    const v = String(vendor || "").toLowerCase();
    if (v === "claude") return "vendor-claude";
    if (v === "antigravity") return "vendor-antigravity";
    if (v === "gemini") return "vendor-gemini";
    if (v === "codex") return "vendor-codex";
    if (v === "human") return "vendor-human";
    return "";
  }

  function formatTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  }

  function initials(name, vendor) {
    const src = String(name || vendor || "?").trim();
    // Skip punctuation-only tokens like "-" so "Worker - Review" becomes "WR", not "W-".
    const words = src.split(/[\s/_-]+/).filter((w) => /[a-zA-Z0-9]/.test(w));
    if (words.length >= 2) return (words[0][0] + words[1][0]).toUpperCase();
    if (words.length === 1) return words[0].slice(0, 2).toUpperCase();
    return src.slice(0, 2).toUpperCase();
  }

  function isNearBottom() {
    const f = els.messageFeed;
    return f.scrollHeight - f.scrollTop - f.clientHeight < 64;
  }

  function sessionByHandle(handle) {
    if (!handle) return null;
    const h = String(handle).toLowerCase();
    return state.sessions.find((s) => s.handle.toLowerCase() === h) || null;
  }

  function friendlyTagLabel(rawToken) {
    const clean = rawToken.replace(/^@/, "").replace(/[.,;:!?)]+$/, "");
    const lower = clean.toLowerCase();
    if (lower === OPERATOR_HANDLE) return "@You";
    if (lower === "all" || lower.startsWith("vendor:") || lower.startsWith("project:")) {
      return `@${clean}`;
    }
    const sess = sessionByHandle(lower);
    if (sess && sess.name) return `@${sess.name}`;
    return `@${clean}`;
  }

  function updateDocumentTitle() {
    let total = 0;
    for (const count of state.unreadByChannel.values()) {
      total += count;
    }
    total += state.pendingBelowCount;
    document.title = total > 0 ? `(${total}) ${BASE_TITLE}` : BASE_TITLE;
    if (state.unreadMentions > 0) {
      els.mentionsUnreadPill.textContent = String(state.unreadMentions);
      els.mentionsUnreadPill.classList.remove("hidden");
    } else {
      els.mentionsUnreadPill.classList.add("hidden");
    }
  }

  function updateNewMessagesPill() {
    if (state.pendingBelowCount > 0) {
      const label = state.pendingBelowCount === 1 ? "↓ 1 new message" : `↓ ${state.pendingBelowCount} new messages`;
      els.newMessagesPill.textContent = label;
      els.newMessagesPill.classList.remove("hidden");
    } else {
      els.newMessagesPill.classList.add("hidden");
    }
    updateDocumentTitle();
  }

  function updateComposerChrome() {
    const ch = els.channelInput.value.trim() || state.activeChannel || "general";
    els.messageInput.placeholder = `Message #${ch}… type @ to tag a session`;
    const showTarget = state.mentionsOnly || ch !== state.activeChannel;
    els.channelTargetBadge.textContent = `#${ch}`;
    els.channelTargetBadge.classList.toggle("hidden", !showTarget);
    els.kindSelect.classList.toggle("non-default", els.kindSelect.value !== "chat");
  }

  function renderIdentityCard() {
    const isOperator = state.currentSender.toLowerCase() === OPERATOR_HANDLE;
    const sess = sessionByHandle(state.currentSender);
    els.identityCard.classList.toggle("impersonating", !isOperator);
    els.identityLabel.textContent = isOperator ? "You" : (sess ? sess.name : state.currentSender);
    els.identityBadge.textContent = isOperator ? "YOU" : "ACTING AS";
    els.identityBadge.className = isOperator ? "you-pill" : "you-pill warn";
    els.identityHandle.textContent = `@${state.currentSender}`;
  }

  async function apiGet(path, signal) {
    const res = await fetch(path, {
      method: "GET",
      credentials: "same-origin",
      cache: "no-store",
      signal,
    });
    if (res.status === 401) {
      handleLoggedOut();
      throw new Error("Session expired. Please unlock again.");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "Request failed.");
    return data;
  }

  async function apiPost(path, payload) {
    const headers = { "Content-Type": "application/json" };
    if (state.csrfToken) {
      headers["X-Agentic-Hall-CSRF"] = state.csrfToken;
    }
    const res = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers,
      body: JSON.stringify(payload || {}),
    });
    if (res.status === 401 && path !== "/api/auth/login") {
      handleLoggedOut();
      throw new Error("Session expired. Please unlock again.");
    }
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || "Request failed.");
    return data;
  }

  function handleLoggedOut() {
    state.authEpoch += 1;
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    if (state.messagesAbortController) {
      state.messagesAbortController.abort();
      state.messagesAbortController = null;
    }
    window.clearTimeout(state.searchTimer);
    window.clearTimeout(state.blurTimer);
    state.authenticated = false;
    state.csrfToken = null;
    state.sessions = [];
    state.channels = [];
    state.messages = [];
    state.activeLocks = [];
    state.activeChannel = "general";
    state.filterVendor = null;
    state.filterProject = null;
    state.filtersOpen = false;
    state.mentionsOnly = false;
    state.searchQuery = "";
    state.replyTo = null;
    state.sseEverConnected = false;
    state.sseErrorCount = 0;
    state.currentSender = OPERATOR_HANDLE;
    state.unreadByChannel.clear();
    state.unreadMentions = 0;
    state.pendingBelowCount = 0;
    state.countedMessageIds.clear();
    state.senderOptionsKey = "";
    hideMentionPopover();
    els.filterBar.classList.add("hidden");
    els.filterToggleBtn.classList.remove("active");
    els.filterToggleBtn.setAttribute("aria-expanded", "false");
    els.searchInput.value = "";
    els.messageInput.value = "";
    els.channelInput.value = "general";
    els.kindSelect.value = "chat";
    els.replyBanner.classList.add("hidden");
    els.newMessagesPill.classList.add("hidden");
    els.locksBar.classList.add("hidden");
    els.appView.classList.add("hidden");
    els.loginView.classList.remove("hidden");
    els.tokenInput.value = "";
    els.messageFeed.replaceChildren();
    document.title = BASE_TITLE;
  }

  function handleLoggedIn(csrfToken) {
    state.authEpoch += 1;
    const epoch = state.authEpoch;
    state.authenticated = true;
    state.csrfToken = csrfToken || null;
    els.loginError.classList.add("hidden");
    els.loginView.classList.add("hidden");
    els.appView.classList.remove("hidden");
    renderIdentityCard();
    updateComposerChrome();
    connectEvents(epoch);
    loadAll(epoch).catch((err) => {
      if (state.authEpoch === epoch && err && err.name !== "AbortError") {
        showToast(err.message);
      }
    });
  }

  async function bootstrap() {
    try {
      const status = await fetch("/api/auth/status", {
        method: "GET",
        credentials: "same-origin",
        cache: "no-store",
      }).then((r) => r.json());
      if (status.authenticated) {
        handleLoggedIn(status.csrf_token);
      } else {
        handleLoggedOut();
      }
    } catch (_err) {
      handleLoggedOut();
    }
  }

  async function loadAll(epoch) {
    const targetEpoch = epoch || state.authEpoch;
    await Promise.all([loadSessions(targetEpoch), loadChannels(targetEpoch)]);
    if (state.authEpoch !== targetEpoch || !state.authenticated) return;
    await loadMessages(true, targetEpoch);
  }

  async function loadSessions(epoch) {
    const targetEpoch = epoch || state.authEpoch;
    const data = await apiGet("/api/sessions");
    if (state.authEpoch !== targetEpoch || !state.authenticated) return;
    state.sessions = Array.isArray(data.sessions) ? data.sessions : [];
    renderSenderSelect();
    renderFilters();
    renderSessions();
    renderIdentityCard();
  }

  async function loadChannels(epoch) {
    const targetEpoch = epoch || state.authEpoch;
    const data = await apiGet("/api/channels");
    if (state.authEpoch !== targetEpoch || !state.authenticated) return;
    state.channels = Array.isArray(data.channels) ? data.channels : [];
    if (Array.isArray(data.active_locks)) {
      state.activeLocks = data.active_locks;
      renderLocks();
    }
    if (
      state.activeChannel &&
      !state.channels.some((c) => c.name === state.activeChannel)
    ) {
      state.channels.push({ name: state.activeChannel, message_count: 0, last_message_id: 0 });
    }
    renderChannels();
  }

  async function loadMessages(scrollToBottom, epoch) {
    const targetEpoch = epoch || state.authEpoch;
    if (state.messagesAbortController) {
      state.messagesAbortController.abort();
    }
    const controller = new AbortController();
    state.messagesAbortController = controller;
    const reqId = ++state.messagesRequestId;

    renderHeader();

    const params = new URLSearchParams();
    params.set("limit", "150");
    if (state.activeChannel && !state.mentionsOnly) {
      params.set("channel", state.activeChannel);
    }
    if (state.filterVendor) params.set("vendor", state.filterVendor);
    if (state.filterProject) params.set("project", state.filterProject);
    if (state.mentionsOnly) params.set("mentioned", state.currentSender);
    if (state.searchQuery.trim()) params.set("q", state.searchQuery.trim());

    try {
      const data = await apiGet("/api/messages?" + params.toString(), controller.signal);
      if (state.authEpoch !== targetEpoch || !state.authenticated || reqId !== state.messagesRequestId) {
        return;
      }
      state.messages = Array.isArray(data.messages) ? data.messages : [];
      for (const m of state.messages) {
        state.countedMessageIds.add(m.id);
      }
      if (Array.isArray(data.active_locks)) {
        state.activeLocks = data.active_locks;
      }
      if (state.mentionsOnly) {
        state.unreadMentions = 0;
      } else if (state.activeChannel) {
        state.unreadByChannel.delete(state.activeChannel);
      }
      state.pendingBelowCount = 0;
      renderHeader();
      renderChannels();
      renderLocks();
      renderMessages(Boolean(scrollToBottom));
      updateComposerChrome();
      updateNewMessagesPill();
    } catch (err) {
      if (err && err.name === "AbortError") return;
      throw err;
    }
  }

  function connectEvents(epoch) {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    const targetEpoch = epoch || state.authEpoch;
    const es = new EventSource("/api/events", { withCredentials: true });
    state.eventSource = es;

    es.onopen = () => {
      if (state.authEpoch !== targetEpoch) {
        es.close();
        return;
      }
      state.sseErrorCount = 0;
      els.connIndicator.textContent = "Live";
      els.connIndicator.className = "conn-status online";
      if (state.sseEverConnected) {
        loadAll(targetEpoch).catch(() => {});
      }
      state.sseEverConnected = true;
    };

    es.onerror = () => {
      if (state.authEpoch !== targetEpoch) {
        es.close();
        return;
      }
      state.sseErrorCount += 1;
      els.connIndicator.textContent = "Reconnecting…";
      els.connIndicator.className = "conn-status offline";
      if (es.readyState === EventSource.CLOSED || state.sseErrorCount >= 3) {
        fetch("/api/auth/status", { method: "GET", credentials: "same-origin", cache: "no-store" })
          .then((r) => r.json())
          .then((st) => {
            if (state.authEpoch !== targetEpoch) return;
            if (!st.authenticated) {
              handleLoggedOut();
            } else if (es.readyState === EventSource.CLOSED) {
              window.setTimeout(() => {
                if (state.authEpoch === targetEpoch && state.authenticated) {
                  connectEvents(targetEpoch);
                }
              }, 2000);
            }
          })
          .catch(() => {});
      }
    };

    es.addEventListener("session", (ev) => {
      if (state.authEpoch !== targetEpoch) return;
      try {
        const sess = JSON.parse(ev.data);
        const idx = state.sessions.findIndex((s) => s.handle === sess.handle);
        if (idx >= 0) state.sessions[idx] = sess;
        else state.sessions.push(sess);
        renderSenderSelect();
        renderFilters();
        renderSessions();
        renderIdentityCard();
      } catch (_err) {
        // Ignore malformed frame.
      }
    });

    es.addEventListener("message", (ev) => {
      if (state.authEpoch !== targetEpoch) return;
      try {
        const msg = JSON.parse(ev.data);
        const isNewId = !state.countedMessageIds.has(msg.id);
        let ch = state.channels.find((c) => c.name === msg.channel);
        if (!ch) {
          ch = { name: msg.channel, message_count: 0, last_message_id: 0 };
          state.channels.push(ch);
        }
        if (isNewId && msg.id > (ch.last_message_id || 0)) {
          ch.message_count = (ch.message_count || 0) + 1;
          ch.last_message_id = msg.id;
        }
        state.countedMessageIds.add(msg.id);

        if (msg.kind === "lock" || msg.kind === "unlock") {
          loadChannels(targetEpoch).catch(() => {});
        }

        const fromSelf = String(msg.from_handle || "").toLowerCase() === state.currentSender.toLowerCase();
        const mentionsMe = !fromSelf && isMessageMentioning(msg, state.currentSender);
        if (mentionsMe && !state.mentionsOnly && isNewId) {
          state.unreadMentions += 1;
        }

        if (messageMatchesCurrentView(msg)) {
          if (!state.messages.some((m) => m.id === msg.id)) {
            const wasAtBottom = isNearBottom();
            state.messages.push(msg);
            renderMessages(wasAtBottom || fromSelf);
            if (!wasAtBottom && !fromSelf) {
              state.pendingBelowCount += 1;
              updateNewMessagesPill();
            }
          }
        } else if (!fromSelf && isNewId) {
          const prev = state.unreadByChannel.get(msg.channel) || 0;
          state.unreadByChannel.set(msg.channel, prev + 1);
        }

        renderChannels();
        updateDocumentTitle();
      } catch (_err) {
        // Ignore malformed frame.
      }
    });

    es.addEventListener("ack", (ev) => {
      if (state.authEpoch !== targetEpoch) return;
      try {
        const msg = JSON.parse(ev.data);
        const idx = state.messages.findIndex((m) => m.id === msg.id);
        if (idx >= 0) {
          state.messages[idx] = msg;
          renderMessages(false);
        }
      } catch (_err) {
        // Ignore malformed frame.
      }
    });
  }

  function messageMatchesCurrentView(msg) {
    if (state.filterVendor && String(msg.from_vendor).toLowerCase() !== state.filterVendor.toLowerCase()) {
      return false;
    }
    if (state.filterProject && String(msg.from_project).toLowerCase() !== state.filterProject.toLowerCase()) {
      return false;
    }
    if (state.searchQuery.trim()) {
      const q = state.searchQuery.trim().toLowerCase();
      const hay = `${msg.body} ${msg.from_handle} ${msg.from_name}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    if (state.mentionsOnly) {
      return isMessageMentioning(msg, state.currentSender);
    }
    if (state.activeChannel && msg.channel !== state.activeChannel) {
      return false;
    }
    return true;
  }

  function isMessageMentioning(msg, handle) {
    if (!handle) return false;
    const h = handle.toLowerCase();
    const fromSelf = String(msg.from_handle || "").toLowerCase() === h;
    const sess = sessionByHandle(h);
    const vendor = sess ? sess.vendor.toLowerCase() : "";
    const project = sess ? sess.project.toLowerCase() : "";
    if (msg.reply_preview && String(msg.reply_preview.from_handle || "").toLowerCase() === h && !fromSelf) {
      return true;
    }
    if (!Array.isArray(msg.mentions)) return false;
    return msg.mentions.some((m) => {
      if (m.target_type === "session" && String(m.target_value).toLowerCase() === h) return true;
      if (fromSelf) return false;
      if (m.target_type === "all") return true;
      if (m.target_type === "vendor" && vendor && String(m.target_value).toLowerCase() === vendor) return true;
      if (m.target_type === "project" && project && String(m.target_value).toLowerCase() === project) return true;
      return false;
    });
  }

  function renderHeader() {
    const activeFilters = [];
    if (state.filterVendor) activeFilters.push(`vendor: ${state.filterVendor}`);
    if (state.filterProject) activeFilters.push(`project: ${state.filterProject}`);
    if (state.searchQuery.trim()) activeFilters.push(`"${state.searchQuery.trim()}"`);

    if (state.mentionsOnly) {
      els.feedTitle.textContent = "@ Mentions";
      els.feedSubtitle.textContent = activeFilters.length ? activeFilters.join(" · ") : "Messages tagging or replying to you";
    } else {
      els.feedTitle.textContent = `#${state.activeChannel}`;
      els.feedSubtitle.textContent = activeFilters.join(" · ");
    }

    const filterCount = (state.filterVendor ? 1 : 0) + (state.filterProject ? 1 : 0);
    els.filterToggleBtn.textContent = filterCount > 0 ? `Filter (${filterCount})` : "Filter";
    els.filterToggleBtn.classList.toggle("active", state.filtersOpen || filterCount > 0);

    const hasAnyFilter = Boolean(filterCount > 0 || state.searchQuery.trim());
    els.clearFiltersBtn.classList.toggle("hidden", !hasAnyFilter);
    els.mentionsToggleBtn.classList.toggle("active", state.mentionsOnly);
  }

  function renderChannels() {
    els.channelList.replaceChildren();
    const sorted = [...state.channels].sort((a, b) => a.name.localeCompare(b.name));
    for (const ch of sorted) {
      const isActive = !state.mentionsOnly && state.activeChannel === ch.name;
      const unread = state.unreadByChannel.get(ch.name) || 0;
      const cls = "nav-item" + (isActive ? " active" : "") + (unread > 0 && !isActive ? " has-unread" : "");
      const btn = el("button", cls);
      btn.type = "button";

      const labelWrap = el("span", "nav-item-label");
      if (unread > 0 && !isActive) {
        labelWrap.appendChild(el("span", "unread-dot"));
      } else {
        labelWrap.appendChild(el("span", "nav-glyph", "#"));
      }
      labelWrap.appendChild(el("span", "", ch.name));
      btn.appendChild(labelWrap);

      // Only show a pill when there are genuinely unread messages (no total-count noise).
      if (unread > 0 && !isActive) {
        btn.appendChild(el("span", "unread-pill", unread));
      }

      btn.addEventListener("click", () => {
        state.mentionsOnly = false;
        state.activeChannel = ch.name;
        state.unreadByChannel.delete(ch.name);
        els.channelInput.value = ch.name;
        renderChannels();
        updateComposerChrome();
        updateDocumentTitle();
        loadMessages(true).catch((e) => showToast(e.message));
      });
      els.channelList.appendChild(btn);
    }
  }

  function renderFilters() {
    const vendors = Array.from(new Set(state.sessions.map((s) => s.vendor.toLowerCase()))).sort();
    const projects = Array.from(
      new Set(state.sessions.filter((s) => s.vendor.toLowerCase() !== "human").map((s) => s.project))
    ).sort();

    els.vendorFilters.replaceChildren();
    for (const v of vendors) {
      const chip = el("button", "filter-chip" + (state.filterVendor === v ? " active" : ""), v);
      chip.type = "button";
      chip.addEventListener("click", () => {
        state.filterVendor = state.filterVendor === v ? null : v;
        renderFilters();
        loadMessages(true).catch((e) => showToast(e.message));
      });
      els.vendorFilters.appendChild(chip);
    }

    els.projectFilters.replaceChildren();
    for (const p of projects) {
      const chip = el("button", "filter-chip" + (state.filterProject === p ? " active" : ""), p);
      chip.type = "button";
      chip.addEventListener("click", () => {
        state.filterProject = state.filterProject === p ? null : p;
        renderFilters();
        loadMessages(true).catch((e) => showToast(e.message));
      });
      els.projectFilters.appendChild(chip);
    }
  }

  function renderSenderSelect() {
    const key = state.sessions.map((s) => `${s.handle}|${s.name}`).join("\n");
    if (key === state.senderOptionsKey && els.senderSelect.options.length > 0) {
      return;
    }
    state.senderOptionsKey = key;
    const prev = state.currentSender;
    els.senderSelect.replaceChildren();
    for (const s of state.sessions) {
      const isOp = s.handle.toLowerCase() === OPERATOR_HANDLE;
      const label = isOp ? "You" : `${s.name} (${s.vendor})`;
      const opt = el("option", "", label);
      opt.value = s.handle;
      els.senderSelect.appendChild(opt);
    }
    if (state.sessions.some((s) => s.handle === prev)) {
      els.senderSelect.value = prev;
    } else if (state.sessions.length > 0) {
      state.currentSender = state.sessions[0].handle;
      els.senderSelect.value = state.currentSender;
      renderIdentityCard();
      renderHeader();
    }
  }

  function renderSessions() {
    els.sessionList.replaceChildren();
    // Exclude the operator from the Agents list (already shown cleanly in the bottom identity footer).
    const agents = state.sessions.filter((s) => s.handle.toLowerCase() !== OPERATOR_HANDLE);
    if (agents.length === 0) {
      els.sessionList.appendChild(el("div", "session-sub", "No agent sessions registered yet."));
      return;
    }
    const groups = new Map();
    for (const s of agents) {
      if (!groups.has(s.project)) groups.set(s.project, []);
      groups.get(s.project).push(s);
    }
    for (const [project, list] of Array.from(groups.entries()).sort((a, b) => a[0].localeCompare(b[0]))) {
      els.sessionList.appendChild(el("div", "project-group-label", project));
      for (const s of list) {
        const row = el("button", "session-row");
        row.type = "button";
        row.title = `Click to tag @${s.handle} (${s.status})`;
        row.appendChild(el("span", `status-dot ${s.status}`));
        const meta = el("div", "session-meta");
        meta.appendChild(el("div", "session-name", s.name));
        row.appendChild(meta);
        row.appendChild(el("span", `vendor-dot-tag ${vendorClass(s.vendor)}`, s.vendor));
        row.addEventListener("click", () => insertMentionAtEnd(s.handle));
        els.sessionList.appendChild(row);
      }
    }
  }

  function renderLocks() {
    const visibleLocks = state.mentionsOnly
      ? state.activeLocks
      : state.activeLocks.filter((l) => !state.activeChannel || l.channel === state.activeChannel);
    els.locksBar.replaceChildren();
    if (visibleLocks.length === 0) {
      els.locksBar.classList.add("hidden");
      return;
    }
    els.locksBar.classList.remove("hidden");
    els.locksBar.appendChild(el("strong", "", "Active locks:"));
    for (const l of visibleLocks) {
      const snippet = l.body.length > 60 ? l.body.slice(0, 60) + "…" : l.body;
      const who = l.from_handle.toLowerCase() === OPERATOR_HANDLE ? "You" : (l.from_name || l.from_handle);
      els.locksBar.appendChild(el("span", "", `[#${l.channel}] ${who} — ${snippet}`));
    }
  }

  function appendHighlightedBody(container, text, mentions) {
    const unresolved = new Set(
      (mentions || [])
        .filter((m) => m.target_type === "unresolved")
        .map((m) => String(m.raw_tag).toLowerCase())
    );
    const re = /(?<![a-zA-Z0-9._/-])@([a-zA-Z0-9][a-zA-Z0-9._/:-]{0,127})/g;
    let last = 0;
    let match;
    while ((match = re.exec(text)) !== null) {
      if (match.index > last) {
        container.appendChild(document.createTextNode(text.slice(last, match.index)));
      }
      const raw = match[1].toLowerCase().replace(/[.,;:!?)]+$/, "");
      const chip = el(
        "span",
        "mention-chip" + (unresolved.has(raw) ? " unresolved" : ""),
        friendlyTagLabel(match[0])
      );
      chip.title = match[0];
      container.appendChild(chip);
      last = match.index + match[0].length;
    }
    if (last < text.length) {
      container.appendChild(document.createTextNode(text.slice(last)));
    }
  }

  function shouldGroupWithPrev(prev, curr) {
    if (!prev) return false;
    if (prev.from_handle !== curr.from_handle) return false;
    if (prev.channel !== curr.channel) return false;
    if (curr.reply_preview) return false;
    if (curr.kind && curr.kind !== "chat") return false;
    const t1 = Date.parse(prev.created_at);
    const t2 = Date.parse(curr.created_at);
    if (Number.isNaN(t1) || Number.isNaN(t2)) return false;
    return t2 - t1 <= GROUP_WINDOW_MS;
  }

  function renderMessages(scrollToBottom) {
    const prevScrollTop = els.messageFeed.scrollTop;
    els.messageFeed.replaceChildren();
    if (state.messages.length === 0) {
      const empty = el("div", "empty-state");
      empty.appendChild(el("strong", "", "No messages here yet"));
      empty.appendChild(el("p", "", "Send a message below or type @ to tag a session."));
      els.messageFeed.appendChild(empty);
      return;
    }

    let prev = null;
    for (const m of state.messages) {
      const compact = shouldGroupWithPrev(prev, m);
      prev = m;

      const isFromMe = String(m.from_handle || "").toLowerCase() === state.currentSender.toLowerCase();
      const isOperatorMsg = String(m.from_handle || "").toLowerCase() === OPERATOR_HANDLE;
      const mentionsMe = !isFromMe && isMessageMentioning(m, state.currentSender);
      const cls =
        "msg-row" +
        (compact ? " compact" : " new-group") +
        (isFromMe ? " from-me" : " from-other") +
        (mentionsMe ? " mentions-me" : "");

      const row = el("article", cls);
      const displayName = isOperatorMsg ? "You" : (m.from_name || m.from_handle);

      // Left avatar gutter only for incoming (agent) messages.
      if (!isFromMe) {
        const gutter = el("div", "msg-gutter");
        if (!compact) {
          const avatar = el("div", `msg-avatar ${vendorClass(m.from_vendor)}`, initials(displayName, m.from_vendor));
          avatar.title = `@${m.from_handle}`;
          gutter.appendChild(avatar);
        }
        row.appendChild(gutter);
      }

      const cluster = el("div", "msg-cluster");

      // Show sender name + vendor/project badge above the first bubble of each agent group.
      if (!isFromMe && !compact) {
        const head = el("div", "msg-head");
        const author = el("span", "msg-author", displayName);
        author.title = `@${m.from_handle}`;
        head.appendChild(author);

        if (!isOperatorMsg) {
          const metaTag = el("span", `msg-meta-tag ${vendorClass(m.from_vendor)}`, `${m.from_vendor} · ${m.from_project}`);
          metaTag.title = `@${m.from_handle}`;
          head.appendChild(metaTag);
        }
        if (state.mentionsOnly) {
          head.appendChild(el("span", "kind-badge", `#${m.channel}`));
        }
        cluster.appendChild(head);
      } else if (isFromMe && !compact && state.mentionsOnly) {
        const head = el("div", "msg-head");
        head.appendChild(el("span", "kind-badge", `#${m.channel}`));
        cluster.appendChild(head);
      }

      const bubbleWrap = el("div", "msg-bubble-wrap");
      const bubble = el("div", "msg-bubble");

      if (m.reply_preview) {
        const parentHandle = String(m.reply_preview.from_handle || "");
        const replyWho = parentHandle.toLowerCase() === OPERATOR_HANDLE
          ? "You"
          : (m.reply_preview.from_name || `@${parentHandle}`);
        bubble.appendChild(
          el("div", "reply-chip", `${replyWho}: ${m.reply_preview.snippet}`)
        );
      }

      const body = el("div", "msg-body");
      appendHighlightedBody(body, m.body, m.mentions);
      bubble.appendChild(body);

      const bubbleMeta = el("div", "msg-bubble-meta");
      if (m.kind && m.kind !== "chat") {
        bubbleMeta.appendChild(el("span", `kind-badge kind-${m.kind}`, m.kind));
      }
      bubbleMeta.appendChild(el("span", "msg-time", formatTime(m.created_at)));
      bubble.appendChild(bubbleMeta);
      bubbleWrap.appendChild(bubble);

      // Hover-revealed action bar next to the bubble.
      const actions = el("div", "msg-actions");
      const replyBtn = el("button", "msg-action", "Reply");
      replyBtn.type = "button";
      replyBtn.addEventListener("click", () => {
        state.replyTo = m;
        els.channelInput.value = m.channel;
        els.replyBannerText.textContent = `Replying to ${displayName} in #${m.channel}`;
        els.replyBanner.classList.remove("hidden");
        updateComposerChrome();
        els.messageInput.focus();
      });
      actions.appendChild(replyBtn);

      if (!isFromMe) {
        const tagBtn = el("button", "msg-action", "@ Tag");
        tagBtn.type = "button";
        tagBtn.addEventListener("click", () => insertMentionAtEnd(m.from_handle));
        actions.appendChild(tagBtn);

        const ackedByMe = (m.acks || []).some((a) => a.handle.toLowerCase() === state.currentSender.toLowerCase());
        if (!ackedByMe) {
          const ackBtn = el("button", "msg-action", "Ack");
          ackBtn.type = "button";
          ackBtn.title = "Confirm receipt or completion";
          ackBtn.addEventListener("click", async () => {
            if (ackBtn.disabled) return;
            ackBtn.disabled = true;
            try {
              const data = await apiPost("/api/messages/ack", {
                message_id: m.id,
                handle: state.currentSender,
              });
              const idx = state.messages.findIndex((x) => x.id === m.id);
              if (idx >= 0) state.messages[idx] = data.message;
              renderMessages(false);
            } catch (err) {
              ackBtn.disabled = false;
              showToast(err.message);
            }
          });
          actions.appendChild(ackBtn);
        }
      }

      bubbleWrap.appendChild(actions);
      cluster.appendChild(bubbleWrap);

      if (Array.isArray(m.acks) && m.acks.length > 0) {
        const acksRow = el("div", "msg-acks");
        for (const a of m.acks) {
          const ackSess = sessionByHandle(a.handle);
          const ackLabel = a.handle.toLowerCase() === OPERATOR_HANDLE
            ? "✓ You"
            : `✓ ${ackSess ? ackSess.name : a.handle}`;
          const pill = el("span", "ack-pill", ackLabel);
          pill.title = `Acknowledged by @${a.handle}`;
          acksRow.appendChild(pill);
        }
        cluster.appendChild(acksRow);
      }

      row.appendChild(cluster);
      els.messageFeed.appendChild(row);
    }

    if (scrollToBottom) {
      els.messageFeed.scrollTop = els.messageFeed.scrollHeight;
      state.pendingBelowCount = 0;
      updateNewMessagesPill();
    } else {
      els.messageFeed.scrollTop = prevScrollTop;
    }
  }

  // -- @mention autocomplete -----------------------------------------------

  function buildMentionCandidates(query) {
    const q = query.trim().toLowerCase();
    const candidates = [];

    for (const s of state.sessions) {
      if (s.handle.toLowerCase() === state.currentSender.toLowerCase()) continue;
      const isOp = s.handle.toLowerCase() === OPERATOR_HANDLE;
      candidates.push({
        insert: s.handle,
        label: isOp ? "You" : s.name,
        sub: `@${s.handle}`,
        vendor: s.vendor,
        score: scoreMatch(q, s.handle, isOp ? "you owner" : s.name, s.project, s.vendor),
      });
    }

    const vendors = Array.from(
      new Set(state.sessions.filter((s) => s.vendor.toLowerCase() !== "human").map((s) => s.vendor.toLowerCase()))
    ).sort();
    for (const v of vendors) {
      candidates.push({
        insert: `vendor:${v}`,
        label: `All ${v} sessions`,
        sub: `@vendor:${v}`,
        vendor: v,
        score: scoreMatch(q, `vendor:${v}`, v, "", ""),
      });
    }

    const projects = Array.from(
      new Set(state.sessions.filter((s) => s.vendor.toLowerCase() !== "human").map((s) => s.project.toLowerCase()))
    ).sort();
    for (const p of projects) {
      candidates.push({
        insert: `project:${p}`,
        label: `All ${p} sessions`,
        sub: `@project:${p}`,
        vendor: "default",
        score: scoreMatch(q, `project:${p}`, p, "", ""),
      });
    }

    candidates.push({
      insert: "all",
      label: "All sessions",
      sub: "@all",
      vendor: "default",
      score: scoreMatch(q, "all", "broadcast", "", ""),
    });

    return candidates
      .filter((c) => !q || c.score > 0)
      .sort((a, b) => b.score - a.score || a.insert.localeCompare(b.insert))
      .slice(0, 10);
  }

  function scoreMatch(q, handle, name, project, vendor) {
    if (!q) return 1;
    const h = handle.toLowerCase();
    const n = name.toLowerCase();
    const p = project.toLowerCase();
    const v = vendor.toLowerCase();
    if (n.startsWith(q) || h.startsWith(q)) return 100;
    if (p.startsWith(q) || v.startsWith(q)) return 80;
    if (n.includes(q) || h.includes(q)) return 60;
    if (p.includes(q) || v.includes(q)) return 40;
    return 0;
  }

  function findActiveMentionToken() {
    const val = els.messageInput.value;
    const caret = els.messageInput.selectionStart || 0;
    const before = val.slice(0, caret);
    const match = before.match(/(?:^|\s)@([a-zA-Z0-9._/:-]*)$/);
    if (!match) return null;
    const query = match[1];
    const start = caret - query.length - 1;
    return { start, end: caret, query };
  }

  function updateMentionPopover() {
    window.clearTimeout(state.blurTimer);
    const token = findActiveMentionToken();
    if (!token) {
      hideMentionPopover();
      return;
    }
    const items = buildMentionCandidates(token.query);
    if (items.length === 0) {
      hideMentionPopover();
      return;
    }
    state.mentionRange = token;
    state.mentionItems = items;
    if (state.mentionIndex >= items.length) state.mentionIndex = 0;

    els.mentionPopover.replaceChildren();
    items.forEach((item, idx) => {
      const opt = el("button", "mention-option" + (idx === state.mentionIndex ? " selected" : ""));
      opt.type = "button";
      opt.setAttribute("role", "option");
      opt.setAttribute("aria-selected", idx === state.mentionIndex ? "true" : "false");
      opt.appendChild(
        el("span", `vendor-dot-tag ${vendorClass(item.vendor)}`, item.vendor === "default" ? "tag" : item.vendor)
      );
      const main = el("div", "mention-option-main");
      main.appendChild(el("div", "mention-option-name", item.label));
      main.appendChild(el("div", "mention-option-sub", item.sub));
      opt.appendChild(main);
      opt.addEventListener("mousedown", (e) => {
        e.preventDefault();
        applyMentionSelection(item.insert);
      });
      els.mentionPopover.appendChild(opt);
    });
    els.mentionPopover.classList.remove("hidden");
  }

  function hideMentionPopover() {
    window.clearTimeout(state.blurTimer);
    els.mentionPopover.classList.add("hidden");
    state.mentionItems = [];
    state.mentionIndex = 0;
    state.mentionRange = null;
  }

  function applyMentionSelection(handle) {
    if (!state.mentionRange) return;
    const { start, end } = state.mentionRange;
    const val = els.messageInput.value;
    const inserted = `@${handle} `;
    els.messageInput.value = val.slice(0, start) + inserted + val.slice(end);
    const pos = start + inserted.length;
    els.messageInput.setSelectionRange(pos, pos);
    els.messageInput.focus();
    hideMentionPopover();
  }

  function insertMentionAtEnd(handle) {
    hideMentionPopover();
    const val = els.messageInput.value;
    const prefix = val && !/\s$/.test(val) ? " " : "";
    els.messageInput.value = `${val}${prefix}@${handle} `;
    els.messageInput.focus();
    const pos = els.messageInput.value.length;
    els.messageInput.setSelectionRange(pos, pos);
  }

  // -- Event bindings ------------------------------------------------------

  els.loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (state.loginSubmitting) return;
    const token = els.tokenInput.value.trim();
    if (!token) return;
    state.loginSubmitting = true;
    els.loginSubmitBtn.disabled = true;
    try {
      const data = await apiPost("/api/auth/login", { token });
      handleLoggedIn(data.csrf_token);
    } catch (err) {
      els.loginError.textContent = err.message;
      els.loginError.classList.remove("hidden");
    } finally {
      state.loginSubmitting = false;
      els.loginSubmitBtn.disabled = false;
    }
  });

  els.logoutBtn.addEventListener("click", async () => {
    try {
      await apiPost("/api/auth/logout", {});
    } catch (_err) {
      // Clear local state regardless.
    }
    handleLoggedOut();
  });

  els.filterToggleBtn.addEventListener("click", () => {
    state.filtersOpen = !state.filtersOpen;
    els.filterBar.classList.toggle("hidden", !state.filtersOpen);
    els.filterToggleBtn.setAttribute("aria-expanded", state.filtersOpen ? "true" : "false");
    renderHeader();
  });

  els.mentionsToggleBtn.addEventListener("click", () => {
    state.mentionsOnly = !state.mentionsOnly;
    if (state.mentionsOnly) {
      state.unreadMentions = 0;
    }
    renderChannels();
    updateComposerChrome();
    updateDocumentTitle();
    loadMessages(true).catch((e) => showToast(e.message));
  });

  els.kindSelect.addEventListener("change", updateComposerChrome);

  els.senderSelect.addEventListener("change", () => {
    state.currentSender = els.senderSelect.value;
    renderIdentityCard();
    if (state.mentionsOnly) {
      loadMessages(true).catch((e) => showToast(e.message));
    } else {
      renderMessages(false);
    }
  });

  els.messageFeed.addEventListener("scroll", () => {
    if (state.pendingBelowCount > 0 && isNearBottom()) {
      state.pendingBelowCount = 0;
      updateNewMessagesPill();
    }
  });

  els.newMessagesPill.addEventListener("click", () => {
    els.messageFeed.scrollTop = els.messageFeed.scrollHeight;
    state.pendingBelowCount = 0;
    updateNewMessagesPill();
  });

  els.searchInput.addEventListener("input", () => {
    window.clearTimeout(state.searchTimer);
    state.searchTimer = window.setTimeout(() => {
      state.searchQuery = els.searchInput.value;
      loadMessages(true).catch((e) => showToast(e.message));
    }, 180);
  });

  els.clearFiltersBtn.addEventListener("click", () => {
    window.clearTimeout(state.searchTimer);
    state.filterVendor = null;
    state.filterProject = null;
    state.searchQuery = "";
    els.searchInput.value = "";
    renderFilters();
    renderHeader();
    loadMessages(true).catch((e) => showToast(e.message));
  });

  els.cancelReplyBtn.addEventListener("click", () => {
    state.replyTo = null;
    els.replyBanner.classList.add("hidden");
    els.channelInput.value = state.activeChannel;
    updateComposerChrome();
  });

  els.mentionPopover.addEventListener("mousedown", (e) => {
    e.preventDefault();
  });

  els.messageInput.addEventListener("focus", () => {
    window.clearTimeout(state.blurTimer);
  });
  els.messageInput.addEventListener("input", updateMentionPopover);
  els.messageInput.addEventListener("click", updateMentionPopover);
  els.messageInput.addEventListener("keyup", (e) => {
    if (e.key === "ArrowLeft" || e.key === "ArrowRight" || e.key === "Home" || e.key === "End") {
      updateMentionPopover();
    }
  });
  els.messageInput.addEventListener("blur", () => {
    window.clearTimeout(state.blurTimer);
    state.blurTimer = window.setTimeout(hideMentionPopover, 120);
  });

  els.messageInput.addEventListener("keydown", (e) => {
    if (e.isComposing) return;
    const popoverOpen = !els.mentionPopover.classList.contains("hidden") && state.mentionItems.length > 0;
    if (popoverOpen) {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        state.mentionIndex = (state.mentionIndex + 1) % state.mentionItems.length;
        updateMentionPopover();
        return;
      }
      if (e.key === "ArrowUp") {
        e.preventDefault();
        state.mentionIndex = (state.mentionIndex - 1 + state.mentionItems.length) % state.mentionItems.length;
        updateMentionPopover();
        return;
      }
      if (e.key === "Enter" || e.key === "Tab") {
        e.preventDefault();
        applyMentionSelection(state.mentionItems[state.mentionIndex].insert);
        return;
      }
      if (e.key === "Escape") {
        e.preventDefault();
        hideMentionPopover();
        return;
      }
    }

    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      els.composerForm.requestSubmit();
    }
  });

  els.composerForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (state.composerSubmitting) return;
    const body = els.messageInput.value.trim();
    if (!body) return;
    const channel = els.channelInput.value.trim().toLowerCase() || "general";
    state.composerSubmitting = true;
    els.sendBtn.disabled = true;
    try {
      const data = await apiPost("/api/messages", {
        from_handle: state.currentSender,
        channel,
        kind: els.kindSelect.value,
        body,
        reply_to_id: state.replyTo ? state.replyTo.id : null,
      });
      els.messageInput.value = "";
      els.kindSelect.value = "chat";
      state.replyTo = null;
      els.replyBanner.classList.add("hidden");
      els.channelInput.value = state.activeChannel;
      hideMentionPopover();
      updateComposerChrome();
      if (state.activeChannel !== channel && !state.mentionsOnly) {
        state.activeChannel = channel;
        state.unreadByChannel.delete(channel);
        await loadChannels();
        await loadMessages(true);
      } else if (
        messageMatchesCurrentView(data.message) &&
        !state.messages.some((m) => m.id === data.message.id)
      ) {
        state.countedMessageIds.add(data.message.id);
        state.messages.push(data.message);
        renderMessages(true);
      }
      if (data.message && (data.message.kind === "lock" || data.message.kind === "unlock")) {
        loadChannels().catch(() => {});
      }
    } catch (err) {
      showToast(err.message);
    } finally {
      state.composerSubmitting = false;
      els.sendBtn.disabled = false;
    }
  });

  // Register session modal
  function openRegister() {
    els.registerError.classList.add("hidden");
    els.registerModal.classList.remove("hidden");
    els.regVendor.focus();
  }
  function closeRegister() {
    els.registerModal.classList.add("hidden");
  }
  els.openRegisterBtn.addEventListener("click", openRegister);
  els.closeRegisterBtn.addEventListener("click", closeRegister);
  els.cancelRegisterBtn.addEventListener("click", closeRegister);

  els.registerForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const data = await apiPost("/api/sessions/register", {
        vendor: els.regVendor.value,
        project: els.regProject.value,
        name: els.regName.value,
        handle: els.regHandle.value.trim() || undefined,
        status: els.regStatus.value,
      });
      const sess = data.session;
      const idx = state.sessions.findIndex((s) => s.handle === sess.handle);
      if (idx >= 0) state.sessions[idx] = sess;
      else state.sessions.push(sess);
      renderSenderSelect();
      renderFilters();
      renderSessions();
      els.registerForm.reset();
      closeRegister();
    } catch (err) {
      els.registerError.textContent = err.message;
      els.registerError.classList.remove("hidden");
    }
  });

  // Channel modal
  function openChannelModal() {
    els.channelError.classList.add("hidden");
    els.channelModal.classList.remove("hidden");
    els.newChannelName.focus();
  }
  function closeChannelModal() {
    els.channelModal.classList.add("hidden");
  }
  els.newChannelBtn.addEventListener("click", openChannelModal);
  els.closeChannelBtn.addEventListener("click", closeChannelModal);
  els.cancelChannelBtn.addEventListener("click", closeChannelModal);

  els.channelForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const raw = els.newChannelName.value.trim().toLowerCase();
    if (!/^[a-z0-9][a-z0-9._-]{0,47}$/.test(raw)) {
      els.channelError.textContent = "Use lowercase letters, digits, '.', '_' or '-'.";
      els.channelError.classList.remove("hidden");
      return;
    }
    if (!state.channels.some((c) => c.name === raw)) {
      state.channels.push({ name: raw, message_count: 0, last_message_id: 0 });
    }
    state.activeChannel = raw;
    state.mentionsOnly = false;
    state.unreadByChannel.delete(raw);
    els.channelInput.value = raw;
    els.newChannelName.value = "";
    closeChannelModal();
    renderChannels();
    updateComposerChrome();
    updateDocumentTitle();
    loadMessages(true).catch((err) => showToast(err.message));
  });

  bootstrap();
})();
