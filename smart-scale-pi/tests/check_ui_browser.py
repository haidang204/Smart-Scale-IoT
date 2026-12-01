"""Chromium smoke test of actual UI assets with fetch fixtures (no network/hardware)."""
import argparse
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = r'''
const browserState={state:"PREVIEW",session_id:"fixture",revision:1,cycle_token:"fixture-cycle",manual_selection_available:true,cart_status:"ACTIVE",weight_g:500,grand_total:65000,total_weight_g:2500,items:[{product_code:"banana",product_name:"Chuối",weight_g:1500,price_per_kg:30000,total_price:45000,addition_count:2},{product_code:"carrot",product_name:"Cà rốt",weight_g:1000,price_per_kg:20000,total_price:20000,addition_count:1}],product:{name:"Xoài",price_per_kg:35000},catalog_status:{state:"ONLINE",revision:"12"},notifications:{version:1,unread_count:3}};
const browserNotes={version:1,unread_count:3,page:0,has_more:false,items:["SYNCED","WAITING","BLOCKED"].map((kind,i)=>({id:i+1,revision:1,kind,read:false,title:["Đơn hàng đã đồng bộ","Đã lưu đơn, chờ đồng bộ","Đơn hàng cần kiểm tra"][i],description:"Đơn hàng được lưu an toàn.",total_amount:65000,payment_label:"Chưa thanh toán",time:"2026-11-09T18:35:00+07:00"}))};
browserNotes.items[0].display_code="DH-000003";browserNotes.items[0].order_code="SS-"+"A".repeat(32);
browserNotes.items[1].order_code="SS-"+"B".repeat(32);
browserNotes.items[2].client_order_uuid="b0b4c414-31c5-4f91-9651-7753fbd0a642";
let browserPosts=0, failSave=false, manualPosts=0;
window.fetch=async(path,options)=>{
 if(path==="/api/confirm-single-type"||path==="/api/open-catalog"){
  browserState.state="MANUAL_CATALOG";browserState.products=[{product_code:"cai_thia",name:"Rau cải thìa",price_per_kg:20000}];return {ok:true,json:async()=>({accepted:true})};
 }
 if(path==="/api/select-product"){
  browserState.state="PREVIEW";browserState.product={name:"Rau cải thìa",product_code:"cai_thia",price_per_kg:20000};return {ok:true,json:async()=>({accepted:true})};
 }
 if(path==="/api/confirm-product"){
  manualPosts++;browserState.items.push({product_id:40,product_code:"cai_thia",product_name:"Rau cải thìa",weight_g:500,price_per_kg:20000,total_price:10000,addition_count:1});browserState.grand_total+=10000;browserState.state="RESULT";browserState.revision++;browserState.cycle_token=null;browserState.manual_selection_available=false;return {ok:true,json:async()=>({accepted:true})};
 }
 if(path.startsWith("/api/notifications/read")){browserNotes.items.forEach(i=>i.read=true);browserNotes.unread_count=0;browserNotes.version++;browserState.notifications={version:browserNotes.version,unread_count:0};return {ok:true,json:async()=>browserNotes};}
 if(path.startsWith("/api/notifications"))return {ok:true,json:async()=>browserNotes};
 if(path==="/api/payment/start"){
  browserPosts++; if(failSave)return {ok:false,json:async()=>({message:"Không thể lưu giỏ. Vui lòng thử lại."})};
  browserState.cart_status="PAYMENT";browserState.revision++;
  browserState.payment={session_id:browserState.session_id,client_order_uuid:"fixture-order",item_count:2,total_amount_vnd:65000,
    payment_method:JSON.parse(options.body).payment_method,phase:"QR_REQUEST",payment_status:"unpaid",sync_status:"PENDING_SYNC",had_qr:true,order:null};
  return {ok:true,json:async()=>({accepted:true})};
 }
 return {ok:true,json:async()=>JSON.parse(JSON.stringify(browserState))};
};
window.browserErrors=[];window.addEventListener("error",e=>browserErrors.push(e.message));
'''
CHECK = r'''
const pause=()=>new Promise(r=>setTimeout(r,60));
setTimeout(async()=>{
 const checks=[];const check=(name,value)=>{checks.push({name,passed:!!value});};
 try{
 browserState.state="MULTI_CLASS";browserState.weight_g=396;show(browserState);
 check("mixed class header asks for review",document.getElementById("connection-status").textContent==="Cần kiểm tra");
 check("mixed class retains measured grams",document.getElementById("top-weight").textContent==="396 g");
 browserState.state="PREVIEW";browserState.weight_g=500;show(browserState);
 check("two aggregated cart rows",document.querySelectorAll(".cart-item").length===2);
 check("no technical order panels",!document.querySelector("#order-sync-panel,#session-code"));
 check("touch buttons fit screen",completeButton.getBoundingClientRect().bottom<=innerHeight);
 bell.click();await pause();check("bell three notifications",document.querySelectorAll(".notification-entry").length===3);
 check("notification prefers official display_code",notificationPanel.innerText.includes("DH-000003")&&!notificationPanel.innerText.includes("SS-"+"A".repeat(32)));
 check("old notification falls back to order_code",notificationPanel.innerText.includes("SS-"+"B".repeat(32)));
 check("no UUID fallback",!notificationPanel.innerText.includes(browserNotes.items[2].client_order_uuid));
 const originalState=JSON.parse(JSON.stringify(browserState));
 browserState.state="LOW_CONFIDENCE";
 browserState.suggestions=[{product_code:"cai_thia",name:"Rau cải thìa",price_per_kg:20000,evidence:{evidence_source:"MEMORY_NEAREST"}},
   {product_code:"carrot",name:"Cà rốt",price_per_kg:10000,evidence:{evidence_source:"YOLO"}}];show(browserState);
 check("Top-K renders only two evidence-backed candidates",document.querySelectorAll("#low_confidence .product-suggestions .selection-card").length===2);
 check("Top-K shows name price and manual catalog remains",document.getElementById("low_confidence").innerText.includes("Rau cải thìa")&&document.getElementById("low_confidence").innerText.includes("20.000")&&!document.getElementById("low-open-catalog").hidden);
 browserState.uncertainty_kind="IDENTITY_UNCERTAIN";
 browserState.recognition_notice="Chưa chắc danh tính sản phẩm. Vui lòng chọn đúng sản phẩm.";show(browserState);
 check("Fusion identity uncertainty is a choice rather than mixture warning",!views.low_confidence.hidden&&views.uncertain_mixture.hidden&&document.getElementById("low-prediction").textContent.includes("danh tính"));
 document.querySelector("#low_confidence .product-suggestions button").click();await pause();
 check("Fusion identity choice goes directly to preview without attestation or auto Add",browserState.state==="PREVIEW"&&singleTypeDialog.hidden&&manualPosts===0);
 browserState.state="ERROR";browserState.message="Cần kiểm tra lại ảnh sản phẩm";browserState.hint="Đặt sản phẩm trọn trong vùng nhìn thấy rồi cân lại.";show(browserState);
 check("Fusion image quality asks to reposition without claiming multiple SKUs",!views.error.hidden&&views.uncertain_mixture.hidden&&document.getElementById("error-hint").textContent.includes("trọn")&&document.querySelectorAll(".product-suggestions").length===0);
 browserState.image_quality_status="UNVERIFIED_BOUNDARY_SOURCE";browserState.hint="Chưa xác minh được vùng biên là sản phẩm hay nền/phản sáng. Kiểm tra ảnh nền hiệu chuẩn.";show(browserState);
 check("Unclassified boundary guides customer without calibration jargon",!views.error.hidden&&views.uncertain_mixture.hidden&&document.getElementById("error-hint").textContent.includes("nhờ nhân viên")&&!document.getElementById("error-hint").textContent.includes("trọn")&&manualPosts===0);
 delete browserState.uncertainty_kind;delete browserState.recognition_notice;
 browserState.state="UNCERTAIN_MIXTURE";show(browserState);
 document.querySelector("#uncertain_mixture .product-suggestions button").click();await pause();
 check("ambiguous suggestion requires single-type dialog before selection",!singleTypeDialog.hidden&&browserState.state==="UNCERTAIN_MIXTURE"&&manualPosts===0);
 document.getElementById("single-type-cancel").click();await pause();
 check("cancel suggested choice preserves uncertainty",browserState.state==="UNCERTAIN_MIXTURE");
 document.querySelector("#uncertain_mixture .product-suggestions button").click();singleTypeDialog.click();
 check("backdrop cancel clears pending suggested SKU",singleTypeDialog.hidden&&suggestedAfterAttestation===null);
 document.getElementById("uncertain-open-catalog").click();
 check("manual catalog acknowledgement does not reuse cancelled suggestion",suggestedAfterAttestation===null);
 document.getElementById("single-type-cancel").click();
 document.querySelector("#uncertain_mixture .product-suggestions button").click();
 document.getElementById("single-type-confirm").click();await pause();await pause();
 check("attested suggested choice previews without auto add",browserState.state==="PREVIEW"&&browserState.product.product_code==="cai_thia"&&manualPosts===0);
 browserState.state="MULTI_CLASS";show(browserState);
 check("proven mixture hides Top-K",document.querySelectorAll(".product-suggestions").length===0);
 browserState.learning_status={state:"PENDING_RETRY"};show(browserState);
 check("retry diagnostics hidden from customers",!document.getElementById("learning-status")&&!document.body.innerText.includes("sẽ cập nhật nhận diện sau"));
 browserState.learning_status={state:"INDEXED"};show(browserState);
 check("indexed diagnostics hidden from customers",!document.getElementById("learning-status"));
 for(const learningState of ["SAVED","INDEXED","PENDING_RETRY","FAILED"]){browserState.learning_status={state:learningState,message:"Product Memory learning sample index retry"};show(browserState);check("hidden learning "+learningState,!document.body.innerText.includes("Product Memory")&&!document.getElementById("learning-status"));}
 delete browserState.suggestions;delete browserState.learning_status;Object.assign(browserState,originalState);show(browserState);
 browserState.memory={status:"suggest",product_code:"new_admin_sku",sample_count:1};
 browserState.product={name:"Sản phẩm mới",product_code:"new_admin_sku",price_per_kg:22000};show(browserState);
 check("one sample memory is visibly tentative and requires confirmation",document.getElementById("preview-hint").textContent.includes("Có thể là Sản phẩm mới")&&document.getElementById("confirm-product").textContent==="THÊM VÀO GIỎ"&&manualPosts===0);
 browserState.memory={status:"preview",product_code:"new_admin_sku",sample_count:1};show(browserState);
 check("memory preview displays learned SKU without automatic cart addition",document.getElementById("preview-name").textContent==="Sản phẩm mới"&&document.getElementById("preview-hint").textContent.includes("Có thể là")&&!document.getElementById("confirm-product").disabled&&manualPosts===0);
 for (const confidence of [0.4090,0.6556]) {
   browserState.memory={status:"preview",product_code:"new_admin_sku",sample_count:2,yolo_label:"tomato",yolo_confidence:confidence};show(browserState);
   check("tiered memory preview needs only explicit Add at YOLO "+confidence,document.getElementById("preview-name").textContent==="Sản phẩm mới"&&!document.getElementById("confirm-product").disabled&&document.querySelectorAll(".product-suggestions").length===0&&manualPosts===0);
 }
 browserState.memory={status:"preview",product_code:"new_admin_sku",sample_count:2,yolo_label:"carrot",yolo_confidence:0.92};show(browserState);
 check("conflict memory preview keeps learned product and explicit Add despite strong YOLO",document.getElementById("preview-name").textContent==="Sản phẩm mới"&&document.getElementById("preview-hint").textContent.includes("Có thể là")&&!document.getElementById("confirm-product").disabled&&manualPosts===0);
 browserState.memory={status:"auto",product_code:"new_admin_sku",sample_count:3};show(browserState);
 check("strong memory preview still requires add to cart",document.getElementById("preview-hint").textContent.includes("kiểm tra đúng sản phẩm")&&manualPosts===0);
 delete browserState.memory;Object.assign(browserState,originalState);show(browserState);
 browserState.state="MANUAL_CATALOG";browserState.products=[{product_code:"cai_thia",name:"Rau cải thìa",price_per_kg:20000}];show(browserState);
 check("realtime product appears in manual list",document.getElementById("manual-catalog-list").innerText.includes("Rau cải thìa"));
 browserState.products[0].price_per_kg=23000;show(browserState);
 check("realtime catalog price displayed",document.getElementById("manual-catalog-list").innerText.includes("23.000"));
 browserState.products=[];show(browserState);
 check("inactive product no longer selectable",!document.getElementById("manual-catalog-list").innerText.includes("Rau cải thìa"));
 browserState.catalog_status={state:"OFFLINE",revision:"12"};show(browserState);
 check("offline cache status visible",document.getElementById("catalog-sync-status").textContent.includes("Mất kết nối"));
 browserState.cart_warnings=["Chuối: giá đã đổi; giỏ giữ giá cũ"];show(browserState);
 check("catalog warning preserves cart and total",!document.getElementById("cart-warning").hidden&&document.querySelectorAll(".cart-item").length===2&&browserState.grand_total===65000);
 browserState.state="UNCERTAIN_MIXTURE";browserState.weight_g=500;browserState.manual_selection_available=true;show(browserState);
 check("uncertain state has enabled manual button",!document.getElementById("uncertain-open-catalog").disabled&&!views.uncertain_mixture.hidden);
 document.getElementById("uncertain-open-catalog").click();
 check("single type acknowledgement dialog visible",!singleTypeDialog.hidden&&singleTypeDialog.innerText.includes("Trên cân chỉ có một loại sản phẩm?"));
 document.getElementById("single-type-cancel").click();check("cancel keeps uncertainty",singleTypeDialog.hidden&&browserState.state==="UNCERTAIN_MIXTURE");
 document.getElementById("uncertain-open-catalog").click();document.getElementById("single-type-confirm").click();await pause();
 check("acknowledgement opens manual catalog",!views.manual_catalog.hidden&&document.getElementById("manual-catalog-list").innerText.includes("Rau cải thìa"));
 document.querySelector("#manual-catalog-list button").click();await pause();
 check("manual selection previews current price and weight",!views.preview.hidden&&document.getElementById("preview-name").textContent==="Rau cải thìa"&&document.getElementById("preview-price").textContent.includes("20.000")&&document.getElementById("top-weight").textContent==="500 g");
 document.getElementById("confirm-product").click();document.getElementById("confirm-product").click();await pause();
 check("manual add once with official identity",manualPosts===1&&browserState.items.filter(i=>i.product_id===40&&i.weight_g===500).length===1);
 browserState.state="MULTI_CLASS";show(browserState);
 check("proven multi class cannot offer manual override",!views.multi_class.hidden&&views.uncertain_mixture.hidden&&document.getElementById("uncertain-open-catalog").disabled);
 browserState.state="UNCERTAIN_MIXTURE";browserState.manual_selection_available=true;browserState.cycle_token="next-cycle";show(browserState);document.getElementById("uncertain-open-catalog").click();
 browserState.state="IDLE";browserState.cycle_token=null;browserState.manual_selection_available=false;document.getElementById("action-message").textContent="Cảnh báo cũ";show(browserState);
 check("EMPTY clears warning and stale acknowledgement",!views.idle.hidden&&singleTypeDialog.hidden&&document.getElementById("action-message").textContent===""&&browserState.items.length===3);
 Object.assign(browserState,originalState);browserState.cart_warnings=[];show(browserState);
 check("normal header only ready status",document.getElementById("catalog-sync-status").hidden);
 check("unpaid remains unpaid",!notificationPanel.innerText.includes("Đã thanh toán"));
 document.getElementById("notification-read").click();await pause();check("read badge cleared",document.getElementById("notification-badge").hidden);
 const checkoutItems=browserState.items.length;closeNotifications();completeButton.click();confirmButton.click();confirmButton.click();await pause();
 check("double checkout only one request",browserPosts===1);

 check("checkout chooses method without clearing cart",browserState.payment?.phase==="QR_REQUEST"&&browserState.items.length===checkoutItems);
 check("restored payment screen visible",!document.getElementById("payment-screen").hidden);
 const p=browserState.payment;
 p.phase="POLL";p.payment_status="pending";p.qr_url="data:image/svg+xml,"+encodeURIComponent('<svg xmlns="http://www.w3.org/2000/svg" width="330" height="330"><rect width="330" height="330" fill="white"/><text x="35" y="145" font-size="26">QR MÔ PHỎNG</text><text x="22" y="185" font-size="18">KHÔNG CHUYỂN TIỀN</text></svg>');
 p.payment_id=101;p.expires_at=new Date(Date.now()+300000).toISOString();p.payment_code="SS123456789012345678901234";p.order={display_code:"DH-000077"};show(browserState);
 check("pending QR visible with backend URL unchanged",!document.getElementById("payment-qr").hidden&&document.getElementById("payment-qr-image").getAttribute("src")===p.qr_url);
 check("backend total and order code shown",document.getElementById("payment-total").textContent.includes("65.000")&&document.getElementById("payment-summary").textContent.includes("DH-000077"));
 check("real expiry countdown",document.getElementById("payment-countdown").textContent.includes("4:")||document.getElementById("payment-countdown").textContent.includes("5:00"));
 check("no customer QR-paid action",!document.getElementById("payment-confirm-cash").offsetParent&&document.getElementById("payment-status").textContent.includes("tự xác nhận"));
 check("QR customer title and labelled order code",document.getElementById("payment-title").textContent==="Thanh toán bằng mã QR"&&document.getElementById("payment-summary").textContent.includes("Mã đơn: DH-000077"));
 document.getElementById("payment-to-cash").scrollIntoView({block:"nearest"});
 check("pending payment actions reachable in scrolling card",document.getElementById("payment-to-cash").getBoundingClientRect().bottom<=innerHeight);
 document.querySelector(".payment-card").scrollTop=0;
 check("cancel QR enabled",!document.getElementById("payment-cancel-qr").hidden);
 document.getElementById("payment-qr-image").onerror();
 check("image failure offers retry",!document.getElementById("payment-image-error").hidden);
 document.getElementById("payment-reload-image").click();
 check("image retry same URL and no new attempt",document.getElementById("payment-qr-image").getAttribute("src")===p.qr_url&&browserPosts===1);
 p.offline=true;show(browserState);
 check("network failure hides QR and keeps cart",document.getElementById("payment-qr").hidden&&browserState.items.length===checkoutItems);
 p.offline=false;p.expires_at=new Date(Date.now()-1000).toISOString();show(browserState);
 check("countdown alone never declares paid",document.getElementById("payment-qr").hidden&&p.payment_status==="pending"&&browserState.items.length===checkoutItems);
 p.payment_status="expired";p.phase="TERMINAL";show(browserState);
 check("expired keeps cart offers new QR",!document.getElementById("payment-recreate").hidden&&browserState.items.length===checkoutItems);
 p.payment_status="cancelled";show(browserState);
 check("cancelled warns about late transfer",!document.getElementById("payment-warning").hidden&&!document.getElementById("payment-to-cash").hidden);
 p.payment_status="needs_review";p.phase="REVIEW";show(browserState);
 check("needs_review disables collection",document.getElementById("payment-confirm-cash").hidden&&document.getElementById("payment-recreate").hidden&&document.getElementById("payment-to-cash").hidden&&document.getElementById("payment-status").textContent.includes("nhân viên"));
 p.phase="CASH_READY";p.payment_status="cancelled";p.payment_method="cash";show(browserState);
 check("cash explicit confirmation and no QR",!document.getElementById("payment-confirm-cash").hidden&&document.getElementById("payment-qr").hidden);
 const savedOrder=p.order;p.order=null;show(browserState);
 check("cash friendly wording without assigned code",document.getElementById("payment-title").textContent==="Thanh toán tiền mặt"&&document.getElementById("payment-summary").textContent==="2 sản phẩm · Thanh toán tiền mặt"&&document.getElementById("payment-status").textContent==="Vui lòng đưa tiền cho nhân viên. Nhân viên xác nhận sau khi nhận đủ tiền.");
 p.order=savedOrder;
 p.had_qr=false;p.cash_received_at=new Date().toISOString();p.phase="CASH_SEND";p.offline=true;browserState.cash_outbox=[p];show(browserState);
 check("offline cash clearly distinct from backend paid",document.getElementById("payment-status").textContent.includes("đang chờ xác nhận")&&!document.getElementById("payment-new").hidden&&!document.getElementById("cash-outbox-status").hidden);
 p.phase="SUCCESS";p.sync_status="SYNCED";p.payment_status="paid";browserState.cash_outbox=[];show(browserState);
 check("backend paid success receipt",document.getElementById("payment-title").textContent.includes("thành công")&&document.getElementById("payment-summary").textContent.includes("Thanh toán tiền mặt")&&document.getElementById("payment-status").hidden&&document.getElementById("receipt-method").textContent==="Tiền mặt"&&!document.getElementById("payment-receipt").hidden&&document.getElementById("payment-qr").hidden);
 check("payment buttons fit viewport",document.getElementById("payment-new").getBoundingClientRect().bottom<=innerHeight);
 const receiptState={...p,error:null};
 const technical=/\b(?:backend|api|polling|webhook|device|request[ _-]*id|payment[ _-]*id|timeout|sync|outbox|uuid|payload|contract|paid|pending|needs_review)\b/i;
 for(const status of ["unpaid","pending","paid","expired","cancelled","needs_review"]){
   Object.assign(p,{payment_status:status,phase:status==="paid"?"SUCCESS":status==="pending"?"POLL":status==="needs_review"?"REVIEW":"TERMINAL",payment_method:"qr",had_qr:true,cash_received_at:null,offline:false,sync_status:"PENDING_SYNC",expires_at:new Date(Date.now()+300000).toISOString(),error:null});
   show(browserState);
   check(`customer wording for ${status}`,!technical.test(paymentScreen.innerText+document.getElementById("payment-qr-image").alt));
 }
 for(const state of [{offline:true,sync_status:"PENDING_SYNC",phase:"POLL"},{offline:false,sync_status:"BLOCKED",phase:"REVIEW"},{offline:false,sync_status:"PENDING_SYNC",phase:"QR_REQUEST"}]){
   Object.assign(p,state,{error:"Backend API timeout; request id / payment id; sync outbox UUID payload contract"});browserState.cash_outbox=[p];show(browserState);
   check(`restored diagnostic hidden ${state.phase}`,!technical.test(paymentScreen.innerText+document.getElementById("cash-outbox-status").innerText)&&Boolean(document.getElementById("payment-error").textContent));
 }
 Object.assign(p,receiptState);browserState.cash_outbox=[];show(browserState);
 browserState.payment=null;browserState.cash_outbox=[];show(browserState);
 clearTimeout(toastTimer);document.getElementById("toast").hidden=true;
 failSave=true;browserState.cart_status="ACTIVE";browserState.revision++;show(browserState);completeButton.click();confirmButton.click();await pause();
 check("SQLite failure has no success receipt",document.getElementById("payment-screen").hidden&&document.getElementById("action-message").textContent.includes("Không thể lưu"));
 check("failed checkout keeps cart",document.querySelectorAll(".cart-item").length===checkoutItems);

 check("preview does not duplicate business rounding",typeof previewAmount==="undefined");
 for(const [value,expected] of [["0","0 g"],["396","396 g"],["999.999","999,999 g"],["1000","1 kg"],["1000.001","1,000001 kg"],["1234.500","1,2345 kg"],["1000000","1.000 kg"],["0.001","0,001 g"],["-396","−396 g"]])check("exact Vietnamese weight "+value,formatWeight(value)===expected);
 check("left panel never repeats cart total",!document.getElementById("current-price")&&!document.querySelector(".scale-metrics").innerText.includes("₫"));
 check("unexpected English errors stay out of customer view",!customerMessage("Unexpected end of JSON input").includes("JSON"));
 // Presentation changes retain all confirmation gates and payment identities.
 const originalFetch=window.fetch;let requests=[];
 window.fetch=async(path,options)=>{if(options?.method==='POST')requests.push({path,body:JSON.parse(options.body)});return originalFetch(path,options);};
 failSave=false;browserState.state="PREVIEW";browserState.cart_status="ACTIVE";browserState.payment=null;browserState.product={name:"Cà rốt",price_per_kg:20000};browserState.weight_g=500;show(browserState);
 check("preview shows separate measured amount",document.getElementById("preview-weight").textContent==="500 g"&&document.getElementById("preview-total").textContent==="Xem trong giỏ hàng");

 // Fixture quotes are authoritative fixed integers from the Python test vectors.
 browserState.product.product_code="pricing-fixture";browserState.cycle_token="pricing-cycle";
 browserState.preview_increment_amount_vnd=2502;browserState.preview_sku_total_after_add_vnd=2502;browserState.preview_cart_total_after_add_vnd=67502;
 browserState.preview_context={session_id:browserState.session_id,revision:browserState.revision,cycle_token:browserState.cycle_token,product_code:browserState.product.product_code,weight_g:"500.0",snapshot_price_per_kg:20000};show(browserState);
 check("Python quote rendered without JS price arithmetic",document.getElementById("preview-total").textContent.includes("2.502")&&document.getElementById("preview-amount-label").textContent==="Tiền thêm vào giỏ");
 browserState.preview_increment_amount_vnd=2503;browserState.preview_sku_total_after_add_vnd=5005;show(browserState);check("second addition renders authoritative marginal amount",document.getElementById("preview-total").textContent.includes("2.503"));
 browserState.preview_increment_amount_vnd=0;show(browserState);check("zero quote is valid money",document.getElementById("preview-total").textContent==="0 ₫");
 browserState.revision++;show(browserState);check("stale quote never displayed",document.getElementById("preview-total").textContent==="Xem trong giỏ hàng");
 browserState.preview_context.revision=browserState.revision;browserState.product.product_code="other";show(browserState);check("changed candidate invalidates quote",document.getElementById("preview-total").textContent==="Xem trong giỏ hàng");
 browserState.preview_context=null;show(browserState);
 const previewOrder=["preview-image","preview-name","preview-weight","preview-price","preview-total","confirm-product"].map(id=>document.getElementById(id).getBoundingClientRect().top);
 check("preview content follows visual reading order",previewOrder.every((y,i)=>!i||y>previewOrder[i-1]));
 check("preview add action visible and touchable",document.getElementById("confirm-product").getBoundingClientRect().height>=48&&document.getElementById("confirm-product").getBoundingClientRect().bottom<=innerHeight);
 completeButton.click();
 check("method modal uses touch cards and large total",document.querySelectorAll(".method-card svg").length===2&&parseFloat(getComputedStyle(document.getElementById("dialog-total")).fontSize)>=36&&confirmButton.getBoundingClientRect().height>=48&&document.getElementById("cash-button").innerText.includes("Thanh toán cho nhân viên")&&document.getElementById("cancel-button").textContent==="Quay lại giỏ hàng");
 check("checkout warns about unadded preview",document.getElementById("checkout-guidance").textContent.includes("chưa được thêm"));document.getElementById("cancel-button").click();
 document.querySelector('.cart-controls button:last-child').click();await pause();
 check("remove opens HTML confirmation and no POST",!document.getElementById("confirm-action-dialog").hidden&&requests.length===0&&document.querySelector("main").inert);
 document.getElementById("confirm-action-cancel").click();check("cancel leaves cart untouched",requests.length===0&&document.getElementById("confirm-action-dialog").hidden);
 document.querySelector('.cart-controls button').click();await pause();check("undo modal describes last weighing",document.getElementById("confirm-action-message").textContent.includes("Các lượt trước vẫn được giữ"));document.getElementById("confirm-action-cancel").click();
 document.getElementById("cancel-session").click();await pause();check("cart cancellation remains explicit",!document.getElementById("confirm-action-dialog").hidden&&requests.length===0);document.getElementById("confirm-action-cancel").click();
 Object.assign(p,{phase:"CASH_READY",payment_status:"unpaid",payment_method:"cash",had_qr:false,cash_received_at:null,offline:false,error:null,busy:false,sync_status:"PENDING_SYNC"});browserState.payment=p;browserState.cart_status="PAYMENT";show(browserState);
 document.getElementById("payment-confirm-cash").click();await pause();
 check("cash modal identifies staff and never auto confirms",document.getElementById("confirm-action-message").textContent.includes("Dành cho nhân viên")&&requests.length===0&&paymentScreen.inert);
 const capturedId=browserState.session_id;document.getElementById("confirm-action-accept").click();document.getElementById("confirm-action-accept").click();await pause();
 check("cash confirmed exactly once with same session",requests.length===1&&requests[0].path==="/api/payment/cash-confirm"&&requests[0].body.confirmed===true&&requests[0].body.session_id===capturedId);
 requests=[];document.getElementById("payment-confirm-cash").click();await pause();browserState.revision++;show(browserState);document.getElementById("confirm-action-accept").click();await pause();
 check("changed session context cannot confirm old modal",requests.length===0&&document.getElementById("payment-error").textContent.includes("đã thay đổi"));
 Object.assign(p,{phase:"POLL",payment_status:"pending",payment_method:"qr",had_qr:true,expires_at:new Date(Date.now()+300000).toISOString()});paymentActionError="";show(browserState);
 for(const id of ["payment-cancel-qr","payment-to-cash"]){document.getElementById(id).click();await pause();check("QR explicit HTML confirmation "+id,!document.getElementById("confirm-action-dialog").hidden&&requests.length===0);document.getElementById("confirm-action-cancel").click();}
 Object.assign(p,{phase:"TERMINAL",payment_status:"expired"});show(browserState);document.getElementById("payment-recreate").click();await pause();check("recreate keeps late payment warning",document.getElementById("confirm-action-message").textContent.includes("nếu chưa chuyển tiền"));document.getElementById("confirm-action-cancel").click();
 Object.assign(p,{phase:"POLL",payment_status:"pending"});show(browserState);
 window.fetch=async(path,options)=>path==="/api/payment/cancel"?{ok:false,json:async()=>({message:"Missing session/revision"})}:originalFetch(path,options);
 await action("/api/payment/cancel");check("action errors visible in payment without internal diagnostic",document.getElementById("payment-error").textContent.includes("nhờ nhân viên")&&!document.getElementById("payment-error").textContent.includes("Missing"));window.fetch=originalFetch;paymentActionError="";
 p.offline=true;p.error="offline";show(browserState);check("offline QR never instructs scanning",!document.getElementById("payment-status").textContent.includes("quét mã")&&document.getElementById("payment-qr").hidden);
 p.phase="QR_REQUEST";p.payment_status="unpaid";show(browserState);check("offline QR creation explains safe wait",document.getElementById("payment-status").textContent.includes("Chưa hiển thị được")&&document.getElementById("payment-to-cash").hidden);
 p.phase="CASH_SEND";p.payment_method="cash";p.had_qr=false;p.cash_received_at=new Date().toISOString();p.sync_status="BLOCKED";show(browserState);check("blocked cash never appears paid",document.getElementById("payment-status").textContent.includes("Không thu thêm")&&!document.getElementById("payment-title").textContent.includes("thành công"));
 browserState.payment=null;browserState.cart_status="ACTIVE";browserState.state="WEIGHING";show(browserState);check("moving weight is unknown rather than false zero",document.getElementById("top-weight").textContent==="—");
 Object.assign(p,{phase:"POLL",payment_status:"pending",payment_method:"qr",had_qr:true,cash_received_at:null,sync_status:"PENDING_SYNC",offline:false,error:null});

 browserState.payment=p;show(browserState);await pause();
 const qrAction=document.getElementById("payment-to-cash"), bounds=qrAction.getBoundingClientRect(), cardBounds=document.querySelector(".payment-card").getBoundingClientRect();
 check("QR actions fully visible without scrolling",!qrAction.hidden&&bounds.bottom<=cardBounds.bottom&&bounds.bottom<=innerHeight&&document.querySelector(".payment-card").scrollTop===0);
 check("important actions meet 48px touch target",qrAction.getBoundingClientRect().height>=48&&document.getElementById("payment-back").getBoundingClientRect().height>=48);
 document.getElementById("payment-cancel-qr").click();await pause();document.getElementById("confirm-action-accept").focus();document.dispatchEvent(new KeyboardEvent("keydown",{key:"Tab",bubbles:true,cancelable:true}));
 check("modal traps focus on Tab",document.activeElement===document.getElementById("confirm-action-cancel"));document.dispatchEvent(new KeyboardEvent("keydown",{key:"Escape",bubbles:true}));
 check("Escape cancels confirmation keeps payment",document.getElementById("confirm-action-dialog").hidden&&!paymentScreen.hidden);
 check("no JavaScript errors",browserErrors.length===0);
 browserState.payment=null;browserState.cart_status="ACTIVE";browserState.state="IDLE";browserState.session_id="scroll-fixture";
 const shortItems=browserState.items;
 browserState.items=Array.from({length:18},(_,i)=>({...shortItems[0],product_code:"long-"+i,product_name:"Sản phẩm "+i,addition_count:1}));show(browserState);
 check("restored long cart starts at first product",cart.scrollTop===0&&cart.firstElementChild.getBoundingClientRect().top>=cart.getBoundingClientRect().top);
 cart.scrollTop=160;const heldScroll=cart.scrollTop;browserState.revision++;show(browserState);check("revision preserves manual cart position",cart.scrollTop===heldScroll);
 actionPending=true;show(browserState);check("busy preserves cart position",cart.scrollTop===heldScroll);actionPending=false;show(browserState);
 cart.scrollTop=0;browserState.items[17].addition_count++;show(browserState);check("addition never steals reading position",cart.scrollTop===0);
 cart.scrollTop=cart.scrollHeight;browserState.items.push({...shortItems[0],product_code:"long-new",addition_count:1});show(browserState);check("new addition follows when already at bottom",cart.scrollHeight-cart.clientHeight-cart.scrollTop<=1);
 check("cart footer stays visible",completeButton.getBoundingClientRect().bottom<=innerHeight&&completeButton.getBoundingClientRect().height>=48);
 browserState.items=shortItems;browserState.session_id="fixture";browserState.payment=p;browserState.cart_status="PAYMENT";
 Object.assign(p,{phase:"SUCCESS",payment_status:"paid"});show(browserState);
 check("paid has clear receipt and thanks",!document.getElementById("payment-receipt").hidden&&!document.getElementById("payment-thanks").hidden&&document.getElementById("payment-new").getBoundingClientRect().height>=48&&document.getElementById("payment-status").hidden);
 p.payment_status="unpaid";show(browserState);check("success phase alone cannot show paid receipt",document.getElementById("payment-receipt").hidden&&document.getElementById("payment-thanks").hidden&&paymentScreen.dataset.tone!=="success");
 // Screenshot shows synthetic payment UI; the image cannot be used to pay.
 document.getElementById("action-message").textContent="";
 Object.assign(p,{phase:"POLL",payment_status:"pending",payment_method:"qr",sync_status:"PENDING_SYNC",had_qr:true,offline:false,cash_received_at:null,expires_at:new Date(Date.now()+300000).toISOString()});
 browserState.payment=p;browserState.cart_status="PAYMENT";show(browserState);closeNotifications();await pause();
 check("refresh restores same pending QR",!document.getElementById("payment-screen").hidden&&document.getElementById("payment-qr-image").getAttribute("src")===p.qr_url&&browserPosts===2);

 }catch(e){checks.push({name:String(e),passed:false});}
 const result=document.createElement("script");result.id="browser-check-result";result.type="application/json";result.textContent=JSON.stringify(checks);document.body.append(result);
},100);
'''

