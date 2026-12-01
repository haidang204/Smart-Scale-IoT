const views = Object.fromEntries(
  ["idle", "weighing", "recognizing", "preview", "select_product", "low_confidence", "manual_catalog", "multi_class", "uncertain_mixture", "submitting", "result", "error", "thank_you"]
    .map((name) => [name, document.getElementById(name)])
);
const vnd = new Intl.NumberFormat("vi-VN", { maximumFractionDigits: 0 });
const cart = document.getElementById("cart-items");
const dialog = document.getElementById("complete-dialog");
const completeButton = document.getElementById("complete-button");
const confirmButton = document.getElementById("confirm-button");
let latestState = { state: "IDLE", items: [], grand_total: 0 };
let cartSignature = "";
let latestCartItems = "";
let renderedCartSession = null;
let paymentActionError = "";
let actionPending = false;
let lastView = "idle";
let renderedCycleToken = null;
let completionContext = null;
const singleTypeDialog = document.getElementById("single-type-dialog");
let singleTypeContext = null;
let suggestedAfterAttestation = null;
function context() { return { session_id: latestState.session_id, revision: latestState.revision, cycle_token: latestState.cycle_token }; }

function orderCode(order) { return order.display_code || order.order_code || ""; }
function money(value) { return `${vnd.format(Number(value) || 0)} ₫`; }
// Validate provenance; monetary arithmetic belongs exclusively to Python.
function previewQuote(snapshot) {
  const c = snapshot.preview_context;
  if (!c || !snapshot.cycle_token || snapshot.cart_status !== "ACTIVE" || snapshot.state !== "PREVIEW" ||
      c.session_id !== snapshot.session_id || c.revision !== snapshot.revision ||
      c.cycle_token !== snapshot.cycle_token || c.product_code !== snapshot.product?.product_code ||
      Number(c.weight_g) !== Number(snapshot.weight_g) ||
      c.snapshot_price_per_kg !== snapshot.product?.price_per_kg ||
      ![snapshot.preview_increment_amount_vnd, snapshot.preview_sku_total_after_add_vnd,
        snapshot.preview_cart_total_after_add_vnd].every(v => Number.isSafeInteger(v) && v >= 0)) return null;
  return snapshot.preview_increment_amount_vnd;
}
// Format decimal grams as text; never change the underlying gram value.
function formatWeight(value) {
  const match = String(value ?? "").match(/^(-?)(\d+)(?:\.(\d+))?$/);
  if (!match) return "—";
  let whole = match[2].replace(/^0+(?=\d)/, ""), fraction = match[3] || "", unit = "g";
  if (whole.length >= 4) { fraction = whole.slice(-3) + fraction; whole = whole.slice(0, -3); unit = "kg"; }
  fraction = fraction.replace(/0+$/, "");
  const sign = match[1] && (whole !== "0" || fraction) ? "−" : "";
  return `${sign}${whole.replace(/\B(?=(\d{3})+(?!\d))/g, ".")}${fraction ? "," + fraction : ""} ${unit}`;
}

async function action(path, payload) {
  if (actionPending) return;
  actionPending = true;
  paymentActionError = "";
  document.getElementById("action-message").textContent = "";
  document.querySelectorAll("main button, #complete-dialog button, #single-type-dialog button").forEach((button) => { if (!["notification-bell", "server-settings-open"].includes(button.id)) button.disabled = true; });
  document.querySelectorAll(".selection-list button, #confirm-product, #choose-again, #retry-button, #select-open-catalog, #low-open-catalog").forEach((button) => { button.disabled = true; });
  try {
    const response = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ ...context(), ...payload }) });
    const result = await response.json();
    if (!response.ok) throw new Error(result.message || "Thao tác chưa được chấp nhận");
    await update();
    if (result.completed) {
      const code = orderCode(result) ? ` · ${orderCode(result)}` : "";
      toast(result.sync_status === "PENDING_SYNC" ? "Đơn hàng đã lưu, đang chờ ghi nhận" :
        result.sync_status === "BLOCKED" ? "Đơn hàng đã lưu, cần nhân viên kiểm tra" :
        `Đơn hàng đã được ghi nhận${code}`);
      checkoutToast = result.sync_status === "PENDING_SYNC" && result.notification_id
        ? {id: result.notification_id, until: Date.now() + 4000, version: -1} : null;
    }
  } catch (error) {
    const message = customerMessage(error.message);
    document.getElementById("action-message").textContent = message;
    if (path.startsWith("/api/payment/")) paymentActionError = message;
    await update();
  }
  finally { actionPending = false; await update(); }
}

function productCard(product) {
  const card = document.createElement("article"); card.className = "selection-card";
  const visual = document.createElement("div"); visual.className = "selection-image";
  if (product.product_image_url) {
    const img = document.createElement("img"); img.src = product.product_image_url; img.alt = product.name;
    img.onerror = () => { visual.textContent = "Chưa có ảnh minh họa"; };
    visual.append(img);
  } else visual.textContent = "Chưa có ảnh minh họa";
  const info = document.createElement("div");
  const name = document.createElement("h2"); name.textContent = product.name;
  const price = document.createElement("p"); price.textContent = `${money(product.price_per_kg)}/kg`;
  const button = document.createElement("button"); button.className = "confirm-button"; button.textContent = "CHỌN";
  button.disabled = actionPending;
  button.onclick = () => action("/api/select-product", { product_code: product.product_code });
  info.append(name, price, button); card.append(visual, info); return card;
}

