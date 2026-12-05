(() => {
  const {slug, session} = window.BRON;
  const key = `bron:${slug}:session`;
  const sid = localStorage.getItem(key) || session;
  localStorage.setItem(key, sid);

  const $ = (id) => document.getElementById(id);
  const messages = $("messages");
  const form = $("composer");
  const input = $("text");
  const send = $("send");
  let busy = false;
  let poll = null;

  const STATUS = {
    hold: ["Ждет оплаты", ""],
    paid: ["Оплачено", "paid"],
    expired: ["Бронь снята", "off"],
    cancelled: ["Отменена", "off"],
    cancel_requested: ["Отмена у владельца", "off"],
    refunded: ["Возврат", "off"],
    done: ["Визит состоялся", "paid"],
  };

  function linkify(text) {
    const div = document.createElement("div");
    const parts = text.split(/(https?:\/\/[^\s)]+)/g);
    for (const p of parts) {
      if (/^https?:\/\//.test(p)) {
        const a = document.createElement("a");
        a.href = p; a.target = "_blank"; a.rel = "noopener";
        a.textContent = p.includes("yoomoney") ? "ссылка на оплату ЮKassa" : p;
        div.appendChild(a);
      } else {
        div.appendChild(document.createTextNode(p));
      }
    }
    return div.childNodes;
  }

  // Сумма и знак рубля, число и единица не разрываются переносом.
  const tidy = (text) => text.replace(/(\d) (?=[\d₽])/g, "$1\u00a0").replace(/(\d) (мин|минут|ч|час)(?![а-яё])/g, "$1\u00a0$2");

  function add(text, who) {
    text = tidy(text);
    const el = document.createElement("div");
    el.className = `msg ${who}`;
    el.append(...linkify(text));
    messages.appendChild(el);
    messages.scrollTop = messages.scrollHeight;
    return el;
  }

  function showBooking(b) {
    const box = $("booking");
    if (!b) { box.hidden = true; return; }
    box.hidden = false;
    $("b-title").textContent = b.service;
    $("b-time").textContent = tidy(b.label).replace(/(\d+) (?=[а-я]+,)/, "$1\u00a0");
    const [label, cls] = STATUS[b.status] || [b.status, ""];
    const badge = $("b-status");
    badge.textContent = label;
    badge.className = `badge ${cls}`;
    $("b-money").textContent = /^0\D/.test(b.pay_on_site)
      ? `Оплата ${b.prepay} при записи, на месте ничего не доплачивать`
      : `Предоплата ${b.prepay}, на месте ${b.pay_on_site}`;
    const hold = $("b-hold");
    hold.hidden = !(b.status === "hold" && b.hold_until);
    hold.textContent = hold.hidden ? "" : `Окно держим до ${b.hold_until}, без оплаты бронь снимется`;
    const pay = $("b-pay");
    if (b.status === "hold" && b.payment_url) {
      pay.hidden = false; pay.href = b.payment_url; pay.textContent = `Оплатить ${b.prepay}`;
    } else {
      pay.hidden = true;
    }
    if (b.status === "hold" && !poll) poll = setInterval(refresh, 5000);
    if (b.status !== "hold" && poll) { clearInterval(poll); poll = null; }
  }

  let lastStatus = null;
  let restored = false;
  let shown = 0;
  async function refresh() {
    if (busy) return;
    try {
      const r = await fetch(`/api/t/${slug}/booking?session=${encodeURIComponent(sid)}`);
      const data = await r.json();
      const b = data.booking;
      if (!restored) {
        for (const m of data.history || []) add(m.text, m.role === "user" ? "me" : "bot");
        shown = (data.history || []).length;
        restored = true;
      }
      const fresh = (data.history || []).slice(shown);
      if (restored) for (const m of fresh) add(m.text, m.role === "user" ? "me" : "bot");
      shown = (data.history || []).length;
      if (b && lastStatus === "hold" && b.status === "expired") add("Время брони вышло, окно освободилось. Напишите – подберу новое.", "bot");
      lastStatus = b ? b.status : null;
      showBooking(b);
    } catch (_) { /* сеть восстановится на следующем опросе */ }
  }

  async function ask(text) {
    if (busy || !text.trim()) return;
    busy = true; send.disabled = true;
    add(text, "me");
    input.value = ""; input.style.height = "";
    const typing = add("Печатает", "bot typing");
    try {
      const r = await fetch(`/api/t/${slug}/chat`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({session: sid, text}),
      });
      if (!r.ok) throw new Error(String(r.status));
      const data = await r.json();
      typing.remove();
      add(data.reply, "bot");
      shown = data.history_len;
      lastStatus = data.booking ? data.booking.status : lastStatus;
      showBooking(data.booking);
    } catch (e) {
      typing.remove();
      add("Связь прервалась. Повторите, пожалуйста, сообщение.", "bot");
    } finally {
      busy = false; send.disabled = false; input.focus();
    }
  }

  form.addEventListener("submit", (e) => { e.preventDefault(); ask(input.value); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ask(input.value); }
  });
  input.addEventListener("input", () => {
    input.style.height = "auto";
    input.style.height = `${Math.min(input.scrollHeight + 2, 140)}px`;
    input.style.overflowY = input.scrollHeight > 140 ? "auto" : "hidden";
  });
  document.querySelectorAll("[data-ask]").forEach((b) => b.addEventListener("click", () => {
    ask(b.dataset.ask);
    document.querySelector(".info").classList.remove("open");
  }));
  const toggle = document.querySelector(".price-toggle");
  toggle.addEventListener("click", () => {
    const info = document.querySelector(".info");
    info.classList.toggle("open");
    toggle.setAttribute("aria-expanded", info.classList.contains("open"));
  });
  refresh();
})();
