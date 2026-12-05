(() => {
  const {slug} = window.OWNER;
  const params = new URLSearchParams(location.search);
  const storeKey = `bron:owner:${slug}`;
  const key = params.get("key") || sessionStorage.getItem(storeKey) || "";
  sessionStorage.setItem(storeKey, key);
  if (params.get("key")) history.replaceState(null, "", location.pathname);
  const $ = (id) => document.getElementById(id);
  const api = (path, opts = {}) => fetch(`/api/owner/${slug}${path}`, {
    ...opts,
    headers: {"X-Owner-Key": key, "Content-Type": "application/json", ...(opts.headers || {})},
  }).then(async (r) => {
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : `Ошибка ${r.status}`);
    return data;
  });
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  };
  const nb = (s) => String(s).replace(/(\d) (?=[\d₽])/g, "$1\u00a0");
  function toast(text) {
    const t = el("div", "toast", text);
    t.setAttribute("role", "status");
    document.body.appendChild(t);
    setTimeout(() => t.remove(), 3500);
  }
  const YK = {pending: "ожидает оплаты", succeeded: "проведен", canceled: "отменен", waiting_for_capture: "ждет подтверждения"};
  const BADGE = {paid: "paid", done: "paid", hold: "", cancel_requested: "bad"};

  let taskSnapshot = "";
  const money = (kop) => `${(kop / 100).toLocaleString("ru-RU", {maximumFractionDigits: 2})}\u00a0₽`;
  const kopecks = (value) => {
    const match = /^(\d+)(?:[,.](\d{1,2}))?$/.exec(value.trim());
    return match ? Number(match[1]) * 100 + Number((match[2] || "").padEnd(2, "0")) : 0;
  };

  function renderTasks(tasks) {
    const snapshot = JSON.stringify(tasks);
    if (snapshot === taskSnapshot) return;
    taskSnapshot = snapshot;
    const box = $("tasks");
    box.innerHTML = "";
    $("tasks-count").textContent = tasks.length || "";
    if (!tasks.length) { box.append(el("p", "empty", "Все спокойно. Исключения появятся здесь.")); return; }
    for (const t of tasks) {
      const card = el("div", "task");
      card.append(el("div", "task-title", t.title));
      card.append(el("div", "", nb(t.text)));
      const meta = el("div", "task-meta");
      if (t.booking) {
        meta.append(el("span", "", [t.booking.client, t.booking.phone].filter(Boolean).join(", ")));
        meta.append(el("span", "", `${t.booking.service}, ${t.booking.label}`));
      }
      meta.append(el("span", "", `Задача от ${t.created}`));
      card.append(meta);
      const actions = el("div", "task-actions");
      if (t.refund) {
        const amount = el("input", "input");
        amount.type = "text";
        amount.inputMode = "decimal";
        amount.value = String(t.refund.amount_kop / 100).replace(".", ",");
        const lbl = el("label", "amount", "Сумма возврата");
        const unit = el("span", "unit");
        unit.append(amount);
        lbl.append(unit);
        const btn = el("button", "btn", `Вернуть ${nb(t.refund.amount)}`);
        btn.type = "button";
        amount.addEventListener("input", () => {
          const kop = kopecks(amount.value);
          btn.textContent = kop > 0 && kop <= t.refund.amount_kop ? `Вернуть ${money(kop)}` : "Вернуть деньги";
        });
        btn.addEventListener("click", async () => {
          const kop = kopecks(amount.value);
          if (kop <= 0 || kop > t.refund.amount_kop) {
            toast(`Укажите сумму больше нуля и не больше ${nb(t.refund.amount)}`);
            amount.focus();
            return;
          }
          const booking = t.booking ? ` по записи №${t.booking.id}` : "";
          if (!window.confirm(`Вернуть клиенту ${money(kop)}${booking} через ЮKassa?`)) return;
          btn.disabled = dismiss.disabled = amount.disabled = true;
          try {
            const r = await api(`/tasks/${t.id}/refund`, {method: "POST", body: JSON.stringify({
              payment_id: t.refund.payment_id,
              amount_kop: kop,
              expected_remaining_kop: t.refund.amount_kop,
            })});
            const msg = {
              succeeded: `ЮKassa подтвердила возврат ${nb(r.amount)}`,
              pending: `Результат возврата ${nb(r.amount)} уточняется в ЮKassa. Не повторяйте действие.`,
              canceled: "ЮKassa отклонила возврат.",
            };
            toast(msg[r.status] || "Проверьте результат возврата в ЮKassa.");
          } catch (e) { toast(e.message); }
          finally { btn.disabled = dismiss.disabled = amount.disabled = false; load(); }
        });
        actions.append(lbl, btn);
      } else if (t.kind !== "handoff") {
        card.append(el("p", "task-meta refund-help", "Возврат сейчас недоступен. Проверьте статус платежа или возврата в ЮKassa."));
      }
      if (t.can_reply) {
        const reply = el("textarea", "input reply");
        reply.rows = 2;
        reply.maxLength = 1000;
        reply.placeholder = "Ответ клиенту, он увидит его в чате";
        reply.setAttribute("aria-label", "Ответ клиенту");
        const sendBtn = el("button", "btn", "Ответить");
        sendBtn.type = "button";
        sendBtn.addEventListener("click", async () => {
          if (!reply.value.trim()) { reply.focus(); return; }
          sendBtn.disabled = reply.disabled = true;
          try {
            await api(`/tasks/${t.id}/reply`, {method: "POST", body: JSON.stringify({text: reply.value})});
            toast("Ответ отправлен в чат клиента");
            load();
          } catch (e) { toast(e.message); sendBtn.disabled = reply.disabled = false; }
        });
        card.append(reply);
        actions.append(sendBtn);
      }
      const dismiss = el("button", "btn ghost", t.kind === "handoff" ? (t.can_reply ? "Закрыть без ответа" : "Готово") : "Закрыть задачу без возврата");
      dismiss.type = "button";
      dismiss.addEventListener("click", async () => {
        dismiss.disabled = true;
        try { await api(`/tasks/${t.id}/dismiss`, {method: "POST"}); load(); } catch (e) { toast(e.message); dismiss.disabled = false; }
      });
      actions.append(dismiss);
      card.append(actions);
      box.append(card);
    }
  }

  function renderBookings(list) {
    const box = $("bookings");
    box.innerHTML = "";
    if (!list.length) { box.append(el("p", "empty", "Записей на ближайшие две недели пока нет.")); return; }
    let day = "";
    for (const b of list) {
      const d = b.label.split(",").slice(0, 2).join(",");
      if (d !== day) { day = d; box.append(el("div", "day", d)); }
      const row = el("div", "bk");
      row.append(el("div", "time", b.start.slice(11)));
      row.append(el("div", "who", b.client));
      row.append(el("div", "phone", b.phone));
      const what = [b.service, `предоплата\u00a0${b.prepay}`];
      if (b.channel === "agent") what.push("через ИИ-помощника");
      row.append(el("div", "what", nb(what.join(", "))));
      row.append(el("span", `badge ${BADGE[b.status] || "off"}`, b.status_ru));
      box.append(row);
    }
  }

  function renderSteps(steps) {
    const box = $("steps");
    box.innerHTML = "";
    if (!steps.length) { box.append(el("li", "empty", "Пока тихо.")); return; }
    for (const s of steps) {
      const li = el("li", s.who.includes("ЮKassa") ? "mcp yk" : s.who.includes("MCP") ? "mcp" : "");
      li.append(el("span", "t", s.time));
      const what = el("span", "", s.count > 1 ? `${s.what} ×${s.count}` : s.what);
      if (!s.ok) what.append(" ", el("span", "badge bad", "ошибка"));
      li.append(what);
      const sub = el("span", "sub");
      sub.append(el("span", "src", s.who), " · ", el("code", "", s.tool));
      if (s.payment_id) sub.append(` · платеж ${s.payment_id}`);
      if (s.booking_id) sub.append(` · запись №${s.booking_id}`);
      li.append(sub);
      box.append(li);
    }
  }

  async function load() {
    try {
      const st = await api("/state");
      $("s-upcoming").textContent = st.stats.upcoming;
      const n = st.stats.upcoming % 100, n1 = n % 10;
      const word = n > 10 && n < 20 ? "записей" : n1 === 1 ? "запись" : n1 >= 2 && n1 <= 4 ? "записи" : "записей";
      $("s-upcoming-lbl").textContent = `${word} на 2 недели`;
      $("s-paid").textContent = st.stats.paid;
      $("s-hold").textContent = st.stats.hold;
      $("s-sum").textContent = nb(st.stats.prepaid_sum);
      if (!$("rec-day").value) $("rec-day").value = st.today;
      renderTasks(st.tasks);
      renderBookings(st.bookings);
      renderSteps(st.steps);
    } catch (e) {
      if (e.message === "Нет доступа к кабинету") {
        document.querySelectorAll(".panel, .stats").forEach((x) => { x.hidden = true; });
        const p = el("p", "panel", "Откройте кабинет по ссылке с ключом, которую выдал мастер подключения.");
        document.querySelector(".page").append(p);
        clearInterval(timer);
        return;
      }
      toast(e.message);
    }
  }

  function operation(row) {
    return row.kind.charAt(0).toUpperCase() + row.kind.slice(1);
  }

  function issueText(row) {
    return row.flags.join("; ") + (row.local_amount ? `. В «Брони»: ${nb(row.local_amount)}` : "");
  }

  function renderOperations(rows) {
    const group = el("div", "rec-operations");
    const table = el("table", "rec-table");
    const head = el("tr");
    for (const h of ["Время", "Операция", "Запись", "Статус ЮKassa", "Сумма", "Расхождение"]) {
      const th = el("th", h === "Сумма" ? "num" : "", h);
      th.scope = "col";
      head.append(th);
    }
    table.createTHead().append(head);
    const body = table.createTBody();
    const cards = el("ul", "rec-cards");
    for (const row of rows) {
      const status = YK[row.status] || row.status;
      const booking = row.booking_id ? `№${row.booking_id}` : "";
      const amount = nb(row.amount);
      const issue = issueText(row);
      const tr = el("tr", issue ? "issue" : "");
      tr.append(el("td", "", row.time || "–"), el("td", "", operation(row)), el("td", "", booking || "Нет записи"),
        el("td", "", status || "–"), el("td", "num", amount || "–"), el("td", "flag", issue));
      body.append(tr);
      const card = el("li", "rec-card");
      const title = el("div", "rec-card-title");
      title.append(el("strong", "", operation(row)), el("strong", "", amount));
      card.append(title);
      const meta = [status, booking ? `запись ${booking}` : "", row.time].filter(Boolean).join(", ");
      if (meta) card.append(el("div", "muted small", meta));
      if (issue) card.append(el("div", "flag", issue));
      cards.append(card);
    }
    group.append(table, cards);
    return group;
  }

  async function reconcile() {
    const box = $("rec");
    const btn = $("rec-run");
    btn.disabled = true;
    box.innerHTML = "";
    box.append(el("p", "muted", "Запрашиваем операции в ЮKassa…"));
    try {
      const r = await api(`/reconcile?day=${$("rec-day").value}`);
      box.innerHTML = "";
      const sum = el("div", "rec-sum");
      for (const [k, v] of [["Получено", r.received], ["Возвращено", r.refunded], ["Итого", r.net]]) {
        const s = el("span", "", `${k}: `); s.append(el("b", "", nb(v))); sum.append(s);
      }
      const iss = el("span", r.issues ? "flag" : "muted", r.issues ? "Расхождений: " : "Расхождений нет");
      if (r.issues) iss.append(el("b", "", String(r.issues)));
      sum.append(iss);
      box.append(sum);
      const attention = r.rows.filter((row) => row.flags.length);
      const complete = r.rows.filter((row) => !row.flags.length && row.status === "succeeded");
      const noAction = r.rows.filter((row) => !row.flags.length && row.status !== "succeeded");
      if (attention.length) {
        box.append(el("h3", "rec-heading", "Сначала проверьте"), renderOperations(attention));
      }
      if (complete.length) {
        box.append(el("h3", "rec-heading", "Проведенные операции без расхождений"), renderOperations(complete));
      }
      if (noAction.length) {
        const details = el("details", "rec-other");
        details.append(el("summary", "", `Не требуют действий (${noAction.length})`), renderOperations(noAction));
        box.append(details);
      }
      if (!r.rows.length) box.append(el("p", "empty", "За выбранный день операций нет."));
    } catch (e) {
      box.innerHTML = "";
      box.append(el("p", "flag", e.message));
    } finally { btn.disabled = false; }
  }

  // Помощник владельца: вопрос словами, ответ и предложения действий с кнопками.
  const aiLog = $("ai-log"), aiText = $("ai-text"), aiSend = $("ai-send");
  const say = (text, who) => { const m = el("div", `msg ${who}`, nb(String(text).trim().replace(/\n{3,}/g, "\n\n"))); aiLog.append(m); aiLog.scrollTop = aiLog.scrollHeight; return m; };
  const KIND = {refund: "Возврат", cancel_booking: "Отмена записи", time_off: "Закрыть время"};
  function renderProposal(p) {
    const box = $("ai-proposals");
    let card = box.querySelector(`[data-id="${p.id}"]`);
    if (!card) { card = el("div", "proposal"); card.dataset.id = p.id; box.append(card); }
    card.innerHTML = "";
    card.className = `proposal ${p.status === "confirmed" ? "done" : p.status === "failed" ? "failed" : ""}`;
    card.append(el("div", "muted small", KIND[p.kind] || p.kind), el("div", "proposal-summary", nb(p.summary)));
    if (p.status === "proposed") {
      const row = el("div", "proposal-actions");
      const yes = el("button", "btn small", "Подтвердить");
      const no = el("button", "btn small ghost", "Отклонить");
      yes.type = no.type = "button";
      const decide = async (ok) => {
        yes.disabled = no.disabled = true;
        try {
          const r = await api(`/proposals/${p.id}/${ok ? "confirm" : "reject"}`, {method: "POST"});
          renderProposal(r);
          load();
        } catch (e) { toast(e.message); yes.disabled = no.disabled = false; }
      };
      yes.addEventListener("click", () => decide(true));
      no.addEventListener("click", () => decide(false));
      row.append(yes, no);
      card.append(row);
    } else {
      const text = p.status === "rejected" ? "Отклонено" : p.result || "Выполняется, проверьте позже";
      card.append(el("div", "proposal-result", nb(text)));
    }
  }
  async function ask(text) {
    if (!text.trim() || aiSend.disabled) return;
    say(text, "me");
    aiText.value = ""; aiText.style.height = "";
    aiSend.disabled = true;
    const wait = say("Смотрю", "bot typing");
    try {
      const r = await api("/agent", {method: "POST", body: JSON.stringify({text})});
      wait.remove();
      say(r.reply, "bot");
      r.proposals.forEach(renderProposal);
    } catch (e) { wait.remove(); say(e.message, "bot"); }
    finally { aiSend.disabled = false; aiText.focus(); }
  }
  $("ai-form").addEventListener("submit", (e) => { e.preventDefault(); ask(aiText.value); });
  aiText.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ask(aiText.value); } });
  aiText.addEventListener("input", () => { aiText.style.height = "auto"; aiText.style.height = `${Math.min(aiText.scrollHeight + 2, 140)}px`; });
  $("ai-chips").addEventListener("click", (e) => { if (e.target.tagName === "BUTTON") ask(e.target.textContent); });
  api("/agent").then((h) => {
    for (const m of h.messages.slice(-10)) say(m.content, m.role === "user" ? "me" : "bot");
    h.proposals.forEach(renderProposal);
  }).catch(() => {});
  $("rec-run").addEventListener("click", reconcile);
  const timer = setInterval(load, 10000);
  load();
})();