function renderSuggestions(snapshot) {
  const state = snapshot.state;
  const allowed = ["PREVIEW", "LOW_CONFIDENCE", "SELECT_PRODUCT", "UNCERTAIN_MIXTURE"].includes(state);
  const host = views[String(state).toLowerCase()]?.querySelector(".selection-panel, .message-block, .preview-card");
  document.querySelectorAll(".product-suggestions").forEach((node) => {
    if (node.parentElement !== host || !allowed) node.remove();
  });
  if (!allowed || !host) return;
  const rows = (snapshot.suggestions || []).slice(0, 5);
  let section = host.querySelector(".product-suggestions");
  if (!rows.length) { section?.remove(); return; }
  if (!section) { section = document.createElement("section"); section.className = "product-suggestions"; host.append(section); }
  const signature = JSON.stringify([rows, actionPending, snapshot.cycle_token, snapshot.session_id, snapshot.revision, snapshot.manual_selection_available]);
  if (section.dataset.signature === signature) return;
  section.dataset.signature = signature;
  const title = document.createElement("p"); title.textContent = "Bạn đang cân sản phẩm nào?";
  const list = document.createElement("div"); list.className = "selection-list suggestion-list";
  for (const product of rows) {
    const card = productCard(product); const button = card.querySelector("button");
    const receipt = {session_id: snapshot.session_id, revision: snapshot.revision, cycle_token: snapshot.cycle_token};
    button.disabled = actionPending || !snapshot.manual_selection_available;
    button.onclick = () => {
      if (latestState.session_id !== receipt.session_id || latestState.revision !== receipt.revision ||
          latestState.cycle_token !== receipt.cycle_token || actionPending) return;
      if (latestState.state === "UNCERTAIN_MIXTURE") {
        openSingleType(product.product_code);
      } else action("/api/select-product", {...receipt, product_code: product.product_code});
    };
    list.append(card);
  }
  section.replaceChildren(title, list);
}

function renderManualCatalog() {
  const list = document.getElementById("manual-catalog-list");
  const query = document.getElementById("catalog-search").value.trim().toLocaleLowerCase("vi");
  const products = (latestState.products || []).filter((product) => product.name.toLocaleLowerCase("vi").includes(query));
  list.replaceChildren(...products.map(productCard));
  list.dataset.query = document.getElementById("catalog-search").value;
  if (!products.length) { const empty = document.createElement("p"); empty.textContent = "Không tìm thấy sản phẩm. Thử tên khác hoặc nhờ nhân viên hỗ trợ."; list.append(empty); }
}

function cartRow(item, latest) {
  const row = document.createElement("article");
  row.className = `cart-item${latest ? " latest" : ""}`;
  const name = document.createElement("div");
  name.className = "cart-item-name";
  name.textContent = item.product_name;
  const weight = document.createElement("div");
  weight.className = "cart-item-weight";
  weight.textContent = formatWeight(item.weight_g);
  const prices = document.createElement("div");
  prices.className = "cart-item-prices";
  const unit = document.createElement("span");
  unit.textContent = `${money(item.price_per_kg)}/kg`;
  const total = document.createElement("strong");
  total.textContent = money(item.total_price);
  prices.append(unit, total);
  const count = document.createElement("div"); count.textContent = `Đã cân ${item.addition_count} lượt`;
  const controls = document.createElement("div"); controls.className = "cart-controls";
  const rowContext = context();
  const remove = document.createElement("button"); remove.textContent = "Xóa";
  remove.disabled = actionPending || latestState.cart_status !== "ACTIVE";
  remove.onclick = () => {
    confirmAction(`Xóa ${item.product_name} khỏi giỏ?`, "Xóa sản phẩm", () => action("/api/remove-item", { ...rowContext, product_code: item.product_code }));
  };
  const undo = document.createElement("button"); undo.textContent = "Bỏ lượt cân cuối";
  undo.disabled = remove.disabled;
  undo.onclick = () => {
    confirmAction(`Chỉ bỏ lượt cân gần nhất của ${item.product_name}? Các lượt trước vẫn được giữ.`, "Bỏ lượt cân cuối", () => action("/api/undo-item", { ...rowContext, product_code: item.product_code }));
  };
  controls.append(undo, remove);
  row.append(name, weight, prices, count, controls);
  return row;
}

