(() => {
  const {
    normalizeChatSettings, loadChatSettings, saveChatSettings, ensurePublicSelection,
    clearMcpServerSelections, readMcpToken, saveMcpToken, clearMcpTokens, mcpServerPayload, buildStreamCustomization,
  } = window.ChatMcpSettings;

  const chatEl = document.getElementById("chat");
  const form = document.getElementById("send-form");
  const input = document.getElementById("message-input");
  const sendStopBtn = document.getElementById("send-stop-btn");
  const clearChatBtn = document.getElementById("clear-chat-btn");
  const settingsBtn = document.getElementById("settings-btn");
  const themeBtn = document.getElementById("theme-btn");
  const searchBtn = document.getElementById("search-btn");
  const exportBtn = document.getElementById("export-btn");
  const searchContainer = document.getElementById("search-container");
  const searchInput = document.getElementById("search-input");
  const searchRoleFilter = document.getElementById("search-role-filter");
  const searchRoleDropdown = document.getElementById("search-role-dropdown");
  const searchRoleFilterToggle = document.getElementById("search-role-filter-toggle");
  const searchRoleFilterLabel = document.getElementById("search-role-filter-label");
  const searchRoleFilterMenu = document.getElementById("search-role-filter-menu");
  const searchRoleFilterOptions = Array.from(document.querySelectorAll(".search-role-filter-option"));
  const searchResults = document.getElementById("search-results");
  const searchPrevBtn = document.getElementById("search-prev-btn");
  const searchNextBtn = document.getElementById("search-next-btn");
  const closeSearchBtn = document.getElementById("close-search-btn");
  const statusEl = document.getElementById("status");
  const sessionIdEl = document.getElementById("session-id");
  const appInfoEl = document.getElementById("app-info");
  const appVersionEl = document.getElementById("app-version");

  // Sidebar elements
  const sidebar = document.getElementById("sidebar");
  const conversationsList = document.getElementById("conversations-list");
  const newConversationBtn = document.getElementById("new-conversation-btn");
  const toggleSidebarBtn = document.getElementById("toggle-sidebar-btn");
  const mobileToggleBtn = document.getElementById("mobile-toggle-sidebar");
  const desktopToggleBtn = document.getElementById("desktop-toggle-sidebar");
  const clearAllConversationsBtn = document.getElementById("clear-all-conversations-btn");

  // Settings elements
  const settingsModal = document.getElementById("settings-modal");
  const settingsCloseBtn = document.getElementById("settings-close-btn");
  const settingsFooterCloseBtn = document.getElementById("settings-footer-close-btn");
  const settingsTabs = Array.from(document.querySelectorAll(".settings-tab"));
  const workspaceInstructionsInput = document.getElementById("workspace-instructions-input");
  const instructionsDisabled = document.getElementById("instructions-disabled");
  const mcpDisabled = document.getElementById("mcp-disabled");
  const instructionsSaveBtn = document.getElementById("instructions-save-btn");
  const instructionsResetBtn = document.getElementById("instructions-reset-btn");
  const settingsExportBtn = document.getElementById("settings-export-btn");
  const settingsImportBtn = document.getElementById("settings-import-btn");
  const settingsImportFile = document.getElementById("settings-import-file");
  const settingsSaveFeedback = document.getElementById("settings-save-feedback");
  const mcpServerNameInput = document.getElementById("mcp-server-name");
  const mcpServerUrlInput = document.getElementById("mcp-server-url");
  const mcpServerTokenInput = document.getElementById("mcp-server-token");
  const mcpPersonal = document.getElementById("mcp-personal");
  const mcpMapping = document.getElementById("mcp-mapping");
  const mcpPresets = document.getElementById("mcp-presets");
  const mcpPresetsList = document.getElementById("mcp-presets-list");
  const mcpServerFormError = document.getElementById("mcp-server-form-error");
  const mcpAddServerBtn = document.getElementById("mcp-add-server-btn");
  const mcpServersList = document.getElementById("mcp-servers-list");
  const mcpActiveToolSelect = document.getElementById("mcp-active-tool-select");
  const mcpActiveToolName = document.getElementById("mcp-active-tool-name");
  const mcpActiveFindToolSelect = document.getElementById("mcp-active-find-tool-select");
  const mcpActiveFindToolName = document.getElementById("mcp-active-find-tool-name");
  const mcpActiveToolError = document.getElementById("mcp-active-tool-error");
  const mcpActiveToolErrorText = document.getElementById("mcp-active-tool-error-text");
  const mcpActiveToolErrorClose = document.getElementById("mcp-active-tool-error-close");

  // Initialize Conversations Manager
  const conversationsManager = new window.ConversationsManager();
  
  // Make conversationsManager available globally for FileViewer
  window.conversationsManager = conversationsManager;

  let convId = ""; // API conversation_id
  let streaming = false;
  let currentAssistantBubble = null;
  let currentEventSource = null;
  let currentSettingsTab = "instructions";
  let settingsFeedbackTimer = null;
  let chatSearchMatches = [];
  let currentChatSearchIndex = -1;
  let chatSearchRefreshTimer = null;
  const messageOriginalHTML = new Map();

  const HISTORY_LIMIT = 500;
  const personalCatalogs = new Map();
  const presetCatalogs = new Map();
  const mcpRefreshes = new Map();
  const presetRefreshes = new Map();
  const defaultChatCapabilities = {
    api_mode: "edt",
    custom_instructions_enabled: false,
    custom_mcp_enabled: false,
    mcp_presets: [],
    custom_instructions_max_length: 4000,
    custom_mcp_max_servers: 10,
    custom_mcp_max_tools_per_server: 100
  };
  let chatCapabilities = { ...defaultChatCapabilities };

  function closeAllTokenTooltips(exceptTooltip = null) {
    document.querySelectorAll(".token-tooltip.visible").forEach((tooltip) => {
      if (tooltip !== exceptTooltip) {
        tooltip.classList.remove("visible");
      }
    });
  }

  document.addEventListener("click", (e) => {
    if (!e.target.closest(".token-btn") && !e.target.closest(".token-tooltip")) {
      closeAllTokenTooltips();
    }
  });

  // ---------------------------------------------------------------------
  // Theme (dark / light)
  //
  // Dark is the default and the app deliberately does NOT follow the OS
  // prefers-color-scheme: everyone was on dark before this feature existed,
  // and silently flipping them to light on update would be a regression.
  // Light is opt-in through the topbar button only.
  //
  // Kept in its own localStorage key rather than inside the chat settings
  // blob: that blob is exported, imported and reset from the settings modal,
  // and the modal itself is hidden when the server disables custom
  // instructions and MCP.
  // ---------------------------------------------------------------------
  const THEME_STORAGE_KEY = "onec_chat_theme";
  const DEFAULT_THEME = "dark";
  const THEMES = ["dark", "light"];
  const THEME_BUTTON_STATE = {
    dark: { icon: "🌙", title: "Тёмная тема — переключить на светлую" },
    light: { icon: "☀", title: "Светлая тема — переключить на тёмную" }
  };
  let currentTheme = DEFAULT_THEME;

  // Mirrors the inline bootstrap script in index.html — keep the two in sync.
  function loadTheme() {
    try {
      const stored = localStorage.getItem(THEME_STORAGE_KEY);
      return THEMES.includes(stored) ? stored : DEFAULT_THEME;
    } catch (e) {
      return DEFAULT_THEME;
    }
  }

  function applyTheme(theme, { rerenderDiagrams = true } = {}) {
    currentTheme = THEMES.includes(theme) ? theme : DEFAULT_THEME;
    document.documentElement.setAttribute("data-theme", currentTheme);

    if (themeBtn) {
      const state = THEME_BUTTON_STATE[currentTheme];
      themeBtn.textContent = state.icon;
      themeBtn.title = state.title;
      themeBtn.setAttribute("aria-label", state.title);
    }

    // Mermaid bakes its palette into the rendered SVG, so it is the one thing
    // that does not follow CSS variables on its own.
    applyMermaidTheme(currentTheme);
    if (rerenderDiagrams) {
      rerenderMermaidDiagrams();
    }
  }

  function initTheme() {
    // The inline script in index.html has already painted the right theme;
    // no diagrams exist yet, so skip the re-render on this first pass.
    applyTheme(loadTheme(), { rerenderDiagrams: false });

    if (themeBtn) {
      themeBtn.addEventListener("click", () => {
        const next = currentTheme === "dark" ? "light" : "dark";
        try {
          localStorage.setItem(THEME_STORAGE_KEY, next);
        } catch (e) {
          console.warn("Failed to persist theme:", e);
        }
        applyTheme(next);
      });
    }
  }

  // Token accumulation for current conversation
  let totalInputTokens = 0;
  let totalOutputTokens = 0;

  function showSettingsFeedback(message) {
    if (!settingsSaveFeedback) return;
    settingsSaveFeedback.textContent = message;
    settingsSaveFeedback.classList.add("visible");
    if (settingsFeedbackTimer) {
      clearTimeout(settingsFeedbackTimer);
    }
    settingsFeedbackTimer = setTimeout(() => {
      settingsSaveFeedback.classList.remove("visible");
      settingsSaveFeedback.textContent = "";
    }, 2200);
  }

  function generateSettingsId(prefix = "srv") {
    return `${prefix}_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
  }

  function isValidMcpServerName(name) {
    return /^[A-Za-z][A-Za-z0-9_-]*$/.test(name || "");
  }

  function getMcpServerNameError(name) {
    if (!name) return "Укажите имя MCP сервера.";
    if (!isValidMcpServerName(name)) {
      return "Имя MCP сервера: только латиница, цифры, _ и -, первый символ — буква.";
    }
    return "";
  }

  function normalizeMcpUrl(url) {
    return String(url || "").trim().replace(/\/+$/, "");
  }

  function findDuplicateMcpServer(settings, { name = "", url = "", excludeId = "" }) {
    const normalizedName = String(name || "").trim().toLowerCase();
    const normalizedUrl = normalizeMcpUrl(url).toLowerCase();
    return (settings.mcpServers || []).find(server => {
      if (server.id === excludeId) return false;
      const serverName = String(server.name || "").trim().toLowerCase();
      const serverUrl = normalizeMcpUrl(server.url).toLowerCase();
      return (normalizedName && serverName === normalizedName) || (normalizedUrl && serverUrl === normalizedUrl);
    }) || null;
  }

  function setMcpFormError(message, field = "") {
    if (!mcpServerFormError) return;
    mcpServerFormError.textContent = message || "";
    mcpServerFormError.hidden = !message;
    mcpServerNameInput.classList.toggle("settings-input-error", !!message && field === "name");
    mcpServerUrlInput.classList.toggle("settings-input-error", !!message && field === "url");
  }

  function setMcpActiveToolError(message) {
    if (!mcpActiveToolError) return;
    if (mcpActiveToolErrorText) {
      mcpActiveToolErrorText.textContent = message || "";
    } else {
      mcpActiveToolError.textContent = message || "";
    }
    mcpActiveToolError.hidden = !message;
  }

  async function loadChatCapabilities() {
    try {
      const response = await fetch("api/config", { cache: "no-store" });
      if (response.ok) {
        const config = await response.json();
        chatCapabilities = { ...chatCapabilities, ...config };

        const appVersion = String(config.app_version || "").trim();
        if (appVersionEl && appVersion) {
          appVersionEl.textContent = `v${appVersion}`;
          appVersionEl.title = `Версия приложения ${appVersion}`;
          if (appInfoEl) {
            appInfoEl.hidden = false;
          }
        }
      }
    } catch (error) {
      console.warn("Failed to load chat capabilities:", error);
    }
  }

  function applySettingsCapabilityState() {
    const instructionsEnabled = !!chatCapabilities.custom_instructions_enabled;
    const mcpEnabled = !!chatCapabilities.custom_mcp_enabled;
    const isPublic = chatCapabilities.api_mode === "public";
    const hasPresets = getMcpPresets().length > 0;
    settingsBtn.hidden = !instructionsEnabled && !mcpEnabled && !hasPresets;
    instructionsDisabled.hidden = instructionsEnabled;
    mcpDisabled.hidden = mcpEnabled;
    mcpPersonal.hidden = !mcpEnabled;
    mcpPresets.hidden = !hasPresets;
    mcpMapping.hidden = isPublic;
    mcpServerTokenInput.disabled = !mcpEnabled;
    workspaceInstructionsInput.disabled = !instructionsEnabled;
    mcpServerNameInput.disabled = !mcpEnabled;
    mcpServerUrlInput.disabled = !mcpEnabled;
    mcpAddServerBtn.disabled = !mcpEnabled;
    mcpActiveToolSelect.disabled = !mcpEnabled;
    mcpActiveFindToolSelect.disabled = !mcpEnabled;
  }

  function openSettingsModal() {
    renderSettingsModal();
    if (chatCapabilities.custom_instructions_enabled) setSettingsTab("instructions");
    else setSettingsTab("mcp");
    settingsModal.classList.remove("hidden");
  }

  function closeSettingsModal() {
    settingsModal.classList.add("hidden");
  }

  function setSettingsTab(tab) {
    currentSettingsTab = tab;
    settingsTabs.forEach(btn => btn.classList.toggle("active", btn.dataset.tab === tab));
    document.getElementById("settings-tab-instructions").classList.toggle("active", tab === "instructions");
    document.getElementById("settings-tab-mcp").classList.toggle("active", tab === "mcp");
    updateSettingsActionHints();
  }

  function updateSettingsActionHints() {
    instructionsSaveBtn.title = "Сохранить настройки";
    settingsExportBtn.title = "Экспортировать все настройки в JSON-файл";
    settingsImportBtn.title = "Импортировать настройки из JSON-файла";
    settingsFooterCloseBtn.title = "Закрыть окно настроек";
    instructionsResetBtn.title = currentSettingsTab === "mcp"
      ? "Сбросить настройки вкладки «MCP сервера»: серверы, инструменты и активные инструменты"
      : "Сбросить настройки вкладки «Инструкции»: инструкции рабочего пространства";
  }

  function saveCurrentSettings() {
    const settings = loadChatSettings();
    settings.workspaceInstructions = workspaceInstructionsInput.value
      .slice(0, chatCapabilities.custom_instructions_max_length || 4000);
    saveChatSettings(settings);
    showSettingsFeedback("Настройки сохранены");
    setStatus("Настройки сохранены");
  }

  function hasUnsavedSettings() {
    const settings = loadChatSettings();
    const currentInstructions = workspaceInstructionsInput.value
      .slice(0, chatCapabilities.custom_instructions_max_length || 4000);
    return currentInstructions !== (settings.workspaceInstructions || "");
  }

  function showUnsavedSettingsDialog() {
    return new Promise(resolve => {
      const overlay = document.createElement("div");
      overlay.className = "settings-confirm-backdrop";

      const dialog = document.createElement("div");
      dialog.className = "settings-confirm-dialog";

      const title = document.createElement("div");
      title.className = "settings-confirm-title";
      title.textContent = "Есть несохраненные изменения";

      const text = document.createElement("div");
      text.className = "settings-confirm-text";
      text.textContent = "Сохранить изменения перед закрытием?";

      const actions = document.createElement("div");
      actions.className = "settings-confirm-actions";

      const yes = document.createElement("button");
      yes.className = "settings-action-primary";
      yes.textContent = "Да";

      const no = document.createElement("button");
      no.className = "settings-action-warn";
      no.textContent = "Нет";

      const cancel = document.createElement("button");
      cancel.className = "settings-action-neutral";
      cancel.textContent = "Отмена";

      const close = value => {
        overlay.remove();
        resolve(value);
      };

      yes.addEventListener("click", () => close("save"));
      no.addEventListener("click", () => close("discard"));
      cancel.addEventListener("click", () => close("cancel"));
      overlay.addEventListener("click", event => {
        if (event.target === overlay) close("cancel");
      });

      actions.append(yes, no, cancel);
      dialog.append(title, text, actions);
      overlay.appendChild(dialog);
      document.body.appendChild(overlay);
      cancel.focus();
    });
  }

  async function requestCloseSettingsModal() {
    if (!hasUnsavedSettings()) {
      closeSettingsModal();
      return;
    }
    const choice = await showUnsavedSettingsDialog();
    if (choice === "save") {
      saveCurrentSettings();
      closeSettingsModal();
    } else if (choice === "discard") {
      renderSettingsModal();
      closeSettingsModal();
    }
  }

  function renderSettingsModal() {
    const settings = loadChatSettings();
    workspaceInstructionsInput.value = settings.workspaceInstructions || "";
    applySettingsCapabilityState();
    renderMcpSettings(settings);
  }

  function renderMcpSettings(settings = loadChatSettings()) {
    if (chatCapabilities.api_mode === "public" && chatCapabilities.custom_mcp_enabled) {
      ensurePublicSelection(settings);
    }
    renderMcpServers(settings);
    renderMcpPresets(settings);
    renderMcpMapping(settings);
  }

  function getMcpPresets() {
    return chatCapabilities.api_mode === "public" && Array.isArray(chatCapabilities.mcp_presets)
      ? chatCapabilities.mcp_presets
      : [];
  }

  function mcpToolCheckbox(tool, checked, onChange, disabled = false) {
    const label = document.createElement("label");
    label.className = "mcp-tool-item";
    const text = tool.unavailable ? tool.name + " (недоступен)" : tool.name;
    label.title = tool.description || text;
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = checked;
    cb.disabled = disabled;
    cb.addEventListener("change", () => onChange(cb.checked));
    label.append(cb, document.createTextNode(" " + text));
    return label;
  }

  function showMcpError(card, message) {
    if (!message) return;
    const error = document.createElement("div");
    error.className = "mcp-server-error";
    error.textContent = message;
    card.appendChild(error);
  }

  function renderMcpPresets(settings) {
    mcpPresetsList.replaceChildren();
    for (const preset of getMcpPresets()) {
      const state = Object.hasOwn(settings.mcpPresetOverrides, preset.id) ? settings.mcpPresetOverrides[preset.id] : {};
      const enabled = state.enabled ?? preset.enabled_by_default;
      function update(change) {
        const latest = loadChatSettings();
        const previous = Object.hasOwn(latest.mcpPresetOverrides, preset.id) ? latest.mcpPresetOverrides[preset.id] : {};
        latest.mcpPresetOverrides = { ...latest.mcpPresetOverrides, [preset.id]: change(previous) };
        saveChatSettings(latest);
        renderMcpPresets(latest);
      }

      const card = document.createElement("div");
      card.className = "mcp-server-card";
      card.dataset.presetId = preset.id;
      const head = document.createElement("label");
      head.className = "mcp-preset-head";
      const serverName = document.createElement("span");
      serverName.className = "mcp-preset-name";
      serverName.textContent = preset.name;
      const status = document.createElement("span");
      status.className = "mcp-preset-status";
      status.textContent = enabled ? "Включён" : "Выключен";
      status.setAttribute("aria-hidden", "true");
      const toggle = document.createElement("input");
      toggle.type = "checkbox";
      toggle.className = "mcp-preset-switch";
      toggle.checked = enabled;
      toggle.setAttribute("role", "switch");
      toggle.addEventListener("change", () => {
        update(previous => ({ ...previous, enabled: toggle.checked }));
      });
      head.append(serverName, status, toggle);
      card.appendChild(head);

      const catalogPanel = document.createElement("div");
      catalogPanel.className = "mcp-preset-catalog";
      const catalogHead = document.createElement("div");
      catalogHead.className = "mcp-preset-catalog-head";
      const catalogTitle = document.createElement("span");
      catalogTitle.textContent = "Инструменты";
      const refresh = document.createElement("button");
      refresh.type = "button";
      refresh.className = "mcp-preset-refresh";
      refresh.setAttribute("aria-label", "Обновить каталог инструментов " + preset.name);
      const refreshIcon = document.createElement("span");
      refreshIcon.textContent = "↻";
      refreshIcon.setAttribute("aria-hidden", "true");
      refresh.append(refreshIcon, document.createTextNode("Обновить"));
      refresh.addEventListener("click", () => refreshPresetTools(preset.id));
      catalogHead.append(catalogTitle, refresh);
      catalogPanel.appendChild(catalogHead);

      const catalog = presetCatalogs.get(preset.id);
      showMcpError(catalogPanel, catalog?.error);
      const tools = document.createElement("div");
      tools.className = "mcp-tools-list";
      tools.setAttribute("role", "group");
      tools.setAttribute("aria-label", "Инструменты " + preset.name);
      for (const name of preset.tools) {
        const detected = catalog?.tools.find(tool => tool.name === name);
        const checked = !Object.hasOwn(state.tools || {}, name) || state.tools[name];
        tools.appendChild(mcpToolCheckbox(detected || { name, unavailable: catalog?.loaded }, checked, value => {
          update(previous => ({ ...previous, tools: { ...previous.tools, [name]: value } }));
        }, !enabled));
      }
      catalogPanel.appendChild(tools);
      card.appendChild(catalogPanel);
      mcpPresetsList.appendChild(card);
    }
  }

  function renderMcpServers(settings) {
    mcpServersList.innerHTML = "";
    if (!chatCapabilities.custom_mcp_enabled) return;
    const isPublic = chatCapabilities.api_mode === "public";
    if (!settings.mcpServers.length) {
      const empty = document.createElement("div");
      empty.className = "settings-hint";
      empty.textContent = "MCP-серверы не настроены.";
      mcpServersList.appendChild(empty);
      return;
    }

    settings.mcpServers.forEach(server => {
      const card = document.createElement("div");
      card.className = "mcp-server-card";
      card.dataset.serverId = server.id;

      const head = document.createElement("div");
      head.className = "mcp-server-head";

      function updateServer(change) {
        const latest = loadChatSettings();
        const current = latest.mcpServers.find(item => item.id === server.id);
        if (!current || current.url !== server.url || change(current, latest) === false) return;
        saveChatSettings(latest);
        renderMcpSettings(latest);
      }

      const cached = isPublic ? personalCatalogs.get(server.id) : null;
      const catalog = cached?.url === server.url ? cached : null;
      const choices = isPublic ? settings.publicActiveTools.filter(item => item.server_id === server.id) : [];
      const chosenNames = new Set(choices.map(item => item.tool_name));
      const tools = [...(catalog?.tools ?? server.tools)];
      for (const name of chosenNames) {
        if (!tools.some(tool => tool.name === name)) {
          tools.push({
            name,
            unavailable: catalog?.loaded,
            description: catalog?.loaded ? "Инструмент отсутствует в каталоге MCP." : "Обновите каталог для проверки.",
          });
        }
      }
      const toggleTools = document.createElement("button");
      toggleTools.type = "button";
      toggleTools.className = "mcp-tools-toggle";
      toggleTools.textContent = server.toolsCollapsed === false ? "−" : "+";
      toggleTools.title = server.toolsCollapsed === false ? "Скрыть инструменты" : "Показать инструменты";
      toggleTools.setAttribute("aria-expanded", String(server.toolsCollapsed === false));
      toggleTools.disabled = !tools.length;
      toggleTools.addEventListener("click", () => updateServer(current => {
        current.toolsCollapsed = current.toolsCollapsed === false;
      }));

      const enabled = document.createElement("input");
      enabled.type = "checkbox";
      enabled.checked = server.enabled !== false;
      enabled.title = "Включить сервер";
      enabled.addEventListener("change", () => updateServer(current => {
        current.enabled = enabled.checked;
      }));

      const name = document.createElement("input");
      name.type = "text";
      name.value = server.name || "";
      name.placeholder = "server_name";
      name.pattern = "[A-Za-z][A-Za-z0-9_-]*";
      name.title = "Латиница, цифры, _ и -. Первый символ — буква.";
      name.addEventListener("change", () => updateServer((current, latest) => {
        const nextName = name.value.trim();
        const error = getMcpServerNameError(nextName);
        const duplicate = findDuplicateMcpServer(latest, { name: nextName, excludeId: server.id });
        if (error || duplicate) {
          name.classList.add("settings-input-error");
          name.value = current.name;
          setStatus(error || "MCP сервер с таким именем уже добавлен.");
          return false;
        }
        current.name = nextName;
      }));

      const url = document.createElement("input");
      url.type = "url";
      url.value = server.url || "";
      url.placeholder = "http://192.168.0.1:6003/mcp";
      url.addEventListener("change", () => {
        const latest = loadChatSettings();
        const current = latest.mcpServers.find(item => item.id === server.id);
        if (!current) return;
        const nextUrl = url.value.trim();
        const duplicate = findDuplicateMcpServer(latest, { url: nextUrl, excludeId: server.id });
        if (duplicate) {
          const message = "MCP сервер с таким URL уже добавлен.";
          url.classList.add("settings-input-error");
          url.value = current.url;
          setStatus(message);
          return;
        }
        url.classList.remove("settings-input-error");
        if (nextUrl === current.url) return;
        saveMcpToken(current, "");
        personalCatalogs.delete(server.id);
        mcpRefreshes.delete(server.id);
        current.url = nextUrl;
        current.tools = [];
        current.error = null;
        clearMcpServerSelections(latest, server.id);
        saveChatSettings(latest);
        renderMcpSettings(latest);
      });

      const refresh = document.createElement("button");
      refresh.type = "button";
      refresh.className = "settings-action-info";
      refresh.title = "Обновить инструменты MCP сервера";
      refresh.innerHTML = '<span class="settings-btn-icon">⟳</span> Обновить';
      refresh.addEventListener("click", () => {
        refreshSingleMcpServerTools(server.id);
      });

      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "settings-action-danger";
      remove.innerHTML = '<span class="settings-btn-icon">×</span> Удалить';
      remove.addEventListener("click", () => {
        const next = loadChatSettings();
        next.mcpServers = next.mcpServers.filter(item => item.id !== server.id);
        clearMcpServerSelections(next, server.id);
        saveMcpToken(server, "");
        personalCatalogs.delete(server.id);
        mcpRefreshes.delete(server.id);
        saveChatSettings(next);
        renderMcpSettings(next);
      });

      head.append(toggleTools, enabled, name, url, refresh, remove);
      card.appendChild(head);
      card.appendChild(renderMcpTokenEditor(server));

      showMcpError(card, catalog ? catalog.error : server.error);

      if (tools.length && server.toolsCollapsed === false) {
        const list = document.createElement("div");
        list.className = "mcp-tools-list";
        tools.forEach(tool => {
          if (isPublic) {
            list.appendChild(mcpToolCheckbox(tool, chosenNames.has(tool.name), checked => updateServer((_, latest) => {
              ensurePublicSelection(latest);
              latest.publicActiveTools = latest.publicActiveTools.filter(
                item => item.server_id !== server.id || item.tool_name !== tool.name,
              );
              if (checked) latest.publicActiveTools.push({ server_id: server.id, tool_name: tool.name });
            }), !server.enabled));
            return;
          }
          const label = document.createElement("label");
          label.className = "mcp-tool-item";
          const cb = document.createElement("input");
          cb.type = "checkbox";
          cb.checked = tool.enabled !== false;
          cb.addEventListener("change", () => updateServer((current, latest) => {
            const currentTool = current.tools.find(item => item.name === tool.name);
            if (!currentTool) return false;
            currentTool.enabled = cb.checked;
            if (!cb.checked) {
              const mapping = { server_id: current.id, tool_name: currentTool.name };
              if (sameMcpMapping(latest.activeMapping, mapping)) latest.activeMapping = null;
              if (sameMcpMapping(latest.activeFindMapping, mapping)) latest.activeFindMapping = null;
            }
          }));
          label.title = tool.description || tool.name;
          label.append(cb, document.createTextNode(" " + tool.name));
          list.appendChild(label);
        });
        card.appendChild(list);
      }

      mcpServersList.appendChild(card);
    });
  }

  function renderMcpTokenEditor(server) {
    const row = document.createElement("div");
    row.className = "mcp-server-auth";
    const token = document.createElement("input");
    token.type = "password";
    token.autocomplete = "new-password";
    token.placeholder = readMcpToken(server) ? "Bearer-токен задан" : "Bearer-токен (необязательно)";
    token.setAttribute("aria-label", "Bearer-токен");
    function update(value) {
      const current = loadChatSettings().mcpServers.find(item => item.id === server.id);
      if (current?.url !== server.url) return;
      saveMcpToken(current, value);
      personalCatalogs.delete(server.id);
      mcpRefreshes.delete(server.id);
      token.value = "";
      renderMcpSettings();
      if (current.enabled) refreshSingleMcpServerTools(server.id);
    }
    const save = document.createElement("button");
    save.type = "button";
    save.className = "settings-action-neutral";
    save.textContent = "Сохранить токен";
    save.addEventListener("click", () => { if (token.value.trim()) update(token.value); });
    row.append(token, save);
    if (readMcpToken(server)) {
      const clear = document.createElement("button");
      clear.type = "button";
      clear.className = "settings-action-neutral";
      clear.textContent = "Удалить токен";
      clear.addEventListener("click", () => update(""));
      row.appendChild(clear);
    }
    return row;
  }

  function getEnabledMcpToolOptions(settings) {
    const options = [];
    settings.mcpServers.forEach(server => {
      if (server.enabled === false) return;
      (server.tools || []).forEach(tool => {
        if (tool.enabled === false) return;
        options.push({ server, tool });
      });
    });
    return options;
  }

  function renderMcpMapping(settings) {
    if (chatCapabilities.api_mode === "public") return;
    const options = getEnabledMcpToolOptions(settings);
    renderMcpMappingSelect(options, settings.activeMapping || {}, mcpActiveToolSelect, mcpActiveToolName);
    renderMcpMappingSelect(options, settings.activeFindMapping || {}, mcpActiveFindToolSelect, mcpActiveFindToolName);
  }

  function renderMcpMappingSelect(options, active, selectEl, nameEl) {
    selectEl.innerHTML = "";

    const empty = document.createElement("option");
    empty.value = "";
    empty.textContent = "Не выбрано";
    selectEl.appendChild(empty);

    options.forEach(({ server, tool }) => {
      const opt = document.createElement("option");
      opt.value = `${server.id}::${tool.name}`;
      opt.textContent = `${server.name || server.id} / ${tool.name}`;
      opt.selected = active.server_id === server.id && active.tool_name === tool.name;
      selectEl.appendChild(opt);
    });

    const selected = options.find(({ server, tool }) => active.server_id === server.id && active.tool_name === tool.name);
    nameEl.textContent = selected
      ? `Итоговое имя: ${(selected.server.name || selected.server.id)}__${selected.tool.name}`
      : "Инструмент не выбран.";
  }

  function sameMcpMapping(left, right) {
    return !!left && !!right && left.server_id === right.server_id && left.tool_name === right.tool_name;
  }

  async function requestMcpCatalog(body) {
    const response = await fetch("api/mcp/list-tools", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      throw new Error((typeof data.error === "string" ? data.error : data.message) || "Каталог MCP недоступен.");
    }
    return data;
  }

  async function refreshSingleMcpServerTools(serverId) {
    if (!chatCapabilities.custom_mcp_enabled) return;
    const server = loadChatSettings().mcpServers.find(item => item.id === serverId);
    if (!server) return;
    const mode = chatCapabilities.api_mode;
    const token = server.enabled ? readMcpToken(server) : "";
    const revision = Symbol();
    mcpRefreshes.set(serverId, revision);
    setStatus("Обновление каталога MCP…", true);
    let updated;
    try {
      const data = await requestMcpCatalog({ servers: [mcpServerPayload(server, mode, token)] });
      updated = (data.servers || []).find(item => item.id === serverId);
    } catch (error) {
      updated = { error: error.message };
    }
    if (mcpRefreshes.get(serverId) !== revision) return;
    mcpRefreshes.delete(serverId);
    const settings = loadChatSettings();
    const current = settings.mcpServers.find(item => item.id === serverId);
    if (!current || current.url !== server.url || current.enabled !== server.enabled ||
        chatCapabilities.api_mode !== mode || !chatCapabilities.custom_mcp_enabled ||
        (current.enabled && readMcpToken(current) !== token)) return;
    current.toolsCollapsed = false;
    const error = updated?.error || (!updated ? "Сервер MCP недоступен." : null);
    if (mode === "public") {
      const previous = personalCatalogs.get(serverId);
      const loaded = updated?.catalog_loaded === true;
      personalCatalogs.set(serverId, {
        url: server.url, error,
        loaded: loaded || previous?.loaded,
        tools: loaded ? updated.tools : previous?.tools ?? current.tools,
      });
    } else {
      current.error = error;
      if (!error && Array.isArray(updated?.tools)) {
        const previous = new Map(current.tools.map(tool => [tool.name, tool.enabled]));
        current.tools = updated.tools.map(tool => ({ ...tool, enabled: previous.get(tool.name) !== false }));
      }
    }
    saveChatSettings(settings);
    renderMcpSettings(settings);
    setStatus(error || "Каталог MCP обновлён");
  }

  async function refreshPresetTools(id) {
    if (!getMcpPresets().some(preset => preset.id === id)) return;
    const revision = Symbol();
    presetRefreshes.set(id, revision);
    setStatus("Обновление каталога MCP…", true);
    let updated;
    try {
      const data = await requestMcpCatalog({ preset_ids: [id] });
      updated = (data.presets || []).find(preset => preset.id === id);
    } catch (error) {
      updated = { error: error.message };
    }
    if (presetRefreshes.get(id) !== revision) return;
    presetRefreshes.delete(id);
    if (!getMcpPresets().some(preset => preset.id === id)) return;
    const error = updated?.error || (!updated ? "Преднастроенный MCP недоступен." : null);
    const previous = presetCatalogs.get(id);
    const loaded = updated?.catalog_loaded === true;
    presetCatalogs.set(id, {
      error,
      loaded: loaded || previous?.loaded,
      tools: loaded ? updated.tools : previous?.tools ?? [],
    });
    renderMcpPresets(loadChatSettings());
    setStatus(error || "Каталог MCP обновлён");
  }

  function exportChatSettings() {
    const blob = new Blob([JSON.stringify(loadChatSettings(), null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `1c-chat-settings-${Date.now()}.json`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
  }

  async function importChatSettings(file) {
    const text = await file.text();
    const parsed = JSON.parse(text);
    if (!parsed || typeof parsed !== "object" || !Array.isArray(parsed.mcpServers)) {
      throw new Error("Некорректный файл настроек");
    }
    const invalidServer = parsed.mcpServers.find(server => !isValidMcpServerName(String(server?.name || "")));
    if (invalidServer) {
      throw new Error("В файле есть MCP сервер с некорректным именем");
    }
    if (!confirm("Заменить текущие настройки импортированными?")) return;
    clearMcpTokens();
    personalCatalogs.clear();
    mcpRefreshes.clear();
    saveChatSettings(normalizeChatSettings(parsed));
    renderSettingsModal();
  }

  // Mermaid initialization and rendering
  //
  // Mermaid resolves its palette at render time and writes the colours into
  // the generated SVG, so switching the page theme means re-initializing it
  // and re-rendering every diagram.
  const MERMAID_THEMES = {
    dark: {
      theme: 'dark',
      themeVariables: {
        darkMode: true,
        background: '#1e1e1e',
        primaryColor: '#4a9eff',
        primaryTextColor: '#e4e4e4',
        primaryBorderColor: '#555',
        lineColor: '#888',
        secondaryColor: '#2d2d30',
        tertiaryColor: '#252526'
      }
    },
    light: {
      theme: 'default',
      themeVariables: {
        darkMode: false,
        background: '#f7f8fa',
        primaryColor: '#dbe6f8',
        primaryTextColor: '#1f2328',
        primaryBorderColor: '#8aa9d6',
        lineColor: '#5b6572',
        secondaryColor: '#eef1f5',
        tertiaryColor: '#ffffff'
      }
    }
  };

  function applyMermaidTheme(theme) {
    if (!window.mermaid) return;
    const preset = MERMAID_THEMES[theme] || MERMAID_THEMES.dark;
    if (window.__mermaidTheme === theme) return;
    try {
      window.mermaid.initialize({
        startOnLoad: false,
        theme: preset.theme,
        themeVariables: preset.themeVariables,
        suppressErrorRendering: true,
        logLevel: 'fatal'
      });
      window.__mermaidTheme = theme;
      window.__mermaidInitialized = true;
    } catch (e) {
      console.error('Mermaid initialization error:', e);
    }
  }

  function initMermaid() {
    if (window.mermaid && !window.__mermaidInitialized) {
      applyMermaidTheme(currentTheme);
    }
  }

  // Drop every rendered diagram back to its source and draw it again with the
  // palette that is now active. The source is preserved in data-mermaid-code,
  // so nothing is lost.
  async function rerenderMermaidDiagrams() {
    if (!window.mermaid) return;
    const rendered = document.querySelectorAll('.mermaid[data-processed]');
    if (!rendered.length) return;

    rendered.forEach((div) => {
      if (!div.getAttribute('data-mermaid-code')) return;
      div.removeAttribute('data-processed');
      div.removeAttribute('data-error');
      div.removeAttribute('data-error-message');
      div.innerHTML = '';
      const wrapper = div.closest('.mermaid-wrapper');
      const staleFixBtn = wrapper && wrapper.querySelector('.mermaid-fix-btn');
      if (staleFixBtn) staleFixBtn.remove();
    });

    await renderMermaidDiagrams(document);

    // A diagram shown fullscreen is a clone of the one in the chat, so refresh
    // it from the freshly rendered original.
    refreshMermaidModalContent();
  }

  // Sanitize and normalize Mermaid code to fix common syntax issues
  function sanitizeMermaidCode(code) {
    // Decode HTML entities that might have been encoded
    const textarea = document.createElement('textarea');
    textarea.innerHTML = code;
    let sanitized = textarea.value;

    // Fix common Mermaid syntax issues that cause parse errors:

    // 1. Remove ALL double quotes from edge labels (text on arrows)
    // This is the most aggressive and reliable approach
    // Process line by line to handle edge labels properly
    const lines = sanitized.split('\n');
    sanitized = lines.map(line => {
      // Check if line contains edge arrows (-->, --->, -.->)
      if (line.includes('-->') || line.includes('--->') || line.includes('-.->')) {
        // Simply remove ALL regular quotes from lines with arrows
        // Node text quotes are already replaced with DOUBLE PRIME (″) in markdown.js
        // so this only affects edge labels which should not have quotes
        return line.replace(/"/g, '');
      }
      return line;
    }).join('\n');

    // 2. Sanitize content ONLY inside curly braces {...} (condition/decision nodes)
    // Leave square brackets in node definitions like A[text] - they are valid Mermaid syntax!
    sanitized = sanitized.replace(/\{([^}]+)\}/g, function(_m, conditionText) {
      let cleaned = conditionText;

      // Remove <br> tags - Mermaid doesn't support line breaks inside condition nodes
      // Replace with space to keep words separated
      cleaned = cleaned.replace(/<br\s*\/?>/gi, ' ');

      // Replace array bracket notation: Массив[j] -> Массив_j
      cleaned = cleaned.replace(/([А-Яа-яA-Za-z_0-9]+)\[([^\]]+)\]/g, '$1_$2');

      // Remove empty parentheses from function names: Количество() -> Количество
      cleaned = cleaned.replace(/([А-Яа-яA-Za-z_0-9]+)\(\)/g, '$1');

      // Replace comparison operators with visually similar Unicode characters
      // This prevents HTML parsing issues while keeping the operators readable
      cleaned = cleaned
        .replace(/\s*<=\s*/g, ' ≤ ')   // U+2264 LESS-THAN OR EQUAL TO
        .replace(/\s*>=\s*/g, ' ≥ ')   // U+2265 GREATER-THAN OR EQUAL TO
        .replace(/\s*<\s*/g, ' ‹ ')    // U+2039 SINGLE LEFT-POINTING ANGLE QUOTATION MARK
        .replace(/\s*>\s*/g, ' › ')    // U+203A SINGLE RIGHT-POINTING ANGLE QUOTATION MARK
        .replace(/\s*!=\s*/g, ' ≠ ')   // U+2260 NOT EQUAL TO
        .replace(/\s*==\s*/g, ' = ');

      // Clean up extra whitespace
      cleaned = cleaned.replace(/\s+/g, ' ').trim();

      return '{' + cleaned + '}';
    });

    // 3. More aggressive global cleanups

    // Remove ALL semicolons - they're not valid Mermaid syntax anywhere
    sanitized = sanitized.replace(/;/g, '');

    // Remove empty parentheses everywhere (not just in conditions)
    // Pattern: word() -> word
    sanitized = sanitized.replace(/([А-Яа-яA-Za-z_0-9]+)\(\)/g, '$1');

    // Replace dots in identifiers with underscores (Массив.Количество -> Массив_Количество)
    // But only if they're part of word.word pattern, not standalone dots
    sanitized = sanitized.replace(/([А-Яа-яA-Za-z_0-9]+)\.([А-Яа-яA-Za-z_0-9]+)/g, '$1_$2');

    return sanitized.trim();
  }

  async function renderMermaidDiagrams(container) {
    if (!window.mermaid) return;

    initMermaid();

    try {
      const mermaidDivs = container.querySelectorAll('.mermaid:not([data-processed])');
      for (let i = 0; i < mermaidDivs.length; i++) {
        const div = mermaidDivs[i];
        const id = 'mermaid-' + Date.now() + '-' + Math.random().toString(36).slice(2, 11);

        // Get code from data attribute or textContent
        let code = div.getAttribute('data-mermaid-code') || div.textContent;

        // Sanitize code to fix common syntax issues
        code = sanitizeMermaidCode(code);

        try {
          const { svg } = await window.mermaid.render(id, code);
          div.innerHTML = svg;
          div.setAttribute('data-processed', 'true');
        } catch (err) {
          // Show error with original and sanitized code for debugging
          div.innerHTML = '<pre style="color:var(--err);padding:1rem;background:var(--err-bg);border-radius:4px;">Ошибка рендеринга диаграммы:\n' +
                          err.message + '\n\nПопробуйте упростить синтаксис диаграммы.</pre>';
          div.setAttribute('data-processed', 'true');
          div.setAttribute('data-error', 'true');
          div.setAttribute('data-error-message', err.message);

          // Add "Fix" button for diagrams with errors
          const wrapper = div.closest('.mermaid-wrapper');
          if (wrapper) {
            const controlsDiv = wrapper.querySelector('.mermaid-controls');
            if (controlsDiv) {
              // Create fix button and insert it at the beginning of controls
              const fixBtn = document.createElement('button');
              fixBtn.type = 'button';
              fixBtn.className = 'mermaid-fix-btn';
              fixBtn.title = 'Исправить диаграмму';
              fixBtn.setAttribute('aria-label', 'Исправить диаграмму');
              fixBtn.setAttribute('data-fix-mermaid', '');
              fixBtn.textContent = '🔧';

              // Insert at the beginning of controls. A previous render may have
              // left one behind (e.g. after a theme switch) — replace it rather
              // than stacking duplicates.
              const staleFixBtn = controlsDiv.querySelector('.mermaid-fix-btn');
              if (staleFixBtn) staleFixBtn.remove();
              controlsDiv.insertBefore(fixBtn, controlsDiv.firstChild);
            }
          }

          console.error('Mermaid parse error:', err, '\nSanitized code:', code);
        }
      }
    } catch (e) {
      console.error('Mermaid rendering error:', e);
    }
  }

  // Helper functions for send/stop button state
  function setSendMode() {
    const sendIcon = sendStopBtn.querySelector('.send-icon');
    const stopIcon = sendStopBtn.querySelector('.stop-icon');
    sendIcon.style.display = 'block';
    stopIcon.style.display = 'none';
    sendStopBtn.classList.remove('stop-mode');
    sendStopBtn.disabled = false;
    sendStopBtn.title = 'Отправить';
  }

  function setStopMode() {
    const sendIcon = sendStopBtn.querySelector('.send-icon');
    const stopIcon = sendStopBtn.querySelector('.stop-icon');
    sendIcon.style.display = 'none';
    stopIcon.style.display = 'block';
    sendStopBtn.classList.add('stop-mode');
    sendStopBtn.disabled = false;
    sendStopBtn.title = 'Остановить';
  }

  // Lock/unlock UI during streaming
  function setStreamingUIState(isStreaming) {
    clearChatBtn.disabled = isStreaming;
    clearAllConversationsBtn.disabled = isStreaming;
    // Disable new conversation button
    newConversationBtn.disabled = isStreaming;
    if (isStreaming) {
      newConversationBtn.classList.add('disabled-during-streaming');
    } else {
      newConversationBtn.classList.remove('disabled-during-streaming');
    }

    // Disable conversation list items
    const conversationItems = document.querySelectorAll('.conversation-item');
    conversationItems.forEach(item => {
      if (isStreaming) {
        item.classList.add('disabled-during-streaming');
        item.style.pointerEvents = 'none';
        item.style.opacity = '0.5';
      } else {
        item.classList.remove('disabled-during-streaming');
        item.style.pointerEvents = '';
        item.style.opacity = '';
      }
    });
  }

  function formatTs(ts) {
    const d = ts ? new Date(ts) : new Date();
    const dd = String(d.getDate()).padStart(2, "0");
    const mm = String(d.getMonth() + 1).padStart(2, "0");
    const yyyy = d.getFullYear();
    const hh = String(d.getHours()).padStart(2, "0");
    const mi = String(d.getMinutes()).padStart(2, "0");
    return `${dd}.${mm}.${yyyy} ${hh}:${mi}`;
  }

  // Format number with k suffix (1300 -> 1.3k)
  function formatTokenCount(num) {
    if (num >= 1000) {
      return (num / 1000).toFixed(1) + 'k';
    }
    return num.toString();
  }

  // Update total tokens display in footer
  function updateTokensDisplay() {
    const tokensEl = document.getElementById("total-tokens");
    if (tokensEl) {
      const total = totalInputTokens + totalOutputTokens;
      tokensEl.innerHTML = `
        <span class="token-arrow">↑</span> ${formatTokenCount(totalInputTokens)}
        <span class="token-arrow">↓</span> ${formatTokenCount(totalOutputTokens)}
        <span class="token-total">(${formatTokenCount(total)})</span>
      `;
    }
  }

  // Reset token counters
  function resetTokenCounters() {
    totalInputTokens = 0;
    totalOutputTokens = 0;
    updateTokensDisplay();
  }

  // Calculate total tokens from history
  function calculateTotalTokensFromHistory() {
    const history = loadHistory();
    let inputSum = 0;
    let outputSum = 0;

    for (const msg of history) {
      if (msg.tokens) {
        inputSum += msg.tokens.input_tokens || 0;
        outputSum += msg.tokens.output_tokens || 0;
      }
    }

    totalInputTokens = inputSum;
    totalOutputTokens = outputSum;
    updateTokensDisplay();
  }

  // Load history for current active conversation
  function loadHistory() {
    const activeConv = conversationsManager.getActive();
    if (!activeConv) return [];
    return conversationsManager.loadHistory(activeConv.id);
  }

  function saveMessageToHistory(msg, conversation) {
    return conversationsManager.saveHistory(conversation.id, history => {
      history.push(msg);
      return history.slice(-HISTORY_LIMIT);
    }, conversation);
  }

  function renderHistory() {
    const arr = loadHistory();
    messageOriginalHTML.clear();
    chatEl.innerHTML = "";
    currentAssistantBubble = null;
    for (const m of arr) {
      appendMessage(m.role, m.text, false, m.ts, m.tokens, m.files, m.message_id, m.reasoning, m.tool_calls);
    }
    if (searchContainer.classList.contains("visible")) {
      performChatSearch({ scrollToCurrent: false });
    }
  }

  // Render conversations list in sidebar
  function renderConversationsList() {
    const conversations = conversationsManager.getAll();
    const activeConv = conversationsManager.getActive();

    conversationsList.innerHTML = "";

    if (conversations.length === 0) {
      conversationsList.innerHTML = '<div style="padding: 20px; text-align: center; color: var(--muted);">Нет бесед</div>';
      return;
    }

    conversations.forEach(conv => {
      const item = document.createElement("div");
      item.className = "conversation-item";
      if (activeConv && conv.id === activeConv.id) {
        item.classList.add("active");
      }

      const title = document.createElement("h3");
      title.className = "conversation-title";
      title.textContent = conv.title;

      const meta = document.createElement("div");
      meta.className = "conversation-meta";

      const count = document.createElement("span");
      count.className = "conversation-count";
      count.innerHTML = `💬 ${conv.message_count}`;

      const time = document.createElement("span");
      time.className = "conversation-time";
      time.textContent = window.conversationsUtils.formatRelativeTime(conv.updated_at);

      const deleteBtn = document.createElement("button");
      deleteBtn.className = "conversation-delete";
      deleteBtn.innerHTML = "✕";
      deleteBtn.title = "Удалить беседу";

      meta.appendChild(count);
      meta.appendChild(time);

      item.appendChild(title);
      item.appendChild(meta);
      item.appendChild(deleteBtn);

      // Click on conversation to switch
      item.addEventListener("click", (e) => {
        if (e.target === deleteBtn) return;
        switchToConversation(conv.id);
      });

      // Delete conversation
      deleteBtn.addEventListener("click", async (e) => {
        e.stopPropagation();
        if (confirm(`Удалить беседу "${conv.title}"?`)) {
          let deleted;
          await conversationsManager.deleteConversation(conv.id, value => { deleted = value; });
          if (deleted && currentEventSource?.conversationId === conv.id) {
            currentEventSource.close();
          }
          renderConversationsList();

          // If we deleted active conversation, switch to the new active one
          const newActive = conversationsManager.getActive();
          if (newActive) {
            switchToConversation(newActive.id);
          }
          if (deleted?.conversation_id && deleted.deletion_key) {
            try {
              const response = await fetch("api/conversations/delete", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                  conversation_id: deleted.conversation_id,
                  api_mode: deleted.api_mode || "edt",
                  deletion_key: deleted.deletion_key,
                }),
                keepalive: true,
              });
              if (!response.ok) throw new Error("Серверное удаление не подтверждено");
            } catch {
              setStatus("Удалено из чата. У Напарника удалить не удалось.");
            }
          }
        }
      });

      conversationsList.appendChild(item);
    });
  }

  // Switch to a different conversation
  function switchToConversation(conversationId) {
    // Save current file viewer state before switching
    const currentConv = conversationsManager.getActive();
    if (currentConv && window.fileViewer) {
      const currentFileState = window.fileViewer.getCurrentState();
      conversationsManager.saveFileViewerState(currentConv.id, currentFileState);
    }

    if (!conversationsManager.setActive(conversationId)) {
      console.error("Failed to switch conversation");
      return;
    }

    const conv = conversationsManager.getById(conversationId);
    if (!conv) return;

    // Update API conversation_id
    convId = conv.conversation_id || "";
    setSession(convId);

    // Render history for this conversation
    renderHistory();

    // Recalculate tokens from history
    calculateTotalTokensFromHistory();

    // Restore file viewer state for this conversation
    if (window.fileViewer) {
      const fileViewerState = conversationsManager.loadFileViewerState(conversationId);
      window.fileViewer.restoreState(fileViewerState);
    }

    // Update sidebar
    renderConversationsList();

    // Close mobile sidebar if open
    sidebar.classList.remove("mobile-open");
    const overlay = document.querySelector(".sidebar-overlay");
    if (overlay) overlay.classList.remove("visible");

    setStatus("Готово");
  }

  function setStatus(text, showSpinner = false) {
    if (showSpinner) {
      const spinner = document.createElement("span");
      spinner.className = "spinner";
      statusEl.replaceChildren(spinner, document.createTextNode(text));
    } else {
      statusEl.textContent = text;
    }
  }

  function setSession(id) {
    convId = id || "";
    sessionIdEl.textContent = convId || "—";
    if (convId) {
      localStorage.setItem("onec_conv_id", convId);
    } else {
      localStorage.removeItem("onec_conv_id");
    }
  }

  function appendMessage(role, text, append = false, ts = null, tokens = null, files = null, messageId = null, reasoning = null, toolCalls = null, textUpdate = "legacy") {
    let bubbleWrap = null;
    let createdNow = false;

    if (append && currentAssistantBubble && role === "assistant") {
      bubbleWrap = currentAssistantBubble;
    } else {
      bubbleWrap = document.createElement("div");
      bubbleWrap.className = "msg " + role;

      // Add avatar
      const avatar = document.createElement("div");
      avatar.className = "avatar";
      if (role === "user") {
        avatar.textContent = "👤";
      } else {
        const img = document.createElement("img");
        img.src = "static/buddy_small.png";
        img.alt = "assistant";
        img.style.width = "100%";
        img.style.height = "100%";
        img.style.objectFit = "contain";
        avatar.appendChild(img);
      }

      const bubble = document.createElement("div");
      bubble.className = "bubble";

      // Add copy button for assistant messages
      if (role === "assistant") {
        const copyBtn = document.createElement("button");
        copyBtn.className = "copy-btn";
        copyBtn.title = "Копировать сообщение";
        copyBtn.innerHTML = "📋";
        copyBtn.addEventListener("click", () => {
          const rawText = bubbleWrap.dataset.raw || text || "";
          navigator.clipboard.writeText(rawText).then(() => {
            copyBtn.innerHTML = "✓";
            copyBtn.classList.add("copied");
            setTimeout(() => {
              copyBtn.innerHTML = "📋";
              copyBtn.classList.remove("copied");
            }, 2000);
          }).catch(() => {
            copyBtn.innerHTML = "✗";
            setTimeout(() => {
              copyBtn.innerHTML = "📋";
            }, 2000);
          });
        });
        bubble.appendChild(copyBtn);

        // Add token info button for assistant messages
        const tokenBtn = document.createElement("button");
        tokenBtn.className = "token-btn";
        tokenBtn.title = "Информация о токенах";
        tokenBtn.innerHTML = "#";

        // Create tooltip for token info
        const tokenTooltip = document.createElement("div");
        tokenTooltip.className = "token-tooltip";

        tokenBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          const willOpen = !tokenTooltip.classList.contains("visible");
          closeAllTokenTooltips(tokenTooltip);
          tokenTooltip.classList.toggle("visible", willOpen);
        });

        bubble.appendChild(tokenBtn);
        bubble.appendChild(tokenTooltip);

        // If tokens data is provided (from history), restore it
        if (tokens) {
          bubbleWrap.dataset.inputTokens = tokens.input_tokens || 0;
          bubbleWrap.dataset.outputTokens = tokens.output_tokens || 0;
          bubbleWrap.dataset.totalTokens = tokens.total_tokens || 0;
          bubbleWrap.dataset.tokensEstimated = String(tokens.estimated === true);

          // Update tooltip content
          tokenTooltip.innerHTML = `
            ${tokens.estimated ? '<div class="token-estimate">Локальная оценка</div>' : ""}
            <div class="token-row">
              <span class="token-label">Исходящие:</span>
              <span class="token-value">${tokens.input_tokens || 0}</span>
            </div>
            <div class="token-separator"></div>
            <div class="token-row">
              <span class="token-label">Входящие:</span>
              <span class="token-value">${tokens.output_tokens || 0}</span>
            </div>
            <div class="token-separator"></div>
            <div class="token-row">
              <span class="token-label">Всего:</span>
              <span class="token-value">${tokens.total_tokens || 0}</span>
            </div>
          `;
        }

        // Restore message_id if provided (from history)
        if (messageId) {
          bubbleWrap.dataset.messageId = messageId;
        }

      }

      // Separate content/meta containers (meta holds timestamp)
      const content = document.createElement("div");
      content.className = "content";
      const meta = document.createElement("div");
      meta.className = "meta";

      bubble.appendChild(content);
      bubble.appendChild(meta);

      bubbleWrap.appendChild(avatar);
      bubbleWrap.appendChild(bubble);
      chatEl.appendChild(bubbleWrap);
      if (role === "assistant") currentAssistantBubble = bubbleWrap;
      createdNow = true;

      // Восстанавливаем блок рассуждений из истории (в свёрнутом виде)
      if (role === "assistant" && reasoning) {
        _renderReasoningBlock(bubbleWrap, reasoning, false);
      }

      // Восстанавливаем tool-блоки из истории (в свёрнутом виде)
      if (role === "assistant" && toolCalls && toolCalls.length > 0) {
        for (const tc of toolCalls) {
          _renderToolCallBlock(bubbleWrap, tc.tool_call_id, tc.tool_name, tc.request_markdown, false);
          if (tc.response_markdown) {
            _updateToolResultBlock(bubbleWrap, tc.tool_call_id, tc.response_markdown, tc.response_details || [], false);
          }
          if (tc.followup_markdown) {
            _updateToolFollowupBlock(bubbleWrap, tc.tool_call_id, tc.followup_markdown);
          }
        }
      }
    }

    const bubble = bubbleWrap.querySelector(".bubble");
    let content = bubble.querySelector(".content");
    if (!content) {
      content = document.createElement("div");
      content.className = "content";
      bubble.appendChild(content);
    }
    let meta = bubble.querySelector(".meta");
    if (!meta) {
      meta = document.createElement("div");
      meta.className = "meta";
      bubble.appendChild(meta);
    }

    if (role === "assistant") {
      // Accumulate raw assistant text and defensively de-duplicate possible "full text" chunks
      const prev = bubbleWrap.dataset.raw || "";
      let delta = text || "";

      if (append && delta && textUpdate === "legacy") {
        // If upstream mistakenly sends full text instead of a pure delta, trim known prefix
        if (delta.startsWith(prev)) {
          delta = delta.slice(prev.length);
        } else if (prev && delta.length > 0) {
          // More aggressive overlap detection: find the longest suffix of prev that matches prefix of delta
          const maxOverlap = Math.min(prev.length, delta.length);
          let overlap = 0;

          // Start from maximum possible overlap and work down
          for (let i = maxOverlap; i > 0; i--) {
            const prevSuffix = prev.slice(-i);
            const deltaPrefix = delta.slice(0, i);
            if (prevSuffix === deltaPrefix) {
              overlap = i;
              break;
            }
          }

          if (overlap > 0) {
            delta = delta.slice(overlap);
          }
        }
      }

      const next = append && textUpdate !== "replace" ? prev + delta : (text || "");
      bubbleWrap.dataset.raw = next;

      if (window.Markdown && typeof window.Markdown.render === "function") {
        content.innerHTML = window.Markdown.render(next);
        // After markdown rendering, highlight BSL blocks and inline code
        if (window.BSL && typeof window.BSL.highlightAll === "function") {
          try {
            window.BSL.highlightAll(content, { autodetect: true, inline: true });
          } catch (e) {}
        }
        // Highlight XML blocks and inline code
        if (window.XML && typeof window.XML.highlightAll === "function") {
          try {
            window.XML.highlightAll(content, { autodetect: true, inline: true });
          } catch (e) {}
        }
        // Render Mermaid diagrams
        renderMermaidDiagrams(content);
      } else {
        content.textContent = next;
      }
    } else {
      // For user messages, render markdown with syntax highlighting
      const rawText = append ? (bubbleWrap.dataset.raw || "") + (text || "") : (text || "");
      bubbleWrap.dataset.raw = rawText;

      if (window.Markdown && typeof window.Markdown.render === "function") {
        content.innerHTML = window.Markdown.render(rawText);
        // After markdown rendering, highlight BSL blocks and inline code
        if (window.BSL && typeof window.BSL.highlightAll === "function") {
          try {
            window.BSL.highlightAll(content, { autodetect: true, inline: true });
          } catch (e) {}
        }
        // Highlight XML blocks and inline code
        if (window.XML && typeof window.XML.highlightAll === "function") {
          try {
            window.XML.highlightAll(content, { autodetect: true, inline: true });
          } catch (e) {}
        }
        // Render Mermaid diagrams
        renderMermaidDiagrams(content);
      } else {
        content.textContent = rawText;
      }
    }

    // Render attached files list for user messages
    if (role === "user" && files && files.length > 0 && createdNow) {
      const filesContainer = document.createElement("div");
      filesContainer.className = "message-attached-files";

      files.forEach(fileInfo => {
        const fileItem = document.createElement("div");
        fileItem.className = "message-file-item";

        const icon = document.createElement("span");
        icon.className = "message-file-icon";
        const fileName = fileInfo.name.toLowerCase();
        if (fileName.endsWith('.xml')) {
          icon.textContent = '🏷️';
        } else if (fileName.endsWith('.txt')) {
          icon.textContent = '📄';
        } else {
          icon.textContent = '📝';
        }

        const name = document.createElement("span");
        name.className = "message-file-name";
        name.textContent = fileInfo.name;

        const size = document.createElement("span");
        size.className = "message-file-size";
        size.textContent = formatFileSize(fileInfo.size);

        // View button
        const viewIcon = document.createElement("span");
        viewIcon.className = "message-file-view";
        viewIcon.textContent = "👁";
        viewIcon.title = "Просмотр";
        viewIcon.style.cursor = "pointer";

        if (fileInfo.content) {
          viewIcon.addEventListener("click", (e) => {
            e.stopPropagation();
            if (window.fileViewer) {
              window.fileViewer.open({
                name: fileInfo.name,
                content: fileInfo.content,
                type: fileInfo.type || 'text/plain',
                size: fileInfo.size
              });
            }
          });
        }

        // Download button
        const downloadIcon = document.createElement("span");
        downloadIcon.className = "message-file-download";
        downloadIcon.textContent = "⬇";
        downloadIcon.title = "Скачать";
        downloadIcon.style.cursor = "pointer";

        if (fileInfo.content) {
          downloadIcon.addEventListener("click", (e) => {
            e.stopPropagation();
            downloadFile(fileInfo.name, fileInfo.content, fileInfo.type);
          });
        }

        fileItem.appendChild(icon);
        fileItem.appendChild(name);
        fileItem.appendChild(size);
        if (fileInfo.content) {
          fileItem.appendChild(viewIcon);
          fileItem.appendChild(downloadIcon);
        }
        filesContainer.appendChild(fileItem);
      });

      bubble.appendChild(filesContainer);
    }

    // Set/update timestamp: on new bubble or on non-append writes
    if (createdNow || !append) {
      meta.textContent = formatTs(ts || Date.now());
    }

    if (searchContainer.classList.contains("visible")) {
      scheduleChatSearchRefresh();
    } else {
      chatEl.scrollTop = chatEl.scrollHeight;
    }
  }

  // ================== Tool Calls UI ==================

  function toolBlockId(event) {
    return event.parent_uuid ? JSON.stringify([event.parent_uuid, event.tool_call_id]) : event.tool_call_id;
  }

  function decodeHtmlEntities(text) {
    const textarea = document.createElement("textarea");
    textarea.innerHTML = text || "";
    return textarea.value || "";
  }

  function renderMarkdownFragment(target, rawText) {
    const text = decodeHtmlEntities(rawText || "").replace(/\u00a0+/g, " ");
    if (window.Markdown && typeof window.Markdown.render === "function") {
      target.innerHTML = window.Markdown.render(text);
      if (window.BSL && typeof window.BSL.highlightAll === "function") {
        try {
          window.BSL.highlightAll(target, { autodetect: true, inline: true });
        } catch (_) {}
      }
      if (window.XML && typeof window.XML.highlightAll === "function") {
        try {
          window.XML.highlightAll(target, { autodetect: true, inline: true });
        } catch (_) {}
      }
      renderMermaidDiagrams(target);
    } else {
      target.textContent = text;
    }
  }

  /** Создаёт блок "🔧 ToolName ⏳" в bubble ассистента. Обновляет dataset.toolCalls. */
  function appendToolCall(id, toolName, requestMd) {
    // Создаём bubble если нет
    if (!currentAssistantBubble) {
      appendMessage("assistant", "", false);
    }
    _renderToolCallBlock(currentAssistantBubble, id, toolName, requestMd, true);
    // Обновляем dataset
    const existing = JSON.parse(currentAssistantBubble.dataset.toolCalls || "[]");
    existing.push({ tool_call_id: id, tool_name: toolName, request_markdown: requestMd });
    currentAssistantBubble.dataset.toolCalls = JSON.stringify(existing);
    chatEl.scrollTop = chatEl.scrollHeight;
  }

  /** Обновляет блок результата инструмента. Обновляет dataset.toolCalls. */
  function updateToolResult(id, responseMd, responseDetails, hideAfter) {
    if (!currentAssistantBubble) return;
    _updateToolResultBlock(currentAssistantBubble, id, responseMd, responseDetails || [], hideAfter);
    // Обновляем dataset
    const existing = JSON.parse(currentAssistantBubble.dataset.toolCalls || "[]");
    const entry = existing.find(e => e.tool_call_id === id);
    if (entry) {
      entry.response_markdown = responseMd;
      entry.response_details = responseDetails || [];
      entry.hide_after = hideAfter;
    }
    currentAssistantBubble.dataset.toolCalls = JSON.stringify(existing);
  }

  /** Обновляет промежуточный текст модели, относящийся к уже выполненному tool-step. */
  function updateToolFollowup(id, followupMd) {
    if (!currentAssistantBubble) return;
    _updateToolFollowupBlock(currentAssistantBubble, id, followupMd || "");
    const existing = JSON.parse(currentAssistantBubble.dataset.toolCalls || "[]");
    const entry = existing.find(e => e.tool_call_id === id);
    if (entry) {
      entry.followup_markdown = followupMd || "";
    }
    currentAssistantBubble.dataset.toolCalls = JSON.stringify(existing);
  }

  /** Создаёт/обновляет <details class="tool-call-block"> внутри bubbleWrap. */
  function _renderToolCallBlock(bubbleWrap, id, toolName, requestMd, isOpen) {
    const bubble = bubbleWrap.querySelector(".bubble");
    if (!bubble) return;
    const content = bubble.querySelector(".content");

    let block = bubbleWrap.querySelector(`.tool-call-block[data-tool-call-id="${CSS.escape(id)}"]`);
    if (!block) {
      block = document.createElement("details");
      block.className = "tool-call-block";
      block.dataset.toolCallId = id;
      if (isOpen) block.setAttribute("open", "");

      const summary = document.createElement("summary");
      summary.textContent = "🔧 " + (toolName || "Tool");
      block.appendChild(summary);

      const reqDiv = document.createElement("div");
      reqDiv.className = "tool-request";
      renderMarkdownFragment(reqDiv, requestMd);
      block.appendChild(reqDiv);

      const placeholder = document.createElement("div");
      placeholder.className = "tool-result-placeholder";
      placeholder.textContent = "⏳ Ожидание результата...";
      block.appendChild(placeholder);

      // Вставляем перед .content (как reasoning)
      if (content) {
        bubble.insertBefore(block, content);
      } else {
        bubble.appendChild(block);
      }
    }
  }

  /** Заменяет placeholder результатом и опционально схлопывает блок. */
  function _updateToolResultBlock(bubbleWrap, id, responseMd, responseDetails, hideAfter) {
    const block = bubbleWrap.querySelector(`.tool-call-block[data-tool-call-id="${CSS.escape(id)}"]`);
    if (!block) return;

    const placeholder = block.querySelector(".tool-result-placeholder");
    if (placeholder) placeholder.remove();

    // Убираем старый результат если есть
    const oldResult = block.querySelector(".tool-result");
    if (oldResult) oldResult.remove();

    const resultDiv = document.createElement("div");
    resultDiv.className = "tool-result";
    renderMarkdownFragment(resultDiv, responseMd || "✓");
    block.appendChild(resultDiv);

    // response_details — вложенный раскрывающийся список
    if (responseDetails && responseDetails.length > 0) {
      const oldDetails = block.querySelector(".tool-result-details");
      if (oldDetails) oldDetails.remove();
      const detailsEl = document.createElement("details");
      detailsEl.className = "tool-result-details";
      const detailsSummary = document.createElement("summary");
      detailsSummary.textContent = `Подробности (${responseDetails.length})`;
      detailsEl.appendChild(detailsSummary);
      const list = document.createElement("ul");
      list.className = "tool-result-details-list";
      for (const item of responseDetails) {
        const li = document.createElement("li");
        if (typeof item === "string") {
          const itemBody = document.createElement("div");
          renderMarkdownFragment(itemBody, item);
          li.appendChild(itemBody);
        } else {
          li.textContent = JSON.stringify(item);
        }
        list.appendChild(li);
      }
      detailsEl.appendChild(list);
      block.appendChild(detailsEl);
    }

    if (hideAfter) block.removeAttribute("open");
  }

  /** Показывает текст модели после результата инструмента внутри того же tool-блока. */
  function _updateToolFollowupBlock(bubbleWrap, id, followupMd) {
    const block = bubbleWrap.querySelector(`.tool-call-block[data-tool-call-id="${CSS.escape(id)}"]`);
    if (!block) return;

    const oldFollowup = block.querySelector(".tool-followup");
    if (oldFollowup) oldFollowup.remove();

    const followupDiv = document.createElement("div");
    followupDiv.className = "tool-followup";
    renderMarkdownFragment(followupDiv, followupMd || "");
    block.appendChild(followupDiv);
  }

  // Helper function to format file size
  function formatFileSize(bytes) {
    if (bytes < 1024) {
      return `${bytes} байт`;
    } else if (bytes < 1024 * 1024) {
      return `${(bytes / 1024).toFixed(1)} КБ`;
    } else {
      return `${(bytes / (1024 * 1024)).toFixed(1)} МБ`;
    }
  }

  // Helper function to download file
  function downloadFile(fileName, content, mimeType = 'text/plain') {
    try {
      const blob = new Blob([content], { type: mimeType });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = fileName;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } catch (error) {
      console.error('Error downloading file:', error);
      alert('Ошибка при скачивании файла');
    }
  }

  // Initialize UI state
  // Theme first: renderHistory() below draws mermaid diagrams, and they must be
  // rendered with the palette that is actually going to be shown.
  initTheme();
  const chatCapabilitiesReady = loadChatCapabilities().then(() => {
    applySettingsCapabilityState();
  });
  const activeConv = conversationsManager.getActive();
  if (activeConv) {
    convId = activeConv.conversation_id || "";
    setSession(convId);
  }
  setStatus("Готово");
  renderHistory();
  calculateTotalTokensFromHistory();
  renderConversationsList();

  // Restore file viewer state for active conversation after FileViewer is initialized
  function restoreInitialFileViewerState() {
    const activeConv = conversationsManager.getActive();
    if (activeConv && window.fileViewer) {
      const fileViewerState = conversationsManager.loadFileViewerState(activeConv.id);
      if (fileViewerState) {
        window.fileViewer.restoreState(fileViewerState);
      }
    }
  }

  // Try to restore immediately if FileViewer is already available
  if (window.fileViewer) {
    restoreInitialFileViewerState();
  } else {
    // Otherwise wait for DOMContentLoaded or use a short delay
    if (document.readyState === 'loading') {
      document.addEventListener('DOMContentLoaded', () => {
        setTimeout(restoreInitialFileViewerState, 100);
      });
    } else {
      setTimeout(restoreInitialFileViewerState, 100);
    }
  }

  // Make restore function available globally for FileViewer initialization
  window.restoreInitialFileViewerState = restoreInitialFileViewerState;

  // New conversation button
  newConversationBtn.addEventListener("click", () => {
    const newConv = conversationsManager.createConversation();
    switchToConversation(newConv.id);
    setStatus("Новая беседа создана");
  });

  // Clear current conversation history
  clearChatBtn.addEventListener("click", async () => {
    const activeConv = conversationsManager.getActive();
    if (!activeConv) return;

    if (confirm("Очистить историю текущей беседы?")) {
      await conversationsManager.resetConversation(activeConv.id, chatCapabilities.api_mode);
      chatEl.innerHTML = "";
      currentAssistantBubble = null;
      messageOriginalHTML.clear();

      if (searchContainer.classList.contains("visible")) {
        performChatSearch({ scrollToCurrent: false });
      }

      convId = "";
      setSession("");

      // Reset token counters
      resetTokenCounters();

      renderConversationsList();
      setStatus("История очищена");
    }
  });

  // Clear all conversations
  clearAllConversationsBtn.addEventListener("click", async () => {
    const conversations = conversationsManager.getAll();
    if (conversations.length === 0) return;

    const confirmMsg = `Вы уверены, что хотите удалить все беседы (${conversations.length})?\n\nЭто действие нельзя отменить!`;
    if (confirm(confirmMsg)) {
      await conversationsManager.clearAll();

      // Clear chat display
      chatEl.innerHTML = "";
      currentAssistantBubble = null;

      // Reset session
      const newActive = conversationsManager.getActive();
      if (newActive) {
        convId = newActive.conversation_id || "";
        setSession(convId);
      }

      renderHistory();
      resetTokenCounters();
      renderConversationsList();
      setStatus("Все беседы удалены");
    }
  });

  // Toggle sidebar (desktop) - кнопка внутри sidebar
  toggleSidebarBtn.addEventListener("click", () => {
    sidebar.classList.toggle("collapsed");
  });

  // Desktop toggle button (в topbar, показывается когда sidebar свернут)
  desktopToggleBtn.addEventListener("click", () => {
    sidebar.classList.remove("collapsed");
  });

  // Mobile sidebar toggle
  mobileToggleBtn.addEventListener("click", () => {
    sidebar.classList.toggle("mobile-open");

    // Create overlay if it doesn't exist
    let overlay = document.querySelector(".sidebar-overlay");
    if (!overlay) {
      overlay = document.createElement("div");
      overlay.className = "sidebar-overlay";
      document.body.appendChild(overlay);

      overlay.addEventListener("click", () => {
        sidebar.classList.remove("mobile-open");
        overlay.classList.remove("visible");
      });
    }

    overlay.classList.toggle("visible");
  });

  // Send/Stop button handler
  sendStopBtn.addEventListener("click", (e) => {
    // If streaming, stop it
    if (streaming && currentEventSource) {
      e.preventDefault();
      currentEventSource.close();
      currentEventSource = null;
      streaming = false;
      setStreamingUIState(false);
      setSendMode();
      setStatus("Остановлено");
      currentAssistantBubble = null;
    }
    // Otherwise, form submit will handle sending
  });


  // Export history handler
  exportBtn.addEventListener("click", () => {
    const history = loadHistory();
    const exportData = {
      exported_at: new Date().toISOString(),
      conversation_id: convId,
      messages: history
    };
    const blob = new Blob([JSON.stringify(exportData, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `1c-chat-history-${Date.now()}.json`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);
    setStatus("История экспортирована");
    setTimeout(() => setStatus("Готово"), 2000);
  });

  // Search button handler
  searchBtn.addEventListener("click", () => {
    if (searchContainer.classList.contains("visible")) {
      closeChatSearch();
      return;
    }
    openChatSearch();
  });

  // Settings handlers
  settingsBtn.addEventListener("click", openSettingsModal);
  settingsCloseBtn.addEventListener("click", requestCloseSettingsModal);
  settingsFooterCloseBtn.addEventListener("click", requestCloseSettingsModal);
  settingsModal.addEventListener("click", (e) => {
    if (e.target === settingsModal) requestCloseSettingsModal();
  });
  settingsTabs.forEach(btn => {
    btn.addEventListener("click", () => setSettingsTab(btn.dataset.tab));
  });
  instructionsSaveBtn.addEventListener("click", () => {
    saveCurrentSettings();
  });
  instructionsResetBtn.addEventListener("click", () => {
    const settings = loadChatSettings();
    if (currentSettingsTab === "mcp") {
      if (!confirm("Сбросить MCP настройки?")) return;
      settings.mcpServers = [];
      settings.activeMapping = null;
      settings.activeFindMapping = null;
      settings.publicActiveTools = [];
      settings.mcpPresetOverrides = {};
      clearMcpTokens();
      personalCatalogs.clear();
      mcpRefreshes.clear();
      saveChatSettings(settings);
      renderMcpSettings(settings);
      return;
    }
    settings.workspaceInstructions = "";
    saveChatSettings(settings);
    renderSettingsModal();
  });
  settingsExportBtn.addEventListener("click", exportChatSettings);
  settingsImportBtn.addEventListener("click", () => settingsImportFile.click());
  settingsImportFile.addEventListener("change", async (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = "";
    if (!file) return;
    try {
      await importChatSettings(file);
      setStatus("Настройки импортированы");
    } catch (error) {
      console.error(error);
      setStatus("Ошибка импорта настроек");
    }
  });
  mcpAddServerBtn.addEventListener("click", () => {
    const name = (mcpServerNameInput.value || "").trim();
    const url = (mcpServerUrlInput.value || "").trim();
    const settings = loadChatSettings();
    const nameError = getMcpServerNameError(name);
    if (nameError) {
      setMcpFormError(nameError, "name");
      mcpServerNameInput.focus();
      setStatus(nameError);
      return;
    }
    if (!url) {
      const message = "Укажите URL MCP сервера.";
      setMcpFormError(message, "url");
      mcpServerUrlInput.focus();
      setStatus(message);
      return;
    }
    const duplicate = findDuplicateMcpServer(settings, { name, url });
    if (duplicate) {
      const sameName = String(duplicate.name || "").trim().toLowerCase() === name.toLowerCase();
      const message = sameName
        ? "MCP сервер с таким именем уже добавлен."
        : "MCP сервер с таким URL уже добавлен.";
      setMcpFormError(message, sameName ? "name" : "url");
      (sameName ? mcpServerNameInput : mcpServerUrlInput).focus();
      setStatus(message);
      return;
    }
    const maxServers = chatCapabilities.custom_mcp_max_servers || 10;
    if (settings.mcpServers.length >= maxServers) {
      setStatus(`Лимит MCP серверов: ${maxServers}`);
      return;
    }
    setMcpFormError("");
    const serverId = generateSettingsId("mcp");
    const server = {
      id: serverId,
      name,
      url,
      enabled: true,
      tools: [],
      toolsCollapsed: false
    };
    settings.mcpServers.push(server);
    saveMcpToken(server, mcpServerTokenInput.value);
    saveChatSettings(settings);
    mcpServerNameInput.value = "";
    mcpServerUrlInput.value = "";
    mcpServerTokenInput.value = "";
    renderMcpSettings(settings);
    refreshSingleMcpServerTools(serverId);
  });
  mcpServerNameInput.addEventListener("input", () => setMcpFormError(""));
  mcpServerUrlInput.addEventListener("input", () => setMcpFormError(""));
  mcpActiveToolErrorClose.addEventListener("click", () => setMcpActiveToolError(""));
  mcpActiveToolSelect.addEventListener("change", () => {
    const settings = loadChatSettings();
    const value = mcpActiveToolSelect.value;
    if (!value) {
      settings.activeMapping = null;
      setMcpActiveToolError("");
    } else {
      const [serverId, toolName] = value.split("::");
      const nextMapping = { server_id: serverId, tool_name: toolName };
      if (sameMcpMapping(nextMapping, settings.activeFindMapping)) {
        const message = "Этот инструмент уже выбран во втором активном слоте.";
        setMcpActiveToolError(message);
        setStatus("Этот инструмент уже выбран.");
        renderMcpMapping(settings);
        return;
      }
      setMcpActiveToolError("");
      settings.activeMapping = nextMapping;
    }
    saveChatSettings(settings);
    renderMcpMapping(settings);
  });
  mcpActiveFindToolSelect.addEventListener("change", () => {
    const settings = loadChatSettings();
    const value = mcpActiveFindToolSelect.value;
    if (!value) {
      settings.activeFindMapping = null;
      setMcpActiveToolError("");
    } else {
      const [serverId, toolName] = value.split("::");
      const nextMapping = { server_id: serverId, tool_name: toolName };
      if (sameMcpMapping(nextMapping, settings.activeMapping)) {
        const message = "Этот инструмент уже выбран в первом активном слоте.";
        setMcpActiveToolError(message);
        setStatus("Этот инструмент уже выбран.");
        renderMcpMapping(settings);
        return;
      }
      setMcpActiveToolError("");
      settings.activeFindMapping = nextMapping;
    }
    saveChatSettings(settings);
    renderMcpMapping(settings);
  });

  // Helper function to save original HTML
  function saveOriginalHTML() {
    const messages = chatEl.querySelectorAll(".msg");
    messages.forEach(msg => {
      const content = msg.querySelector(".bubble .content");
      if (content && !content.querySelector(".highlight")) {
        messageOriginalHTML.set(content, content.innerHTML);
      }
    });
  }

  // Helper function to remove all highlights and restore original HTML
  function removeAllHighlights() {
    messageOriginalHTML.forEach((originalHTML, contentEl) => {
      if (contentEl.isConnected) {
        contentEl.innerHTML = originalHTML;
      } else {
        messageOriginalHTML.delete(contentEl);
      }
    });
  }

  function closeSearchRoleDropdown({ restoreFocus = false } = {}) {
    searchRoleFilterMenu.hidden = true;
    searchRoleFilterToggle.setAttribute("aria-expanded", "false");
    if (restoreFocus) {
      searchRoleFilterToggle.focus();
    }
  }

  function openSearchRoleDropdown() {
    searchRoleFilterMenu.hidden = false;
    searchRoleFilterToggle.setAttribute("aria-expanded", "true");
  }

  function focusSearchRoleOption(offset = 0) {
    const selectedIndex = Math.max(
      0,
      searchRoleFilterOptions.findIndex(option => option.dataset.value === searchRoleFilter.value)
    );
    const nextIndex = (selectedIndex + offset + searchRoleFilterOptions.length) % searchRoleFilterOptions.length;
    searchRoleFilterOptions[nextIndex].focus();
  }

  function setSearchRoleFilter(value, { notify = true } = {}) {
    const selectedOption = searchRoleFilterOptions.find(option => option.dataset.value === value)
      || searchRoleFilterOptions[0];
    const selectedValue = selectedOption.dataset.value;
    const selectedLabel = selectedOption.textContent.trim();

    searchRoleFilter.value = selectedValue;
    searchRoleFilterLabel.textContent = selectedLabel;
    searchRoleFilterToggle.title = `Фильтр сообщений: ${selectedLabel}`;
    searchRoleFilterOptions.forEach(option => {
      option.setAttribute("aria-selected", String(option === selectedOption));
    });

    if (notify) {
      searchRoleFilter.dispatchEvent(new Event("change", { bubbles: true }));
    }
  }

  function applySearchRoleFilter() {
    const role = searchRoleFilter.value;
    chatEl.classList.toggle("search-role-user", role === "user");
    chatEl.classList.toggle("search-role-assistant", role === "assistant");
  }

  function getSearchableMessages() {
    const role = searchRoleFilter.value;
    if (role === "user" || role === "assistant") {
      return Array.from(chatEl.querySelectorAll(`.msg.${role}`));
    }
    return Array.from(chatEl.querySelectorAll(".msg"));
  }

  function updateChatSearchUI(messageCount = getSearchableMessages().length) {
    const query = searchInput.value.trim();
    const matchCount = chatSearchMatches.length;

    if (!query) {
      searchResults.textContent = searchRoleFilter.value === "all"
        ? ""
        : `Сообщений: ${messageCount}`;
    } else if (matchCount === 0) {
      searchResults.textContent = "Не найдено";
    } else {
      searchResults.textContent = `${currentChatSearchIndex + 1} из ${matchCount}`;
    }

    const navigationDisabled = !query || matchCount === 0;
    searchPrevBtn.disabled = navigationDisabled;
    searchNextBtn.disabled = navigationDisabled;
  }

  function updateCurrentChatSearchMatch({ scroll = true } = {}) {
    chatSearchMatches.forEach(match => match.classList.remove("current"));
    if (currentChatSearchIndex < 0 || currentChatSearchIndex >= chatSearchMatches.length) {
      return;
    }

    const currentMatch = chatSearchMatches[currentChatSearchIndex];
    currentMatch.classList.add("current");

    if (scroll) {
      const matchRect = currentMatch.getBoundingClientRect();
      const chatRect = chatEl.getBoundingClientRect();
      if (matchRect.top < chatRect.top || matchRect.bottom > chatRect.bottom) {
        currentMatch.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    }
  }

  function navigateChatSearch(direction) {
    const matchCount = chatSearchMatches.length;
    if (matchCount === 0) return;

    currentChatSearchIndex = (currentChatSearchIndex + direction + matchCount) % matchCount;
    updateCurrentChatSearchMatch();
    updateChatSearchUI();
  }

  function openChatSearch() {
    searchContainer.classList.add("visible");
    applySearchRoleFilter();
    performChatSearch({ scrollToCurrent: false });
    searchInput.focus();
  }

  function closeChatSearch() {
    if (chatSearchRefreshTimer) {
      clearTimeout(chatSearchRefreshTimer);
      chatSearchRefreshTimer = null;
    }

    removeAllHighlights();
    messageOriginalHTML.clear();
    chatSearchMatches = [];
    currentChatSearchIndex = -1;
    searchInput.value = "";
    setSearchRoleFilter("all", { notify: false });
    closeSearchRoleDropdown();
    searchResults.textContent = "";
    searchPrevBtn.disabled = true;
    searchNextBtn.disabled = true;
    chatEl.classList.remove("search-role-user", "search-role-assistant");
    searchContainer.classList.remove("visible");
  }

  function scheduleChatSearchRefresh() {
    if (!searchContainer.classList.contains("visible")) return;
    if (chatSearchRefreshTimer) {
      clearTimeout(chatSearchRefreshTimer);
    }
    chatSearchRefreshTimer = setTimeout(() => {
      chatSearchRefreshTimer = null;
      performChatSearch({ preserveCurrent: true, scrollToCurrent: false });
    }, 200);
  }

  // Helper function to highlight text in HTML while preserving structure
  function highlightInHTML(html, query) {
    const tempDiv = document.createElement("div");
    tempDiv.innerHTML = html;

    function processNode(node) {
      if (node.nodeType === Node.TEXT_NODE) {
        const text = node.textContent;
        const lowerText = text.toLowerCase();
        const lowerQuery = query.toLowerCase();

        if (lowerText.includes(lowerQuery)) {
          const fragment = document.createDocumentFragment();
          let lastIndex = 0;
          let index = lowerText.indexOf(lowerQuery);

          while (index !== -1) {
            if (index > lastIndex) {
              fragment.appendChild(document.createTextNode(text.substring(lastIndex, index)));
            }

            const mark = document.createElement("span");
            mark.className = "highlight";
            mark.textContent = text.substring(index, index + query.length);
            fragment.appendChild(mark);

            lastIndex = index + query.length;
            index = lowerText.indexOf(lowerQuery, lastIndex);
          }

          if (lastIndex < text.length) {
            fragment.appendChild(document.createTextNode(text.substring(lastIndex)));
          }

          node.parentNode.replaceChild(fragment, node);
          return true;
        }
      } else if (node.nodeType === Node.ELEMENT_NODE) {
        if (node.classList && node.classList.contains("highlight")) {
          return false;
        }

        const children = Array.from(node.childNodes);
        let found = false;
        children.forEach(child => {
          if (processNode(child)) {
            found = true;
          }
        });
        return found;
      }
      return false;
    }

    processNode(tempDiv);
    return tempDiv.innerHTML;
  }

  function performChatSearch({ preserveCurrent = false, scrollToCurrent = true } = {}) {
    if (chatSearchRefreshTimer) {
      clearTimeout(chatSearchRefreshTimer);
      chatSearchRefreshTimer = null;
    }

    const query = searchInput.value.trim();
    const previousIndex = currentChatSearchIndex;

    applySearchRoleFilter();
    saveOriginalHTML();
    removeAllHighlights();
    chatSearchMatches = [];
    currentChatSearchIndex = -1;

    const messages = getSearchableMessages();
    if (!query) {
      updateChatSearchUI(messages.length);
      return;
    }

    messages.forEach(msg => {
      const content = msg.querySelector(".bubble .content");
      if (!content) return;

      // Check if content contains query (case-insensitive)
      if (content.textContent.toLowerCase().includes(query.toLowerCase())) {
        const originalHTML = messageOriginalHTML.get(content);
        if (originalHTML !== undefined) {
          const highlightedHTML = highlightInHTML(originalHTML, query);
          content.innerHTML = highlightedHTML;
          chatSearchMatches.push(...content.querySelectorAll(".highlight"));
        }
      }
    });

    if (chatSearchMatches.length > 0) {
      currentChatSearchIndex = preserveCurrent
        ? Math.min(Math.max(previousIndex, 0), chatSearchMatches.length - 1)
        : 0;
      updateCurrentChatSearchMatch({ scroll: scrollToCurrent });
    }

    updateChatSearchUI(messages.length);
  }

  closeSearchBtn.addEventListener("click", closeChatSearch);

  searchInput.addEventListener("input", () => {
    performChatSearch();
  });

  searchRoleFilter.addEventListener("change", () => {
    performChatSearch();
  });

  searchRoleFilterToggle.addEventListener("click", () => {
    if (searchRoleFilterMenu.hidden) {
      openSearchRoleDropdown();
    } else {
      closeSearchRoleDropdown();
    }
  });

  searchRoleFilterToggle.addEventListener("keydown", (event) => {
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      openSearchRoleDropdown();
      focusSearchRoleOption();
    } else if (event.key === "Escape" && !searchRoleFilterMenu.hidden) {
      event.preventDefault();
      event.stopPropagation();
      closeSearchRoleDropdown();
    }
  });

  searchRoleFilterOptions.forEach(option => {
    option.addEventListener("click", () => {
      setSearchRoleFilter(option.dataset.value);
      closeSearchRoleDropdown({ restoreFocus: true });
    });
  });

  searchRoleFilterMenu.addEventListener("keydown", (event) => {
    const activeIndex = searchRoleFilterOptions.indexOf(document.activeElement);
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const direction = event.key === "ArrowDown" ? 1 : -1;
      const nextIndex = (Math.max(activeIndex, 0) + direction + searchRoleFilterOptions.length)
        % searchRoleFilterOptions.length;
      searchRoleFilterOptions[nextIndex].focus();
    } else if (event.key === "Home" || event.key === "End") {
      event.preventDefault();
      const edgeIndex = event.key === "Home" ? 0 : searchRoleFilterOptions.length - 1;
      searchRoleFilterOptions[edgeIndex].focus();
    } else if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      if (activeIndex >= 0) {
        searchRoleFilterOptions[activeIndex].click();
      }
    } else if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      closeSearchRoleDropdown({ restoreFocus: true });
    } else if (event.key === "Tab") {
      closeSearchRoleDropdown();
    }
  });

  document.addEventListener("click", (event) => {
    if (!searchRoleDropdown.contains(event.target)) {
      closeSearchRoleDropdown();
    }
  });

  searchInput.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      navigateChatSearch(event.shiftKey ? -1 : 1);
    }
  });

  searchContainer.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      closeChatSearch();
      searchBtn.focus();
    }
  });

  searchPrevBtn.addEventListener("click", () => navigateChatSearch(-1));
  searchNextBtn.addEventListener("click", () => navigateChatSearch(1));


  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    await chatCapabilitiesReady;
    if (streaming) return;
    const inputValue = input.value || "";
    const message = inputValue.trim();
    const fileManager = window.fileAttachmentManager;
    const attachments = [...(fileManager?.attachedFiles || [])];
    if (!message && !attachments.length) return;

    const skipUserMessage = window.__skipUserMessage || false;
    window.__skipUserMessage = false;
    let conversation = conversationsManager.getActive();
    if (!conversation || (
      conversation.conversation_id && (conversation.api_mode || "edt") !== chatCapabilities.api_mode
    )) {
      conversation = conversationsManager.createConversation();
      switchToConversation(conversation.id);
    }

    const attachedFilesInfo = attachments.length ? attachments.map(fileData => ({
      name: fileData.file.name,
      size: fileData.file.size,
      content: fileData.content,
      type: fileData.file.type || "text/plain",
    })) : null;
    const fullMessage = message + (attachments.length ? fileManager.getAttachedFilesContent() : "");
    const ts = Date.now();
    const controller = new AbortController();
    const request = { conversationId: conversation.id, close: () => controller.abort() };
    let confirmed = false;
    async function confirmUserMessage(savedConversation) {
      if (confirmed) return;
      confirmed = true;
      if (input.value === inputValue) {
        input.value = "";
        input.style.height = "auto";
      }
      if (attachments.length) fileManager.clearAttachedFiles(attachments);
      if (!skipUserMessage) {
        appendMessage("user", message, false, ts, null, attachedFilesInfo);
        await saveMessageToHistory({
          role: "user", text: message, ts, convId: savedConversation.conversation_id, files: attachedFilesInfo,
        }, savedConversation);
        renderConversationsList();
        setStreamingUIState(true);
      }
    }

    setStatus("Отправка...", true);
    currentAssistantBubble = null;
    currentEventSource = request;
    streaming = true;
    setStreamingUIState(true);
    setStopMode();

    try {
      const warnings = await startStream(fullMessage, conversation, controller.signal, confirmUserMessage);
      if (!controller.signal.aborted) setStatus(warnings.length ? warnings.join(" · ") : "Готово");
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error.code === "api_mode_mismatch") {
        await loadChatCapabilities();
        if (controller.signal.aborted) return;
        applySettingsCapabilityState();
        switchToConversation(conversationsManager.createConversation().id);
        setStatus("Режим изменился. Отправьте черновик в новой беседе.");
      } else {
        appendMessage("assistant", "Ошибка: " + (error.message || "Связь с сервером прервана."));
        setStatus("Ошибка");
      }
    } finally {
      if (currentEventSource === request) {
        currentEventSource = null;
        currentAssistantBubble = null;
        streaming = false;
        setStreamingUIState(false);
        setSendMode();
      }
    }
  });

  // Creates a reasoning block inside bubbleWrap and fills it with text
  function _renderReasoningBlock(bubbleWrap, text, open = true) {
    const bubble = bubbleWrap.querySelector(".bubble");
    if (!bubble) return;
    let block = bubbleWrap.querySelector(".reasoning-block");
    if (!block) {
      block = document.createElement("details");
      block.className = "reasoning-block";
      const summary = document.createElement("summary");
      summary.textContent = "🤔 Рассуждения";
      const rc = document.createElement("div");
      rc.className = "reasoning-content";
      block.appendChild(summary);
      block.appendChild(rc);
      // Insert before .content
      const content = bubble.querySelector(".content");
      bubble.insertBefore(block, content);
    }
    if (open) block.setAttribute("open", "");
    else block.removeAttribute("open");
    const rc = block.querySelector(".reasoning-content");
    if (rc) rc.textContent = text;
    return block;
  }

  // Appends reasoning delta in real time during streaming
  function appendReasoning(delta) {
    if (!delta) return;

    // Create assistant bubble if it doesn't exist yet:
    // reasoning-chunks arrive before the first text-delta
    if (!currentAssistantBubble) {
      appendMessage("assistant", "", false);
    }

    // Accumulate in dataset for saving to history
    const prev = currentAssistantBubble.dataset.reasoning || "";
    currentAssistantBubble.dataset.reasoning = prev + delta;

    // Find or create the block — accumulate already collected text
    const block = _renderReasoningBlock(currentAssistantBubble, currentAssistantBubble.dataset.reasoning, true);
    const rc = block ? block.querySelector(".reasoning-content") : null;
    if (rc) rc.scrollTop = rc.scrollHeight;
  }

  async function startStream(message, conversation, signal, confirmUserMessage) {
    const conversationId = conversation.conversation_id || null;
    const mode = conversationId ? conversation.api_mode || "edt" : chatCapabilities.api_mode;
    let parentUuid = conversation.parent_uuid || null;
    if (conversationId && !Object.hasOwn(conversation, "parent_uuid")) {
      const last = conversationsManager.loadHistory(conversation.id).reverse().find(
        item => item.role === "assistant" && item.message_id,
      );
      parentUuid = last?.message_id || null;
    }
    const response = await fetch("api/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        message,
        conversation_id: conversationId,
        api_mode: mode,
        create_new_session: !conversationId,
        programming_language: null,
        parent_uuid: conversationId ? parentUuid : null,
        ...buildStreamCustomization(chatCapabilities, mode),
      }),
      signal,
    });
    if (!response.ok) {
      const data = await response.json().catch(() => ({}));
      const error = new Error(data.error?.message || ("Ошибка HTTP " + response.status));
      error.code = data.error?.code;
      throw error;
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    let finished = false;
    let streamError = null;
    const warnings = [];
    let savedConversation = conversation;
    setStatus("Стрим...", true);

    function rememberConversation(updated) {
      if (!updated) throw new Error("Беседа изменилась в другой вкладке.");
      savedConversation = updated;
    }

    const listeners = {};
    const es = {
      addEventListener(event, listener) {
        listeners[event] = listener;
      },
      emit(event, data) {
        return listeners[event]?.({ data });
      },
    };

    es.addEventListener("mcp_warning", ev => {
      const message = JSON.parse(ev.data).message;
      warnings.push(message);
      setStatus(message, true);
    });
    es.addEventListener("meta", async (ev) => {
      const data = JSON.parse(ev.data);
      if (data.conversation_id) {
        rememberConversation(await conversationsManager.updateApiConversationId(
          conversation.id, data.conversation_id, data.api_mode || mode, savedConversation, data.deletion_key,
        ));
        if (conversationsManager.getActive()?.id === conversation.id) setSession(data.conversation_id);
      }
      if (mode === "edt") await confirmUserMessage(savedConversation);
    });
    es.addEventListener("accepted", async (ev) => {
      if (mode === "public") {
        const messageId = JSON.parse(ev.data).message_id;
        if (!messageId) throw new Error("Отсутствует подтверждение сообщения Напарником.");
        rememberConversation(await conversationsManager.acceptApiMessage(
          conversation.id, messageId, savedConversation,
        ));
        await confirmUserMessage(savedConversation);
      }
    });
    es.addEventListener("replace", (ev) => {
      const data = JSON.parse(ev.data);
      if (!currentAssistantBubble && !data.text && !data.reasoning) return;
      appendMessage("assistant", data.text || "", true, null, null, null, null, null, null, "replace");
      if (data.message_id) currentAssistantBubble.dataset.messageId = data.message_id;
      if ("reasoning" in data) {
        currentAssistantBubble.dataset.reasoning = data.reasoning || "";
        if (data.reasoning) {
          _renderReasoningBlock(currentAssistantBubble, data.reasoning);
        } else {
          currentAssistantBubble.querySelector(".reasoning-block")?.remove();
        }
      }
    });

    es.addEventListener("reset", () => {
      // Server detected upstream restart - remove old bubble and start fresh
      if (currentAssistantBubble) {
        // Remove the incomplete bubble from DOM
        currentAssistantBubble.remove();
        currentAssistantBubble = null;
      }
    });

    es.addEventListener("delta", (ev) => {
      try {
        const d = JSON.parse(ev.data);
        // Debug: enable with localStorage.setItem("onec_debug_stream", "1")
        if (localStorage.getItem("onec_debug_stream") === "1") {
          const t = String(d.text || "");
          console.debug("[SSE delta]", { len: t.length, head: t.slice(0, 80), tail: t.slice(-80) });
        }
        appendMessage("assistant", d.text || "", true, null, null, null, null, null, null, d.exact ? "delta" : "legacy");

        if (d.message_id && currentAssistantBubble) {
          currentAssistantBubble.dataset.messageId = d.message_id;
        }
      } catch (_) {}
    });

    es.addEventListener("reasoning", (ev) => {
      try {
        const d = JSON.parse(ev.data);
        appendReasoning(d.text || "");
      } catch (_) {}
    });

    es.addEventListener("tool_call", (ev) => {
      try {
        const d = JSON.parse(ev.data);
        appendToolCall(toolBlockId(d), d.tool_name, d.request_markdown);
      } catch (_) {}
    });

    es.addEventListener("tool_progress", () => setStatus("Выполняется инструмент…", true));

    es.addEventListener("tool_result", (ev) => {
      try {
        const d = JSON.parse(ev.data);
        updateToolResult(toolBlockId(d), d.response_markdown, d.response_details || [], d.hide_after);
      } catch (_) {}
    });

    es.addEventListener("tool_followup", (ev) => {
      try {
        const d = JSON.parse(ev.data);
        updateToolFollowup(toolBlockId(d), d.text || "");
      } catch (_) {}
    });

    es.addEventListener("tokens", (ev) => {
      try {
        const d = JSON.parse(ev.data);
        if (currentAssistantBubble) {
          // Store token info in bubble dataset
          currentAssistantBubble.dataset.inputTokens = d.input_tokens || 0;
          currentAssistantBubble.dataset.outputTokens = d.output_tokens || 0;
          currentAssistantBubble.dataset.totalTokens = d.total_tokens || 0;
          currentAssistantBubble.dataset.tokensEstimated = String(d.estimated === true);

          // Accumulate tokens for conversation total
          totalInputTokens += d.input_tokens || 0;
          totalOutputTokens += d.output_tokens || 0;
          updateTokensDisplay();

          // Update token tooltip content
          const bubble = currentAssistantBubble.querySelector(".bubble");
          const tokenTooltip = bubble ? bubble.querySelector(".token-tooltip") : null;
          if (tokenTooltip) {
            tokenTooltip.innerHTML = `
              ${d.estimated ? '<div class="token-estimate">Локальная оценка</div>' : ""}
              <div class="token-row">
                <span class="token-label">Исходящие:</span>
                <span class="token-value">${d.input_tokens || 0}</span>
              </div>
              <div class="token-separator"></div>
              <div class="token-row">
                <span class="token-label">Входящие:</span>
                <span class="token-value">${d.output_tokens || 0}</span>
              </div>
              <div class="token-separator"></div>
              <div class="token-row">
                <span class="token-label">Всего:</span>
                <span class="token-value">${d.total_tokens || 0}</span>
              </div>
            `;
          }
        }
      } catch (e) {
        console.error("Token event parsing error:", e);
      }
    });

    es.addEventListener("done", async (ev) => {
      finished = true;
      const messageId = JSON.parse(ev.data).message_id || currentAssistantBubble?.dataset.messageId;
      if (messageId) {
        rememberConversation(await conversationsManager.updateApiParent(conversation.id, messageId, savedConversation));
      }
      if (!currentAssistantBubble) return;

      const bubble = currentAssistantBubble;
      const ts = Date.now();
      const meta = bubble.querySelector(".meta");
      if (meta) meta.textContent = formatTs(ts);
      bubble.querySelectorAll(".reasoning-block, .tool-call-block").forEach(block => block.removeAttribute("open"));
      await saveMessageToHistory({
        role: "assistant",
        text: bubble.dataset.raw || "",
        reasoning: bubble.dataset.reasoning || "",
        tool_calls: JSON.parse(bubble.dataset.toolCalls || "[]"),
        ts,
        convId: savedConversation.conversation_id,
        tokens: {
          input_tokens: Number(bubble.dataset.inputTokens || 0),
          output_tokens: Number(bubble.dataset.outputTokens || 0),
          total_tokens: Number(bubble.dataset.totalTokens || 0),
          estimated: bubble.dataset.tokensEstimated === "true",
        },
        message_id: messageId,
      }, savedConversation);
      renderConversationsList();
    });
    es.addEventListener("error", (ev) => {
      const data = JSON.parse(ev.data);
      streamError = new Error(data.message || "Не удалось получить ответ.");
      streamError.code = data.error_type;
    });

    try {
      let currentEvent = "message";
      while (!finished && !streamError && !signal.aborted) {
        const { done, value } = await reader.read();
        if (done || signal.aborted) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() || "";
        for (const line of lines) {
          if (!line.trim()) {
            currentEvent = "message";
          } else if (line.startsWith("event: ")) {
            currentEvent = line.slice(7).trim();
          } else if (line.startsWith("data: ")) {
            await es.emit(currentEvent, line.slice(6));
            if (finished || streamError || signal.aborted) break;
          }
        }
      }
      if (streamError) throw streamError;
      if (!finished && !signal.aborted) throw new Error("Поток завершился до получения полного ответа.");
    } finally {
      await reader.cancel().catch(() => {});
    }
    return warnings;
  }
})();

// Code Format Menu - контекстное меню для форматирования кода
class CodeFormatMenu {
  constructor() {
    this.textarea = document.getElementById('message-input');
    this.menu = document.getElementById('format-menu');
    this.isMenuOpen = false;
    this.selectedText = '';
    this.selectionStart = 0;
    this.selectionEnd = 0;

    this.init();
  }

  init() {
    // Показать меню при выделении текста
    this.textarea.addEventListener('mouseup', () => this.handleSelection());
    this.textarea.addEventListener('keyup', () => this.handleSelection());

    // Обработка вставки из буфера обмена
    this.textarea.addEventListener('paste', (e) => {
      // Получаем вставленный текст из буфера сразу
      const pastedText = e.clipboardData?.getData('text') || '';

      // Проверяем, что текст многострочный (содержит переносы строк)
      const isMultiline = /[\n\r]/.test(pastedText);

      if (pastedText.trim().length > 1 && isMultiline) {
        // Сохраняем позицию курсора ДО вставки
        const startBeforePaste = this.textarea.selectionStart;

        // Небольшая задержка, чтобы текст успел вставиться
        setTimeout(() => {
          // Вычисляем позицию вставленного текста
          const pasteStart = startBeforePaste;
          const pasteEnd = startBeforePaste + pastedText.length;

          // Выделяем вставленный текст
          this.textarea.setSelectionRange(pasteStart, pasteEnd);

          // Обновляем переменные выделения
          this.selectedText = pastedText;
          this.selectionStart = pasteStart;
          this.selectionEnd = pasteEnd;

          // Показываем меню
          this.showMenu();
        }, 10);
      }
    });

    // Обработка кликов по кнопкам форматирования
    this.menu.querySelectorAll('.format-btn').forEach(btn => {
      btn.addEventListener('click', (e) => {
        const format = e.currentTarget.dataset.format;
        this.applyFormat(format);
      });
    });

    // Закрытие меню при клике вне его
    document.addEventListener('click', (e) => {
      if (!this.menu.contains(e.target) && e.target !== this.textarea) {
        this.hideMenu();
      }
    });

    // Закрытие по Escape
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && this.isMenuOpen) {
        this.hideMenu();
      }
    });

    // Скрыть меню при начале нового выделения
    this.textarea.addEventListener('mousedown', () => {
      if (this.isMenuOpen) {
        this.hideMenu();
      }
    });

    // Горячие клавиши: Ctrl+Shift+1 для 1С, Ctrl+Shift+X для XML
    this.textarea.addEventListener('keydown', (e) => {
      // Ctrl+Shift+1 для 1С
      if (e.ctrlKey && e.shiftKey && e.key === '!') { // ! это Shift+1
        e.preventDefault();
        if (this.textarea.selectionStart !== this.textarea.selectionEnd) {
          this.selectedText = this.textarea.value.substring(
            this.textarea.selectionStart,
            this.textarea.selectionEnd
          );
          this.selectionStart = this.textarea.selectionStart;
          this.selectionEnd = this.textarea.selectionEnd;
          this.applyFormat('1c');
        }
      }
      // Ctrl+Shift+X для XML
      if (e.ctrlKey && e.shiftKey && e.key === 'X') {
        e.preventDefault();
        if (this.textarea.selectionStart !== this.textarea.selectionEnd) {
          this.selectedText = this.textarea.value.substring(
            this.textarea.selectionStart,
            this.textarea.selectionEnd
          );
          this.selectionStart = this.textarea.selectionStart;
          this.selectionEnd = this.textarea.selectionEnd;
          this.applyFormat('xml');
        }
      }
    });
  }

  handleSelection() {
    const start = this.textarea.selectionStart;
    const end = this.textarea.selectionEnd;

    // Проверяем, есть ли выделенный текст
    if (start !== end) {
      this.selectedText = this.textarea.value.substring(start, end);
      this.selectionStart = start;
      this.selectionEnd = end;

      // Показываем меню только если выделено больше 1 символа
      if (this.selectedText.trim().length > 1) {
        this.showMenu();
      }
    } else {
      this.hideMenu();
    }
  }

  showMenu() {
    // Позиционирование меню относительно textarea
    const textareaRect = this.textarea.getBoundingClientRect();

    // Позиция: в верхнем правом углу textarea
    this.menu.style.top = `${textareaRect.top}px`;
    this.menu.style.left = `${textareaRect.right - 150}px`; // 150px примерная ширина меню

    // Подсветить наиболее вероятный язык
    const detectedLang = this.detectLanguage(this.selectedText);
    this.menu.querySelectorAll('.format-btn').forEach(btn => {
      btn.classList.toggle('suggested', btn.dataset.format === detectedLang);
    });

    this.menu.classList.remove('hidden');
    this.isMenuOpen = true;
  }

  hideMenu() {
    this.menu.classList.add('hidden');
    this.isMenuOpen = false;
  }

  detectLanguage(code) {
    // Если есть ключевые слова 1С
    if (/\b(Функция|Процедура|КонецФункции|КонецПроцедуры|Если|Тогда|Для|Каждого|Из|Цикл|Function|Procedure|EndFunction|EndProcedure)\b/i.test(code)) {
      return '1c';
    }
    // Если XML
    if (/^\s*<\?xml|^\s*<[a-zA-Z][\w\-:]*[^>]*>/.test(code.trim())) {
      return 'xml';
    }
    return null;
  }

  applyFormat(lang) {
    // Получаем текущее значение textarea
    const text = this.textarea.value;

    // Формируем код с markdown-тегами
    const formattedCode = `\`\`\`${lang}\n${this.selectedText}\n\`\`\``;

    // Заменяем выделенный текст на отформатированный
    const newText =
      text.substring(0, this.selectionStart) +
      formattedCode +
      text.substring(this.selectionEnd);

    // Обновляем значение textarea
    this.textarea.value = newText;

    // Устанавливаем курсор после вставленного кода
    const newCursorPos = this.selectionStart + formattedCode.length;
    this.textarea.setSelectionRange(newCursorPos, newCursorPos);

    // Фокус обратно на textarea
    this.textarea.focus();

    // Скрываем меню
    this.hideMenu();

    // Показать уведомление
    this.showNotification(`Код оформлен как ${lang.toUpperCase()}`);
  }

  showNotification(message) {
    // Простое уведомление
    const notification = document.createElement('div');
    notification.className = 'format-notification';
    notification.textContent = message;
    document.body.appendChild(notification);

    setTimeout(() => {
      notification.classList.add('show');
    }, 10);

    setTimeout(() => {
      notification.classList.remove('show');
      setTimeout(() => notification.remove(), 300);
    }, 2000);
  }
}

// Инициализация CodeFormatMenu при загрузке страницы
document.addEventListener('DOMContentLoaded', () => {
  window.codeFormatMenu = new CodeFormatMenu();
});

// File attachment manager
class FileAttachmentManager {
  constructor() {
    this.attachBtn = document.getElementById('attach-btn');
    this.fileInput = document.getElementById('file-input');
    this.attachedFilesContainer = document.getElementById('attached-files');
    this.attachedFiles = []; // Array to store {file: File, content: string, size: number}
    this.maxSizeKB = 500; // Default, will be loaded from config

    this.init();
  }

  async init() {
    // Load configuration from server
    await this.loadConfig();

    // Click attach button to open file picker
    this.attachBtn.addEventListener('click', () => {
      this.fileInput.click();
    });

    // Handle file selection
    this.fileInput.addEventListener('change', async (e) => {
      await this.handleFileSelection(e.target.files);
      // Clear input to allow selecting same file again
      e.target.value = '';
    });
  }

  async loadConfig() {
    try {
      const response = await fetch("api/config");
      if (response.ok) {
        const config = await response.json();
        this.maxSizeKB = config.max_attached_files_size_kb || 500;
      }
    } catch (error) {
      console.warn('Failed to load chat config, using defaults:', error);
    }
  }

  async handleFileSelection(files) {
    const validExtensions = ['.bsl', '.xml', '.txt'];
    let addedCount = 0;

    for (const file of files) {
      const fileName = file.name.toLowerCase();
      const hasValidExtension = validExtensions.some(ext => fileName.endsWith(ext));

      if (!hasValidExtension) {
        this.showNotification(`Файл "${file.name}" пропущен. Разрешены только .bsl, .xml и .txt файлы.`, 'error');
        continue;
      }

      // Check if file already attached
      if (this.attachedFiles.some(f => f.file.name === file.name)) {
        this.showNotification(`Файл "${file.name}" уже прикреплен.`, 'warning');
        continue;
      }

      try {
        const content = await this.readFileContent(file);
        const sizeKB = file.size / 1024;

        // Check if adding this file would exceed the limit
        const currentTotalSizeKB = this.getTotalSizeKB();
        if (currentTotalSizeKB + sizeKB > this.maxSizeKB) {
          this.showNotification(
            `Файл "${file.name}" (${this.formatSize(file.size)}) не может быть прикреплен. ` +
            `Превышен лимит: ${this.formatSize(this.maxSizeKB * 1024)}. ` +
            `Текущий размер: ${this.formatSize(currentTotalSizeKB * 1024)}.`,
            'error'
          );
          continue;
        }

        this.attachedFiles.push({ file, content, size: file.size });
        addedCount++;
      } catch (error) {
        this.showNotification(`Ошибка при чтении файла "${file.name}".`, 'error');
        console.error('File read error:', error);
      }
    }

    // Render all attached files once after processing all files
    if (addedCount > 0) {
      this.renderAttachedFiles();
      if (addedCount === 1) {
        this.showNotification(`Прикреплен 1 файл.`, 'success');
      } else {
        this.showNotification(`Прикреплено файлов: ${addedCount}.`, 'success');
      }
    }
  }

  readFileContent(file) {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = (e) => resolve(e.target.result);
      reader.onerror = (e) => reject(e);
      reader.readAsText(file, 'UTF-8');
    });
  }

  renderAttachedFiles() {
    if (this.attachedFiles.length === 0) {
      this.attachedFilesContainer.classList.remove('has-files');
      this.attachedFilesContainer.innerHTML = '';
      return;
    }

    this.attachedFilesContainer.classList.add('has-files');
    this.attachedFilesContainer.innerHTML = '';

    this.attachedFiles.forEach((fileData, index) => {
      const item = document.createElement('div');
      item.className = 'attached-file-item';

      const icon = document.createElement('span');
      icon.className = 'attached-file-icon';
      const fileName = fileData.file.name.toLowerCase();
      if (fileName.endsWith('.xml')) {
        icon.textContent = '🏷️';
      } else if (fileName.endsWith('.txt')) {
        icon.textContent = '📄';
      } else {
        icon.textContent = '📝';
      }

      const name = document.createElement('span');
      name.className = 'attached-file-name';
      name.textContent = fileData.file.name;
      name.title = fileData.file.name;

      const removeBtn = document.createElement('button');
      removeBtn.className = 'attached-file-remove';
      removeBtn.innerHTML = '✕';
      removeBtn.title = 'Удалить файл';
      removeBtn.addEventListener('click', () => this.removeFile(index));

      item.appendChild(icon);
      item.appendChild(name);
      item.appendChild(removeBtn);
      this.attachedFilesContainer.appendChild(item);
    });
  }

  removeFile(index) {
    const fileName = this.attachedFiles[index].file.name;
    this.attachedFiles.splice(index, 1);
    this.renderAttachedFiles();
    this.showNotification(`Файл "${fileName}" удален.`, 'info');
  }

  getAttachedFilesContent() {
    if (this.attachedFiles.length === 0) {
      return '';
    }

    let filesContent = '\n\n';

    for (const fileData of this.attachedFiles) {
      const fileName = fileData.file.name;
      const lowerFileName = fileName.toLowerCase();

      let extension;
      if (lowerFileName.endsWith('.xml')) {
        extension = 'xml';
      } else if (lowerFileName.endsWith('.txt')) {
        extension = 'text';
      } else {
        extension = '1c';
      }

      filesContent += `--- Прикрепленный файл: ${fileName} ---\n`;
      filesContent += `\`\`\`${extension}\n`;
      filesContent += fileData.content;
      filesContent += `\n\`\`\`\n\n`;
    }

    return filesContent;
  }

  clearAttachedFiles(files = this.attachedFiles) {
    this.attachedFiles = this.attachedFiles.filter(file => !files.includes(file));
    this.renderAttachedFiles();
  }

  getTotalSizeKB() {
    return this.attachedFiles.reduce((sum, fileData) => sum + (fileData.size / 1024), 0);
  }

  formatSize(bytes) {
    if (bytes < 1024) {
      return `${bytes} байт`;
    } else if (bytes < 1024 * 1024) {
      return `${(bytes / 1024).toFixed(1)} КБ`;
    } else {
      return `${(bytes / (1024 * 1024)).toFixed(1)} МБ`;
    }
  }

  showNotification(message, type = 'info') {
    const notification = document.createElement('div');
    notification.className = 'format-notification';
    notification.textContent = message;

    // Set color based on type
    if (type === 'error') {
      notification.style.background = 'var(--err)';
    } else if (type === 'warning') {
      notification.style.background = 'var(--warn)';
    } else if (type === 'success') {
      notification.style.background = 'var(--ok)';
    }

    document.body.appendChild(notification);

    setTimeout(() => {
      notification.classList.add('show');
    }, 10);

    setTimeout(() => {
      notification.classList.remove('show');
      setTimeout(() => notification.remove(), 300);
    }, 3000);
  }
}

