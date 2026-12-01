/**
 * Conversations Manager - manages multiple chat conversations with isolated contexts
 */
(() => {
  const LEGACY_CONVERSATIONS_KEY = "onec_conversations_list";
  const CONVERSATION_KEY_PREFIX = "onec_conversation_meta_";
  const ACTIVE_CONV_KEY = "onec_active_conversation";
  const WRITE_DATABASE = "onec_chat_conversation_writes";
  const WRITE_STORE = "writes";

  // Generate unique ID for conversations
  function generateId() {
    return `conv_${Date.now()}_${Math.random().toString(36).substring(2, 9)}`;
  }

  // Generate conversation title from first user message
  function generateTitle(firstMessage) {
    if (!firstMessage) return "Новая беседа";
    const cleaned = firstMessage.trim();
    if (cleaned.length <= 50) return cleaned;
    return cleaned.substring(0, 47) + "...";
  }

  function sameApiState(conversation, expected) {
    // In public mode the echoed user UUID identifies the turn, even while its parent is null.
    return conversation.conversation_id === expected.conversation_id &&
      conversation.api_mode === expected.api_mode &&
      conversation.last_user_message_uuid === expected.last_user_message_uuid &&
      ((conversation.api_mode === "public" && Boolean(expected.last_user_message_uuid)) ||
        conversation.parent_uuid === expected.parent_uuid);
  }

  function openWriteDatabase() {
    return new Promise(resolve => {
      try {
        const request = indexedDB.open(WRITE_DATABASE, 1);
        request.onupgradeneeded = () => request.result.createObjectStore(WRITE_STORE);
        request.onsuccess = () => resolve(request.result);
        request.onerror = () => resolve(null);
      } catch (_) {
        resolve(null);
      }
    });
  }

  // Format relative time (e.g., "5 мин назад", "Вчера")
  function formatRelativeTime(timestamp) {
    const now = Date.now();
    const diff = now - timestamp;
    const seconds = Math.floor(diff / 1000);
    const minutes = Math.floor(seconds / 60);
    const hours = Math.floor(minutes / 60);
    const days = Math.floor(hours / 24);

    if (seconds < 60) return "Только что";
    if (minutes < 60) return `${minutes} мин назад`;
    if (hours < 24) return `${hours} ч назад`;
    if (days === 1) return "Вчера";
    if (days < 7) return `${days} дн назад`;

    const date = new Date(timestamp);
    return date.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" });
  }

  class ConversationsManager {
    constructor() {
      this.activeId = localStorage.getItem(ACTIVE_CONV_KEY);
      if (!this.getActive()) {
        this.activeId = (this.getAll()[0] || this.createConversation()).id;
      }
    }

    loadLegacyConversations() {
      try {
        const data = localStorage.getItem(LEGACY_CONVERSATIONS_KEY);
        if (!data) return [];
        const parsed = JSON.parse(data);
        return Array.isArray(parsed) ? parsed.filter(item => item && typeof item.id === "string") : [];
      } catch (e) {
        console.error("Failed to load conversations:", e);
        return [];
      }
    }

    saveConversation(conversation) {
      try {
        localStorage.setItem(CONVERSATION_KEY_PREFIX + conversation.id, JSON.stringify(conversation));
      } catch (e) {
        console.error("Failed to save conversation:", e);
      }
    }

    updateConversation(conversationId, update, expected) {
      return this.withWriteLock(() => {
        const conv = this.getById(conversationId);
        if (!conv || (expected && !sameApiState(conv, expected))) return;
        update(conv);
        this.saveConversation(conv);
        return conv;
      });
    }

    async withWriteLock(write) {
      const database = await (this.writeDatabase ??= openWriteDatabase());
      if (!database) return write();
      // One readwrite transaction at a time can enter this store across tabs,
      // including when the chat is served over HTTP outside localhost.
      return new Promise((resolve, reject) => {
        const transaction = database.transaction(WRITE_STORE, "readwrite");
        const gate = transaction.objectStore(WRITE_STORE).get("lock");
        let result;
        gate.onsuccess = () => {
          try {
            result = write();
          } catch (error) {
            reject(error);
            transaction.abort();
          }
        };
        transaction.oncomplete = () => resolve(result);
        transaction.onabort = () => reject(transaction.error || new Error("Не удалось сохранить беседу."));
      });
    }

    // Get history key for a specific conversation
    getHistoryKey(conversationId) {
      return `onec_conversation_history_${conversationId}`;
    }

    // Load history for a specific conversation
    loadHistory(conversationId) {
      try {
        const key = this.getHistoryKey(conversationId);
        const data = localStorage.getItem(key);
        if (!data) return [];
        const parsed = JSON.parse(data);
        return Array.isArray(parsed) ? parsed : [];
      } catch (e) {
        console.error("Failed to load history:", e);
        return [];
      }
    }

    // Save history for a specific conversation
    async saveHistory(conversationId, historyOrUpdate, expected) {
      try {
        await this.updateConversation(conversationId, conv => {
          const history = typeof historyOrUpdate === "function"
            ? historyOrUpdate(this.loadHistory(conversationId))
            : historyOrUpdate;
          localStorage.setItem(this.getHistoryKey(conversationId), JSON.stringify(history));
          conv.updated_at = Date.now();
          conv.message_count = history.length;

          // Update title from first user message if title is default
          if (conv.title === "Новая беседа" && history.length > 0) {
            const firstUserMsg = history.find(m => m.role === "user");
            if (firstUserMsg) {
              conv.title = generateTitle(firstUserMsg.text);
            }
          }
        }, expected);
      } catch (e) {
        console.error("Failed to save history:", e);
      }
    }

    // Create a new conversation
    createConversation(title = "Новая беседа") {
      const conv = {
        id: generateId(),
        title: title,
        created_at: Date.now(),
        updated_at: Date.now(),
        message_count: 0,
        conversation_id: null  // Will be set when first message is sent to API
      };

      this.saveConversation(conv);
      return conv;
    }

    removeConversationData(conversationId) {
      try {
        const key = CONVERSATION_KEY_PREFIX + conversationId;
        const legacy = this.loadLegacyConversations();
        const remaining = legacy.filter(conv => conv.id !== conversationId);
        if (remaining.length < legacy.length) {
          // Keep a tombstone in case a concurrent deletion writes an older legacy list.
          localStorage.setItem(key, "null");
          localStorage.setItem(LEGACY_CONVERSATIONS_KEY, JSON.stringify(remaining));
        } else {
          localStorage.removeItem(key);
        }
        localStorage.removeItem(this.getHistoryKey(conversationId));
        localStorage.removeItem(this.getFileViewerStateKey(conversationId));
      } catch (e) {
        console.error("Failed to delete conversation data:", e);
      }
    }

    // Delete a conversation
    async deleteConversation(conversationId, capture = null) {
      return this.withWriteLock(() => {
        const conversation = this.getById(conversationId);
        const deleted = this.deleteStoredConversation(conversationId);
        if (deleted && capture) capture(conversation);
        return deleted;
      });
    }

    deleteStoredConversation(conversationId) {
      if (!this.getById(conversationId)) return false;
      this.removeConversationData(conversationId);

      // If we deleted the active conversation, switch to another one
      if (this.activeId === conversationId) {
        this.activeId = this.getAll()[0]?.id || null;
        if (this.activeId) {
          localStorage.setItem(ACTIVE_CONV_KEY, this.activeId);
        } else {
          localStorage.removeItem(ACTIVE_CONV_KEY);
          // Create a new default conversation
          const newConv = this.createConversation();
          this.activeId = newConv.id;
        }
      }

      return true;
    }

    // Set active conversation
    setActive(conversationId) {
      if (!this.getById(conversationId)) return false;

      this.activeId = conversationId;
      localStorage.setItem(ACTIVE_CONV_KEY, conversationId);
      return true;
    }

    // Get active conversation
    getActive() {
      return this.getById(this.activeId);
    }

    // Get all conversations sorted by updated_at
    getAll() {
      const byId = new Map(this.loadLegacyConversations().map(conv => [conv.id, conv]));
      for (let index = 0; index < localStorage.length; index++) {
        const key = localStorage.key(index);
        if (!key?.startsWith(CONVERSATION_KEY_PREFIX)) continue;
        const id = key.slice(CONVERSATION_KEY_PREFIX.length);
        const stored = localStorage.getItem(key);
        if (stored === null) continue;
        try {
          const conv = JSON.parse(stored);
          if (conv) byId.set(id, conv);
          else byId.delete(id);
        } catch (e) {
          console.error("Failed to load conversation:", e);
        }
      }
      return [...byId.values()].sort((a, b) => b.updated_at - a.updated_at);
    }

    // Update conversation's API conversation_id (from backend)
    updateApiConversationId(localId, apiConversationId, mode, expected, deletionKey) {
      return this.updateConversation(localId, conv => {
        if (!apiConversationId || conv.conversation_id !== apiConversationId || (conv.api_mode || "edt") !== mode) {
          delete conv.parent_uuid;
          delete conv.last_user_message_uuid;
          delete conv.deletion_key;
        }
        conv.conversation_id = apiConversationId;
        conv.api_mode = mode;
        if (typeof deletionKey === "string" && deletionKey) conv.deletion_key = deletionKey;
      }, expected);
    }

    acceptApiMessage(localId, messageUuid, expected) {
      return this.updateConversation(localId, conv => {
        conv.last_user_message_uuid = messageUuid;
        conv.parent_uuid = null;
      }, expected);
    }

    updateApiParent(localId, parentUuid, expected) {
      return this.updateConversation(localId, conv => {
        conv.parent_uuid = parentUuid;
      }, expected);
    }

    // Rename conversation
    async renameConversation(conversationId, newTitle) {
      return Boolean(await this.updateConversation(conversationId, conv => {
        conv.title = newTitle.trim() || "Новая беседа";
      }));
    }

    // Get conversation by ID
    getById(conversationId) {
      if (!conversationId) return;
      try {
        const stored = localStorage.getItem(CONVERSATION_KEY_PREFIX + conversationId);
        if (stored !== null) return JSON.parse(stored) || undefined;
        return this.loadLegacyConversations().find(c => c.id === conversationId);
      } catch (e) {
        console.error("Failed to load conversation:", e);
      }
    }

    // Get file viewer state key for a specific conversation
    getFileViewerStateKey(conversationId) {
      return `onec_conversation_fileviewer_${conversationId}`;
    }

    // Save file viewer state for a specific conversation
    saveFileViewerState(conversationId, fileData) {
      try {
        const key = this.getFileViewerStateKey(conversationId);
        if (fileData) {
          localStorage.setItem(key, JSON.stringify(fileData));
        } else {
          localStorage.removeItem(key);
        }
      } catch (e) {
        console.error("Failed to save file viewer state:", e);
      }
    }

    // Load file viewer state for a specific conversation
    loadFileViewerState(conversationId) {
      try {
        const key = this.getFileViewerStateKey(conversationId);
        const data = localStorage.getItem(key);
        if (!data) return null;
        return JSON.parse(data);
      } catch (e) {
        console.error("Failed to load file viewer state:", e);
        return null;
      }
    }

    resetConversation(conversationId, mode) {
      return this.updateConversation(conversationId, conv => {
        localStorage.removeItem(this.getHistoryKey(conversationId));
        conv.updated_at = Date.now();
        conv.message_count = 0;
        conv.conversation_id = null;
        delete conv.deletion_key;
        conv.api_mode = mode;
        delete conv.last_user_message_uuid;
        delete conv.parent_uuid;
      });
    }

    clearAll() {
      return this.withWriteLock(() => {
        const conversations = this.getAll();
        localStorage.removeItem(LEGACY_CONVERSATIONS_KEY);
        conversations.forEach(conv => this.removeConversationData(conv.id));
        localStorage.removeItem(ACTIVE_CONV_KEY);
        this.activeId = this.createConversation().id;
      });
    }
  }

  // Export to global scope
  window.ConversationsManager = ConversationsManager;
  window.conversationsUtils = {
    formatRelativeTime,
    generateTitle,
    generateId
  };
})();
