(() => {
  const SETTINGS_KEY = "onec_chat_custom_settings";
  const TOKEN_PREFIX = "onec_chat_mcp_bearer_";
  const LEGACY_TOKENS_CLEARED_KEY = "onec_chat_mcp_legacy_tokens_cleared";

  function choice(value) {
    return value && typeof value.server_id === "string" && typeof value.tool_name === "string"
      ? { server_id: value.server_id, tool_name: value.tool_name }
      : null;
  }

  function normalizeOverrides(value) {
    return Object.fromEntries(Object.entries(value || {}).flatMap(([id, state]) => {
      if (!state || typeof state !== "object") return [];
      return [[id, {
        ...(typeof state.enabled === "boolean" ? { enabled: state.enabled } : {}),
        tools: Object.fromEntries(Object.entries(state.tools || {}).filter(([, checked]) => typeof checked === "boolean")),
      }]];
    }));
  }

  function normalizeChatSettings(data = {}) {
    const servers = Array.isArray(data.mcpServers) ? data.mcpServers : [];
    return {
      workspaceInstructions: String(data.workspaceInstructions || ""),
      mcpServers: servers.filter(server => server && typeof server.id === "string").map(server => ({
        id: server.id,
        name: String(server.name || ""),
        url: String(server.url || ""),
        enabled: server.enabled !== false,
        toolsCollapsed: server.toolsCollapsed !== false,
        error: typeof server.error === "string" ? server.error : null,
        tools: (Array.isArray(server.tools) ? server.tools : [])
          .filter(tool => tool && typeof tool.name === "string")
          .map(tool => ({ name: tool.name, description: String(tool.description || ""), enabled: tool.enabled !== false })),
      })),
      activeMapping: choice(data.activeMapping),
      activeFindMapping: choice(data.activeFindMapping),
      ...(Array.isArray(data.publicActiveTools) ? { publicActiveTools: data.publicActiveTools.map(choice).filter(Boolean) } : {}),
      mcpPresetOverrides: normalizeOverrides(data.mcpPresetOverrides),
    };
  }

  function loadChatSettings() {
    try {
      return normalizeChatSettings(JSON.parse(localStorage.getItem(SETTINGS_KEY)) || {});
    } catch {
      return normalizeChatSettings();
    }
  }

  function saveChatSettings(settings) {
    localStorage.setItem(SETTINGS_KEY, JSON.stringify(normalizeChatSettings(settings)));
  }

  function ensurePublicSelection(settings) {
    if (Array.isArray(settings.publicActiveTools)) return;
    const selected = [];
    for (const legacy of [settings.activeMapping, settings.activeFindMapping]) {
      if (!legacy) continue;
      const server = settings.mcpServers.find(item => item.id === legacy.server_id);
      if (server?.enabled && !server.tools.some(tool => tool.name === legacy.tool_name && !tool.enabled) &&
          !selected.some(item => item.server_id === legacy.server_id && item.tool_name === legacy.tool_name)) {
        selected.push(legacy);
      }
    }
    settings.publicActiveTools = selected;
    try {
      saveChatSettings(settings);
    } catch {
      // The migrated selection is still available for this request.
    }
  }

  function clearMcpServerSelections(settings, serverId) {
    if (settings.activeMapping?.server_id === serverId) settings.activeMapping = null;
    if (settings.activeFindMapping?.server_id === serverId) settings.activeFindMapping = null;
    if (settings.publicActiveTools) {
      settings.publicActiveTools = settings.publicActiveTools.filter(item => item.server_id !== serverId);
    }
  }

  function tokenForUrl(value, url) {
    const entry = JSON.parse(value);
    return entry?.url === url && typeof entry.token === "string" ? entry.token : "";
  }

  function readMcpToken(server) {
    const key = TOKEN_PREFIX + server.id;
    try {
      const saved = localStorage.getItem(key);
      if (saved !== null) return tokenForUrl(saved, server.url);
      if (localStorage.getItem(LEGACY_TOKENS_CLEARED_KEY)) return "";

      const legacy = tokenForUrl(sessionStorage.getItem(key), server.url);
      if (legacy) {
        try {
          saveMcpToken(server, legacy);
        } catch {
          // Keep using the old tab token if the browser could not persist it.
        }
      }
      return legacy;
    } catch {
      return "";
    }
  }

  function saveMcpToken(server, value) {
    const token = value.trim();
    const key = TOKEN_PREFIX + server.id;
    // An explicit deletion takes precedence over the legacy token in another tab.
    localStorage.setItem(key, token ? JSON.stringify({ url: server.url, token }) : "null");
    sessionStorage.removeItem(key);
  }

  function clearMcpTokens() {
    localStorage.setItem(LEGACY_TOKENS_CLEARED_KEY, "1");
    for (const storage of [localStorage, sessionStorage]) {
      Object.keys(storage).filter(key => key.startsWith(TOKEN_PREFIX)).forEach(key => storage.removeItem(key));
    }
  }

  function mcpServerPayload(server, mode, token = "") {
    return {
      id: server.id,
      name: server.name || server.id,
      url: server.url,
      enabled: server.enabled,
      ...(token ? { bearer_token: token } : {}),
      ...(mode === "public" ? {} : {
        tools: server.tools.map(({ name, enabled }) => ({ name, enabled })),
      }),
    };
  }

  function buildStreamCustomization(capabilities, mode) {
    const settings = loadChatSettings();
    const body = {};
    if (capabilities.custom_instructions_enabled && settings.workspaceInstructions.trim()) {
      body.workspace_instructions = settings.workspaceInstructions.slice(0, capabilities.custom_instructions_max_length || 4000);
    }
    if (mode === "public") {
      body.mcp_preset_overrides = settings.mcpPresetOverrides;
    }
    if (!capabilities.custom_mcp_enabled) return body;

    let servers = settings.mcpServers.slice(0, capabilities.custom_mcp_max_servers ?? 10);
    if (mode === "public") {
      ensurePublicSelection(settings);
      const enabled = new Set(servers.filter(server => server.enabled).map(server => server.id));
      body.active_mcp_tools = settings.publicActiveTools.filter(item => enabled.has(item.server_id));
    } else {
      if (settings.activeMapping) body.active_mcp_mapping = settings.activeMapping;
      if (settings.activeFindMapping) body.active_mcp_find_mapping = settings.activeFindMapping;
    }
    const selected = new Set(mode === "public"
      ? body.active_mcp_tools.map(item => item.server_id)
      : [settings.activeMapping?.server_id, settings.activeFindMapping?.server_id]);
    if (mode === "public") servers = servers.filter(server => selected.has(server.id));
    body.mcp_config = {
      servers: servers.map(server => {
        const token = server.enabled && selected.has(server.id) ? readMcpToken(server) : "";
        return mcpServerPayload(server, mode, token);
      }),
    };
    return body;
  }

  window.ChatMcpSettings = {
    normalizeChatSettings, loadChatSettings, saveChatSettings, ensurePublicSelection,
    clearMcpServerSelections, readMcpToken, saveMcpToken, clearMcpTokens, mcpServerPayload, buildStreamCustomization,
  };
})();