function show(snapshot) {
  const enteredIdle = snapshot.state === "IDLE" &&
    (lastView !== "idle" || (renderedCycleToken && !snapshot.cycle_token));
  renderedCycleToken = snapshot.cycle_token || null;
  latestState = snapshot;
  renderPayment(snapshot);
  if (enteredIdle) document.getElementById("action-message").textContent = "";
  if (!singleTypeDialog.hidden && (snapshot.state !== "UNCERTAIN_MIXTURE" ||
      snapshot.cycle_token !== singleTypeContext?.cycle_token ||
      snapshot.session_id !== singleTypeContext?.session_id || snapshot.revision !== singleTypeContext?.revision ||
      !snapshot.manual_selection_available)) { singleTypeDialog.hidden = true; suggestedAfterAttestation = null; }
  const active = views[String(snapshot.state || "").toLowerCase()] ? snapshot.state.toLowerCase() : "error";
  if (active === "manual_catalog" && lastView !== active) document.getElementById("catalog-search").value = "";
  lastView = active;
  for (const [name, section] of Object.entries(views)) section.hidden = name !== active;
  renderSuggestions(snapshot);
  // Learning diagnostics stay in the producer/logs, outside the customer UI.

  const items = Array.isArray(snapshot.items) ? snapshot.items : [];
  const signature = JSON.stringify([items, snapshot.session_id, snapshot.revision, actionPending, snapshot.cart_status]);
  if (signature !== cartSignature) {
    const previousScroll = cart.scrollTop;
    const openingCart = renderedCartSession !== snapshot.session_id;
    const previousItems = latestCartItems ? JSON.parse(latestCartItems) : [];
    const added = items.some(item => (item.addition_count || 0) > (previousItems.find(old => old.product_code === item.product_code)?.addition_count || 0));
    const nearBottom = cart.scrollHeight - cart.clientHeight - previousScroll <= 32;
    const followAddition = !openingCart && added && nearBottom;
    renderedCartSession = snapshot.session_id;
    latestCartItems = JSON.stringify(items);
    cart.replaceChildren(...items.map((item, index) => cartRow(item, index === items.length - 1)));
    cartSignature = signature;
    cart.scrollTop = openingCart ? 0 : followAddition ? cart.scrollHeight : previousScroll;
  }
  const catalogStatus = document.getElementById("catalog-sync-status");
  const catalogState = snapshot.catalog_status?.state;
  catalogStatus.hidden = catalogState === "ONLINE";
  catalogStatus.textContent = catalogState === "ONLINE" ? "Danh sách sản phẩm đã cập nhật" : catalogState === "CONFIG_ERROR" ? "Chưa cập nhật được danh sách sản phẩm. Vui lòng nhờ nhân viên hỗ trợ." : catalogState === "OFFLINE" || catalogState === "CACHED" ? "Mất kết nối. Đang dùng danh sách sản phẩm đã lưu." : "Đang cập nhật danh sách sản phẩm";
  const warnings = snapshot.cart_warnings || [];
  document.getElementById("cart-warning").textContent = warnings.map(customerMessage).join(" · ");
  document.getElementById("cart-warning").hidden = !warnings.length;
  document.getElementById("cart-empty").hidden = items.length !== 0;
  document.getElementById("item-count").textContent = `${items.length} sản phẩm`;
  document.getElementById("grand-total").textContent = money(snapshot.grand_total);
  completeButton.disabled = actionPending || items.length === 0 || !["ACTIVE", "PAYMENT"].includes(snapshot.cart_status);
  document.getElementById("cancel-session").disabled = actionPending || snapshot.cart_status !== "ACTIVE";
  confirmButton.disabled = actionPending;
  confirmButton.querySelector(".method-title").textContent = actionPending ? "Đang lưu…" : "Chuyển khoản QR";
  document.getElementById("cash-button").disabled = actionPending;
  completeButton.textContent = actionPending ? "Đang xử lý…" : "Thanh toán";
  document.getElementById("cancel-button").disabled = actionPending;
  document.getElementById("total-weight").textContent = formatWeight(snapshot.total_weight_g || 0);
  notificationMeta(snapshot.notifications || { unread_count: 0, version: 0 });
  document.getElementById("connection-status").textContent = ["error", "multi_class", "uncertain_mixture"].includes(active) ? "Cần kiểm tra" : ["weighing", "recognizing"].includes(active) ? "Đang xử lý" : "Sẵn sàng";

  const activeWeight = ["result", "recognizing", "preview", "select_product", "low_confidence", "manual_catalog", "uncertain_mixture", "multi_class"].includes(active) ? snapshot.weight_g : null;
  document.getElementById("top-weight").textContent = activeWeight == null ? (active === "idle" ? formatWeight(0) : "—") : formatWeight(activeWeight);
  document.getElementById("weight-label").textContent = active === "result" ? "KHỐI LƯỢNG LOẠI NÀY TRONG GIỎ" : "KHỐI LƯỢNG ĐANG CÂN";
  document.getElementById("detail-title").textContent = active === "result" ? "Sản phẩm trong giỏ" : "Sản phẩm đang cân";

  if (active === "preview") {
    document.getElementById("preview-hint").textContent = snapshot.memory
      ? (snapshot.memory.status === "auto" ? "Vui lòng kiểm tra đúng sản phẩm trước khi thêm." : `Có thể là ${snapshot.product?.name || "sản phẩm này"}`)
      : (snapshot.price_snapshot ? "Sản phẩm này giữ đơn giá đã áp dụng trong giỏ." : "");
    document.getElementById("confirm-product").textContent = "THÊM VÀO GIỎ";
    document.getElementById("preview-name").textContent = snapshot.product?.name || "Sản phẩm";
    document.getElementById("preview-weight").textContent = formatWeight(snapshot.weight_g);
    const quote = previewQuote(snapshot);
    document.getElementById("preview-amount-label").textContent = "Tiền thêm vào giỏ";
    document.getElementById("preview-total").textContent = quote == null ? "Xem trong giỏ hàng" : money(quote);
    const amountNote = document.getElementById("preview-amount-note");
    amountNote.hidden = true;
    amountNote.textContent = "Số tiền được hiển thị trong giỏ sau khi thêm sản phẩm.";
    document.getElementById("preview-price").textContent = `${money(snapshot.product?.price_per_kg)}/kg`;
    const visual = document.getElementById("preview-image"); visual.replaceChildren();
    if (snapshot.product?.product_image_url) { const img = document.createElement("img"); img.src = snapshot.product.product_image_url; img.alt = snapshot.product.name; img.onerror = () => { visual.textContent = "Chưa có ảnh minh họa"; }; visual.append(img); }
    else visual.textContent = "Chưa có ảnh minh họa";
    document.getElementById("confirm-product").disabled = actionPending || snapshot.pricing_ready === false;
    document.getElementById("choose-again").disabled = actionPending;
  } else if (active === "select_product") {
    const list = document.getElementById("selection-list");
    const signature = JSON.stringify(snapshot.products || []);
    if (list.dataset.signature !== signature) { list.replaceChildren(...(snapshot.products || []).map(productCard)); list.dataset.signature = signature; }
    document.getElementById("selection-title").textContent = "Vui lòng chọn đúng sản phẩm";
    document.getElementById("select-open-catalog").disabled = actionPending;
  } else if (active === "low_confidence") {
    document.getElementById("low-prediction").textContent = customerMessage(snapshot.recognition_notice || "Vui lòng chọn sản phẩm để tiếp tục.");
    document.getElementById("low-guidance").textContent = snapshot.show_retry === false
      ? "Vui lòng kiểm tra và chọn đúng sản phẩm."
      : "Vui lòng kiểm tra sản phẩm hoặc thử lại.";
    document.getElementById("retry-button").hidden = snapshot.show_retry === false;
    document.getElementById("retry-button").disabled = actionPending;
    document.getElementById("low-open-catalog").disabled = actionPending;
  } else if (active === "manual_catalog") {
    const signature = JSON.stringify(snapshot.products || []);
    const list = document.getElementById("manual-catalog-list");
    if (list.dataset.signature !== signature || list.dataset.query !== document.getElementById("catalog-search").value) {
      renderManualCatalog();
      list.dataset.signature = signature;
      list.dataset.query = document.getElementById("catalog-search").value;
    }
  } else if (active === "result") {
    document.getElementById("product-name").textContent = snapshot.product_name || "Sản phẩm";
    document.getElementById("product-weight").textContent = formatWeight(snapshot.weight_g);
    document.getElementById("unit-price").textContent = `${money(snapshot.price_per_kg)} / kg`;
    document.getElementById("product-total").textContent = money(snapshot.total_price);
    const image = document.getElementById("product-image");
    const placeholder = document.getElementById("image-placeholder");
    image.hidden = !snapshot.product_image_url;
    placeholder.hidden = Boolean(snapshot.product_image_url);
    if (snapshot.product_image_url) {
      image.onerror = () => { image.hidden = true; placeholder.hidden = false; };
      if (image.getAttribute("src") !== snapshot.product_image_url) image.src = snapshot.product_image_url;
      image.alt = snapshot.product_name || "Ảnh sản phẩm";
    } else {
      image.removeAttribute("src");
    }
  } else if (active === "error") {
    document.getElementById("error-message").textContent = customerMessage(snapshot.message || "Không thể cập nhật màn hình");
    document.getElementById("error-hint").textContent = /Cân tạm thời|Cân đang/.test(snapshot.message || "")
      ? "Vui lòng nhờ nhân viên hỗ trợ."
      : customerMessage(snapshot.hint || "Vui lòng thử lại.");
  } else if (active === "thank_you") {
    dialog.hidden = true;
  }
  document.querySelectorAll(".selection-list button").forEach((button) => { button.disabled = actionPending; });
  for (const id of ["confirm-product", "choose-again", "select-open-catalog", "low-open-catalog", "uncertain-open-catalog"]) {
    document.getElementById(id).disabled = actionPending || !snapshot.manual_selection_available;
  }
  document.getElementById("single-type-confirm").disabled = actionPending || !snapshot.manual_selection_available;
  document.getElementById("single-type-cancel").disabled = actionPending;
}