// Keyboard shortcuts: Enter = send, Shift+Enter = newline
document.addEventListener("DOMContentLoaded", () => {
  const form = document.getElementById("send-form");
  const input = document.getElementById("message-input");
  const sendStopBtn = document.getElementById("send-stop-btn");

  if (input && form && sendStopBtn) {
    // Auto-resize textarea as user types
    function autoResize() {
      input.style.height = 'auto';
      input.style.height = Math.min(input.scrollHeight, 300) + 'px';
    }

    input.addEventListener("input", autoResize);

    // Initial resize
    autoResize();

    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        if (!sendStopBtn.disabled) {
          // Triggers the existing submit handler
          if (typeof form.requestSubmit === "function") {
            form.requestSubmit();
          } else {
            form.dispatchEvent(new Event("submit", { cancelable: true, bubbles: true }));
          }
        }
      }
    });
  }

  // Initialize file attachment manager
  window.fileAttachmentManager = new FileAttachmentManager();

  // Mermaid fullscreen modal handler
  let mermaidModal = null;
  let modalZoom = 1;
  // The .mermaid element the fullscreen view was opened from, so its SVG can be
  // pulled in again after a re-render.
  let fullscreenMermaidSource = null;

  function refreshMermaidModalContent() {
    if (!mermaidModal || mermaidModal.element.style.display === 'none') return;
    if (!fullscreenMermaidSource || !fullscreenMermaidSource.isConnected) return;
    mermaidModal.show(fullscreenMermaidSource.innerHTML);
  }

  function createMermaidModal() {
    if (mermaidModal) return mermaidModal;

    // Create modal overlay
    const modal = document.createElement('div');
    modal.id = 'mermaid-fullscreen-modal';
    modal.style.cssText = `
      display: none;
      position: fixed;
      top: 0;
      left: 0;
      width: 100%;
      height: 100%;
      background: var(--modal-scrim);
      z-index: 10000;
      overflow: auto;
    `;

    // Create content container with overflow
    const content = document.createElement('div');
    content.className = 'mermaid-fullscreen-content';
    content.style.cssText = `
      position: relative;
      width: 100%;
      height: 100%;
      padding: 60px 20px 20px;
      box-sizing: border-box;
      overflow: auto;
    `;

    // Create centering wrapper
    const centerWrapper = document.createElement('div');
    centerWrapper.className = 'mermaid-center-wrapper';
    centerWrapper.style.cssText = `
      min-height: 100%;
      display: flex;
      align-items: center;
      justify-content: center;
    `;

    // Create diagram wrapper that will expand based on scale
    const diagramWrapper = document.createElement('div');
    diagramWrapper.className = 'mermaid-fullscreen-wrapper';
    diagramWrapper.style.cssText = `
      position: relative;
      display: inline-block;
    `;

    // Create diagram container
    const diagramContainer = document.createElement('div');
    diagramContainer.className = 'mermaid-fullscreen-diagram';
    diagramContainer.style.cssText = `
      transform-origin: center center;
      transition: transform 0.2s ease;
    `;

    // Create controls bar
    const controls = document.createElement('div');
    controls.className = 'mermaid-fullscreen-controls';
    controls.style.cssText = `
      position: fixed;
      top: 10px;
      right: 10px;
      display: flex;
      gap: 8px;
      z-index: 10001;
    `;

    const buttonStyle = `
      padding: 8px 16px;
      border-radius: 8px;
      border: 1px solid rgba(var(--on-surface-rgb), 0.3);
      background: var(--hover);
      color: var(--text);
      cursor: pointer;
      font-size: 14px;
      font-weight: 500;
      transition: all 0.2s ease;
    `;

    // Zoom out button
    const zoomOutBtn = document.createElement('button');
    zoomOutBtn.textContent = '−';
    zoomOutBtn.title = 'Уменьшить (Ctrl + колесико вниз)';
    zoomOutBtn.style.cssText = buttonStyle;

    // Zoom in button
    const zoomInBtn = document.createElement('button');
    zoomInBtn.textContent = '+';
    zoomInBtn.title = 'Увеличить (Ctrl + колесико вверх)';
    zoomInBtn.style.cssText = buttonStyle;

    // Reset zoom button
    const resetBtn = document.createElement('button');
    resetBtn.textContent = '100%';
    resetBtn.title = 'Сбросить масштаб';
    resetBtn.style.cssText = buttonStyle;

    // Close button
    const closeBtn = document.createElement('button');
    closeBtn.textContent = '✕';
    closeBtn.title = 'Закрыть (ESC)';
    closeBtn.style.cssText = buttonStyle;

    controls.appendChild(zoomOutBtn);
    controls.appendChild(zoomInBtn);
    controls.appendChild(resetBtn);
    controls.appendChild(closeBtn);

    diagramWrapper.appendChild(diagramContainer);
    centerWrapper.appendChild(diagramWrapper);
    content.appendChild(centerWrapper);
    modal.appendChild(controls);
    modal.appendChild(content);
    document.body.appendChild(modal);

    // Store natural SVG dimensions
    let naturalSvgWidth = 0;
    let naturalSvgHeight = 0;

    // Event handlers
    function updateZoom(newZoom) {
      modalZoom = Math.max(0.1, Math.min(100, newZoom)); // 10% to 10000%
      diagramContainer.style.transform = `scale(${modalZoom})`;
      resetBtn.textContent = `${Math.round(modalZoom * 100)}%`;

      // Update wrapper and center wrapper sizes to account for scale
      if (naturalSvgWidth && naturalSvgHeight) {
        // Set wrapper to natural size (where transform will be applied)
        diagramWrapper.style.width = `${naturalSvgWidth}px`;
        diagramWrapper.style.height = `${naturalSvgHeight}px`;

        // Set centerWrapper min-size to scaled dimensions for proper scrolling
        const scaledWidth = naturalSvgWidth * modalZoom;
        const scaledHeight = naturalSvgHeight * modalZoom;
        centerWrapper.style.minWidth = `${scaledWidth}px`;
        centerWrapper.style.minHeight = `${scaledHeight}px`;
      }
    }

    zoomInBtn.addEventListener('click', () => updateZoom(modalZoom + 0.25));
    zoomOutBtn.addEventListener('click', () => updateZoom(modalZoom - 0.25));
    resetBtn.addEventListener('click', () => updateZoom(1));

    closeBtn.addEventListener('click', () => {
      modal.style.display = 'none';
      modalZoom = 1;
      updateZoom(1);
    });

    // Close on overlay click
    modal.addEventListener('click', (e) => {
      if (e.target === modal || e.target === content) {
        modal.style.display = 'none';
        modalZoom = 1;
        updateZoom(1);
      }
    });

    // ESC to close
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && modal.style.display === 'flex') {
        modal.style.display = 'none';
        modalZoom = 1;
        updateZoom(1);
      }
    });

    // Mouse wheel zoom with Ctrl
    diagramContainer.addEventListener('wheel', (e) => {
      if (e.ctrlKey || e.metaKey) {
        e.preventDefault();
        const delta = e.deltaY > 0 ? -0.1 : 0.1;
        updateZoom(modalZoom + delta);
      }
    }, { passive: false });

    mermaidModal = {
      element: modal,
      diagramContainer,
      show: (svgContent) => {
        // Insert SVG first
        diagramContainer.innerHTML = svgContent;

        // Reset transform for accurate measurement
        diagramContainer.style.transform = 'scale(1)';

        // Show modal to measure sizes
        modal.style.display = 'flex';

        // Get SVG dimensions
        const svg = diagramContainer.querySelector('svg');
        if (svg) {
          // Force reflow to get accurate dimensions
          void svg.offsetWidth;

          // Get natural size of SVG (without any transform)
          const svgRect = svg.getBoundingClientRect();
          naturalSvgWidth = svgRect.width || 800;
          naturalSvgHeight = svgRect.height || 600;

          // Get available viewport space (account for padding and controls)
          const availableWidth = window.innerWidth * 0.90;  // 90% of viewport width
          const availableHeight = window.innerHeight * 0.85; // 85% of viewport height

          // Calculate scale to fit screen
          const scaleX = availableWidth / naturalSvgWidth;
          const scaleY = availableHeight / naturalSvgHeight;

          // Use the smaller scale to ensure it fits both dimensions
          const optimalScale = Math.min(scaleX, scaleY); // No max limit for initial scale
          const finalScale = Math.max(optimalScale, 1); // Minimum 1x

          modalZoom = finalScale;
          updateZoom(finalScale);
        } else {
          naturalSvgWidth = 0;
          naturalSvgHeight = 0;
          modalZoom = 1;
          updateZoom(1);
        }
      }
    };

    return mermaidModal;
  }

  // Listen for fullscreen event from markdown.js
  document.addEventListener('mermaid-fullscreen', (e) => {
    const modal = createMermaidModal();
    fullscreenMermaidSource = e.detail.source || null;
    modal.show(e.detail.svg);
  });
});