def main():
    parser=argparse.ArgumentParser();parser.add_argument('--output',required=True);parser.add_argument('--width',type=int,default=1280)
    parser.add_argument('--height',type=int,default=800)
    args=parser.parse_args();out=Path(args.output).resolve();out.mkdir(parents=True,exist_ok=True)
    html=(ROOT/'ui/index.html').read_text().replace('<link rel="stylesheet" href="/style.css">','<style>'+(ROOT/'ui/style.css').read_text()+'</style>').replace('<script src="/app.js" defer></script>','')
    html=html.replace('</body>','<script>'+FIXTURE+'\n'+(ROOT/'ui/app.js').read_text()+'\n'+CHECK+'</script></body>')
    fixture=out/'fixture.html';fixture.write_text(html)
    result=subprocess.run(['chromium','--headless','--no-sandbox','--disable-gpu','--disable-dev-shm-usage','--no-first-run',f'--user-data-dir={out/"profile"}',f'--window-size={args.width},{args.height}','--virtual-time-budget=5000',f'--screenshot={out/"preview.png"}','--dump-dom',fixture.as_uri()],capture_output=True,text=True,timeout=45)
    (out/'chromium.log').write_text(result.stderr)
    from html.parser import HTMLParser
    class Results(HTMLParser):
        recording=False; checks=None
        def handle_starttag(self,tag,attrs):
            if dict(attrs).get('id')=='browser-check-result':self.recording=True
        def handle_data(self,data):
            if self.recording:self.checks=json.loads(data);self.recording=False
    parsed=Results();parsed.feed(result.stdout)
    checks=parsed.checks or [{'name':'Browser did not finish checks','passed':False}]
    (out/'results.json').write_text(json.dumps(checks,ensure_ascii=False,indent=2))
    print(json.dumps(checks,ensure_ascii=False,indent=2))
    if result.returncode or not all(c['passed'] for c in checks):raise SystemExit(1)

if __name__=='__main__':main()