async function update() {
  try {
    const operatorPollTrace = globalThis.smartScaleOperatorTrace?.request("GET", "/api/state");
    const response = await fetch("/api/state", { cache: "no-store", headers: operatorPollTrace?.headers || {} });
    globalThis.smartScaleOperatorTrace?.response(operatorPollTrace, response.status);
    if (!response.ok) throw new Error("State unavailable");
    show(await response.json());
  } catch {
    document.getElementById("connection-status").textContent = "Mất kết nối màn hình";
    show({ ...latestState, payment: latestState.payment ? {...latestState.payment, offline:true,
      error:"Kết nối đang bị gián đoạn. Nếu đã chuyển tiền, vui lòng không chuyển lần nữa."} : null,
      state: "ERROR", message: "Không thể cập nhật màn hình", hint: "Vui lòng thử lại." });
  }
}

completeButton.addEventListener("click", () => {
  if (latestState.payment) { paymentPicker = false; renderPayment(latestState); return; }
  if (!latestState.items?.length) return;
  document.getElementById("checkout-guidance").textContent = latestState.state === "PREVIEW" ? "Sản phẩm đang cân chưa được thêm vào giỏ. Kiểm tra đã thêm đủ sản phẩm trước khi tiếp tục." : "Kiểm tra đã thêm đủ sản phẩm vào giỏ trước khi tiếp tục.";
  document.getElementById("dialog-summary").textContent = `${latestState.items.length} loại sản phẩm · ${formatWeight(latestState.total_weight_g)}`;
  document.getElementById("dialog-total").textContent = money(latestState.grand_total);
  document.getElementById("dialog-limit").hidden = latestState.grand_total >= 2000;
  dialog.hidden = false;
  document.getElementById("cancel-button").focus();
});
document.getElementById("cancel-button").addEventListener("click", () => {
  dialog.hidden = true;
  completeButton.focus();
});
dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.hidden = true; });
document.addEventListener("keydown", (event) => { if (event.key === "Escape") { dialog.hidden = true; singleTypeDialog.hidden = true; closeNotifications(); } });
confirmButton.addEventListener("click", async () => {
  if (actionPending) return;
  dialog.hidden = true;
  await action("/api/payment/start", {...completionContext, payment_method: "qr"});
});
document.getElementById("cash-button").onclick = async () => {
  if (actionPending) return;
  dialog.hidden = true;
  await action("/api/payment/start", {...completionContext, payment_method: "cash"});
};
document.getElementById("cancel-session").onclick = () => {
  const current = context();
  confirmAction("Hủy toàn bộ sản phẩm trong giỏ chưa thanh toán?", "Hủy giỏ hàng", () => action("/api/cancel-session", current));
};