// File Viewer Class - manages the right sidebar file viewer panel
class FileViewer {
  constructor() {
    this.panel = document.getElementById('file-viewer-panel');
    this.closeBtn = document.getElementById('close-file-viewer-btn');
    this.contentEl = document.getElementById('file-viewer-content');
    this.filenameEl = document.getElementById('file-viewer-filename');
    this.sizeEl = document.getElementById('file-viewer-size');
    this.copyBtn = document.getElementById('copy-file-content-btn');
    this.downloadBtn = document.getElementById('download-file-btn');
    this.collapseAllBtn = document.getElementById('collapse-all-btn');
    this.expandAllBtn = document.getElementById('expand-all-btn');

    // Search elements
    this.searchBtn = document.getElementById('search-file-btn');
    this.searchContainer = document.getElementById('file-search-container');
    this.searchInput = document.getElementById('file-search-input');
    this.searchResults = document.getElementById('file-search-results');
    this.searchSpinner = document.getElementById('file-search-spinner');
    this.searchPrevBtn = document.getElementById('file-search-prev-btn');
    this.searchNextBtn = document.getElementById('file-search-next-btn');
    this.closeSearchBtn = document.getElementById('close-file-search-btn');

    this.currentFile = null; // {name, content, type, size}
    this.overlay = null;
    this.codeFoldingManager = null; // NEW: Instance of CodeFoldingManager for BSL files

    // Search state
    this.searchMatches = []; // Array of match elements (fallback for DOM approach)
    this.searchRanges = []; // Array of Range objects (for CSS Highlight API)
    this.currentMatchIndex = -1;
    this.originalContent = ''; // Store original HTML content (after syntax highlighting, before folding)
    this.savedFoldingState = null; // Store folding state before search (for restoration on close)
    this.searchTimeout = null; // Timeout for async search execution
    this.usingHighlightAPI = false; // Flag to track which approach is being used

    this.init();
  }

