(() => {
  const picker = document.getElementById("station-picker");
  const disclosure = picker.closest("details");
  const buttons = document.getElementById("station-buttons");
  const status = document.getElementById("station-status");
  const pay = document.getElementById("station-pay");
  const qr = document.getElementById("station-qr");
  const image = document.getElementById("station-qr-image");
  const caption = document.getElementById("station-qr-caption");
  const memo = document.getElementById("station-memo");
  let selected = new URLSearchParams(location.search).get("station");
  let request;
  let timer;

  function clearPayment(message) {
    pay.hidden = true;
    qr.hidden = true;
    image.removeAttribute("src");
    memo.textContent = "";
    status.textContent = message;
  }

  function render(stations, station) {
    const byId = new Map(Array.from(buttons.children, (button) => [button.value, button]));
    for (const item of stations) {
      let button = byId.get(item.logical);
      if (!button) {
        button = document.createElement("button");
        button.type = "submit";
        button.name = "station";
        button.value = item.logical;
        button.className = "amount-btn";
        button.textContent = item.label;
      }
      button.textContent = item.label;
      buttons.append(button);
      const active = item.logical === selected;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
      byId.delete(item.logical);
    }
    for (const button of byId.values()) button.remove();

    const message = station?.status ||
      (stations.length ? "Chọn một trụ để tiếp tục." : "Chưa có trụ tích hợp sạc.");
    if (!station?.qr) {
      clearPayment(message);
      pay.elements.station.value = station?.logical || "";
      pay.hidden = !station?.can_pay;
      return;
    }
    const src = "data:image/png;base64," + station.qr;
    if (image.getAttribute("src") !== src) image.src = src;
    image.alt = station.demo ? "Mã QR demo" : "VietQR thanh toán";
    caption.textContent = station.demo ? "Mã thử nghiệm" : "Nội dung chuyển khoản";
    memo.textContent = station.memo;
    status.textContent = message;
    pay.hidden = true;
    qr.hidden = false;
  }

  async function refresh() {
    clearTimeout(timer);
    if (request) request.abort();
    const current = new AbortController();
    request = current;
    const timeout = setTimeout(() => current.abort(), 4000);
    const url = new URL(location.href);
    url.searchParams.set("format", "json");
    if (selected) url.searchParams.set("station", selected);
    try {
      const response = await fetch(url, { signal: current.signal, cache: "no-store" });
      if (!response.ok) throw new Error("Payment status unavailable");
      const data = await response.json();
      if (request === current) render(data.stations, data.selected);
    } catch {
      if (request === current) clearPayment("Chưa cập nhật được trạng thái. Vui lòng chờ.");
    } finally {
      clearTimeout(timeout);
      if (request === current) timer = setTimeout(refresh, 3000);
    }
  }

  function selectStation(logical) {
    selected = logical;
    const url = new URL(location.href);
    if (selected) url.searchParams.set("station", selected);
    else url.searchParams.delete("station");
    url.searchParams.delete("pay");
    history.replaceState(null, "", url);
    for (const button of buttons.children) {
      const active = button.value === selected;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    }
  }

  disclosure.addEventListener("toggle", () => {
    if (disclosure.open || selected === null) return;
    selectStation(null);
    clearPayment("Chọn một trụ để tiếp tục.");
    refresh();
  });

  picker.addEventListener("submit", (event) => {
    if (!event.submitter) return;
    event.preventDefault();
    selectStation(event.submitter.value);
    clearPayment("Đang chờ thiết bị.");
    refresh();
  });

  refresh();
})();