const bell = document.getElementById("notification-bell");
const notificationPanel = document.getElementById("notification-panel");
let notificationPage = 0, notificationVersion = -1, notificationEntries = [], notificationLoading = false;
let toastTimer;
let checkoutToast = null, checkoutToastLoading = false;
function toast(message) {
  const node = document.getElementById("toast"); node.textContent = message; node.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => { node.hidden = true; }, 4000);
}
function closeNotifications() { notificationPanel.hidden = true; bell.setAttribute("aria-expanded", "false"); }
function notificationMeta(meta) {
  const badge = document.getElementById("notification-badge");
  badge.textContent = meta.unread_count > 99 ? "99+" : meta.unread_count;
  badge.hidden = !meta.unread_count;
  bell.setAttribute("aria-label", `Thông báo, ${meta.unread_count} chưa đọc`);
  if (!notificationPanel.hidden && meta.version !== notificationVersion) loadNotifications();
  refreshCheckoutToast(meta.version);
}
async function refreshCheckoutToast(version) {
  const receipt = checkoutToast;
  if (!receipt || checkoutToastLoading || version === receipt.version) return;
  if (Date.now() >= receipt.until) { checkoutToast = null; return; }
  receipt.version = version; checkoutToastLoading = true;
  try {
    const response = await fetch("/api/notifications?page=0", {cache: "no-store"});
    if (!response.ok) throw new Error();
    const data = await response.json();
    const entry = data.items.find(item => item.id === receipt.id);
    if (checkoutToast === receipt && Date.now() < receipt.until && entry?.kind === "SYNCED") {
      toast(`Đơn hàng đã được ghi nhận${orderCode(entry) ? ` · ${orderCode(entry)}` : ""}`);
      checkoutToast = null;
    }
  } catch { receipt.version = -1; }
  finally { checkoutToastLoading = false; }
}
async function loadNotifications() {
  if (notificationLoading) return;
  notificationLoading = true;
  try {
    const response = await fetch(`/api/notifications?page=${notificationPage}`, {cache: "no-store"});
    if (!response.ok) throw new Error();
    const data = await response.json(); notificationVersion = data.version; notificationEntries = data.items;
    const entries = data.items.map(item => {
      const row = document.createElement("article"); row.className = `notification-entry ${item.kind.toLowerCase()} ${item.read ? "read" : "unread"}`;
      const icon = document.createElement("span"); icon.className = "notification-icon"; icon.innerHTML = statusIcon(item.payment_label === "Đã thanh toán" ? "check" : ["BLOCKED", "ERROR"].includes(item.kind) ? "alert" : "info");
      const body = document.createElement("div");
      const title = document.createElement("strong"); title.textContent = customerMessage(item.title);
      const description = document.createElement("p"); description.textContent = customerMessage(item.description);
      const code = document.createElement("p"); code.className = "notification-order-code";
      code.textContent = orderCode(item); code.hidden = !orderCode(item);
      const amount = document.createElement("p"); amount.className = "notification-amount"; amount.textContent = `${money(item.total_amount)} · ${customerMessage(item.payment_label)}`;
      const time = document.createElement("time"); time.dateTime = item.time;
      time.textContent = new Intl.DateTimeFormat("vi-VN", {timeZone:"Asia/Ho_Chi_Minh", hour:"2-digit", minute:"2-digit", day:"2-digit", month:"2-digit"}).format(new Date(item.time));
      body.append(title, code, description, amount, time);
      if (!item.read) { const read = document.createElement("button"); read.className = "read-button"; read.textContent = "Đã đọc"; read.onclick = () => markNotifications([item]); body.append(read); }
      row.append(icon, body); return row;
    });
    const list = document.getElementById("notification-list"); list.replaceChildren(...entries);
    if (!entries.length) list.textContent = "Chưa có thông báo. Đơn hàng mới sẽ xuất hiện tại đây.";
    document.getElementById("notification-page").textContent = notificationPage + 1;
    document.getElementById("notification-prev").disabled = notificationPage === 0;
    document.getElementById("notification-next").disabled = !data.has_more;
    document.getElementById("notification-read").disabled = !data.items.some(i => !i.read);
    notificationMeta(data);
  } catch { document.getElementById("notification-list").textContent = "Chưa tải được thông báo. Vui lòng mở lại."; }
  finally { notificationLoading = false; }
}
async function markNotifications(items) {
  try {
    const response = await fetch("/api/notifications/read", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({entries:items.map(({id,revision}) => ({id,revision}))})});
    if (!response.ok) throw new Error();
    notificationMeta(await response.json()); await loadNotifications();
  } catch { toast("Chưa đánh dấu được thông báo. Vui lòng thử lại."); }
}
bell.onclick = () => { if (!notificationPanel.hidden) closeNotifications(); else { notificationPanel.hidden = false; bell.setAttribute("aria-expanded", "true"); notificationPage = 0; loadNotifications(); document.getElementById("notification-close").focus(); } };
document.getElementById("notification-close").onclick = () => { closeNotifications(); bell.focus(); };
document.getElementById("notification-read").onclick = () => markNotifications(notificationEntries.filter(i => !i.read));
document.getElementById("notification-prev").onclick = () => { notificationPage--; loadNotifications(); };
document.getElementById("notification-next").onclick = () => { notificationPage++; loadNotifications(); };
document.addEventListener("click", e => { if (!notificationPanel.hidden && !notificationPanel.contains(e.target) && !bell.contains(e.target)) closeNotifications(); });

async function updateLoop() { await update(); setTimeout(updateLoop, 400); }
updateLoop();
document.getElementById("confirm-product").onclick = () => action("/api/confirm-product");
document.getElementById("choose-again").onclick = () => action("/api/choose-again");
document.getElementById("retry-button").onclick = () => action("/api/retry");
document.getElementById("select-open-catalog").onclick = () => action("/api/open-catalog");
document.getElementById("low-open-catalog").onclick = () => action("/api/open-catalog");
document.getElementById("catalog-search").addEventListener("input", renderManualCatalog);

function openSingleType(suggested = null) {
  if (actionPending || !latestState.manual_selection_available || latestState.state !== "UNCERTAIN_MIXTURE") return;
  suggestedAfterAttestation = suggested;
  singleTypeContext = context(); singleTypeDialog.hidden = false;
  document.getElementById("single-type-cancel").focus();
}
document.getElementById("uncertain-open-catalog").onclick = () => openSingleType();
document.getElementById("single-type-cancel").onclick = () => {
  suggestedAfterAttestation = null;
  singleTypeDialog.hidden = true; document.getElementById("uncertain-open-catalog").focus();
};
singleTypeDialog.onclick = (event) => { if (event.target === singleTypeDialog) {
  singleTypeDialog.hidden = true; suggestedAfterAttestation = null;
} };
document.getElementById("single-type-confirm").onclick = async () => {
  if (actionPending) return;
  const receipt = singleTypeContext;
  const suggested = suggestedAfterAttestation;
  suggestedAfterAttestation = null;
  singleTypeDialog.hidden = true;
  await action("/api/confirm-single-type", receipt);
  if (suggested && latestState.state === "MANUAL_CATALOG" &&
      latestState.cycle_token === receipt?.cycle_token && latestState.session_id === receipt?.session_id &&
      latestState.revision === receipt?.revision) {
    await action("/api/select-product", {product_code: suggested});
  }
};

