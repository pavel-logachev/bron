(() => {
  const {slug, session} = window.BRON;
  const key = `bron:${slug}:session`;
  const sid = localStorage.getItem(key) || session;
  localStorage.setItem(key, sid);

  const $ = (id) => document.getElementById(id);
  const messages = $("messages");
  const greeting = messages.firstElementChild;
  const form = $("composer");
  const input = $("text");
  const send = $("send");
  let busy = false;
  let poll = null;
  let turn = 0;
  let lastStatus = null;
  let historySnapshot = null;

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
  const scrollToLatest = () => { messages.scrollTop = messages.scrollHeight; };

  function add(text, who) {
    const el = document.createElement("div");
    el.className = `msg ${who}`;
    el.append(...linkify(tidy(text)));
    messages.appendChild(el);
    return el;
  }

  function showBooking(b) {
    const box = $("booking");
    const onHold = b?.status === "hold";
    $("chips").hidden = onHold;
    $("hold-chips").hidden = !onHold;
    box.hidden = !b;
    // Пока ждем оплату – опрос чаще; в остальное время редкий, чтобы ответ владельца дошел без перезагрузки.
    const every = onHold ? 5000 : 15000;
    if (poll && poll.every !== every) { clearInterval(poll.id); poll = null; }
    if (!poll) poll = {id: setInterval(refresh, every), every};
    if (!b) return;

    $("b-title").textContent = b.service;
    $("b-time").textContent = tidy(b.label).replace(/(\d+) (?=[а-я]+,)/, "$1\u00a0");
    const [label0, cls] = STATUS[b.status] || [b.status, ""];
    const prepaidOnly = b.status === "paid" && b.pay_on_site && !/^0\D/.test(b.pay_on_site);
    const label = prepaidOnly ? "Предоплата внесена" : label0;
    const badge = $("b-status");
    badge.textContent = label;
    badge.className = `badge ${cls}`;
    const money = $("b-money");
    const showsPrice = onHold || b.status === "paid";
    const balance = /^0\D/.test(b.pay_on_site) ? "Доплачивать не нужно" : `На месте: ${b.pay_on_site}`;
    money.textContent = tidy(b.payment_note || (showsPrice ? `Цена услуги: ${b.price}. ${balance}.` : ""));
    money.hidden = !money.textContent;
    const hold = $("b-hold");
    hold.hidden = !onHold || !b.hold_message;
    hold.textContent = hold.hidden ? "" : tidy(b.hold_message);
    const pay = $("b-pay");
    pay.hidden = !b.payment_url;
    const test = $("b-test");
    if (test) test.hidden = pay.hidden;
    if (pay.hidden) {
      pay.removeAttribute("href");
    } else {
      pay.href = b.payment_url;
      pay.textContent = tidy(`Оплатить ${b.payment_amount}`);
    }
    const saveWrap = $("b-save-wrap");
    const save = $("b-save");
    saveWrap.hidden = !onHold || !b.payment_url || !b.save_card;
    save.checked = b.save_card === "on";
    save.disabled = false;
    $("b-save-text").textContent = "Запомнить карту для следующих записей";
  }

  $("b-save").addEventListener("change", async (e) => {
    const box = e.target;
    const on = box.checked;
    if (busy) { box.checked = !on; return; }
    box.disabled = true;
    try {
      const r = await fetch(`/api/t/${slug}/save-card`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({session: sid, on}),
      });
      if (!r.ok) throw new Error(String(r.status));
      showState(await r.json());
    } catch (_) {
      box.checked = !on;
      box.disabled = false;
      add(on
        ? "Не получилось подготовить оплату с сохранением карты. Оплатить можно и без этого."
        : "Не получилось убрать сохранение карты. Попробуйте еще раз.", "bot");
    }
  });

  const WEEKDAY_SHORT = {понедельник: "пн", вторник: "вт", среда: "ср", четверг: "чт", пятница: "пт", суббота: "сб", воскресенье: "вс"};
  // Окна, которые агент назвал в последнем ответе: клиент выбирает кнопкой, а не печатает время.
  function showOffers(history, booking) {
    const box = $("offer-chips");
    const last = history[history.length - 1];
    const offers = booking?.status === "hold" ? [] : (last?.role === "assistant" && last.offers) || [];
    box.replaceChildren();
    const days = new Set(offers.map((o) => o.start.slice(0, 10)));
    for (const o of offers) {
      const b = document.createElement("button");
      b.type = "button";
      const time = o.start.slice(11, 16);
      const wd = WEEKDAY_SHORT[o.label.split(", ")[0]] || "";
      b.textContent = days.size > 1 ? `${wd} ${o.start.slice(8, 10)}.${o.start.slice(5, 7)}, ${time}`.trim() : time;
      b.addEventListener("click", () => ask(`Запишите меня: ${o.service}, ${o.label}`));
      box.append(b);
    }
    box.hidden = !offers.length;
    if (offers.length) $("chips").hidden = true;
  }

  function showState({booking, history}, afterAsk = false) {
    const first = historySnapshot === null;
    const nearEnd = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 24;
    showBooking(booking);
    showOffers(history, booking);
    const snapshot = JSON.stringify(history);
    if (afterAsk || snapshot !== historySnapshot) {
      const previousTop = messages.scrollTop;
      messages.replaceChildren(greeting);
      for (const m of history) add(m.text, m.role === "user" ? "me" : "bot");
      if (!nearEnd && !afterAsk && !first) messages.scrollTop = previousTop;
      historySnapshot = snapshot;
    }
    if (lastStatus === "hold" && booking?.status === "expired") {
      add("Время брони вышло, окно освободилось. Напишите – подберу новое.", "bot");
    }
    lastStatus = booking?.status;
    if (first || nearEnd || afterAsk) scrollToLatest();
    if (first && history.length) form.scrollIntoView({block: "nearest"});
  }

  async function refresh() {
    if (busy) return;
    const requestTurn = turn;
    try {
      const r = await fetch(`/api/t/${slug}/booking?session=${encodeURIComponent(sid)}`);
      if (!r.ok) return;
      const data = await r.json();
      if (!busy && requestTurn === turn) showState(data);
    } catch (_) { /* сеть восстановится на следующем опросе */ }
  }

  async function ask(text) {
    if (busy || !text.trim()) return;
    turn++;
    busy = true; send.disabled = true;
    add(text, "me");
    input.value = ""; input.style.height = "";
    const typing = add("Печатает", "bot typing");
    scrollToLatest();
    try {
      const r = await fetch(`/api/t/${slug}/chat`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({session: sid, text}),
      });
      if (!r.ok) throw new Error(String(r.status));
      showState(await r.json(), true);
    } catch (_) {
      typing.remove();
      add("Связь прервалась. Повторите, пожалуйста, сообщение.", "bot");
      scrollToLatest();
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

  const policy = $("booking-policy");
  const policyChip = $("show-policy");
  policy.addEventListener("toggle", () => {
    policyChip.setAttribute("aria-expanded", String(policy.open));
    scrollToLatest();
  });
  policyChip.addEventListener("click", () => {
    policy.open = true;
    policy.querySelector("summary").focus();
  });

  const desktop = matchMedia("(min-width: 900px)");
  const prices = $("prices");
  const toggle = document.querySelector(".price-toggle");
  function setPrices(open) {
    prices.classList.toggle("open", open);
    toggle.setAttribute("aria-expanded", String(open));
  }
  setPrices(desktop.matches);
  desktop.addEventListener("change", (e) => setPrices(e.matches));
  toggle.addEventListener("click", () => setPrices(!prices.classList.contains("open")));
  $("close-prices").addEventListener("click", () => {
    setPrices(false);
    toggle.focus();
  });
  document.querySelectorAll("[data-ask]").forEach((b) => b.addEventListener("click", () => {
    // Необратимое действие (отмена) – со вторым нажатием: первое только спрашивает «Точно?».
    if (b.dataset.confirm) {
      if (!b.dataset.label) b.dataset.label = b.textContent;
      const disarm = () => { clearTimeout(b._t); b.classList.remove("armed"); b.textContent = b.dataset.label; };
      if (!b.classList.contains("armed")) {
        b.classList.add("armed");
        b.textContent = b.dataset.confirm;
        b._t = setTimeout(disarm, 4000);
        return;
      }
      disarm();
    }
    if (!desktop.matches) setPrices(false);
    ask(b.dataset.ask);
  }));
  refresh();
})();
