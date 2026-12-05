(() => {
  const $ = (id) => document.getElementById(id);
  const DAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"];
  let draft = null;
  let started = null;
  let tick = null;

  const fmt = (sec) => `${Math.floor(sec / 60)}:${String(Math.floor(sec % 60)).padStart(2, "0")}`;
  function startTimer() {
    if (started) return;
    started = Date.now();
    $("timer").hidden = false;
    tick = setInterval(() => { $("timer").textContent = fmt((Date.now() - started) / 1000); }, 250);
  }
  $("price").addEventListener("input", startTimer);
  $("price").addEventListener("paste", startTimer);

  function step(n) {
    for (const i of [1, 2, 3]) $(`step${i}`).hidden = i !== n;
    document.querySelectorAll(".steps li").forEach((li) => {
      const k = Number(li.dataset.step);
      li.classList.toggle("on", k === n);
      li.classList.toggle("past", k < n);
    });
    window.scrollTo({top: 0, behavior: "smooth"});
  }

  const code = () => ($("code") ? $("code").value.trim() : "");

  async function post(url, body) {
    const r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Не получилось, попробуйте еще раз");
    return data;
  }

  const rub = (kop) => Math.round(kop / 100);

  function renderDays() {
    const box = $("days");
    box.innerHTML = "";
    DAYS.forEach((d, i) => {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = d;
      b.setAttribute("aria-pressed", draft.work_days.includes(i) ? "true" : "false");
      b.addEventListener("click", () => {
        const on = draft.work_days.includes(i);
        draft.work_days = on ? draft.work_days.filter((x) => x !== i) : [...draft.work_days, i].sort();
        b.setAttribute("aria-pressed", on ? "false" : "true");
      });
      box.appendChild(b);
    });
  }

  function field(label, input) {
    const l = document.createElement("label");
    l.append(label, input);
    return l;
  }

  function num(value, min, max, stepv, onChange) {
    const i = document.createElement("input");
    i.className = "input"; i.type = "number"; i.min = min; i.max = max; i.step = stepv; i.value = value;
    i.inputMode = "numeric";
    i.addEventListener("input", () => onChange(Number(i.value)));
    return i;
  }

  function renderServices() {
    const list = $("svc-list");
    list.innerHTML = "";
    $("svc-count").textContent = `(${draft.services.length})`;
    draft.services.forEach((s, idx) => {
      const el = document.createElement("div");
      el.className = "svc";
      const name = document.createElement("textarea");
      name.className = "input name"; name.value = s.name; name.maxLength = 128;
      name.rows = 1;
      const fit = () => { name.style.height = "auto"; name.style.height = `${name.scrollHeight + 2}px`; };
      requestAnimationFrame(fit);
      name.addEventListener("input", fit);
      name.setAttribute("aria-label", "Название услуги");
      name.addEventListener("input", () => { s.name = name.value; });
      const del = document.createElement("button");
      del.className = "del"; del.type = "button"; del.textContent = "×";
      del.setAttribute("aria-label", `Убрать «${s.name}»`);
      del.addEventListener("click", () => { draft.services.splice(idx, 1); renderServices(); });

      const row = document.createElement("div");
      row.className = "row";
      const duration = num(s.duration_min, 5, 600, 5, (v) => { s.duration_min = v; });
      duration.required = true;
      duration.classList.add("duration");
      duration.setAttribute("aria-describedby", "duration-help");
      row.append(
        field(s.price_from ? "Цена от, ₽" : "Цена, ₽", num(rub(s.price_kop), 1, 1000000, 1, (v) => { s.price_kop = v * 100; })),
        field("Минут", duration),
      );
      const kind = document.createElement("select");
      kind.className = "input";
      [["percent", "Процент"], ["fixed", "Сумма, ₽"], ["full", "Полная оплата"]].forEach(([v, t]) => {
        const o = document.createElement("option"); o.value = v; o.textContent = t; kind.appendChild(o);
      });
      kind.value = s.prepay_kind;
      kind.setAttribute("aria-label", "Предоплата");
      const val = num(s.prepay_kind === "fixed" ? rub(s.prepay_value) : s.prepay_value, 1, 1000000, 1, (v) => {
        s.prepay_value = s.prepay_kind === "fixed" ? v * 100 : v;
      });
      val.setAttribute("aria-label", "Размер предоплаты");
      const unit = document.createElement("span");
      unit.className = "unit";
      unit.dataset.unit = s.prepay_kind === "fixed" ? "₽" : "%";
      unit.hidden = s.prepay_kind === "full";
      unit.append(val);
      kind.addEventListener("change", () => {
        s.prepay_kind = kind.value;
        s.prepay_value = kind.value === "percent" ? 30 : kind.value === "fixed" ? Math.round(s.price_kop * 0.3 / 100) * 100 : 0;
        val.value = kind.value === "fixed" ? rub(s.prepay_value) : s.prepay_value;
        unit.hidden = kind.value === "full";
        unit.dataset.unit = kind.value === "fixed" ? "₽" : "%";
      });
      const pre = document.createElement("label");
      pre.className = "prepay";
      const pair = document.createElement("span");
      pair.className = "pair" + (s.prepay_kind === "full" ? " full" : "");
      pair.append(kind, unit);
      pre.append("Предоплата", pair);
      row.append(pre);
      kind.addEventListener("change", () => pair.classList.toggle("full", kind.value === "full"));

      el.append(name, del, row);
      const meta = [s.category && s.category.toLowerCase() !== s.name.toLowerCase() && s.category !== "Услуги" ? s.category : ""].filter(Boolean);
      if (meta.length) {
        const cat = document.createElement("div");
        cat.className = "cat"; cat.textContent = meta.join(" · ");
        el.append(cat);
      }
      if (s.notes && s.notes.length) {
        const h = document.createElement("div");
        h.className = "hint";
        for (const n of s.notes) {
          const sp = document.createElement("span");
          sp.textContent = n.charAt(0).toUpperCase() + n.slice(1);
          if (n.startsWith("предоплата")) sp.className = "soft";
          h.append(sp);
        }
        el.append(h);
      }
      list.appendChild(el);
    });
  }

  $("draft").addEventListener("click", async () => {
    const text = $("price").value.trim();
    if (!text) { $("price").focus(); return; }
    startTimer();
    $("draft").disabled = true;
    $("draft-state").textContent = "Модель читает прайс…";
    try {
      draft = await post("/api/onboard/draft", {text, code: code()});
      $("biz-name").value = draft.business_name || "";
      $("biz-address").value = draft.address || "";
      $("w-start").value = draft.work_start;
      $("w-end").value = draft.work_end;
      $("masters").value = draft.masters;
      const notes = $("global-notes");
      notes.hidden = !draft.notes.length;
      notes.textContent = draft.notes.join(". ");
      renderDays();
      renderServices();
      $("draft-state").textContent = "";
      $("yk-token").required = false;
      setShopMode();
      step(2);
    } catch (e) {
      $("draft-state").textContent = e.message;
    } finally {
      $("draft").disabled = false;
    }
  });

  $("back").addEventListener("click", () => step(1));
  const setShopMode = () => {
    const own = Boolean($("yk-token").value.trim());
    $("shop-mode").hidden = own || $("yk-token").required;
    $("create").textContent = own || $("yk-token").required ? "Запустить запись" : "Запустить в тестовом режиме";
  };
  $("yk-token").addEventListener("input", setShopMode);
  $("connect-shop").addEventListener("click", () => {
    $("create-state").textContent = "";
    $("shop-setup").open = true;
    // Вернулись из демо: новый бизнес создаем только со своим токеном.
    $("yk-token").required = true;
    setShopMode();
    step(2);
    $("shop-setup").querySelector("summary").focus({preventScroll: true});
  });

  $("create").addEventListener("click", async () => {
    const name = $("biz-name").value.trim();
    if (!name) { $("biz-name").focus(); return; }
    if ($("yk-token").required && !$("yk-token").value.trim()) {
      $("shop-setup").open = true;
      $("create-state").textContent = "Вставьте токен своего магазина ЮKassa.";
      $("yk-token").focus();
      return;
    }
    for (const input of [$("masters"), ...$("svc-list").querySelectorAll(".duration")]) {
      if (!input.reportValidity()) return;
    }
    draft.masters = $("masters").valueAsNumber;
    draft.work_start = $("w-start").value;
    draft.work_end = $("w-end").value;
    $("create").disabled = true;
    $("create-state").textContent = "Создаем бизнес…";
    try {
      const r = await post("/api/onboard/create", {name, address: $("biz-address").value, yookassa_token: $("yk-token").value, draft, code: code()});
      $("yk-token").value = "";
      setShopMode();
      clearInterval(tick);
      const took = started ? fmt((Date.now() - started) / 1000) : "";
      $("done-title").textContent = r.own_shop ? `Страница записи создана: «${r.name}»` : `Тестовая запись подключена: «${r.name}»`;
      if (took) $("timer").textContent = took;
      $("l-page").href = r.page; $("l-page").textContent = r.page;
      $("l-mcp").textContent = r.mcp;
      $("demo-notice").hidden = r.own_shop;
      $("shop-note").hidden = !r.own_shop;
      $("open-owner").href = r.owner;
      $("open-page").href = r.page;
      step(3);
    } catch (e) {
      $("create-state").textContent = e.message;
    } finally {
      $("create").disabled = false;
    }
  });

  document.querySelectorAll("[data-copy]").forEach((b) => b.addEventListener("click", async () => {
    const target = $(b.dataset.copy);
    await navigator.clipboard.writeText(target.href || target.textContent);
    const label = b.textContent;
    b.textContent = "Скопировано";
    b.disabled = true;
    setTimeout(() => { b.textContent = label; b.disabled = false; }, 1500);
  }));
})();