let paymentPicker = false, paymentIdentity = null, qrImageUrl = null;
const paymentScreen = document.getElementById("payment-screen");
function paymentAction(suffix, extra = {}) {
  paymentPicker = false;
  return action(`/api/payment/${suffix}`, extra);
}
function renderPayment(snapshot) {
  const p = snapshot.payment;
  const cashQueue = snapshot.cash_outbox || [];
  const queueNode = document.getElementById("cash-outbox-status");
  queueNode.hidden = !cashQueue.length;
  queueNode.textContent = cashQueue.length ? `${cashQueue.length} đơn đã nhận tiền mặt · ${cashQueue.some(i => i.sync_status === "BLOCKED") ? "vui lòng liên hệ nhân viên để kiểm tra" : "đang chờ xác nhận"}` : "";
  paymentScreen.hidden = !p;
  if (!p) paymentActionError = "";
  if (!p) { paymentIdentity = null; qrImageUrl = null; return; }
  if (paymentIdentity !== p.client_order_uuid) { paymentActionError = ""; paymentIdentity = p.client_order_uuid; paymentPicker = false; }
  const blocked = p.sync_status === "BLOCKED";
  const success = p.phase === "SUCCESS" && p.payment_status === "paid";
  const localCash = Boolean(p.cash_received_at) && !p.had_qr;
  const locked = actionPending || p.busy;
  const terminal = p.phase === "TERMINAL" && ["expired", "cancelled", "unpaid"].includes(p.payment_status);
  const cashReady = p.phase === "CASH_READY";
  const pendingQR = p.phase === "POLL" && p.payment_status === "pending";
  const canChoose = !blocked && !success && !p.cash_received_at && ["CASH_READY", "POLL", "TERMINAL"].includes(p.phase);
  document.getElementById("payment-title").textContent = blocked || p.phase === "REVIEW" ? "Cần nhân viên hỗ trợ" : success ? "Thanh toán thành công" : localCash ? "Thanh toán tiền mặt" : paymentPicker ? "Chọn phương thức thanh toán" : cashReady ? "Thanh toán tiền mặt" : "Thanh toán bằng mã QR";
  const code = orderCode(p.order || {});
  document.getElementById("payment-summary").textContent = `${p.item_count} sản phẩm${code ? ` · Mã đơn: ${code}` : ""} · ${p.payment_method === "cash" ? "Thanh toán tiền mặt" : "Chuyển khoản QR"}${p.total_amount_vnd < 2000 && !success ? " · Với số tiền dưới 2.000 ₫, bạn nên chọn tiền mặt. Số tiền thanh toán không thay đổi." : ""}`;
  document.getElementById("payment-total").textContent = money(p.order?.total_amount_vnd ?? p.total_amount_vnd);
  document.getElementById("payment-summary").hidden = success;
  document.getElementById("payment-receipt").hidden = !success;
  document.getElementById("payment-thanks").hidden = !success;
  document.getElementById("receipt-code").textContent = code || "Đang cập nhật";
  document.getElementById("receipt-method").textContent = p.payment_method === "cash" ? "Tiền mặt" : "Chuyển khoản QR";
  document.getElementById("receipt-count").textContent = p.item_count;
  document.getElementById("payment-status").hidden = success;
  const labels = {unpaid:"Chưa thanh toán",pending:"Quét mã để thanh toán. Màn hình sẽ tự xác nhận khi nhận được kết quả.",paid:"Thanh toán đã được xác nhận",expired:"Mã QR đã hết hạn. Nếu chưa chuyển tiền, bạn có thể tạo mã mới hoặc chọn tiền mặt.",cancelled:"Đã hủy mã QR. Giỏ hàng vẫn được giữ.",needs_review:"Vui lòng liên hệ nhân viên để kiểm tra thanh toán. Không thanh toán thêm."};
  document.getElementById("payment-status").textContent = success ? "" : localCash ? "Đã nhận đủ tiền mặt. Đơn hàng đang chờ xác nhận." : cashReady ? "Vui lòng đưa tiền cho nhân viên. Nhân viên xác nhận sau khi nhận đủ tiền." : labels[p.payment_status] || "Đơn hàng đang được xử lý";
  // Present saved diagnostic errors as customer guidance, including restored sessions.
  document.getElementById("payment-error").textContent = paymentActionError || (p.error
    ? blocked || p.phase === "REVIEW"
      ? "Đơn hàng cần được kiểm tra. Vui lòng liên hệ nhân viên và không thanh toán thêm."
      : p.offline
        ? "Kết nối đang bị gián đoạn. Hệ thống sẽ thử lại. Nếu đã chuyển tiền, vui lòng không chuyển lần nữa."
        : "Chưa thể xác nhận thanh toán. Vui lòng chờ hoặc liên hệ nhân viên. Nếu đã chuyển tiền, vui lòng không chuyển lần nữa."
    : (locked ? "Đang xử lý…" : ""));
  document.getElementById("payment-back").hidden = !canChoose;
  document.getElementById("payment-back").disabled = locked;
  document.getElementById("payment-methods").hidden = !paymentPicker || !canChoose;
  document.getElementById("payment-select-cash").disabled = locked;
  document.getElementById("payment-select-qr").disabled = locked;
  document.getElementById("payment-warning").hidden = !p.had_qr || success;
  const expires = Date.parse(p.expires_at);
  const seconds = Math.max(0, Math.ceil((expires - Date.now()) / 1000));
  const showQR = pendingQR && !paymentPicker && !blocked && !p.offline && Boolean(p.qr_url) && seconds > 0;
  document.getElementById("payment-qr").hidden = !showQR;
  document.getElementById("payment-bank").hidden = !showQR;
  const image = document.getElementById("payment-qr-image");
  if (showQR) {
    document.getElementById("payment-code").textContent = p.payment_code || "";
    document.getElementById("payment-countdown").textContent = `Còn ${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")} · Chỉ chuyển tiền một lần`;
    if (qrImageUrl !== p.qr_url) {
      qrImageUrl = p.qr_url;
      document.getElementById("payment-image-error").hidden = true;
      document.getElementById("payment-reload-image").hidden = true;
      image.hidden = false;
      image.src = p.qr_url; // Preserve Backend URL exactly; never alter amount/des.
    }
  } else {
    image.removeAttribute("src"); qrImageUrl = null;
  }
  if (pendingQR && seconds === 0) document.getElementById("payment-status").textContent = "Đã hết thời gian quét mã. Hệ thống đang kiểm tra thanh toán. Vui lòng không chuyển thêm tiền.";
  const statusNode = document.getElementById("payment-status");
  const progress = {QR_REQUEST:"Đang chuẩn bị mã QR. Vui lòng chờ.", CANCEL:"Đang hủy mã QR…", SWITCH_CASH:"Đang chuyển sang tiền mặt…", RECREATE:"Đang chuẩn bị mã QR mới…"};
  if (!success && !localCash && !blocked && p.phase !== "REVIEW") {
    if (p.offline) statusNode.textContent = p.phase === "QR_REQUEST"
      ? "Chưa hiển thị được mã QR. Hệ thống đang thử kết nối lại. Vui lòng chờ hoặc nhờ nhân viên hỗ trợ."
      : "Đang kiểm tra kết nối. Nếu đã chuyển tiền, vui lòng không chuyển lại.";
    else if (paymentPicker) statusNode.textContent = "Chọn phương thức cho đơn hàng này. Giỏ hàng vẫn được giữ.";
    else if (progress[p.phase]) statusNode.textContent = progress[p.phase];
  }
  if (blocked && !localCash) statusNode.textContent = "Đơn hàng cần nhân viên kiểm tra. Vui lòng không thanh toán thêm.";
  if (localCash && blocked) statusNode.textContent = "Đã nhận tiền mặt. Đơn hàng cần nhân viên kiểm tra. Không thu thêm tiền.";
  paymentScreen.dataset.tone = success ? "success" : blocked || p.phase === "REVIEW" ? "review" : localCash ? "waiting" : "normal";
  paymentScreen.classList.toggle("has-qr", showQR);
  document.getElementById("payment-symbol").innerHTML = statusIcon(success ? "check" : blocked || p.phase === "REVIEW" ? "alert" : localCash ? "clock" : "cash");
  document.getElementById("payment-symbol").hidden = showQR;
  const visible = {
    "payment-confirm-cash": cashReady && !paymentPicker && !blocked,
    "payment-cancel-qr": pendingQR && !blocked,
    "payment-recreate": terminal && !blocked,
    "payment-to-cash": (pendingQR || terminal) && !blocked,
    "payment-refresh": ["TERMINAL", "REVIEW"].includes(p.phase) && !blocked,
    "payment-new": success || localCash && p.phase === "CASH_SEND"
  };
  for (const [id, shown] of Object.entries(visible)) {
    const button = document.getElementById(id); button.hidden = !shown; button.disabled = locked;
    if (id === "payment-confirm-cash" && p.had_qr && p.offline) button.disabled = true;
  }
}
document.getElementById("payment-back").onclick = () => { paymentPicker = !paymentPicker; renderPayment(latestState); };
document.getElementById("payment-select-cash").onclick = () => paymentAction("cash");
document.getElementById("payment-select-qr").onclick = () => {
  if (latestState.payment?.had_qr) { paymentPicker = false; renderPayment(latestState); }
  else paymentAction("qr");
};
document.getElementById("payment-confirm-cash").onclick = () => {
  confirmAction(`Dành cho nhân viên: đã nhận đủ ${money(latestState.payment?.total_amount_vnd)} tiền mặt? Chỉ xác nhận sau khi nhận tiền.`, "Xác nhận đã nhận đủ tiền", () => paymentAction("cash-confirm", {confirmed:true}));
};
document.getElementById("payment-to-cash").onclick = () => {
  confirmAction("Kiểm tra đơn và hủy QR đang chờ trước khi nhận tiền mặt. QR cũ vẫn có thể nhận tiền; nếu đã chuyển, hãy liên hệ nhân viên.", "Chuyển sang tiền mặt", () => paymentAction("cash"));
};
document.getElementById("payment-cancel-qr").onclick = () => {
  confirmAction("Hủy QR này? Đơn hàng vẫn giữ nguyên. Ngân hàng vẫn có thể nhận tiền vào QR cũ.", "Hủy mã QR", () => paymentAction("cancel"));
};
document.getElementById("payment-recreate").onclick = () => {
  confirmAction("Chỉ tạo QR mới nếu chưa chuyển tiền. QR cũ vẫn có thể nhận tiền sau hủy/hết hạn.", "Tạo mã QR mới", () => paymentAction("recreate"));
};
document.getElementById("payment-refresh").onclick = () => paymentAction("refresh");
document.getElementById("payment-new").onclick = () => paymentAction("new-session");
document.getElementById("payment-qr-image").onerror = () => {
  document.getElementById("payment-qr-image").hidden = true;
  document.getElementById("payment-image-error").hidden = false;
  document.getElementById("payment-reload-image").hidden = false;
};
document.getElementById("payment-reload-image").onclick = () => {
  const url = latestState.payment?.qr_url;
  if (!url || document.getElementById("payment-qr").hidden) return;
  const image = document.getElementById("payment-qr-image");
  image.hidden = false; document.getElementById("payment-image-error").hidden = true;
  document.getElementById("payment-reload-image").hidden = true;
  image.removeAttribute("src"); image.src = url;
};

