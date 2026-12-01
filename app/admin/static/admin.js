"use strict";

(() => {
  const $ = id => document.getElementById(id);
  const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
  const date = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "medium" });
  const chartDate = new Intl.DateTimeFormat("ru-RU", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const channels = { chat: "Чат", api: "API", mcp: "MCP" };
  const protocols = { openai: "Chat Completions", anthropic: "Anthropic Messages", responses: "OpenAI Responses" };
  const modes = { edt: "EDT", public: "Public" };
  const outcomes = {
    ok: "Успех", http_error: "Ошибка HTTP", operation_error: "Ошибка операции",
    cancelled: "Отменён", incomplete: "Незавершён",
  };
  const requestSeries = [["chat", "Чат", "#8dbbff"], ["api", "API", "#4ed8aa"], ["mcp", "MCP", "#f0ad64"]];
  const tokenSeries = [["input_tokens", "Вход", "#8dbbff"], ["output_tokens", "Выход", "#4ed8aa"], ["reasoning_tokens", "Размышление", "#f0ad64"]];
  const charts = [
    { id: "request-chart", legend: "request-legend", series: requestSeries, fillZero: true, type: "line" },
    { id: "token-chart", legend: "token-legend", series: tokenSeries, fillZero: false, type: "line" },
  ];
  const requestPageSize = 50;
  const conversationPageSize = 100;
  const viewButtons = [...document.querySelectorAll("[data-view]")];
  const periodStart = $("period-start");
  const periodEnd = $("period-end");
  const periodPicker = $("period-picker");
  const selectedConversations = new Set();
  const loaders = new Map();
  let view = "stats";
  let mode;
  let range;
  let stats;
  let conversationOffset = 0;
  let lastKnownConversationPage = 1;
  let pageConversations = [];
  let openedConversation = null;
  let openFilterSelect = null;
  let deleting = false;
  let traceRun = null;
  const traceCards = new Map();
  const traceStepNames = {
    client_request: "Клиент → шлюз", client_body: "Клиент → шлюз · JSON запроса",
    conversation: "Шлюз · беседа подтверждена", routing: "Шлюз · маршрутизация",
    upstream_request: "Шлюз → Напарник", upstream_body: "Шлюз → Напарник · JSON запроса",
    upstream_status: "Напарник → шлюз · HTTP", upstream_packet: "Напарник → шлюз · пакет",
    upstream_error: "Напарник → шлюз · ошибка", client_status: "Шлюз → клиент · HTTP",
    client_packet: "Шлюз → клиент · пакет", request_end: "Запрос завершён",
    mcp_operation: "Шлюз · операция MCP", mcp_tool: "Шлюз · инструмент MCP",
    agent_tool_calls: "Шлюз → агент · вызовы инструментов", agent_tool_results: "Агент → шлюз · результаты инструментов",
  };
  const tracePacketNames = {
    delta: "Дельта", finished: "Финальный пакет", done: "Конец потока", tool_calls: "Вызовы инструментов",
    tool_results: "Результаты инструментов", tool_progress: "Выполнение инструмента", json: "JSON",
  };

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== null && text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }

  function status(id, text = "", error = false) {
    const element = $(id);
    element.textContent = text;
    element.hidden = !text;
    element.classList.toggle("error", error);
  }

  async function api(path, options = {}) {
    const response = await fetch(new URL("api/" + path, document.baseURI), { cache: "no-store", ...options });
    const data = await response.json();
    if (!response.ok) {
      const details = data.detail || data.message;
      const error = new Error(typeof details === "string" ? details : "Запрос завершился ошибкой.");
      error.status = response.status;
      throw error;
    }
    return data;
  }

  async function load(key, path, loading, render) {
    loaders.get(key)?.abort();
    const controller = new AbortController();
    loaders.set(key, controller);
    status(key, loading);
    try {
      const data = await api(path, { signal: controller.signal });
      if (loaders.get(key) === controller) {
        status(key);
        render(data);
      }
    } catch (error) {
      if (error.name !== "AbortError" && loaders.get(key) === controller) status(key, error.message, true);
    }
  }

  function updateMode(next) {
    if (mode && mode !== next) {
      selectedConversations.clear();
      lastKnownConversationPage = 1;
      closeConversation();
    }
    mode = next;
    $("mode-indicator").textContent = modes[mode] || "";
  }

  function formatDate(value) {
    const parsed = typeof value === "number" ? new Date(value * 1000) : new Date(value || NaN);
    return Number.isNaN(+parsed) ? "—" : date.format(parsed);
  }

  function formatNumber(value) {
    return typeof value === "number" ? number.format(value) : "—";
  }

  function twoDigits(value) {
    return String(value).padStart(2, "0");
  }

  function calendarDate(year, month, day) {
    const value = new Date(0);
    value.setHours(12, 0, 0, 0);
    value.setFullYear(year, month, day);
    return value;
  }

  function periodDateText(value) {
    return [twoDigits(value.getDate()), twoDigits(value.getMonth() + 1), String(value.getFullYear()).padStart(4, "0")].join(".");
  }

  function periodTimeParts(value) {
    return [value.getHours(), value.getMinutes(), value.getSeconds()].map(twoDigits);
  }

  function periodInputText(value) {
    return periodDateText(value) + " " + periodTimeParts(value).join(":");
  }

  function parsePeriodInput(text) {
    const parts = /^(\d{1,2})\.(\d{1,2})\.(\d{4})\s+(\d{1,2}):(\d{2})(?::(\d{2}))?$/.exec(text.trim());
    if (!parts) return null;
    const [day, month, year, hour, minute, second] = parts.slice(1).map(value => Number(value ?? 0));
    const value = calendarDate(year, month - 1, day);
    value.setHours(hour, minute, second, 0);
    if (year < 1 || value.getFullYear() !== year || value.getMonth() !== month - 1 || value.getDate() !== day
        || value.getHours() !== hour || value.getMinutes() !== minute || value.getSeconds() !== second) return null;
    return value;
  }

  function clearPeriodValidity() {
    periodStart.setCustomValidity("");
    periodEnd.setCustomValidity("");
  }

  function periodPickerOpen() {
    return typeof periodPicker.showPopover === "function" && periodPicker.matches(":popover-open");
  }

  function setupPeriodPicker() {
    const toggles = [...document.querySelectorAll("[data-period-target]")];
    if (typeof periodPicker.showPopover !== "function") {
      for (const toggle of toggles) toggle.hidden = true;
      return;
    }
    const monthTitle = $("period-picker-month");
    const grid = $("period-picker-days");
    const previous = $("period-picker-previous");
    const next = $("period-picker-next");
    const timeInputs = [...periodPicker.querySelectorAll(".period-picker-time input")];
    const monthLabel = new Intl.DateTimeFormat("ru-RU", { month: "long", year: "numeric" });
    const dayLabel = new Intl.DateTimeFormat("ru-RU", { dateStyle: "full" });
    let opener;
    let selectedDay;
    let cursor;

    const dayOf = value => calendarDate(value.getFullYear(), value.getMonth(), value.getDate());
    const weekday = value => (value.getDay() + 6) % 7;
    const selectable = value => value.getFullYear() >= 1 && value.getFullYear() <= 9999;
    const focusDay = () => grid.querySelector('[tabindex="0"]').focus({ preventScroll: true });

    function positionPicker() {
      if (!periodPickerOpen()) return;
      const field = opener.parentElement.getBoundingClientRect();
      const width = document.documentElement.clientWidth;
      const height = periodPicker.offsetHeight;
      const left = Math.min(field.left, width - periodPicker.offsetWidth - 8);
      let top = field.bottom + 6;
      const above = field.top - height - 6;
      if (top + height > window.innerHeight - 8 && above >= 8) top = above;
      periodPicker.style.left = `${Math.max(8, left)}px`;
      periodPicker.style.top = `${Math.max(8, Math.min(top, window.innerHeight - height - 8))}px`;
    }

    function renderCalendar() {
      const year = cursor.getFullYear();
      const month = cursor.getMonth();
      const firstDay = 1 - weekday(calendarDate(year, month, 1));
      const today = +dayOf(new Date());
      monthTitle.textContent = monthLabel.format(cursor);
      previous.disabled = !selectable(calendarDate(year, month - 1, 1));
      next.disabled = !selectable(calendarDate(year, month + 1, 1));
      grid.replaceChildren(...Array.from({ length: 42 }, (_, index) => {
        const day = calendarDate(year, month, firstDay + index);
        const button = node("button", day.getDate());
        button.type = "button";
        button.disabled = !selectable(day);
        button.tabIndex = +day === +cursor ? 0 : -1;
        button.classList.toggle("outside-month", day.getMonth() !== month);
        button.setAttribute("aria-label", dayLabel.format(day));
        button.setAttribute("aria-pressed", String(+day === +selectedDay));
        if (+day === today) button.setAttribute("aria-current", "date");
        button.addEventListener("click", () => chooseDay(day));
        return button;
      }));
    }

    function moveTo(value) {
      if (!selectable(value)) return;
      cursor = value;
      renderCalendar();
    }

    function moveMonth(offset) {
      const year = cursor.getFullYear();
      const month = cursor.getMonth() + offset;
      const lastDay = calendarDate(year, month + 1, 0).getDate();
      moveTo(calendarDate(year, month, Math.min(cursor.getDate(), lastDay)));
    }

    function clearTimeError() {
      status("period-picker-error");
      positionPicker();
    }

    function chooseDay(day) {
      selectedDay = day;
      moveTo(day);
      clearTimeError();
      focusDay();
    }

    function updateToggles() {
      const open = periodPickerOpen();
      for (const toggle of toggles) toggle.setAttribute("aria-expanded", String(open && toggle === opener));
    }

    for (const toggle of toggles) {
      toggle.addEventListener("click", event => {
        event.preventDefault();
        if (periodPickerOpen()) {
          periodPicker.hidePopover();
          if (opener === toggle) return;
        }
        opener = toggle;
        const value = parsePeriodInput($(toggle.dataset.periodTarget).value) ?? new Date();
        selectedDay = cursor = dayOf(value);
        const time = periodTimeParts(value);
        timeInputs.forEach((input, index) => { input.value = time[index]; });
        status("period-picker-error");
        renderCalendar();
        opener.focus({ preventScroll: true });
        periodPicker.showPopover({ source: opener });
        updateToggles();
        positionPicker();
        focusDay();
      });
    }

    previous.addEventListener("click", () => moveMonth(-1));
    next.addEventListener("click", () => moveMonth(1));
    $("period-picker-today").addEventListener("click", () => chooseDay(dayOf(new Date())));
    for (const input of timeInputs) input.addEventListener("input", clearTimeError);
    grid.addEventListener("keydown", event => {
      const daySteps = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7, Home: -weekday(cursor), End: 6 - weekday(cursor) };
      const monthSteps = { PageUp: -1, PageDown: 1 };
      const dayStep = daySteps[event.key];
      const monthStep = monthSteps[event.key];
      if (dayStep === undefined && monthStep === undefined) return;
      event.preventDefault();
      if (monthStep) moveMonth(monthStep);
      else moveTo(calendarDate(cursor.getFullYear(), cursor.getMonth(), cursor.getDate() + dayStep));
      focusDay();
    });
    $("period-picker-form").addEventListener("submit", event => {
      event.preventDefault();
      const time = timeInputs.map(input => input.value.trim());
      const value = time.every(part => /^\d{1,2}$/.test(part))
        ? parsePeriodInput(periodDateText(selectedDay) + " " + time.map(twoDigits).join(":")) : null;
      if (!value) {
        status("period-picker-error", "Проверьте время для выбранной даты.", true);
        positionPicker();
        return;
      }
      $(opener.dataset.periodTarget).value = periodInputText(value);
      clearPeriodValidity();
      periodPicker.hidePopover();
      opener.focus();
    });
    periodPicker.addEventListener("toggle", updateToggles);
    window.addEventListener("resize", positionPicker);
    document.addEventListener("scroll", positionPicker, { capture: true, passive: true });
  }

  function applyRange(start, end, hours) {
    if (!Number.isFinite(start) || !Number.isFinite(end) || start >= end) {
      periodEnd.setCustomValidity("Окончание должно быть позже начала периода.");
      $("period-form").reportValidity();
      return;
    }
    const since = new Date(start);
    const until = new Date(end);
    range = { since: since.toISOString(), until: until.toISOString() };
    periodStart.value = periodInputText(since);
    periodEnd.value = periodInputText(until);
    periodPicker.hidePopover?.();
    for (const button of document.querySelectorAll("[data-hours]")) {
      const active = Number(button.dataset.hours) === hours;
      button.classList.toggle("selected", active);
      button.setAttribute("aria-pressed", String(active));
    }
    refreshView();
  }

  function selectPreset(hours) {
    clearPeriodValidity();
    const end = Date.now();
    applyRange(end - hours * 3600000, end, hours);
  }

  function refreshView() {
    if (view === "stats") loadStats();
    if (view === "requests") loadRequests(0);
    if (view === "conversations") loadConversations(0);
  }

  function showView(name) {
    if (view === name) return;
    closeFilterSelect();
    periodPicker.hidePopover?.();
    if (view === "trace" && traceRun) stopTrace();
    if (name === "trace") closeConversation();
    view = name;
    for (const button of viewButtons) {
      const active = button.dataset.view === name;
      button.classList.toggle("selected", active);
      if (active) button.setAttribute("aria-current", "page");
      else button.removeAttribute("aria-current");
      $("view-" + button.dataset.view).hidden = !active;
    }
    $("request-log-controls").hidden = name === "conversations" || name === "trace";
    if (range) refreshView();
  }

  function showViewFromLocation() {
    const name = window.location.hash.slice(1);
    showView(viewButtons.some(button => button.dataset.view === name) ? name : "stats");
  }

  function traceState(text, active = false) {
    const state = $("trace-state");
    state.textContent = text;
    state.dataset.active = String(active);
  }

  function clearTrace() {
    traceCards.clear();
    $("trace-rows").replaceChildren();
    status("trace-loss");
  }

  function stopTrace(message = "Трассировка остановлена") {
    for (const source of traceRun?.sources || []) source.close();
    traceRun = null;
    $("trace-filters").disabled = false;
    $("trace-stop").disabled = true;
    $("trace-start").disabled = false;
    traceState(message);
  }

  function traceCounts(entry) {
    const usage = entry.usage ?? {};
    const counters = [
      [usage.input_tokens ?? usage.prompt_tokens, "Вход"],
      [usage.output_tokens ?? usage.completion_tokens, "Выход"],
      [usage.reasoning_tokens, "Размышление"],
    ];
    const result = counters.filter(([value]) => value != null).map(([value, name]) => `${name} ${formatNumber(value)}`);
    const context = usage.context_tokens ?? usage.total_tokens;
    const max = usage.max_context_length ?? entry.max_context_length;
    if (context != null) result.push(`Контекст ${formatNumber(context)}${max != null ? ` / ${formatNumber(max)}` : ""}`);
    return result;
  }

  function renderTrace(entry) {
    let card = traceCards.get(entry.request_id);
    if (!card) {
      const element = node("details", null, "admin-panel trace-card");
      const heading = node("summary");
      const summary = node("span", null, "trace-summary");
      const result = node("small");
      summary.append(node("strong", `${entry.method} ${entry.path}`),
        node("small", [formatDate(entry.at), channels[entry.channel], protocols[entry.protocol], modes[entry.upstream_mode]].filter(Boolean).join(" · ")),
        result);
      heading.append(summary);
      const metadata = node("div", null, "trace-meta");
      const conversation = node("code");
      metadata.append(node("code", entry.request_id), node("span", entry.client_ip), conversation);
      const steps = node("ol", null, "trace-steps");
      element.append(heading, metadata, steps);
      card = { element, result, conversation, steps, pending: [] };
      element.addEventListener("toggle", () => {
        if (element.open) renderPendingTraceSteps(card);
      });
      traceCards.set(entry.request_id, card);
      $("trace-rows").append(element);
    }
    if ((entry.kind === "request_end" || entry.kind === "conversation" && !card.finished) && entry.conversation_id) {
      card.conversation.textContent = entry.conversation_id;
    }
    if (entry.kind === "client_status" && !card.finished) card.result.textContent = `HTTP ${entry.http_status}`;
    if (entry.kind === "request_end") {
      card.finished = true;
      card.result.textContent = [entry.http_status && `HTTP ${entry.http_status}`, outcomes[entry.outcome],
        `${formatNumber(entry.duration_ms)} мс`].filter(Boolean).join(" · ");
    }
    card.pending.push(entry);
    if (card.element.open) renderPendingTraceSteps(card);
  }

  function renderPendingTraceSteps(card) {
    const fragment = document.createDocumentFragment();
    for (const entry of card.pending) fragment.append(renderTraceStep(entry));
    card.steps.append(fragment);
    card.pending.length = 0;
  }

  function renderTraceStep(entry) {
    const row = node("li");
    const line = node("div", null, "trace-step");
    const info = [
      entry.exchange && `#${entry.exchange}`, entry.upstream_method, entry.destination, entry.http_status,
      entry.packet_type && (tracePacketNames[entry.packet_type] ?? entry.packet_type), entry.role,
      entry.conversation_id, entry.error_type, entry.decision, entry.sent_chars != null && `${formatNumber(entry.sent_chars)} симв.`,
      entry.kind === "mcp_operation" && entry.operation, entry.tool, entry.tools?.join(", "), entry.count,
      entry.duration_ms != null && `${formatNumber(entry.duration_ms)} мс`, outcomes[entry.outcome], ...traceCounts(entry),
    ].filter(value => value != null && value !== false && value !== "");
    line.append(node("span", `+${formatNumber(entry.elapsed_ms)} мс`, "trace-time"),
      node("strong", traceStepNames[entry.kind] || entry.kind), node("span", info.join(" · ")));
    row.append(line);
    if (Object.hasOwn(entry, "body")) {
      const packet = node("details", null, "trace-packet");
      packet.append(node("summary", "Содержимое"));
      packet.addEventListener("toggle", () => {
        packet.append(node("pre", JSON.stringify(entry.body, null, 2)));
      }, { once: true });
      row.append(packet);
    }
    return row;
  }

  function connectTrace(run, replacement = false) {
    const source = new EventSource(run.url);
    run.sources.add(source);
    if (replacement) run.replacement = source;
    else run.source = source;
    const isCurrentRun = () => traceRun === run && run.sources.has(source);

    source.addEventListener("ready", () => {
      if (!isCurrentRun()) return;
      if (run.replacement === source) {
        run.source = source;
        run.replacement = null;
      }
      if (run.source === source) traceState("Трассировка включена", true);
    });
    source.addEventListener("renew", () => {
      if (isCurrentRun() && run.source === source && !run.replacement) connectTrace(run, true);
    });
    source.addEventListener("trace", event => {
      if (!isCurrentRun()) return;
      const entry = JSON.parse(event.data);
      if (run.seen.has(entry.id)) return;
      run.seen.add(entry.id);
      if (run.seen.size > 1536) run.seen.delete(run.seen.values().next().value);
      renderTrace(entry);
    });
    source.addEventListener("dropped", event => {
      if (!isCurrentRun() || run.source !== source) return;
      run.dropped += JSON.parse(event.data).count;
      status("trace-loss", `Пропущено при доставке ${formatNumber(run.dropped)}`);
    });
    source.addEventListener("expired", () => {
      if (isCurrentRun()) stopTrace("Сессия истекла. Откройте админку по ссылке с токеном.");
    });
    source.addEventListener("error", async () => {
      if (!isCurrentRun()) return;
      if (source !== run.source && source !== run.replacement) {
        source.close();
        run.sources.delete(source);
        return;
      }
      if (source.readyState !== EventSource.CLOSED) {
        if (source === run.source || !run.source) traceState("Переподключение…");
        return;
      }
      run.sources.delete(source);
      if (source === run.replacement) run.replacement = null;
      if (source === run.source) run.source = null;
      if (run.source || run.replacement) return;
      stopTrace("Соединение с трассировкой закрыто");
      try {
        await api("config");
      } catch (error) {
        if (traceRun === null && error.status === 401) traceState("Сессия истекла. Откройте админку по ссылке с токеном.");
      }
    });
  }

  function startTrace(form) {
    if (traceRun) return;
    const conversation = $("trace-conversation");
    const identifier = conversation.value.trim();
    if (identifier && !/^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(identifier)) {
      conversation.setCustomValidity("Укажите корректный UUID беседы.");
      conversation.reportValidity();
      return;
    }
    const url = new URL("api/trace", document.baseURI);
    for (const [key, value] of new FormData(form)) {
      if (value.trim()) url.searchParams.set(key, value.trim());
    }
    clearTrace();
    closeFilterSelect();
    $("trace-filters").disabled = true;
    $("trace-start").disabled = true;
    $("trace-stop").disabled = false;
    traceState("Подключение…");
    traceRun = { url, sources: new Set(), seen: new Set(), dropped: 0, source: null, replacement: null };
    connectTrace(traceRun);
  }

  function drawChart(chart) {
    const { id, series, fillZero, type } = chart;
    const canvas = $(id);
    chart.plot = null;
    chart.tooltip.hidden = true;
    if (!stats || !canvas.clientWidth) return;
    const width = canvas.clientWidth;
    const height = canvas.clientHeight;
    const scale = window.devicePixelRatio || 1;
    canvas.width = width * scale;
    canvas.height = height * scale;
    const context = canvas.getContext("2d");
    context.scale(scale, scale);
    context.font = "11px system-ui, sans-serif";
    const styles = getComputedStyle(canvas);
    const max = Math.max(1, ...stats.series.flatMap(point => series.map(([key]) => point[key] || 0)));
    const left = Math.min(width * .32, context.measureText(formatNumber(max)).width + 13);
    const right = width - 7;
    const top = 10;
    const bottom = height - 23;
    for (const fraction of [0, .5, 1]) {
      const y = bottom - (bottom - top) * fraction;
      context.strokeStyle = styles.getPropertyValue("--border-medium");
      context.beginPath();
      context.moveTo(left, y);
      context.lineTo(right, y);
      context.stroke();
      context.fillStyle = styles.getPropertyValue("--muted");
      context.fillText(formatNumber(Math.round(max * fraction)), 0, y + 3);
    }
    const points = new Map(stats.series.map(point => [point.bucket, point]));
    const count = Math.ceil((stats.until - stats.since) / stats.step_seconds);
    const bucketWidth = (right - left) / count;
    chart.plot = { left, right, top, bottom, count, bucketWidth, points };
    const barSpacing = Math.min(bucketWidth * .8, 72) / series.length;
    const barWidth = barSpacing * .85;
    for (const [seriesIndex, [key, , color]] of series.entries()) {
      context.strokeStyle = color;
      context.fillStyle = color;
      context.lineWidth = 2;
      let previous = null;
      for (let index = 0; index < count; index += 1) {
        const value = points.get(index)?.[key] ?? (fillZero ? 0 : null);
        if (value === null) {
          previous = null;
          continue;
        }
        const x = left + bucketWidth * (index + .5);
        const y = bottom - (bottom - top) * value / max;
        if (type === "bars") {
          if (value > 0) {
            const center = x + (seriesIndex - (series.length - 1) / 2) * barSpacing;
            const barHeight = Math.max(1, bottom - y);
            context.fillRect(center - barWidth / 2, bottom - barHeight, barWidth, barHeight);
          }
          continue;
        }
        if (previous) {
          context.beginPath();
          context.moveTo(previous.x, previous.y);
          context.lineTo(x, y);
          context.stroke();
        }
        context.fillRect(x - 1.5, y - 1.5, 3, 3);
        previous = { x, y };
      }
    }
    context.fillStyle = styles.getPropertyValue("--muted");
    context.fillText(chartDate.format(stats.since * 1000), left, height - 3);
    context.textAlign = "right";
    context.fillText(chartDate.format(stats.until * 1000), right, height - 3);
  }

  function drawCharts() {
    for (const chart of charts) drawChart(chart);
  }

  function setupChartTooltip(chart) {
    const canvas = $(chart.id);
    const tooltip = chart.tooltip = node("div", null, "chart-tooltip");
    tooltip.hidden = true;
    tooltip.setAttribute("role", "tooltip");
    canvas.after(tooltip);
    let activeBucket;

    canvas.addEventListener("pointermove", event => {
      const bounds = canvas.getBoundingClientRect();
      const x = event.clientX - bounds.left;
      const y = event.clientY - bounds.top;
      const plot = chart.plot;
      if (!plot || x < plot.left || x > plot.right || y < plot.top - 2 || y > plot.bottom + 2) {
        tooltip.hidden = true;
        return;
      }

      const index = Math.min(plot.count - 1, Math.floor((x - plot.left) / plot.bucketWidth));
      if (tooltip.hidden || activeBucket !== index) {
        const point = plot.points.get(index);
        const values = chart.series.map(([key]) => point?.[key] ?? (chart.fillZero ? 0 : null));
        if (values.every(value => value === null)) {
          tooltip.hidden = true;
          return;
        }

        const start = stats.since + index * stats.step_seconds;
        const end = Math.min(start + stats.step_seconds, stats.until);
        const time = date.formatRange(new Date(start * 1000), new Date(end * 1000));
        const rows = chart.series.map(([, title, color], seriesIndex) => {
          const row = node("div", null, "chart-tooltip-row");
          const label = node("span", title, "chart-key");
          label.style.setProperty("--series-color", color);
          row.append(label, node("strong", formatNumber(values[seriesIndex])));
          return row;
        });
        tooltip.replaceChildren(node("div", time, "chart-tooltip-time"), ...rows);
        activeBucket = index;
        tooltip.hidden = false;
      }

      const offset = 12;
      const width = tooltip.offsetWidth;
      const height = tooltip.offsetHeight;
      const left = x + offset + width <= canvas.clientWidth ? x + offset : x - offset - width;
      const top = y + offset + height <= canvas.clientHeight ? y + offset : y - offset - height;
      tooltip.style.left = Math.max(0, left) + "px";
      tooltip.style.top = Math.max(0, top) + "px";
    });
    canvas.addEventListener("pointerleave", () => { tooltip.hidden = true; });
  }

  function setupChartMode(chart) {
    const storageKey = "onec_buddy_admin_chart_" + chart.id;
    const buttons = document.querySelectorAll(`[data-chart="${chart.id}"] [data-chart-type]`);
    const select = type => {
      chart.type = type;
      for (const button of buttons) {
        const active = button.dataset.chartType === type;
        button.classList.toggle("selected", active);
        button.setAttribute("aria-pressed", String(active));
      }
      drawChart(chart);
    };
    try {
      if (localStorage.getItem(storageKey) === "bars") select("bars");
    } catch { /* Browser storage may be disabled. */ }
    for (const button of buttons) {
      button.addEventListener("click", () => {
        select(button.dataset.chartType);
        try {
          localStorage.setItem(storageKey, chart.type);
        } catch { /* Keep the active selection for this page. */ }
      });
    }
  }

  function renderStats(data) {
    stats = data;
    const series = [
      ["requests", "Всего запросов"], ...requestSeries.map(([key, title]) => [key, title]),
      ...tokenSeries.map(([key, title]) => [
        key, title === "Размышление" ? "Токены размышления" : title + " · токены",
        data.totals[{ input_tokens: "measured_input", output_tokens: "measured_output", reasoning_tokens: "measured_reasoning" }[key]],
      ]),
    ];
    $("stats-cards").replaceChildren(...series.map(([key, title, measured]) => {
      const card = node("div", null, "stat-card");
      card.append(node("span", title), node("strong", formatNumber(data.totals[key])));
      if (typeof measured === "number") card.append(node("small", "Запросов с замером " + formatNumber(measured)));
      return card;
    }));
    $("stats-retention").textContent = "Запросов с замерами Напарника " + formatNumber(data.totals.measured_requests)
      + " · Хранение журнала " + data.retention_days + " дн."
      + (data.dropped ? " · Пропущено при записи с запуска " + formatNumber(data.dropped) : "");
    drawCharts();
  }

  function loadStats() {
    load("stats-status", "stats?" + new URLSearchParams(range), "Загрузка статистики…", renderStats);
  }

  function loadBudget() {
    load("budget-status", "budget", "Загрузка лимитов…", data => {
      const windows = $("budget-windows");
      windows.replaceChildren();
      if (!data.limits) {
        status("budget-status", "Лимиты доступны в режиме Public.");
        return;
      }
      for (const [key, title] of [["sliding_5h", "5-часовое окно"], ["weekly", "Неделя"]]) {
        const item = data.limits[key];
        const container = node("div", null, "budget-item");
        const progress = node("progress");
        progress.max = 100;
        progress.value = item.used_percent;
        progress.setAttribute("aria-label", title);
        container.append(node("span", title + " · " + formatNumber(item.used_percent) + "%"), progress,
          node("small", item.resets_at ? "Сброс " + formatDate(item.resets_at) : "Время сброса отсутствует"));
        windows.append(container);
      }
    });
  }

  function closeFilterSelect(restoreFocus = false) {
    if (!openFilterSelect) return;
    const { menu, toggle } = openFilterSelect;
    openFilterSelect = null;
    menu.hidden = true;
    toggle.setAttribute("aria-expanded", "false");
    if (restoreFocus) toggle.focus({ preventScroll: true });
  }

  function setupFilterSelect(select) {
    const field = select.parentElement;
    const label = select.labels[0];
    const dropdown = node("div", null, "filter-select");
    const toggle = node("button", null, "filter-select-toggle");
    const value = node("span", null, "filter-select-value");
    const menu = node("div", null, "filter-select-menu");

    toggle.type = "button";
    toggle.id = select.id + "-toggle";
    value.id = select.id + "-value";
    menu.id = select.id + "-menu";
    toggle.setAttribute("aria-labelledby", label.id + " " + value.id);
    toggle.setAttribute("aria-haspopup", "listbox");
    toggle.setAttribute("aria-controls", menu.id);
    toggle.setAttribute("aria-expanded", "false");
    menu.setAttribute("role", "listbox");
    menu.setAttribute("aria-labelledby", label.id);
    menu.hidden = true;
    toggle.append(value);
    dropdown.append(toggle, menu);

    const options = Array.from(select.options, (option, index) => {
      const button = node("button", option.label, "filter-select-option");
      button.type = "button";
      button.tabIndex = -1;
      button.setAttribute("role", "option");
      button.addEventListener("click", () => {
        if (select.selectedIndex !== index) {
          select.selectedIndex = index;
          select.dispatchEvent(new Event("change", { bubbles: true }));
        }
        closeFilterSelect(true);
      });
      return button;
    });
    menu.append(...options);
    select.before(dropdown);
    select.hidden = true;
    label.htmlFor = toggle.id;

    function sync() {
      value.textContent = select.selectedOptions[0]?.label || "";
      options.forEach((option, index) => option.setAttribute("aria-selected", String(index === select.selectedIndex)));
    }

    function openMenu() {
      closeFilterSelect();
      openFilterSelect = { field, menu, toggle };
      menu.hidden = false;
      toggle.setAttribute("aria-expanded", "true");
      const bounds = toggle.getBoundingClientRect();
      const height = menu.offsetHeight + 5;
      menu.classList.toggle("opens-up", bounds.bottom + height > window.innerHeight && bounds.top >= height);
      options[Math.max(0, select.selectedIndex)].focus();
    }

    toggle.addEventListener("click", () => {
      if (menu.hidden) openMenu();
      else closeFilterSelect();
    });
    dropdown.addEventListener("keydown", event => {
      const vertical = event.key === "ArrowDown" || event.key === "ArrowUp";
      if (menu.hidden) {
        if (vertical) {
          event.preventDefault();
          openMenu();
        }
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        closeFilterSelect(true);
      } else if (event.key === "Tab") {
        closeFilterSelect(true);
      } else if (vertical || event.key === "Home" || event.key === "End") {
        event.preventDefault();
        const current = Math.max(0, options.indexOf(document.activeElement));
        const direction = event.key === "ArrowDown" ? 1 : -1;
        const next = event.key === "Home" ? 0 : event.key === "End" ? options.length - 1
          : (current + direction + options.length) % options.length;
        options[next].focus();
      }
    });
    dropdown.addEventListener("focusout", event => {
      if (openFilterSelect?.menu === menu && !dropdown.contains(event.relatedTarget)) closeFilterSelect();
    });
    select.addEventListener("change", sync);
    sync();
    return sync;
  }

  function cell(parent, text, className) {
    const element = node("td", text, className);
    parent.append(element);
    return element;
  }

  function conversationLink(identifier, label, upstreamMode) {
    const link = node("a", label);
    link.href = "?" + new URLSearchParams({ conversation: identifier, mode: upstreamMode });
    link.addEventListener("click", event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      openConversation(identifier, upstreamMode);
    });
    return link;
  }

  function renderPagination(id, page, lastPage, selectPage) {
    const pager = $(id);
    pager.hidden = lastPage === 0;
    if (!lastPage) {
      pager.replaceChildren();
      return;
    }

    function arrow(direction, label, target) {
      const button = node("button", null, "pagination-arrow");
      button.type = "button";
      button.dataset.direction = direction;
      button.title = label;
      button.setAttribute("aria-label", label);
      button.disabled = target < 1 || target > lastPage;
      const icon = node("span", null, "pagination-chevron");
      icon.setAttribute("aria-hidden", "true");
      button.append(icon);
      button.addEventListener("click", () => selectPage(target));
      return button;
    }

    function pageButton(target) {
      const button = node("button", target);
      button.type = "button";
      button.setAttribute("aria-label", "Страница " + target);
      if (target === page) {
        button.classList.add("selected");
        button.setAttribute("aria-current", "page");
      } else {
        button.addEventListener("click", () => selectPage(target));
      }
      return button;
    }

    const controls = [arrow("previous", "Предыдущая страница", page - 1)];
    const first = Math.min(Math.max(1, page - 1), Math.max(1, lastPage - 2));
    const pages = new Set([1]);
    for (let target = first; target <= Math.min(first + 2, lastPage); target++) pages.add(target);
    pages.add(lastPage);
    let previous = 0;
    for (const target of pages) {
      if (target - previous === 2) {
        controls.push(pageButton(previous + 1));
      } else if (target - previous > 2) {
        const ellipsis = node("span", "…", "pagination-ellipsis");
        ellipsis.setAttribute("aria-hidden", "true");
        controls.push(ellipsis);
      }
      controls.push(pageButton(target));
      previous = target;
    }
    controls.push(arrow("next", "Следующая страница", page + 1));
    const restoreFocus = pager.contains(document.activeElement);
    pager.replaceChildren(...controls);
    if (restoreFocus) pager.querySelector('[aria-current="page"]').focus();
  }

  async function loadRequests(offset) {
    if (!mode) await configReady;
    const params = new URLSearchParams({ ...range, offset, limit: requestPageSize });
    for (const [key, value] of new FormData($("request-filters"))) {
      if (value.trim()) params.set(key, value.trim());
    }
    load("requests-status", "requests?" + params, "Загрузка запросов…", data => {
      const lastPage = Math.ceil(data.total / requestPageSize);
      const lastOffset = Math.max(0, lastPage - 1) * requestPageSize;
      if (offset > lastOffset) {
        loadRequests(lastOffset);
        return;
      }
      const list = $("request-rows");
      list.replaceChildren();
      for (const item of data.items) {
        const row = node("tr");
        cell(row, formatDate(item.started_at), "nowrap")
          .append(node("small", formatNumber(item.duration_ms) + " мс · " + item.request_id));
        cell(row, protocols[item.protocol] || channels[item.channel], "nowrap")
          .append(node("small", item.operation + (item.tool ? " · " + item.tool : "")));
        cell(row, item.client_ip || "—", "nowrap");
        cell(row, modes[item.upstream_mode]);
        cell(row, item.http_status ?? "—").append(node("small", outcomes[item.outcome]));
        for (const key of ["input_tokens", "output_tokens", "reasoning_tokens"]) cell(row, formatNumber(item[key]), "nowrap");
        cell(row, formatNumber(item.context_tokens) + " / " + formatNumber(item.max_context_length), "nowrap");
        const idCell = cell(row, null, "nowrap");
        if (item.conversation_deleted) {
          idCell.textContent = item.conversation_id;
          idCell.append(node("small", "Беседа удалена"));
        } else if (item.conversation_id && item.upstream_mode === mode) {
          idCell.append(conversationLink(item.conversation_id, item.conversation_id, mode));
        } else {
          idCell.textContent = item.conversation_id || "—";
          if (item.conversation_id) idCell.append(node("small", "Доступно в режиме " + modes[item.upstream_mode]));
        }
        list.append(row);
      }
      if (!data.items.length) status("requests-status", "За этот период запросы по выбранным фильтрам не найдены.");
      renderPagination("requests-pagination", Math.floor(offset / requestPageSize) + 1, lastPage,
        page => loadRequests((page - 1) * requestPageSize));
    });
  }

  function updateSelection() {
    const ordinary = pageConversations.filter(item => item.deletable);
    const checked = ordinary.filter(item => selectedConversations.has(item.uuid)).length;
    $("select-page").checked = ordinary.length > 0 && checked === ordinary.length;
    $("select-page").indeterminate = checked > 0 && checked < ordinary.length;
    $("select-page").disabled = deleting || ordinary.length === 0;
    $("conversations-delete").disabled = deleting || !selectedConversations.size;
    $("conversations-delete").textContent = selectedConversations.size
      ? "Удалить выбранные (" + selectedConversations.size + ")" : "Удалить выбранные";
  }

  function loadConversations(offset) {
    const params = new URLSearchParams({ offset, limit: conversationPageSize });
    load("conversations-status", "conversations?" + params, "Загрузка бесед Напарника…", data => {
      updateMode(data.upstream_mode);
      const page = Math.floor(offset / conversationPageSize) + 1;
      if (!data.items.length && offset > 0) {
        lastKnownConversationPage = page - 1;
        loadConversations(Math.min(conversationOffset, offset - conversationPageSize));
        return;
      }
      conversationOffset = offset;
      lastKnownConversationPage = data.next_offset === null ? page : Math.max(lastKnownConversationPage, page + 1);
      pageConversations = data.items;
      const list = $("conversation-rows");
      list.replaceChildren();
      for (const item of data.items) {
        const row = node("tr");
        const selection = cell(row);
        if (item.deletable) {
          const checkbox = node("input");
          checkbox.type = "checkbox";
          checkbox.checked = selectedConversations.has(item.uuid);
          checkbox.setAttribute("aria-label", "Выбрать беседу " + (item.title || item.uuid));
          checkbox.addEventListener("change", () => {
            if (checkbox.checked) selectedConversations.add(item.uuid);
            else selectedConversations.delete(item.uuid);
            updateSelection();
          });
          selection.append(checkbox);
        }
        cell(row, null, "conversation-name").append(
          conversationLink(item.uuid, item.title || "Без названия", mode), node("small", item.uuid),
        );
        cell(row, formatDate(item.last_activity || item.create_time), "nowrap");
        cell(row, item.system ? "Служебная" : (item.is_subagent ? "Субагент" : (item.skill_name || "—")));
        list.append(row);
      }
      if (!data.items.length) status("conversations-status", "На этой странице бесед нет.");
      renderPagination("conversations-pagination", page, data.items.length ? lastKnownConversationPage : 0, target =>
        loadConversations(target === page + 1 && data.next_offset !== null
          ? data.next_offset : (target - 1) * conversationPageSize));
      updateSelection();
    });
  }

  function confirmConversationDeletion(ids) {
    const dialog = $("conversations-delete-dialog");
    const heading = $("conversations-delete-title");
    const description = $("conversations-delete-description");
    if (ids.length === 1) {
      const title = pageConversations.find(item => item.uuid === ids[0])?.title;
      heading.textContent = "Удалить беседу?";
      description.textContent = title
        ? `Беседа «${title}» будет удалена у Напарника.`
        : "Выбранная беседа будет удалена у Напарника.";
    } else {
      heading.textContent = `Удалить выбранные беседы (${formatNumber(ids.length)})?`;
      description.textContent = "Выбранные беседы будут удалены у Напарника.";
    }
    dialog.returnValue = "";
    dialog.showModal();
    return new Promise(resolve => {
      dialog.addEventListener("close", () => resolve(dialog.returnValue === "delete"), { once: true });
    });
  }

  async function deleteSelected() {
    const ids = [...selectedConversations];
    if (deleting || !ids.length) return;
    const upstreamMode = mode;
    deleting = true;
    try {
      if (!await confirmConversationDeletion(ids)) return;
      updateSelection();
      status("delete-status", "Удаление выбранных бесед…");
      const data = await api("conversations/delete", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ upstream_mode: upstreamMode, ids }),
      });
      const failed = [];
      let deleted = 0;
      for (const item of data.results) {
        if (item.deleted) {
          selectedConversations.delete(item.uuid);
          if (openedConversation === item.uuid) closeConversation();
          deleted += 1;
        } else {
          failed.push(item.uuid + " · " + (item.message || item.status));
        }
      }
      status("delete-status", ["Удалено " + deleted, ...failed].join("\n"), failed.length > 0);
      lastKnownConversationPage = 1;
      loadConversations(conversationOffset);
    } catch (error) {
      status("delete-status", error.message, true);
      if (error.status === 409) loadConversations(0);
    } finally {
      deleting = false;
      updateSelection();
    }
  }

  function markdown(text, codeLanguage) {
    const fragment = node("div", null, "history-body");
    fragment.innerHTML = codeLanguage
      ? window.Markdown.renderCodeBlock(text, codeLanguage) : window.Markdown.render(text);
    window.BSL.highlightAll(fragment, { autodetect: true, inline: true });
    window.XML.highlightAll(fragment, { autodetect: true, inline: true });
    return fragment;
  }

  function expandable(parent, title, body, className) {
    const details = node("details", null, className);
    details.append(node("summary", title), body);
    parent.append(details);
  }

  function rawData(value) {
    return node("pre", typeof value === "string" ? value : JSON.stringify(value, null, 2));
  }

  function renderToolResult(entry, value) {
    const result = node("div", null, "tool-result");
    const text = value?.content ?? value?.text ?? value;
    if (typeof text === "string" && text) result.append(markdown(text));
    else if (text != null && text !== value) result.append(rawData(text));
    if (value?.structured_content != null) {
      expandable(result, "Структурированные данные", rawData(value.structured_content), "tool-result-details");
    }
    if (value?.name || value?.tool_call_id) {
      const label = "Результат " + (value.name || value.tool_call_id) + (value.status ? " · " + value.status : "");
      expandable(entry, label, result, "tool-call-block");
    } else {
      entry.append(result);
    }
  }

  function renderMessage(message) {
    const roles = { user: "Пользователь", assistant: "Напарник", tool: "Инструмент", system: "Система" };
    const entry = node("article", null, "history-entry");
    entry.dataset.role = message.role;
    const heading = (roles[message.role] || "Сообщение") + (message.create_time ? " · " + formatDate(message.create_time) : "");
    entry.append(node("div", heading, "history-meta"));
    const content = message.content;
    if (message.role === "tool") {
      for (const result of Array.isArray(content) ? content : [content]) renderToolResult(entry, result);
      return entry;
    }
    if (typeof content === "string") {
      entry.append(markdown(content));
    } else if (content && typeof content === "object") {
      const text = content.content;
      if (typeof text === "string" && text) entry.append(markdown(text));
      else if (text && typeof text === "object" && (text.instruction || text.code)) {
        if (typeof text.instruction === "string") entry.append(markdown(text.instruction));
        if (typeof text.code === "string" && text.code) entry.append(markdown(text.code, "bsl"));
      } else if (text != null) expandable(entry, "Содержимое", rawData(text));
      if (typeof content.reasoning_content === "string" && content.reasoning_content) {
        const reasoning = markdown(content.reasoning_content);
        reasoning.classList.add("reasoning-content");
        expandable(entry, "Размышления", reasoning, "reasoning-block");
      }
      if (Array.isArray(content.tool_calls)) {
        for (const call of content.tool_calls) {
          const name = call?.function?.name;
          const args = node("div", null, "tool-request");
          args.append(rawData(call?.function?.arguments ?? call));
          expandable(entry, name ? "Вызов " + name : "Вызов инструмента", args, "tool-call-block");
        }
      }
    }
    return entry;
  }

  function setConversationContext(text = "", tooltip = "") {
    status("conversation-context", text);
    $("conversation-context-tooltip").textContent = tooltip;
  }

  async function loadConversationContext(path, controller) {
    let text;
    let tooltip;
    try {
      const data = await api(path + "/context_tokens", { signal: controller.signal });
      const used = formatNumber(data.token_count);
      const capacity = formatNumber(data.max_context_length);
      const percent = formatNumber(Math.round(data.token_count / data.max_context_length * 100)) + "\u202f%";
      text = used + " / " + capacity + " · " + percent;
      tooltip = "Использовано " + used + " из " + capacity + " токенов контекста. Заполнено " + percent + ".";
    } catch (error) {
      if (error.name === "AbortError") return;
      text = "Контекст недоступен";
      tooltip = "Не удалось получить счётчик контекста у Напарника.";
    }
    if (loaders.get("history") === controller && !controller.signal.aborted) setConversationContext(text, tooltip);
  }

  async function openConversation(identifier, upstreamMode) {
    loaders.get("history")?.abort();
    const controller = new AbortController();
    loaders.set("history", controller);
    openedConversation = identifier;
    $("conversation-pane").hidden = false;
    $("conversation-title").textContent = "Беседа";
    const uuid = $("conversation-uuid");
    uuid.textContent = identifier;
    uuid.title = identifier;
    setConversationContext();
    const container = $("conversation-content");
    container.replaceChildren(node("p", "Загрузка сообщений…", "admin-status"));
    container.scrollTop = 0;
    if (window.matchMedia("(max-width: 760px)").matches) $("conversation-pane").scrollIntoView();
    const path = "conversations/" + encodeURIComponent(identifier);
    try {
      const history = api(path + "?mode=" + encodeURIComponent(upstreamMode), { signal: controller.signal });
      if (mode === "public" && upstreamMode === "public") void loadConversationContext(path, controller);
      const data = await history;
      if (loaders.get("history") !== controller) return;
      $("conversation-title").textContent = data.title || "Беседа";
      const messages = document.createDocumentFragment();
      for (const message of data.messages) messages.append(renderMessage(message));
      container.replaceChildren(data.messages.length ? messages : node("p", "Сообщений нет.", "admin-status"));
    } catch (error) {
      if (error.name !== "AbortError" && loaders.get("history") === controller) {
        if ([404, 409, 410].includes(error.status)) {
          controller.abort();
          setConversationContext();
        }
        if (error.status === 410) {
          $("conversation-title").textContent = "Беседа удалена";
        }
        container.replaceChildren(node("p", error.message, "admin-status error"));
      }
    }
  }

  function closeConversation() {
    loaders.get("history")?.abort();
    loaders.delete("history");
    $("conversation-pane").hidden = true;
    setConversationContext();
    $("conversation-content").replaceChildren();
    openedConversation = null;
  }

  const chartSizes = new ResizeObserver(drawCharts);
  for (const chart of charts) {
    for (const [, title, color] of chart.series) {
      const key = node("span", title, "chart-key");
      key.style.setProperty("--series-color", color);
      $(chart.legend).append(key);
    }
    setupChartTooltip(chart);
    setupChartMode(chart);
    chartSizes.observe($(chart.id));
  }
  for (const button of viewButtons) {
    button.addEventListener("click", () => { window.location.hash = button.dataset.view; });
  }
  window.addEventListener("hashchange", showViewFromLocation);
  for (const button of document.querySelectorAll("[data-hours]")) button.addEventListener("click", () => selectPreset(Number(button.dataset.hours)));
  setupPeriodPicker();
  periodStart.addEventListener("input", clearPeriodValidity);
  periodEnd.addEventListener("input", clearPeriodValidity);
  $("period-form").addEventListener("submit", event => {
    event.preventDefault();
    const start = parsePeriodInput(periodStart.value);
    const end = parsePeriodInput(periodEnd.value);
    if (!start || !end) {
      const input = start ? periodEnd : periodStart;
      input.setCustomValidity("Введите дату и время в формате ДД.ММ.ГГГГ ЧЧ:ММ:СС.");
      input.reportValidity();
      return;
    }
    applyRange(+start, +end);
  });
  $("budget-refresh").addEventListener("click", loadBudget);
  const requestFilters = $("request-filters");
  const syncFilterSelects = Array.from(requestFilters.querySelectorAll("select"), setupFilterSelect);
  const traceForm = $("trace-form");
  for (const select of traceForm.querySelectorAll("select")) setupFilterSelect(select);
  traceForm.addEventListener("submit", event => {
    event.preventDefault();
    startTrace(traceForm);
  });
  $("trace-conversation").addEventListener("input", event => event.currentTarget.setCustomValidity(""));
  $("trace-stop").addEventListener("click", () => stopTrace());
  window.addEventListener("pagehide", () => {
    if (traceRun) stopTrace();
    clearTrace();
  });
  document.addEventListener("pointerdown", event => {
    if (openFilterSelect && !openFilterSelect.field.contains(event.target)) closeFilterSelect();
  });
  requestFilters.addEventListener("submit", event => {
    event.preventDefault();
    loadRequests(0);
  });
  requestFilters.addEventListener("reset", () => {
    closeFilterSelect();
    setTimeout(() => {
      for (const sync of syncFilterSelects) sync();
      loadRequests(0);
    }, 0);
  });
  $("conversations-refresh").addEventListener("click", () => {
    lastKnownConversationPage = 1;
    loadConversations(conversationOffset);
  });
  $("select-page").addEventListener("change", event => {
    for (const item of pageConversations) {
      if (!item.deletable) continue;
      if (event.target.checked) selectedConversations.add(item.uuid);
      else selectedConversations.delete(item.uuid);
    }
    for (const checkbox of $("conversation-rows").querySelectorAll('input[type="checkbox"]')) checkbox.checked = event.target.checked;
    updateSelection();
  });
  $("conversations-delete").addEventListener("click", deleteSelected);
  $("close-conversation").addEventListener("click", closeConversation);
  document.addEventListener("keydown", event => {
    if (event.key === "Escape" && openedConversation && !periodPickerOpen() && !$("conversations-delete-dialog").open) {
      closeConversation();
    }
  });
  const configReady = api("config").then(data => {
    updateMode(data.upstream_mode);
    $("request-log-status").hidden = data.request_log_enabled !== false;
    const url = new URLSearchParams(window.location.search);
    const identifier = url.get("conversation");
    if (identifier) openConversation(identifier, url.get("mode") || mode);
  }).catch(error => status("stats-status", error.message, true));
  showViewFromLocation();
  selectPreset(24);
  loadBudget();
})();