  init() {
    // Close button handler
    this.closeBtn.addEventListener('click', () => {
      this.close();
    });

    // Copy button handler
    this.copyBtn.addEventListener('click', () => {
      this.copyContent();
    });

    // Download button handler
    this.downloadBtn.addEventListener('click', () => {
      this.downloadFile();
    });

    // Collapse all button handler
    this.collapseAllBtn.addEventListener('click', () => {
      if (this.codeFoldingManager) {
        this.codeFoldingManager.collapseAll();
      }
    });

    // Expand all button handler
    this.expandAllBtn.addEventListener('click', () => {
      if (this.codeFoldingManager) {
        this.codeFoldingManager.expandAll();
      }
    });

    // Create overlay for mobile
    this.createOverlay();

    // Close on overlay click (mobile)
    this.overlay.addEventListener('click', () => {
      this.close();
    });

    // Close on Escape key
    document.addEventListener('keydown', (e) => {
      if (e.key === 'Escape' && this.panel.classList.contains('open')) {
        this.close();
      }
    });

    // Search button handler
    this.searchBtn.addEventListener('click', () => {
      this.toggleSearch();
    });

    // Close search button handler
    this.closeSearchBtn.addEventListener('click', () => {
      this.closeSearch();
    });

    // Search input handler with debounce
    let searchTimeout;
    this.searchInput.addEventListener('input', () => {
      clearTimeout(searchTimeout);
      searchTimeout = setTimeout(() => {
        this.performSearch();
      }, 300);
    });

    // Search input keyboard navigation
    this.searchInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        if (e.shiftKey) {
          this.navigateToPrevious();
        } else {
          this.navigateToNext();
        }
      } else if (e.key === 'Escape') {
        this.closeSearch();
      }
    });

    // Navigation buttons
    this.searchPrevBtn.addEventListener('click', () => {
      this.navigateToPrevious();
    });

    this.searchNextBtn.addEventListener('click', () => {
      this.navigateToNext();
    });
  }

  createOverlay() {
    this.overlay = document.createElement('div');
    this.overlay.className = 'file-viewer-overlay';
    document.body.appendChild(this.overlay);
  }

  open(fileData) {
    // fileData: {name, content, type, size}
    this.currentFile = fileData;

    // Update filename
    this.filenameEl.textContent = fileData.name;

    // Update size
    this.sizeEl.textContent = this.formatSize(fileData.size);

    // Render content with syntax highlighting
    this.renderContent(fileData);

    // Show panel
    this.panel.classList.add('open');
    this.overlay.classList.add('visible');

    // Enable buttons
    this.copyBtn.disabled = false;
    this.downloadBtn.disabled = false;

    // Save state to current conversation
    this.saveCurrentState();
  }

  close() {
    this.panel.classList.remove('open');
    this.overlay.classList.remove('visible');
    this.currentFile = null;

    // Close search if open
    this.closeSearch();

    // NEW: Cleanup code folding manager
    if (this.codeFoldingManager) {
      this.codeFoldingManager.cleanup();
      this.codeFoldingManager = null;
    }

    // Hide collapse/expand buttons
    this.collapseAllBtn.style.display = 'none';
    this.expandAllBtn.style.display = 'none';

    // Save closed state to current conversation
    this.saveCurrentState();
  }

  // Toggle search panel visibility
  toggleSearch() {
    if (this.searchContainer.classList.contains('visible')) {
      this.closeSearch();
    } else {
      this.openSearch();
    }
  }

  // Open search panel
  openSearch() {
    if (!this.currentFile) return;

    // UPDATED: Save folding state when opening search (not just on first search)
    // This ensures state is preserved even if user closes search without searching
    if (!this.savedFoldingState) {
      this.savedFoldingState = this.codeFoldingManager?.getFoldingState() || null;
    }

    // Save original content if not saved yet
    if (!this.originalContent) {
      const pre = this.contentEl.querySelector('pre');
      if (pre) {
        this.originalContent = pre.innerHTML;
      }
    }

    this.searchContainer.classList.add('visible');
    this.searchInput.focus();
  }

  // Close search panel and clear highlights
  closeSearch() {
    // Cancel pending search if any
    if (this.searchTimeout) {
      clearTimeout(this.searchTimeout);
      this.searchTimeout = null;
    }

    this.searchContainer.classList.remove('visible');
    this.searchInput.value = '';
    this.clearSearchHighlights();
    this.searchMatches = [];
    this.searchRanges = [];
    this.currentMatchIndex = -1;
    this.searchSpinner.classList.remove('visible');
    this.updateSearchUI();

    // CRITICAL FIX: Restore original HTML BEFORE reapplying folding
    // This ensures DOM is clean (no leftover fold-body wrappers from collapseAll during search)
    if (this.originalContent) {
      const pre = this.contentEl.querySelector('pre');
      if (pre) {
        pre.innerHTML = this.originalContent;
      }
    }

    // UPDATED: Restore ORIGINAL folding state (before search was opened)
    this.reapplyCodeFolding(this.savedFoldingState);
    this.savedFoldingState = null;  // Clear saved state
  }

  // Clear all search highlights - CSS CUSTOM HIGHLIGHT API VERSION
  // NO DOM modifications when using modern API
  clearSearchHighlights() {
    if (this.usingHighlightAPI) {
      // MODERN APPROACH: Simply delete the highlights (NO DOM changes!)
      if (typeof CSS !== 'undefined' && CSS.highlights) {
        CSS.highlights.delete('search-results');
        CSS.highlights.delete('search-current');
      }
      this.searchRanges = [];
    } else {
      // FALLBACK: Remove highlight spans from DOM
      const highlights = this.contentEl.querySelectorAll('.search-highlight, .search-highlight-current');
      highlights.forEach(span => {
        // Replace highlight span with its text content
        const textNode = document.createTextNode(span.textContent);
        span.parentNode.replaceChild(textNode, span);
      });

      // Normalize text nodes to merge adjacent text nodes
      const pre = this.contentEl.querySelector('pre');
      if (pre) {
        pre.normalize();
      }

      this.searchMatches = [];
    }
  }

  // Perform search and highlight matches - OPTIMIZED VERSION
  // Key optimization: Don't recreate code folding on every search!
  performSearch() {
    const query = this.searchInput.value.trim();

    // Cancel previous search if still pending
    if (this.searchTimeout) {
      clearTimeout(this.searchTimeout);
      this.searchTimeout = null;
    }

    // Clear previous highlights
    this.clearSearchHighlights();
    this.searchMatches = [];
    this.searchRanges = [];
    this.currentMatchIndex = -1;

    if (!query) {
      // If query is empty, just update UI
      this.updateSearchUI();
      this.searchSpinner.classList.remove('visible');
      return;
    }

    // Show spinner for visual feedback
    this.searchSpinner.classList.add('visible');
    this.searchResults.textContent = 'Поиск...';

    // Use setTimeout to allow spinner to render before heavy operation
    this.searchTimeout = setTimeout(() => {
      const startTime = performance.now();

      // Save ORIGINAL folding state before first search (for restoration on close)
      if (!this.savedFoldingState && this.codeFoldingManager) {
        this.savedFoldingState = this.codeFoldingManager.getFoldingState() || null;
        console.log('✓ Saved folding state before search');
      }

      const pre = this.contentEl.querySelector('pre');
      if (!pre) {
        this.searchSpinner.classList.remove('visible');
        return;
      }

      // Get the code element
      const code = pre.querySelector('code');
      if (!code) {
        this.searchSpinner.classList.remove('visible');
        return;
      }

      // Perform case-insensitive search
      this.highlightMatches(code, query);

      // OPTIMIZATION: Don't call reapplyCodeFolding() here!
      // The folding structure is already in place, we just need to expand blocks with matches
      // This saves HUGE amount of time (parsing, DOM creation, event listeners, etc.)

      // Automatically expand blocks that contain search matches
      this.expandBlocksWithMatches();

      // Update match count and navigate to first match
      if (this.usingHighlightAPI) {
        // Using CSS Highlight API - searchRanges already populated by highlightMatches()
        if (this.searchRanges && this.searchRanges.length > 0) {
          this.currentMatchIndex = 0;
          this.updateCurrentMatch();
        }
      } else {
        // Using DOM fallback - query for highlight elements
        this.searchMatches = Array.from(this.contentEl.querySelectorAll('.search-highlight'));
        if (this.searchMatches.length > 0) {
          this.currentMatchIndex = 0;
          this.updateCurrentMatch();
        }
      }

      // Hide spinner
      this.searchSpinner.classList.remove('visible');
      this.updateSearchUI();

      const endTime = performance.now();
      const matchCount = this.usingHighlightAPI ? (this.searchRanges ? this.searchRanges.length : 0) : this.searchMatches.length;
      console.log(`✓ performSearch: ${matchCount} matches found in ${(endTime - startTime).toFixed(2)}ms`);

      // Clear timeout reference
      this.searchTimeout = null;
    }, 10); // Small delay to allow UI update
  }

  // Highlight all matches in the code - CSS CUSTOM HIGHLIGHT API VERSION
  // Key improvements over DOM manipulation approach:
  // 1. NO DOM modifications - works with CSS Custom Highlight API
  // 2. No conflicts with code folding structure
  // 3. Better performance - browser handles rendering
  // 4. Fallback to DOM manipulation for older browsers
  highlightMatches(element, query) {
    const startTime = performance.now();
    const lowerQuery = query.toLowerCase();

    // Feature detection: Check if CSS Custom Highlight API is supported
    if (typeof CSS !== 'undefined' && CSS.highlights) {
      // MODERN APPROACH: Use CSS Custom Highlight API
      this.highlightMatchesWithAPI(element, query, lowerQuery);
    } else {
      // FALLBACK: Use DOM manipulation for older browsers
      console.warn('CSS Custom Highlight API not supported, using DOM fallback');
      this.highlightMatchesWithDOM(element, query, lowerQuery);
    }

    const endTime = performance.now();
    const matchCount = this.usingHighlightAPI
      ? (this.searchRanges ? this.searchRanges.length : 0)
      : (this.searchMatches ? this.searchMatches.length : 0);
    console.log(`✓ highlightMatches: ${matchCount} matches found in ${(endTime - startTime).toFixed(2)}ms`);
  }

  // Modern implementation using CSS Custom Highlight API
  highlightMatchesWithAPI(element, query, lowerQuery) {
    const ranges = [];

    // Walk through all text nodes to find matches
    const walker = document.createTreeWalker(
      element,
      NodeFilter.SHOW_TEXT,
      {
        acceptNode: (node) => {
          // Skip folding indicators and placeholders
          const parent = node.parentElement;
          if (parent && (
            parent.classList.contains('fold-indicator') ||
            parent.classList.contains('fold-placeholder')
          )) {
            return NodeFilter.FILTER_REJECT;
          }
          return NodeFilter.FILTER_ACCEPT;
        }
      }
    );

    let node;
    while (node = walker.nextNode()) {
      const text = node.textContent;
      const lowerText = text.toLowerCase();
      let index = lowerText.indexOf(lowerQuery);

      while (index !== -1) {
        // Create a Range for this match (NO DOM modification!)
        const range = new Range();
        range.setStart(node, index);
        range.setEnd(node, index + query.length);
        ranges.push(range);

        index = lowerText.indexOf(lowerQuery, index + 1);
      }
    }

    // Store ranges for navigation
    this.searchRanges = ranges;
    this.usingHighlightAPI = true;

    // Create and register the highlight
    if (ranges.length > 0) {
      const highlight = new Highlight(...ranges);
      CSS.highlights.set('search-results', highlight);
    } else {
      // Clear if no matches
      CSS.highlights.delete('search-results');
    }
  }

  // Fallback implementation using DOM manipulation (old approach)
  highlightMatchesWithDOM(element, query, lowerQuery) {
    const replacements = []; // Array of {node, fragment}

    function collectNodesToHighlight(node) {
      if (node.nodeType === Node.TEXT_NODE) {
        const text = node.textContent;
        const lowerText = text.toLowerCase();

        if (lowerText.includes(lowerQuery)) {
          const fragment = document.createDocumentFragment();
          let lastIndex = 0;
          let index = lowerText.indexOf(lowerQuery);

          while (index !== -1) {
            // Add text before match
            if (index > lastIndex) {
              fragment.appendChild(document.createTextNode(text.substring(lastIndex, index)));
            }

            // Add highlighted match
            const mark = document.createElement('span');
            mark.className = 'search-highlight';
            mark.textContent = text.substring(index, index + query.length);
            fragment.appendChild(mark);

            lastIndex = index + query.length;
            index = lowerText.indexOf(lowerQuery, lastIndex);
          }

          // Add remaining text
          if (lastIndex < text.length) {
            fragment.appendChild(document.createTextNode(text.substring(lastIndex)));
          }

          // Store replacement info
          replacements.push({ node, fragment });
        }
      } else if (node.nodeType === Node.ELEMENT_NODE) {
        // Skip already highlighted elements and folding controls
        if (node.classList && (node.classList.contains('search-highlight') ||
            node.classList.contains('search-highlight-current') ||
            node.classList.contains('fold-indicator') ||
            node.classList.contains('fold-placeholder'))) {
          return;
        }

        // Process child nodes
        const children = node.childNodes;
        for (let i = 0; i < children.length; i++) {
          collectNodesToHighlight(children[i]);
        }
      }
    }

    // Collect all text nodes that need highlighting
    collectNodesToHighlight(element);

    // Apply all replacements at once (triggers minimal reflows)
    replacements.forEach(({ node, fragment }) => {
      node.parentNode.replaceChild(fragment, node);
    });

    // For fallback, collect created highlight elements for navigation
    this.searchMatches = Array.from(element.querySelectorAll('.search-highlight'));
    this.searchRanges = null; // Not using ranges in fallback
    this.usingHighlightAPI = false;
  }

  // Navigate to next match
  navigateToNext() {
    const matchCount = this.usingHighlightAPI ? (this.searchRanges ? this.searchRanges.length : 0) : this.searchMatches.length;
    if (matchCount === 0) return;

    this.currentMatchIndex = (this.currentMatchIndex + 1) % matchCount;
    this.updateCurrentMatch();
    this.updateSearchUI();
  }

  // Navigate to previous match
  navigateToPrevious() {
    const matchCount = this.usingHighlightAPI ? (this.searchRanges ? this.searchRanges.length : 0) : this.searchMatches.length;
    if (matchCount === 0) return;

    this.currentMatchIndex = (this.currentMatchIndex - 1 + matchCount) % matchCount;
    this.updateCurrentMatch();
    this.updateSearchUI();
  }

  // Update current match highlighting
  updateCurrentMatch() {
    if (this.usingHighlightAPI) {
      // MODERN APPROACH: Update highlights using CSS Custom Highlight API
      const matchCount = this.searchRanges ? this.searchRanges.length : 0;

      if (this.currentMatchIndex >= 0 && this.currentMatchIndex < matchCount) {
        // Create highlight for all non-current matches
        const otherRanges = this.searchRanges.filter((_, index) => index !== this.currentMatchIndex);
        const currentRange = this.searchRanges[this.currentMatchIndex];

        // Update CSS highlights
        if (otherRanges.length > 0) {
          const allHighlight = new Highlight(...otherRanges);
          CSS.highlights.set('search-results', allHighlight);
        } else {
          CSS.highlights.delete('search-results');
        }

        // Set current match highlight
        const currentHighlight = new Highlight(currentRange);
        CSS.highlights.set('search-current', currentHighlight);

        // Expand block containing current match
        this.expandBlockContainingRange(currentRange);

        // Scroll to current match
        this.scrollToRange(currentRange);
      }
    } else {
      // FALLBACK: Update DOM-based highlights
      this.searchMatches.forEach(match => {
        match.classList.remove('search-highlight-current');
        match.classList.add('search-highlight');
      });

      if (this.currentMatchIndex >= 0 && this.currentMatchIndex < this.searchMatches.length) {
        const currentMatch = this.searchMatches[this.currentMatchIndex];
        currentMatch.classList.remove('search-highlight');
        currentMatch.classList.add('search-highlight-current');

        // Expand block containing current match if it's collapsed
        this.expandBlockContainingElement(currentMatch);

        // Scroll to current match
        this.scrollToCurrentMatch();
      }
    }
  }

  // Scroll to current match
  scrollToCurrentMatch() {
    if (this.currentMatchIndex < 0 || this.currentMatchIndex >= this.searchMatches.length) return;

    const currentMatch = this.searchMatches[this.currentMatchIndex];
    const container = this.contentEl;

    // Calculate position to scroll
    const matchRect = currentMatch.getBoundingClientRect();
    const containerRect = container.getBoundingClientRect();

    // Scroll if match is not in view
    if (matchRect.top < containerRect.top || matchRect.bottom > containerRect.bottom) {
      currentMatch.scrollIntoView({ behavior: 'smooth', block: 'center' });
    }
  }

  // Update search UI (result count and button states)
  // Works with both CSS Highlight API and DOM fallback
  updateSearchUI() {
    const count = this.usingHighlightAPI
      ? (this.searchRanges ? this.searchRanges.length : 0)
      : this.searchMatches.length;

    if (count === 0) {
      this.searchResults.textContent = this.searchInput.value.trim() ? 'Не найдено' : '';
      this.searchPrevBtn.disabled = true;
      this.searchNextBtn.disabled = true;
    } else {
      this.searchResults.textContent = `${this.currentMatchIndex + 1} из ${count}`;
      this.searchPrevBtn.disabled = false;
      this.searchNextBtn.disabled = false;
    }
  }

  // Get current state (for saving)
  getCurrentState() {
    try {
      if (!this.currentFile || !this.panel.classList.contains('open')) {
        return null;
      }
      
      const state = {
        name: this.currentFile.name,
        content: this.currentFile.content,
        type: this.currentFile.type,
        size: this.currentFile.size
      };

      // NEW: Include folding state for BSL files
      if (this.codeFoldingManager) {
        try {
          state.foldingState = this.codeFoldingManager.getFoldingState();
        } catch (foldingError) {
          console.error('Error getting folding state:', foldingError);
          // Continue without folding state
        }
      }

      return state;

    } catch (error) {
      console.error('Error getting current state:', error);
      return null;
    }
  }

  // Restore state (when switching conversations)
  restoreState(fileData) {
    if (fileData) {
      this.open(fileData);
    } else {
      this.close();
    }
  }

  // Save current state to active conversation
  saveCurrentState() {
    if (window.conversationsManager) {
      const activeConv = window.conversationsManager.getActive();
      if (activeConv) {
        const state = this.getCurrentState();
        window.conversationsManager.saveFileViewerState(activeConv.id, state);
      }
    }
  }

  renderContent(fileData) {
    const { name, content } = fileData;
    const lowerName = name.toLowerCase();

    // Clear content
    this.contentEl.innerHTML = '';

    // Reset search state
    this.originalContent = '';
    this.searchMatches = [];
    this.currentMatchIndex = -1;
    this.savedFoldingState = null;  // Clear saved folding state from previous file
    if (this.searchContainer.classList.contains('visible')) {
      this.searchInput.value = '';
      this.updateSearchUI();
    }

    // Create wrapper for flex layout (gutter + pre)
    const wrapper = document.createElement('div');
    wrapper.className = 'code-container';

    // Create line numbers gutter
    const lineGutter = document.createElement('div');
    lineGutter.className = 'line-numbers-gutter';
    lineGutter.setAttribute('aria-hidden', 'true');

    // Create pre and code elements
    const pre = document.createElement('pre');
    const code = document.createElement('code');

    // Detect language
    let language = 'text';
    if (lowerName.endsWith('.bsl')) {
      language = '1c';
      code.className = 'lang-1c'; // Add class for highlighter
    } else if (lowerName.endsWith('.xml')) {
      language = 'xml';
      code.className = 'lang-xml'; // Add class for highlighter
    }

    // Normalize line endings (convert \r\n to \n, remove standalone \r)
    const normalizedContent = content.replace(/\r\n/g, '\n').replace(/\r/g, '\n');

    // Populate line numbers gutter
    const lineCount = normalizedContent.split('\n').length;
    for (let i = 1; i <= lineCount; i++) {
      const span = document.createElement('span');
      span.className = 'line-number';
      span.textContent = i;
      lineGutter.appendChild(span);
    }

    // Set text content
    code.textContent = normalizedContent;
    pre.appendChild(code);

    wrapper.appendChild(lineGutter);
    wrapper.appendChild(pre);
    this.contentEl.appendChild(wrapper);

    // Apply syntax highlighting
    if (language === '1c' && window.BSL && typeof window.BSL.highlightAll === 'function') {
      try {
        window.BSL.highlightAll(this.contentEl, { autodetect: false, inline: false });
      } catch (e) {
        console.error('BSL highlighting error:', e);
      }
    } else if (language === 'xml' && window.XML && typeof window.XML.highlightAll === 'function') {
      try {
        window.XML.highlightAll(this.contentEl, { autodetect: false, inline: false });
      } catch (e) {
        console.error('XML highlighting error:', e);
      }
    }

    // UPDATED: Save originalContent AFTER syntax highlighting, but BEFORE folding
    // This ensures search can restore clean highlighted HTML without folding elements
    this.originalContent = pre.innerHTML;

    // NEW: Apply code folding for BSL files
    if (language === '1c') {
      this.applyCodeFolding();
    }
  }

  /**
   * NEW: Applies code folding functionality to BSL files
   * Creates CodeFoldingManager instance, parses procedures/functions,
   * injects fold indicators, and restores saved folding state
   */
  applyCodeFolding() {
    // Check if CodeFoldingManager is available
    if (typeof CodeFoldingManager === 'undefined') {
      console.warn('CodeFoldingManager is not available');
      return;
    }

    try {
      // Cleanup previous instance if exists
      if (this.codeFoldingManager) {
        this.codeFoldingManager.cleanup();
      }

      // Create new instance
      this.codeFoldingManager = new CodeFoldingManager(
        this.contentEl,
        () => this.updateLineNumbersGutter()
      );

      // Parse procedures and functions
      const blocks = this.codeFoldingManager.parseProceduresAndFunctions();

      if (blocks.length === 0) {
        // No foldable blocks found, cleanup and return
        this.codeFoldingManager = null;
        return;
      }

      // Inject fold indicators into DOM
      this.codeFoldingManager.injectFoldIndicators();

      // Attach event listeners for fold indicators
      this.codeFoldingManager.attachFoldEventListeners();

      // Show collapse/expand buttons
      this.collapseAllBtn.style.display = '';
      this.expandAllBtn.style.display = '';

      // Restore folding state if exists
      const savedState = this.loadFoldingStateForCurrentFile();
      if (savedState) {
        this.codeFoldingManager.restoreFoldingState(savedState);
      }

    } catch (error) {
      console.error('Error applying code folding:', error);
      // Cleanup on error
      if (this.codeFoldingManager) {
        this.codeFoldingManager.cleanup();
        this.codeFoldingManager = null;
      }
    }
  }

  /**
   * Re-applies code folding after search operations
   * Preserves the folding state by accepting it as a parameter
   * This method is called when search modifies the DOM and folding needs to be recreated
   * @param {Object|null} foldingState - Saved folding state to restore
   */
  reapplyCodeFolding(foldingState) {
    // Check if we have a folding manager and if it's a BSL file
    if (!this.currentFile || !this.currentFile.name.toLowerCase().endsWith('.bsl')) {
      return;
    }

    // Check if CodeFoldingManager is available
    if (typeof CodeFoldingManager === 'undefined') {
      console.warn('CodeFoldingManager is not available');
      return;
    }

    try {
      // Cleanup previous instance if exists
      if (this.codeFoldingManager) {
        this.codeFoldingManager.cleanup();
        this.codeFoldingManager = null;
      }

      // Create new instance
      this.codeFoldingManager = new CodeFoldingManager(
        this.contentEl,
        () => this.updateLineNumbersGutter()
      );

      // Parse procedures and functions
      const blocks = this.codeFoldingManager.parseProceduresAndFunctions();

      if (blocks.length === 0) {
        // No foldable blocks found, cleanup and return
        this.codeFoldingManager = null;
        this.updateLineNumbersGutter(); // reset gutter — reveal all line numbers
        this.collapseAllBtn.style.display = 'none';
        this.expandAllBtn.style.display = 'none';
        return;
      }

      // Inject fold indicators into DOM
      this.codeFoldingManager.injectFoldIndicators();

      // Attach event listeners for fold indicators
      this.codeFoldingManager.attachFoldEventListeners();

      // Show collapse/expand buttons
      this.collapseAllBtn.style.display = '';
      this.expandAllBtn.style.display = '';

      // Restore folding state
      // Priority: 1) Provided state parameter, 2) Saved state from localStorage
      if (foldingState && Object.keys(foldingState).length > 0) {
        this.codeFoldingManager.restoreFoldingState(foldingState);
      } else {
        const savedState = this.loadFoldingStateForCurrentFile();
        if (savedState) {
          this.codeFoldingManager.restoreFoldingState(savedState);
        }
      }

    } catch (error) {
      console.error('Error reapplying code folding:', error);
      // Cleanup on error
      if (this.codeFoldingManager) {
        this.codeFoldingManager.cleanup();
        this.codeFoldingManager = null;
      }
    }
  }

  /**
   * Updates the line numbers gutter to reflect current fold state.
   * Called via callback from CodeFoldingManager after each collapse/expand.
   */
  updateLineNumbersGutter() {
    const gutter = this.contentEl.querySelector('.line-numbers-gutter');
    if (!gutter) return;

    const spans = Array.from(gutter.querySelectorAll('.line-number'));
    // Reset: show all line numbers
    spans.forEach(span => { span.style.display = ''; });

    if (!this.codeFoldingManager) return;

    // Hide numbers for lines hidden by folding (including trailing empty lines)
    this.codeFoldingManager.foldableBlocks.forEach(block => {
      if (block.collapsed) {
        const endLine = block.collapsedEndLine ?? block.endLine;
        for (let i = block.startLine + 1; i <= endLine; i++) {
          if (spans[i]) spans[i].style.display = 'none';
        }
      }
    });
  }

  /**
   * NEW: Loads folding state for the current file from the active conversation
   * @returns {Object|null} Folding state object or null if not found
   */
  loadFoldingStateForCurrentFile() {
    try {
      if (!this.currentFile) {
        return null;
      }

      // Get active conversation
      const activeConv = window.conversationsManager?.getActive();
      if (!activeConv) {
        return null;
      }

      // Load file viewer state for this conversation
      const fileViewerState = window.conversationsManager.loadFileViewerState(activeConv.id);
      if (!fileViewerState || fileViewerState.name !== this.currentFile.name) {
        return null;
      }

      // Return folding state if it exists
      return fileViewerState.foldingState || null;

    } catch (error) {
      console.error('Error loading folding state for current file:', error);
      return null;
    }
  }

  /**
   * Automatically expands blocks that contain search matches
   * Works with both CSS Highlight API and DOM fallback
   */
  expandBlocksWithMatches() {
    if (!this.codeFoldingManager || !this.codeFoldingManager.foldableBlocks) {
      return;
    }

    try {
      const startTime = performance.now();
      const pre = this.contentEl.querySelector('pre');
      if (!pre) return;

      const code = pre.querySelector('code');
      if (!code || !code.textContent) return;

      let highlightLines = new Set();

      if (this.usingHighlightAPI) {
        // MODERN APPROACH: Calculate line numbers from Range objects
        if (!this.searchRanges || this.searchRanges.length === 0) return;

        this.searchRanges.forEach(range => {
          const lineNumber = this.getLineNumberFromRange(code, range);
          if (lineNumber !== -1) {
            highlightLines.add(lineNumber);
          }
        });

      } else {
        // FALLBACK: Calculate line numbers from DOM elements
        const allHighlights = code.querySelectorAll('.search-highlight, .search-highlight-current');
        if (allHighlights.length === 0) return;

        // Get positions for all highlights in ONE TreeWalker pass
        const highlightPositions = new Map();
        const walker = document.createTreeWalker(code, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT, null);
        let charPos = 0;
        let node;

        while (node = walker.nextNode()) {
          // Check if this node is a highlight element
          if (node.nodeType === Node.ELEMENT_NODE &&
              (node.classList.contains('search-highlight') ||
               node.classList.contains('search-highlight-current'))) {
            highlightPositions.set(node, charPos);
          }
          // Add text length
          if (node.nodeType === Node.TEXT_NODE) {
            charPos += node.textContent.length;
          }
        }

        // Calculate line numbers for highlights
        const lines = code.textContent.split('\n');
        let lineCharCount = 0;

        for (let lineNum = 0; lineNum < lines.length; lineNum++) {
          const lineStartPos = lineCharCount;
          const lineEndPos = lineCharCount + lines[lineNum].length;

          // Check if any highlight positions fall on this line
          for (const [, pos] of highlightPositions) {
            if (pos >= lineStartPos && pos < lineEndPos) {
              highlightLines.add(lineNum);
            }
          }

          lineCharCount += lines[lineNum].length + 1; // +1 for \n
        }
      }

      // Batch expand operations (same for both approaches)
      let expandedCount = 0;
      this.codeFoldingManager.foldableBlocks.forEach(block => {
        if (!block.collapsed) return;

        // Check if block contains any highlight lines
        const hasMatches = Array.from(highlightLines).some(lineNum =>
          lineNum >= block.startLine && lineNum <= block.endLine
        );

        if (hasMatches) {
          this.codeFoldingManager.expandBlock(block.startLine);
          expandedCount++;
        }
      });

      const endTime = performance.now();
      if (expandedCount > 0) {
        console.log(`✓ Auto-expanded ${expandedCount} blocks in ${(endTime - startTime).toFixed(2)}ms`);
      }

    } catch (error) {
      console.error('Error expanding blocks with matches:', error);
    }
  }

  /**
   * Checks if a block contains search highlight elements
   * @param {Object} _block - Block to check (unused, kept for API consistency)
   * @param {number} startLine - Start line of block
   * @param {number} endLine - End line of block
   * @returns {boolean} true if block contains matches
   */
  blockContainsSearchMatches(_block, startLine, endLine) {
    try {
      const pre = this.contentEl.querySelector('pre');
      if (!pre) return false;

      const code = pre.querySelector('code');
      if (!code) return false;

      // Get all search highlight elements
      const allHighlights = Array.from(code.querySelectorAll('.search-highlight, .search-highlight-current'));

      if (allHighlights.length === 0) {
        return false;
      }

      // For each match, determine which line it's on
      const lines = code.textContent.split('\n');
      let charCount = 0;

      for (let lineNum = 0; lineNum < lines.length; lineNum++) {
        const lineStartPos = charCount;
        const lineEndPos = charCount + lines[lineNum].length;

        // Check if any matches are on this line
        for (const highlight of allHighlights) {
          // Find position of element in text
          const highlightPos = this.getElementCharPosition(code, highlight);

          if (highlightPos >= lineStartPos && highlightPos < lineEndPos) {
            // Match found on this line
            if (lineNum >= startLine && lineNum <= endLine) {
              return true;  // Match inside block
            }
          }
        }

        charCount += lines[lineNum].length + 1; // +1 for \n
      }

      return false;

    } catch (error) {
      console.error('Error checking block for matches:', error);
      return false;
    }
  }

  /**
   * Determines character position for a given DOM element in text
   * @param {HTMLElement} container - Container with text
   * @param {HTMLElement} element - Element to find
   * @returns {number} Character position or -1 if not found
   */
  getElementCharPosition(container, element) {
    try {
      const walker = document.createTreeWalker(
        container,
        NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT,
        null,
        false
      );

      let charPos = 0;
      let node;

      while (node = walker.nextNode()) {
        if (node === element) {
          return charPos;
        }

        if (node.nodeType === Node.TEXT_NODE) {
          charPos += node.textContent.length;
        }
      }

      return -1;

    } catch (error) {
      console.error('Error getting element char position:', error);
      return -1;
    }
  }

  /**
   * Expands a block containing the specified element (if block is collapsed)
   * Used during search navigation to ensure current match is visible (DOM fallback)
   * @param {HTMLElement} element - Element inside block
   */
  expandBlockContainingElement(element) {
    if (!this.codeFoldingManager || !element) {
      return;
    }

    try {
      // Check if element is inside a collapsed block
      let currentNode = element;

      while (currentNode && currentNode !== this.contentEl) {
        // Check if current node is fold-body
        if (currentNode.classList && currentNode.classList.contains('fold-body')) {
          // Find line number of this block
          const startLine = parseInt(currentNode.getAttribute('data-start'), 10);

          if (!isNaN(startLine)) {
            // Find block by line number
            const block = this.codeFoldingManager.foldableBlocks.find(
              b => b.startLine === startLine ||
                   (b.startLine <= startLine && b.endLine >= startLine)
            );

            if (block && block.collapsed) {
              console.log(`Auto-expanding block at line ${block.startLine} to show search match`);
              this.codeFoldingManager.expandBlock(block.startLine);
            }
          }

          break;
        }

        currentNode = currentNode.parentNode;
      }

    } catch (error) {
      console.error('Error expanding block containing element:', error);
    }
  }

  /**
   * Expands a block containing the specified range (if block is collapsed)
   * Used during search navigation with CSS Highlight API
   * @param {Range} range - Range object to check
   */
  expandBlockContainingRange(range) {
    if (!this.codeFoldingManager || !range) {
      return;
    }

    try {
      const pre = this.contentEl.querySelector('pre');
      if (!pre) return;

      const code = pre.querySelector('code');
      if (!code) return;

      // Get the line number for this range
      const lineNumber = this.getLineNumberFromRange(code, range);
      if (lineNumber === -1) return;

      // Check if this line is inside a collapsed block
      const block = this.codeFoldingManager.foldableBlocks.find(
        b => b.collapsed && lineNumber >= b.startLine && lineNumber <= b.endLine
      );

      if (block) {
        console.log(`Auto-expanding block at line ${block.startLine} to show search match`);
        this.codeFoldingManager.expandBlock(block.startLine);
      }

    } catch (error) {
      console.error('Error expanding block containing range:', error);
    }
  }

  /**
   * Scrolls to a Range object (for CSS Highlight API)
   * @param {Range} range - Range to scroll to
   */
  scrollToRange(range) {
    if (!range) return;

    try {
      // Get bounding rectangles for the range
      const rects = range.getClientRects();
      if (rects.length === 0) return;

      // Use the first rect (in case of multi-line matches)
      const rect = rects[0];
      const container = this.contentEl;

      // Calculate position to scroll
      const containerRect = container.getBoundingClientRect();
      const scrollTop = container.scrollTop;
      const offset = rect.top - containerRect.top + scrollTop;

      // Scroll to position (centered vertically)
      container.scrollTo({
        top: offset - container.clientHeight / 2 + rect.height / 2,
        behavior: 'smooth'
      });

    } catch (error) {
      console.error('Error scrolling to range:', error);
    }
  }

  /**
   * Gets the line number for a given Range in the code element
   * @param {HTMLElement} code - Code element
   * @param {Range} range - Range to find line number for
   * @returns {number} Line number (0-indexed) or -1 if not found
   */
  getLineNumberFromRange(code, range) {
    try {
      if (!code || !range) return -1;

      // Get the start container and offset
      const startContainer = range.startContainer;

      // Calculate character position of range start
      let charPosition = 0;
      const walker = document.createTreeWalker(
        code,
        NodeFilter.SHOW_TEXT,
        null
      );

      let node;
      let found = false;
      while (node = walker.nextNode()) {
        if (node === startContainer) {
          charPosition += range.startOffset;
          found = true;
          break;
        }
        charPosition += node.textContent.length;
      }

      if (!found) return -1;

      // Convert character position to line number
      const text = code.textContent;
      const lines = text.split('\n');
      let currentPos = 0;

      for (let lineNum = 0; lineNum < lines.length; lineNum++) {
        const lineEndPos = currentPos + lines[lineNum].length;
        if (charPosition >= currentPos && charPosition <= lineEndPos) {
          return lineNum;
        }
        currentPos = lineEndPos + 1; // +1 for newline
      }

      return -1;

    } catch (error) {
      console.error('Error getting line number from range:', error);
      return -1;
    }
  }

  copyContent() {
    if (!this.currentFile) return;

    navigator.clipboard.writeText(this.currentFile.content).then(() => {
      // Visual feedback
      const originalText = this.copyBtn.textContent;
      this.copyBtn.textContent = '✓ Скопировано';
      this.copyBtn.style.background = 'rgba(40, 167, 69, 0.2)';
      this.copyBtn.style.borderColor = 'rgba(40, 167, 69, 0.4)';

      setTimeout(() => {
        this.copyBtn.textContent = originalText;
        this.copyBtn.style.background = '';
        this.copyBtn.style.borderColor = '';
      }, 2000);
    }).catch((error) => {
      console.error('Copy error:', error);
      alert('Ошибка копирования в буфер обмена');
    });
  }

  downloadFile() {
    if (!this.currentFile) return;

    try {
      const blob = new Blob([this.currentFile.content], { type: this.currentFile.type || 'text/plain' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = this.currentFile.name;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      URL.revokeObjectURL(url);
    } catch (error) {
      console.error('Download error:', error);
      alert('Ошибка при скачивании файла');
    }
  }

  formatSize(bytes) {
    if (bytes < 1024) {
      return `${bytes} байт`;
    } else if (bytes < 1024 * 1024) {
      return `${(bytes / 1024).toFixed(1)} КБ`;
    } else {
      return `${(bytes / (1024 * 1024)).toFixed(1)} МБ`;
    }
  }
}

// Initialize File Viewer when DOM is ready
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', () => {
    window.fileViewer = new FileViewer();
  });
} else {
  window.fileViewer = new FileViewer();
}