// Customer-facing copy for source diagnostics, including restored older sessions.
function customerMessage(value) {
  const text = String(value || "");
  const messages = {
    "Đã lưu an toàn trên Pi, đang gửi đơn hàng.": "Đơn hàng đã được lưu. Đang chờ hệ thống ghi nhận.",
    "Đã lưu đơn, chờ đồng bộ": "Đơn hàng đã lưu, đang chờ ghi nhận",
    "Đơn hàng đã đồng bộ": "Đơn hàng đã được ghi nhận",
    "Đồng bộ chưa thành công": "Chưa gửi được đơn hàng",
    "Không thể đồng bộ đơn. Vui lòng nhờ nhân viên hỗ trợ.": "Đơn hàng cần được kiểm tra. Vui lòng nhờ nhân viên hỗ trợ.",
    "Cần đối soát": "Cần nhân viên kiểm tra",
    "Thao tác đã cũ hoặc không hợp lệ. Vui lòng kiểm tra lại giỏ.": "Chưa thực hiện được thao tác. Vui lòng kiểm tra lại giỏ và thử lại.",
    "Giỏ đã được khôi phục": "Giỏ hàng của bạn đã được giữ lại",
    "Nhấc vật khỏi cân rồi cân lượt mới.": "Nhấc sản phẩm khỏi cân trước khi cân tiếp.",
    "Chưa chắc danh tính sản phẩm. Vui lòng chọn đúng sản phẩm hoặc mở danh mục.": "Bạn đang cân sản phẩm nào? Chọn bên dưới hoặc mở danh sách.",
    "Mẫu đã học chưa có trong danh mục hiện tại. Vui lòng kiểm tra đồng bộ danh mục.": "Sản phẩm này chưa có trong danh sách đang bán. Vui lòng nhờ nhân viên hỗ trợ.",
    "Có bằng chứng mẫu đã sửa nhưng chưa đủ phân biệt. Vui lòng chọn đúng sản phẩm.": "Chưa nhận diện chắc chắn. Vui lòng chọn đúng sản phẩm.",
    "Không nhận diện được sản phẩm": "Chưa nhận diện được sản phẩm",
    "Cân tạm thời không sẵn sàng": "Cân đang gặp sự cố",
    "Vui lòng thử lại.": "Nhấc sản phẩm ra rồi đặt lại. Nếu vẫn gặp lỗi, nhờ nhân viên hỗ trợ.",
  };
  if (messages[text]) return messages[text];
  if (/giá đã đổi/.test(text)) return text.split(":")[0] + " đã thay đổi giá. Vui lòng nhờ nhân viên kiểm tra giỏ trước khi thanh toán.";
  if (/hiện không bán hoặc danh mục đã thay đổi/.test(text)) return text.split(":")[0] + " cần được kiểm tra trước khi thanh toán. Vui lòng nhờ nhân viên hỗ trợ.";
  if (/ảnh nền hiệu chuẩn|nền\/phản sáng/.test(text)) return "Chưa nhìn rõ sản phẩm. Nhấc sản phẩm ra và đặt lại giữa mặt cân. Nếu vẫn gặp lỗi, nhờ nhân viên hỗ trợ.";
  if (/Chưa đủ bằng chứng|Chưa xác định chắc chắn/.test(text)) return "Chưa nhận diện chắc chắn. Vui lòng chọn từ danh sách.";
  if (/hình ảnh còn xung đột/.test(text)) return "Chưa nhận diện chắc chắn. Nếu có nhiều loại, vui lòng cân riêng; nếu chỉ một loại, chọn đúng sản phẩm.";
  if (/Khối lượng phải|Giá trị cân\/giá/.test(text)) return "Chưa đọc được khối lượng hợp lệ. Nhấc sản phẩm ra rồi đặt lại hoặc nhờ nhân viên hỗ trợ.";
  if (/backend|frontend|\bAPI\b|UART|STM32|HX711|YOLO|embedding|webhook|polling|outbox|database|SQLite|request.?id|payment.?id|UUID|HTTP|exception|traceback|failed to fetch|missing|invalid|SKU|catalog|VND\/kg|\berror\b/i.test(text))
    return "Chưa thực hiện được. Vui lòng thử lại hoặc nhờ nhân viên hỗ trợ.";
  if (/[A-Za-z]/.test(text) && !/[À-ỹĐđ]/u.test(text)) return "Chưa thực hiện được. Vui lòng thử lại hoặc nhờ nhân viên hỗ trợ.";
  return text;
}
function statusIcon(kind) {
  const paths = {check:"M6 16l7 7L27 9", alert:"M16 6v13m0 5v2", clock:"M16 8v9l6 3", cash:"M7 11h18v13H7zM11 7h10", info:"M16 14v10m0-16v2"};
  return `<svg viewBox="0 0 32 32" width="32" height="32" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="16" cy="16" r="14"/><path d="${paths[kind] || paths.alert}"/></svg>`;
}
let confirmation = null;
function confirmAction(message, label, operation) {
  if (confirmation || actionPending) return;
  confirmation = {context: context(), operation};
  document.getElementById("confirm-action-title").textContent = label;
  document.getElementById("confirm-action-message").textContent = message;
  document.getElementById("confirm-action-accept").textContent = label;
  document.getElementById("confirm-action-dialog").hidden = false;
  syncLayers();
}
function closeConfirmation(accepted) {
  const saved = confirmation; confirmation = null;
  document.getElementById("confirm-action-dialog").hidden = true;
  syncLayers();
  if (!accepted || !saved) return;
  const current = context();
  if (saved.context.session_id !== current.session_id || saved.context.revision !== current.revision) {
    paymentActionError = "Đơn hàng đã thay đổi. Vui lòng kiểm tra lại trước khi xác nhận.";
    document.getElementById("action-message").textContent = paymentActionError;
    if (latestState.payment) renderPayment(latestState);
    return;
  }
  saved.operation();
}
document.getElementById("confirm-action-cancel").onclick = () => closeConfirmation(false);
document.getElementById("confirm-action-accept").onclick = () => closeConfirmation(true);
let focusedLayer = null, focusBeforeLayer = null;
const layerFocus = new WeakMap();
function syncLayers() {
  const layers = [paymentScreen, dialog, singleTypeDialog, document.getElementById("confirm-action-dialog")];
  const serverSettings = document.getElementById("server-settings");
  if (serverSettings?.open) layers.push(serverSettings);
  const top = layers.filter(e => !e.hidden).at(-1) || null;
  document.querySelector("main").inert = Boolean(top);
  notificationPanel.inert = Boolean(top);
  for (const layer of layers) layer.inert = Boolean(top && layer !== top);
  if (top !== focusedLayer) {
    if (focusedLayer?.contains(document.activeElement)) layerFocus.set(focusedLayer, document.activeElement);
    if (!focusedLayer) focusBeforeLayer = document.activeElement;
    focusedLayer = top;
    if (top) {
      top.tabIndex = -1;
      const saved = layerFocus.get(top);
      const previous = saved?.isConnected && !saved.disabled && !saved.closest('[hidden]') ? saved : null;
      (previous || top.querySelector('[id$="cancel"]:not([hidden]):not(:disabled), #cancel-button:not(:disabled), #payment-back:not([hidden]):not(:disabled), button:not([hidden]):not(:disabled)') || top).focus();
    }
    else if (focusBeforeLayer?.isConnected && !focusBeforeLayer.closest('[hidden]')) focusBeforeLayer.focus();
  }
}
new MutationObserver(syncLayers).observe(document.body, {subtree:true, attributes:true, attributeFilter:["hidden", "open"]});
document.addEventListener("keydown", event => {
  if (event.key === "Escape" && confirmation) { event.preventDefault(); closeConfirmation(false); return; }
  if (event.key !== "Tab" || !focusedLayer) return;
  const buttons = [...focusedLayer.querySelectorAll('button:not(:disabled), input:not(:disabled), select:not(:disabled), [tabindex="0"]')].filter(e => e.getClientRects().length && !e.closest('[hidden]'));
  if (!buttons.length) { event.preventDefault(); return; }
  const first = buttons[0], last = buttons.at(-1);
  if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
  else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
});
document.querySelectorAll(".error-icon").forEach(node => { node.innerHTML = statusIcon("alert"); });
document.querySelectorAll(".thanks-icon").forEach(node => { node.innerHTML = statusIcon("check"); });
