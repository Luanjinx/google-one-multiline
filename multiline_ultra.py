#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Plan A：基础存储 + Gmail Add On → 基础存储 + AI Ultra → AI Ultra。

只构造 Billing 9.1.0 结算参数并拉起 Play 收银台，不自动点击购买。
"""

import argparse
import json
import re
import sys
import threading
import time
from pathlib import Path

STAGE_INITIAL = "initial"
STAGE_ADD_ULTRA = "add-ultra"
STAGE_STRIP_BASE = "strip-base"
STAGE_AUTO = "auto"
STAGE_INSPECT = "inspect"

BASE_SKU_CANDIDATES = ("g1.30gb", "g1.100gb", "g1.200gb", "g1.2tb")
DEFAULT_BASE_SKU = BASE_SKU_CANDIDATES[0]
BASE_SKU = DEFAULT_BASE_SKU
GMAIL_SKU = "g1.workspace_addon"
ULTRA_SKU = "g1.ai.pro"
SKU_PATTERN = r"[A-Za-z0-9._-]+"
WITHOUT_PRORATION = 3
DEFAULT_STATE_PATH = "multiline-ultra-report/plan-a-state.json"
DEFAULT_BILLING_MODULE = "/data/local/tmp/module_910.apk"
DEFAULT_BILLING_MODULE_SOURCE = str(
    Path(__file__).resolve().parent / "modules" / "module_910.apk"
)


class OfferSelectionError(ValueError):
    """没有满足当前阶段条件的 Offer。"""


class StateError(RuntimeError):
    """订单状态或设备流程不满足继续执行的条件。"""


class UserAborted(RuntimeError):
    """用户没有确认收银台结果。"""


def _micros(value):
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _is_regular_p1m_offer(row):
    if not row.get("token"):
        return False
    phases = row.get("phases")
    if not isinstance(phases, list) or len(phases) != 1:
        return False
    recurring = phases[0]
    return recurring.get("period") == "P1M" and (_micros(recurring.get("micros")) or 0) > 0


def select_regular_offer(offers, product_id):
    """选择单阶段普通付费月付 Offer。"""
    for row in offers:
        if row.get("product") == product_id and _is_regular_p1m_offer(row):
            return row
    raise OfferSelectionError("%s 没有单阶段普通付费 P1M Offer" % product_id)


def list_regular_base_offers(offers, candidates=BASE_SKU_CANDIDATES):
    """列出当前 Offer 中可用的普通付费月付基础存储档位（按价格升序）。"""
    seen = {}
    for row in offers:
        product = row.get("product") or ""
        if not product or product in (GMAIL_SKU, ULTRA_SKU) or product in seen:
            continue
        if _is_regular_p1m_offer(row):
            seen[product] = row
    order = {sku: index for index, sku in enumerate(candidates)}
    return sorted(
        seen.values(),
        key=lambda row: (
            _micros(row["phases"][0].get("micros")) or 0,
            order.get(row["product"], len(order)),
            row["product"],
        ),
    )


def validate_base_sku(base_sku):
    if not base_sku or base_sku in (GMAIL_SKU, ULTRA_SKU) or not re.fullmatch(SKU_PATTERN, base_sku):
        raise StateError("无效的基础存储 SKU：%s" % base_sku)
    return base_sku


def prompt_base_sku(offers):
    """列出可用基础存储档位供用户选择，也支持直接输入其他 SKU。"""
    available = list_regular_base_offers(offers)
    print()
    if available:
        print("当前账号可用的基础存储档位（按月付价格从低到高）：")
        for index, row in enumerate(available, 1):
            phase = row["phases"][0]
            price = "%s/%s" % (phase.get("formatted") or phase.get("micros"), phase.get("period"))
            title = row.get("title") or ""
            suffix = (" | %s" % title) if title else ""
            print("  %d. %-12s | %s%s" % (index, row["product"], price, suffix))
        prompt = "请选择编号 [1-%d]（回车默认 1，或直接输入自定义 SKU，输入 q 取消）：" % len(available)
    else:
        print("未在默认候选（%s）中找到可用普通月付档位。" % " / ".join(BASE_SKU_CANDIDATES))
        prompt = "请直接输入自定义基础 SKU（如 g1.100gb），或直接回车/输入 q 取消："

    for _ in range(3):
        try:
            answer = input(prompt).strip()
        except EOFError:
            return ""
        if answer.lower() in ("q", "quit", "exit"):
            return ""
        if not answer:
            if available:
                chosen = available[0]["product"]
                print("  (默认选择 %s)" % chosen)
                return chosen
            return ""
        if answer.isdigit():
            idx = int(answer)
            if 1 <= idx <= len(available):
                return available[idx - 1]["product"]
            print("  [!] 编号超出范围，请输入 1-%d。" % len(available))
            continue
        if answer in (GMAIL_SKU, ULTRA_SKU):
            print("  [!] 基础档位不能是 %s 或 %s。" % (GMAIL_SKU, ULTRA_SKU))
            continue
        if re.fullmatch(SKU_PATTERN, answer):
            return answer
        print("  [!] SKU 格式无效，请重新输入。")
    return ""


def resolve_base_sku_from_state(state):
    """从状态中读取或推断本账号流程使用的基础存储 SKU。"""
    if not isinstance(state, dict):
        return ""
    recorded = state.get("base_sku") or ""
    if recorded:
        return recorded
    for product in state.get("products") or []:
        if product and product not in (GMAIL_SKU, ULTRA_SKU):
            return product
    for product in (state.get("offer_tokens") or {}).keys():
        if product and product not in (GMAIL_SKU, ULTRA_SKU):
            return product
    return ""


def resolve_stage_base_sku(stage, state, base_sku=None):
    if base_sku:
        validate_base_sku(base_sku)
    if stage == STAGE_INITIAL:
        return base_sku or DEFAULT_BASE_SKU
    state_base = resolve_base_sku_from_state(state)
    if base_sku and state_base and base_sku != state_base:
        raise StateError(
            "指定的基础档位 %s 与状态中记录的 %s 不一致" % (base_sku, state_base)
        )
    return base_sku or state_base or DEFAULT_BASE_SKU


class StateStore:
    """保存连续换购所需的最新 purchaseToken 和各商品 Offer token。"""

    VERSION = 1

    def __init__(self, path):
        self.path = Path(path)

    @staticmethod
    def empty():
        return {
            "version": StateStore.VERSION,
            "latest_token": "",
            "products": [],
            "offer_tokens": {},
            "last_stage": "",
            "base_sku": "",
            "history": [],
        }

    def load(self):
        if not self.path.exists():
            return self.empty()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StateError("无法读取订单状态：%s" % exc) from exc
        valid = (
            isinstance(data, dict)
            and data.get("version") == self.VERSION
            and isinstance(data.get("latest_token"), str)
            and isinstance(data.get("products"), list)
            and isinstance(data.get("offer_tokens"), dict)
            and isinstance(data.get("last_stage"), str)
            and isinstance(data.get("history"), list)
            and ("base_sku" not in data or isinstance(data.get("base_sku"), str))
        )
        if not valid:
            raise StateError("订单状态格式异常；请备份状态文件后从 initial 重新执行")
        data.setdefault("base_sku", "")
        return data

    def save(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    def record(self, purchase, offer_tokens, stage, base_sku=None):
        token = purchase.get("purchaseToken") if purchase else ""
        if not token:
            raise StateError("缺少最新 purchaseToken，停止后续阶段")
        state = self.load()
        state["latest_token"] = token
        state["products"] = list(purchase.get("products") or [])
        merged = dict(state.get("offer_tokens") or {})
        merged.update({key: value for key, value in offer_tokens.items() if value})
        state["offer_tokens"] = merged
        state["last_stage"] = stage
        if base_sku:
            state["base_sku"] = base_sku
        elif not state.get("base_sku"):
            state["base_sku"] = resolve_base_sku_from_state(state)
        state["history"].append({
            "stage": stage,
            "purchaseToken": token,
            "products": state["products"],
            "purchaseTime": purchase.get("purchaseTime", 0),
        })
        state["history"] = state["history"][-20:]
        self.save(state)
        return state


def build_launch_message(stage, offers, state, base_sku=None):
    """生成 Plan A 阶段的 Frida launch 消息。"""
    saved_tokens = state.get("offer_tokens") or {}
    old_token = "" if stage == STAGE_INITIAL else state.get("latest_token") or ""
    if stage != STAGE_INITIAL and not old_token:
        raise StateError("没有上一阶段的 purchaseToken；请先完成前一阶段")
    target_base = resolve_stage_base_sku(stage, state, base_sku)

    if stage == STAGE_INITIAL:
        items = [
            {"product": target_base, "offerToken": select_regular_offer(offers, target_base)["token"], "keep": False},
            {"product": GMAIL_SKU, "offerToken": select_regular_offer(offers, GMAIL_SKU)["token"], "keep": False},
        ]
    elif stage == STAGE_ADD_ULTRA:
        base_token = saved_tokens.get(target_base) or ""
        items = [
            {"product": target_base, "offerToken": base_token, "keep": True},
            {
                "product": ULTRA_SKU,
                "offerToken": select_regular_offer(offers, ULTRA_SKU)["token"],
                "keep": False,
                "replaceFrom": GMAIL_SKU,
                "replacementMode": WITHOUT_PRORATION,
            },
        ]
    elif stage == STAGE_STRIP_BASE:
        ultra_token = saved_tokens.get(ULTRA_SKU) or ""
        items = [{"product": ULTRA_SKU, "offerToken": ultra_token, "keep": True}]
    else:
        raise ValueError("不支持的下单阶段：%s" % stage)

    message = {
        "action": "launch",
        "stage": stage,
        "baseSku": target_base,
        "oldToken": old_token,
        "items": items,
        "expectedProducts": [row["product"] for row in items],
    }
    return message


FRIDA_JS = r'''// Plan A：Billing 9.1.0 Item 级替换，不自动确认购买。
var dexLoader = null, ctxRef = null, clientRef = null;
var pdMap = {}, replacementParamsClass = null, billingReady = false, pending = [];
var KEEP_EXISTING = 6;
function L(value) { Java.classFactory.loader = value; }
function S(value) { send(value); }

function getActivity() {
  L(null);
  try {
    var AT = Java.use("android.app.ActivityThread");
    var Activity = Java.use("android.app.Activity");
    var activities = AT.currentActivityThread().mActivities.value;
    var iterator = activities.values().iterator();
    while (iterator.hasNext()) {
      var record = iterator.next();
      var field = record.getClass().getDeclaredField("activity");
      field.setAccessible(true);
      var activity = Java.cast(field.get(record), Activity);
      if (!activity.isFinishing() && !activity.isDestroyed()) return activity;
    }
  } catch (e) { S({ev: "error", where: "getActivity", message: String(e)}); }
  return null;
}

function queryProducts(products) {
  L(dexLoader);
  var Product = Java.use("com.android.billingclient.api.QueryProductDetailsParams$Product");
  var Params = Java.use("com.android.billingclient.api.QueryProductDetailsParams");
  var Listener = Java.use("com.android.billingclient.api.ProductDetailsResponseListener");
  var callback = Java.registerClass({
    name: "pa.Q" + Date.now(), implements: [Listener], methods: {
      onProductDetailsResponse: function(result, detailsOrResult, maybeList) {
        try {
          L(dexLoader);
          var list = maybeList || (detailsOrResult && detailsOrResult.getProductDetailsList
            ? detailsOrResult.getProductDetailsList() : detailsOrResult);
          var code = result.getResponseCode();
          if (code !== 0) {
            S({ev: "error", where: "queryProducts", code: code,
               message: String(result.getDebugMessage() || "")});
            return;
          }
          var PD = Java.use("com.android.billingclient.api.ProductDetails");
          var Offer = Java.use("com.android.billingclient.api.ProductDetails$SubscriptionOfferDetails");
          var Phase = Java.use("com.android.billingclient.api.ProductDetails$PricingPhase");
          var rows = [];
          pdMap = {};
          for (var i = 0; list && i < list.size(); i++) {
            var pd = Java.cast(list.get(i), PD);
            var productId = String(pd.getProductId());
            pdMap[productId] = pd;
            var offers = pd.getSubscriptionOfferDetails();
            if (!offers) continue;
            for (var j = 0; j < offers.size(); j++) {
              var offer = Java.cast(offers.get(j), Offer);
              var phaseList = offer.getPricingPhases().getPricingPhaseList();
              var phases = [];
              for (var k = 0; k < phaseList.size(); k++) {
                var phase = Java.cast(phaseList.get(k), Phase);
                phases.push({
                  micros: String(phase.getPriceAmountMicros()),
                  period: String(phase.getBillingPeriod()),
                  cycles: phase.getBillingCycleCount(),
                  formatted: String(phase.getFormattedPrice())
                });
              }
              rows.push({
                product: productId,
                id: String(offer.getOfferId()),
                token: String(offer.getOfferToken()),
                title: String(pd.getTitle()),
                phases: phases
              });
            }
          }
          S({ev: "offers", rows: rows});
        } catch (e) { S({ev: "error", where: "onProductDetails", message: String(e)}); }
      }
    }
  });
  var requested = Java.use("java.util.ArrayList").$new();
  for (var i = 0; i < products.length; i++) {
    requested.add(Product.newBuilder().setProductId(products[i]).setProductType("subs").build());
  }
  clientRef.queryProductDetailsAsync(Params.newBuilder().setProductList(requested).build(), callback.$new());
}

function launch(message) {
  S({ev: "launch_stage", detail: "begin"});
  L(dexLoader);
  if (!replacementParamsClass) throw new Error("Plan A 需要 Billing 9.1.0 Item 级替换 API");
  var PDP = Java.use("com.android.billingclient.api.BillingFlowParams$ProductDetailsParams");
  var BFP = Java.use("com.android.billingclient.api.BillingFlowParams");
  var list = Java.use("java.util.ArrayList").$new();
  for (var i = 0; i < message.items.length; i++) {
    var item = message.items[i];
    var pd = pdMap[item.product];
    if (!pd) throw new Error("ProductDetails 未加载：" + item.product);
    var builder = PDP.newBuilder().setProductDetails(pd);
    if (item.keep) {
      var kept = replacementParamsClass.newBuilder()
        .setOldProductId(item.product).setReplacementMode(KEEP_EXISTING).build();
      builder = builder.setSubscriptionProductReplacementParams(kept);
    } else {
      if (!item.offerToken) throw new Error("缺少 offerToken：" + item.product);
      builder = builder.setOfferToken(item.offerToken);
      if (item.replaceFrom) {
        var replacement = replacementParamsClass.newBuilder()
          .setOldProductId(item.replaceFrom).setReplacementMode(item.replacementMode).build();
        builder = builder.setSubscriptionProductReplacementParams(replacement);
      }
    }
    list.add(builder.build());
  }
  var flow = BFP.newBuilder().setProductDetailsParamsList(list);
  if (message.oldToken) {
    var SUP = Java.use("com.android.billingclient.api.BillingFlowParams$SubscriptionUpdateParams");
    var update = SUP.newBuilder().setOldPurchaseToken(message.oldToken);
    if (message.replacementMode) update = update.setSubscriptionReplacementMode(message.replacementMode);
    flow = flow.setSubscriptionUpdateParams(update.build());
  }
  S({ev: "launch_stage", detail: "params_built", items: message.items.length});
  var params = flow.build();
  var activity = getActivity();
  if (!activity) { S({ev: "error", where: "launch", message: "没有可用 Activity"}); return; }
  L(null);
  var Handler = Java.use("android.os.Handler"), Looper = Java.use("android.os.Looper");
  var Runnable = Java.use("java.lang.Runnable");
  var runner = Java.registerClass({
    name: "pa.R" + Date.now(), implements: [Runnable], methods: {
      run: function() {
        try {
          L(dexLoader);
          var Activity = Java.use("android.app.Activity");
          var result = clientRef.launchBillingFlow(Java.cast(activity, Activity), params);
          S({ev: "launched", stage: message.stage, code: result.getResponseCode(),
             message: String(result.getDebugMessage() || "")});
        } catch (e) { S({ev: "error", where: "launchBillingFlow", message: String(e)}); }
      }
    }
  });
  Handler.$new(Looper.getMainLooper()).post(runner.$new());
}

function queryPurchases() {
  L(dexLoader);
  var Params = Java.use("com.android.billingclient.api.QueryPurchasesParams");
  var Listener = Java.use("com.android.billingclient.api.PurchasesResponseListener");
  var callback = Java.registerClass({
    name: "pa.P" + Date.now(), implements: [Listener], methods: {
      onQueryPurchasesResponse: function(result, list) {
        try {
          var rows = [];
          var Purchase = Java.use("com.android.billingclient.api.Purchase");
          for (var i = 0; list && i < list.size(); i++) {
            var purchase = Java.cast(list.get(i), Purchase);
            var source = purchase.getProducts(), products = [];
            for (var j = 0; j < source.size(); j++) products.push(String(source.get(j)));
            var orderId = "";
            try { orderId = String(purchase.getOrderId() || ""); } catch (_) {}
            rows.push({
              products: products,
              purchaseToken: String(purchase.getPurchaseToken()),
              purchaseTime: Number(String(purchase.getPurchaseTime())),
              purchaseState: purchase.getPurchaseState(),
              acknowledged: purchase.isAcknowledged(),
              orderId: orderId
            });
          }
          S({ev: "purchases", code: result.getResponseCode(), rows: rows});
        } catch (e) { S({ev: "error", where: "queryPurchases", message: String(e)}); }
      }
    }
  });
  clientRef.queryPurchasesAsync(Params.newBuilder().setProductType("subs").build(), callback.$new());
}

function handle(message) {
  try {
    if (message.action === "query") queryProducts(message.products || []);
    else if (message.action === "launch") launch(message);
    else if (message.action === "verify") queryPurchases();
  } catch (e) { S({ev: "error", where: String(message.action || "command"), message: String(e)}); }
}

function commandHandler(message) {
  if (!billingReady) pending.push(message);
  else handle(message);
  recv("command", commandHandler);
}
recv("command", commandHandler);

function boot() {
  Java.perform(function() {
    try {
      L(null);
      ctxRef = Java.use("android.app.ActivityThread").currentApplication().getApplicationContext();
      var Dex = Java.use("dalvik.system.DexClassLoader");
      dexLoader = Dex.$new("/data/local/tmp/module_910.apk",
        ctxRef.getCodeCacheDir().getAbsolutePath(), null, ctxRef.getClassLoader());
      L(dexLoader);
      var BillingClient = Java.use("com.android.billingclient.api.BillingClient");
      var PurchaseListener = Java.use("com.android.billingclient.api.PurchasesUpdatedListener");
      var listener = Java.registerClass({
        name: "pa.L" + Date.now(), implements: [PurchaseListener], methods: {
          onPurchasesUpdated: function(result, purchases) {
            S({ev: "purchase_cb", code: result.getResponseCode(),
               message: String(result.getDebugMessage() || "")});
          }
        }
      });
      var builder = BillingClient.newBuilder(ctxRef).setListener(listener.$new());
      try {
        var Pending = Java.use("com.android.billingclient.api.PendingPurchasesParams");
        builder.enablePendingPurchases(Pending.newBuilder().enableOneTimeProducts().build());
      } catch (_) {
        try { builder.enablePendingPurchases(); } catch (_) {}
      }
      clientRef = builder.build();
      try {
        replacementParamsClass = Java.use("com.android.billingclient.api.BillingFlowParams$ProductDetailsParams$SubscriptionProductReplacementParams");
      } catch (_) { replacementParamsClass = null; }
      var StateListener = Java.use("com.android.billingclient.api.BillingClientStateListener");
      var stateListener = Java.registerClass({
        name: "pa.S" + Date.now(), implements: [StateListener], methods: {
          onBillingSetupFinished: function(result) {
            var code = result.getResponseCode();
            if (code !== 0) {
              S({ev: "error", where: "billingSetup", code: code,
                 message: String(result.getDebugMessage() || "")});
              return;
            }
            if (!replacementParamsClass) {
              S({ev: "error", where: "billingSetup", message: "未找到 Billing 9.1.0 Item 级替换 API"});
              return;
            }
            billingReady = true;
            S({ev: "ready"});
            for (var i = 0; i < pending.length; i++) handle(pending[i]);
            pending = [];
          },
          onBillingServiceDisconnected: function() { billingReady = false; S({ev: "disconnected"}); }
        }
      });
      clientRef.startConnection(stateListener.$new());
    } catch (e) { S({ev: "error", where: "boot", message: String(e)}); }
  });
}

var tries = 0;
var timer = setInterval(function() {
  try {
    L(null);
    var app = Java.use("android.app.ActivityThread").currentApplication();
    tries++;
    if (app || tries > 10) { clearInterval(timer); boot(); }
  } catch (_) {
    tries++;
    if (tries > 10) { clearInterval(timer); boot(); }
  }
}, 400);
setInterval(function() {}, 1000);
'''


def auto_stages():
    return [STAGE_INITIAL, STAGE_ADD_ULTRA, STAGE_STRIP_BASE]


def can_advance(launched, purchase):
    return bool(
        launched and launched.get("code") == 0 and purchase and purchase.get("purchaseToken")
    )


def select_stage_purchase(purchases, expected_products, previous_tokens=()):
    expected = set(expected_products)
    if isinstance(previous_tokens, str):
        previous_tokens = {previous_tokens}
    else:
        previous_tokens = set(previous_tokens)
    candidates = []
    for row in purchases:
        if row.get("purchaseState", 1) != 1:
            continue
        token = row.get("purchaseToken") or ""
        if not token or token in previous_tokens:
            continue
        if expected == set(row.get("products") or []):
            candidates.append(row)
    if not candidates:
        return None
    return max(candidates, key=lambda row: int(row.get("purchaseTime") or 0))


def select_deferred_strip_purchase(purchases, previous_token, base_sku=None):
    """接受仅 Ultra 新订单，或人工确认的到期移除基础档位方案变更。"""
    immediate = select_stage_purchase(purchases, {ULTRA_SKU}, previous_token)
    if immediate:
        return immediate
    for row in purchases:
        products = set(row.get("products") or [])
        if row.get("purchaseState", 1) != 1 or row.get("purchaseToken") != previous_token:
            continue
        if base_sku:
            matched = products == {base_sku, ULTRA_SKU}
        else:
            matched = ULTRA_SKU in products and len(products) == 2 and GMAIL_SKU not in products
        if matched:
            return row
    return None


def library_row_to_purchase(raw):
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    token = data.get("purchaseToken") or ""
    products = data.get("productIds") or []
    if not token or not products:
        return None
    return {
        "products": products,
        "purchaseToken": token,
        "purchaseTime": data.get("purchaseTime", 0),
        "purchaseState": 1 if data.get("purchaseState") == 0 else 0,
        "orderId": data.get("orderId", ""),
    }


def query_library_purchases(device):
    """直接读取 Play library.db，避开 Frida Purchase 回调的类加载/超时问题。"""
    remote = "/data/local/tmp/plan_a_library_live.db"
    local = Path("multiline-ultra-report/library-live.db")
    local.parent.mkdir(parents=True, exist_ok=True)
    device.sh(
        "shell",
        "cp /data/data/com.android.vending/databases/library.db %s 2>/dev/null; chmod 666 %s" % (
            remote, remote,
        ),
    )
    device.sh("pull", remote, str(local), check=True)
    import sqlite3
    con = sqlite3.connect(str(local))
    try:
        raw_rows = con.execute(
            "select inapp_purchase_data from ownership where doc_id like '%g1.%'"
        ).fetchall()
    finally:
        con.close()
    rows = [library_row_to_purchase(raw) for (raw,) in raw_rows]
    return [row for row in rows if row]


def products_for_query(stage, base_sku=None):
    if stage == STAGE_INITIAL:
        if base_sku:
            return [base_sku, GMAIL_SKU]
        return list(BASE_SKU_CANDIDATES) + [GMAIL_SKU]
    if stage == STAGE_ADD_ULTRA:
        return [base_sku or DEFAULT_BASE_SKU, ULTRA_SKU]
    if stage == STAGE_STRIP_BASE:
        return [ULTRA_SKU]
    if base_sku:
        return [base_sku, GMAIL_SKU, ULTRA_SKU]
    return list(BASE_SKU_CANDIDATES) + [GMAIL_SKU, ULTRA_SKU]


def validate_stage_state(stage, state, base_sku=None):
    if base_sku:
        validate_base_sku(base_sku)
    prerequisites = {
        STAGE_ADD_ULTRA: (STAGE_INITIAL, GMAIL_SKU),
        STAGE_STRIP_BASE: (STAGE_ADD_ULTRA, ULTRA_SKU),
    }
    if stage not in prerequisites:
        return
    previous_stage, companion_sku = prerequisites[stage]
    state_base = resolve_base_sku_from_state(state)
    if base_sku and state_base and base_sku != state_base:
        raise StateError(
            "指定的基础档位 %s 与状态中记录的 %s 不一致" % (base_sku, state_base)
        )
    target_base = base_sku or state_base
    if not target_base:
        raise StateError("状态中缺少基础存储档位信息；请先完成 %s" % previous_stage)
    expected_products = {target_base, companion_sku}
    allowed_stages = {previous_stage}
    if stage == STAGE_STRIP_BASE:
        allowed_stages.add(STAGE_STRIP_BASE)
    if state.get("last_stage") not in allowed_stages or set(state.get("products") or []) != expected_products:
        raise StateError(
            "状态与 %s 不匹配；请先完成 %s 并回查商品 %s" % (
                stage, previous_stage, sorted(expected_products),
            )
        )


def recover_prerequisite_state(stage, purchases, base_sku=None):
    """本地无状态文件时，从设备当前活跃订阅自动恢复前置阶段状态。"""
    prerequisites = {
        STAGE_ADD_ULTRA: (STAGE_INITIAL, GMAIL_SKU),
        STAGE_STRIP_BASE: (STAGE_ADD_ULTRA, ULTRA_SKU),
    }
    if stage not in prerequisites:
        return None
    if base_sku:
        validate_base_sku(base_sku)
    previous_stage, companion_sku = prerequisites[stage]
    candidates = []
    for row in purchases:
        if row.get("purchaseState", 1) != 1 or not row.get("purchaseToken"):
            continue
        products = list(row.get("products") or [])
        if len(products) != 2 or companion_sku not in products:
            continue
        others = [p for p in products if p != companion_sku]
        if len(others) != 1 or others[0] in (GMAIL_SKU, ULTRA_SKU):
            continue
        found_base = others[0]
        if base_sku and found_base != base_sku:
            continue
        candidates.append((row, found_base))
    if not candidates:
        return None
    purchase, found_base = max(candidates, key=lambda item: int(item[0].get("purchaseTime") or 0))
    recovered = StateStore.empty()
    recovered.update({
        "latest_token": purchase["purchaseToken"],
        "products": list(purchase.get("products") or []),
        "last_stage": previous_stage,
        "base_sku": found_base,
    })
    return recovered


class StageController:
    def __init__(self, bridge, store, confirm, verify_retries=1, retry_delay=0,
                 base_sku=None, select_base=None):
        self.bridge = bridge
        self.store = store
        self.confirm = confirm
        self.verify_retries = max(1, verify_retries)
        self.retry_delay = max(0, retry_delay)
        self.base_sku = base_sku or None
        self.select_base = select_base

    def _select_initial_base(self, offers):
        if self.select_base is not None:
            chosen = self.select_base(offers)
            if not chosen:
                raise UserAborted("未选择基础存储档位，流程停止")
            validate_base_sku(chosen)
            if not any(row.get("product") == chosen for row in offers):
                offers = self.bridge.query([chosen, GMAIL_SKU])
            return chosen, offers
        available = list_regular_base_offers(offers)
        return (available[0]["product"] if available else DEFAULT_BASE_SKU), offers

    def run(self, stage):
        state = self.store.load()
        if (
            stage in (STAGE_ADD_ULTRA, STAGE_STRIP_BASE)
            and not state.get("last_stage")
            and not state.get("latest_token")
        ):
            recovered = recover_prerequisite_state(stage, self.bridge.verify(), base_sku=self.base_sku)
            if recovered:
                state = recovered
                print(
                    "   [sync] 已从设备现有订阅恢复 %s 状态：base=%s, token=%s…" % (
                        state["last_stage"], state["base_sku"], state["latest_token"][:12],
                    ),
                    flush=True,
                )
        validate_stage_state(stage, state, base_sku=self.base_sku)
        if stage == STAGE_INITIAL:
            stage_base = self.base_sku
            offers = self.bridge.query(products_for_query(stage, base_sku=stage_base))
            if not stage_base:
                stage_base, offers = self._select_initial_base(offers)
        else:
            stage_base = resolve_stage_base_sku(stage, state, self.base_sku)
            offers = self.bridge.query(products_for_query(stage, base_sku=stage_base))
        message = build_launch_message(stage, offers, state, base_sku=stage_base)
        previous_tokens = {
            row.get("purchaseToken") for row in self.bridge.verify() if row.get("purchaseToken")
        }
        previous_tokens.add(message["oldToken"])
        launched = self.bridge.launch(message)
        if launched.get("code") != 0:
            raise StateError("拉起收银台失败：%s" % launched.get("message", launched))
        if not self.confirm(message):
            raise UserAborted("未确认购买，流程停止")

        purchase = None
        for attempt in range(self.verify_retries):
            if self.verify_retries > 1:
                print("   [verify] 第 %d/%d 次回查订单…" % (attempt + 1, self.verify_retries), flush=True)
            if stage == STAGE_STRIP_BASE:
                purchase = select_deferred_strip_purchase(
                    self.bridge.verify(), message["oldToken"], base_sku=stage_base,
                )
            else:
                purchase = select_stage_purchase(
                    self.bridge.verify(), message["expectedProducts"], previous_tokens,
                )
            if purchase or attempt + 1 >= self.verify_retries:
                break
            time.sleep(self.retry_delay)
        if not can_advance(launched, purchase):
            raise StateError("没有回查到本阶段商品完全匹配的新订单；不继续下一阶段")

        offer_tokens = {row["product"]: row["offerToken"] for row in message["items"]}
        self.store.record(purchase, offer_tokens, stage, base_sku=stage_base)
        return purchase

    def run_auto(self):
        return [self.run(stage) for stage in auto_stages()]


def ensure_billing_module(device_module, remote_path, local_source):
    """Billing 9.1.0 必须从明确的本地 APK 推送，禁止回退旧版。"""
    if not local_source:
        raise StateError("必须提供 Billing 9.1.0 本地 APK")
    source = Path(local_source)
    if not source.is_file():
        raise StateError("Billing 模块本地文件不存在：%s" % source)
    device_module.sh("push", str(source), remote_path, timeout=120, check=True)


class FridaBridge:
    def __init__(self, timeout=90, frida_port=27042, billing_module=DEFAULT_BILLING_MODULE,
                 billing_module_source=DEFAULT_BILLING_MODULE_SOURCE):
        self.timeout = timeout
        self.frida_port = frida_port
        self.billing_module = billing_module
        self.billing_module_source = billing_module_source
        self.events = {}
        self.payloads = {}
        self.session = None
        self.script = None
        self.device = None

    def __enter__(self):
        import frida
        import plan_a_device as device

        self.device = device
        device.ADB = device.find_adb()
        device.pick_device()
        device.ensure_root()
        device.ensure_network()
        device.stop_frida_server()
        device.ensure_vending()
        pid = device.launch_app()
        if not pid:
            raise StateError("Google One 进程启动失败")
        try:
            device.ensure_frida_server(self.frida_port)
            ensure_billing_module(device, self.billing_module, self.billing_module_source)
            device.sh("forward", "tcp:%d" % self.frida_port, "tcp:%d" % self.frida_port)
            remote = frida.get_device_manager().add_remote_device("127.0.0.1:%d" % self.frida_port)
            self.session = remote.attach(pid)
            source = FRIDA_JS.replace(DEFAULT_BILLING_MODULE, self.billing_module)
            self.script = self.session.create_script(source)
            self.script.on("message", self._on_message)
            self.script.load()
            self._wait("ready")
            return self
        except Exception:
            device.stop_frida_server()
            raise

    def __exit__(self, exc_type, exc_value, traceback):
        if self.script:
            try:
                self.script.unload()
            except Exception:
                pass
        if self.session:
            try:
                self.session.detach()
            except Exception:
                pass
        if self.device:
            try:
                self.device.stop_frida_server()
            except Exception:
                pass

    def _on_message(self, message, _data):
        if message.get("type") != "send":
            payload = {"ev": "error", "where": "frida", "message": str(message)}
        else:
            payload = message.get("payload") or {}
        event = payload.get("ev", "")
        if not event:
            return
        if event == "launch_stage":
            print("   [launch] %s" % payload, flush=True)
        self.payloads[event] = payload
        if event in self.events:
            self.events[event].set()
        if event == "error":
            for waiter in self.events.values():
                waiter.set()

    def _wait(self, event):
        if event not in self.payloads and "error" not in self.payloads:
            waiter = self.events.setdefault(event, threading.Event())
            if not waiter.wait(self.timeout):
                raise StateError("等待 Frida 事件超时：%s" % event)
        if "error" in self.payloads:
            error = self.payloads.pop("error")
            raise StateError("%s：%s" % (error.get("where", "Frida"), error.get("message", error)))
        return self.payloads.get(event) or {}

    def query(self, products):
        print("   [host] query %s" % products, flush=True)
        self.events.setdefault("offers", threading.Event()).clear()
        self.payloads.pop("offers", None)
        self.payloads.pop("error", None)
        self.script.post({"type": "command", "action": "query", "products": products})
        rows = list(self._wait("offers").get("rows") or [])
        print("   [host] offers=%d" % len(rows), flush=True)
        return rows

    def launch(self, message):
        print("   [host] launch %s" % message.get("stage"), flush=True)
        self.events.setdefault("launched", threading.Event()).clear()
        self.payloads.pop("launched", None)
        self.payloads.pop("error", None)
        self.script.post({"type": "command", **message})
        return self._wait("launched")

    def verify(self):
        if not self.device:
            raise StateError("设备连接尚未建立")
        return query_library_purchases(self.device)


def print_offers(rows):
    for row in rows:
        phases = " → ".join(
            "%s/%s" % (phase.get("formatted"), phase.get("period"))
            for phase in row.get("phases", [])
        )
        print("%s | %s | %s" % (row.get("product"), row.get("id"), phases))


def print_purchases(rows):
    if not rows:
        print("没有查询到活跃订阅。")
    for row in sorted(rows, key=lambda item: int(item.get("purchaseTime") or 0), reverse=True):
        token = row.get("purchaseToken") or ""
        print("products=%s | token=%s… | time=%s | state=%s" % (
            ",".join(row.get("products") or []), token[:12], row.get("purchaseTime"), row.get("purchaseState"),
        ))


def manual_confirm(message):
    base_label = message.get("baseSku") or "基础存储套餐"
    print("\n阶段：%s" % message["stage"])
    for row in message["items"]:
        print("  %s %s" % ("[保留]" if row["keep"] else "[新增/替换]", row["product"]))
    if message["stage"] == STAGE_INITIAL:
        print("第 1 步：请核对 %s 与 Gmail Add On 的今日应付、各自优惠和后续总价。" % base_label)
    elif message["stage"] == STAGE_ADD_ULTRA:
        print("第 2 步：请核对保留 %s、替换 Gmail Add On 为 Ultra，以及 Ultra 立即生效、今日合计、首次合单扣款日期与后续总价。" % base_label)
    elif message["stage"] == STAGE_STRIP_BASE:
        print("第 3 步：请核对移除 %s 后只保留 Ultra，以及今日合计、后续价格和生效日期。完成后到 Play 订阅页核对下次付款仅 Ultra；当前周期可能仍显示组合方案。" % base_label)
    else:
        raise StateError("未知确认阶段：%s" % message["stage"])
    print("脚本不会点击订阅。完成购买且结果正确后，输入 y 回查；其他输入均停止。")
    try:
        return input("确认回查？[y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Plan A：基础存储+Gmail → 基础存储+AI Ultra → AI Ultra（手动确认）"
    )
    parser.add_argument("--stage", default=STAGE_INSPECT,
                        choices=[STAGE_INSPECT, STAGE_INITIAL, STAGE_ADD_ULTRA, STAGE_STRIP_BASE, STAGE_AUTO])
    parser.add_argument("--state", default=DEFAULT_STATE_PATH, help="本地订单状态 JSON")
    parser.add_argument("--base-sku", default="",
                        help="指定基础存储 SKU（如 g1.30gb、g1.100gb、g1.200gb、g1.2tb）；留空则在查询可用档位后交互选择")
    parser.add_argument("--timeout", type=int, default=90, help="每个 Frida 事件的等待秒数")
    parser.add_argument("--frida-port", type=int, default=27042, help="本机转发后的 Frida 端口")
    parser.add_argument("--billing-module", default=DEFAULT_BILLING_MODULE,
                        help="设备上的 Billing 9.1.0 模块路径")
    parser.add_argument("--billing-module-source", default=DEFAULT_BILLING_MODULE_SOURCE,
                        help="本地 Billing 9.1.0 APK")
    return parser.parse_args(argv)


def configure_console():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None):
    configure_console()
    args = parse_args(argv)
    base_sku = args.base_sku.strip() or None
    store = StateStore(args.state)
    try:
        if base_sku:
            validate_base_sku(base_sku)
        with FridaBridge(timeout=args.timeout, frida_port=args.frida_port,
                         billing_module=args.billing_module,
                         billing_module_source=args.billing_module_source) as bridge:
            if args.stage == STAGE_INSPECT:
                print("=== ProductDetails / Offers ===")
                print_offers(bridge.query(products_for_query(STAGE_INSPECT, base_sku=base_sku)))
                print("\n=== Purchases ===")
                print_purchases(bridge.verify())
                return 0
            controller = StageController(
                bridge, store, manual_confirm, verify_retries=6, retry_delay=5,
                base_sku=base_sku, select_base=prompt_base_sku,
            )
            if args.stage == STAGE_AUTO:
                controller.run_auto()
            else:
                controller.run(args.stage)
            print("本阶段已回查并保存。状态文件：%s" % store.path.resolve())
            return 0
    except UserAborted as exc:
        print("已停止：%s" % exc)
        return 2
    except (OfferSelectionError, StateError, RuntimeError) as exc:
        print("错误：%s" % exc)
        return 1
    except KeyboardInterrupt:
        print("用户中断。")
        return 130


if __name__ == "__main__":
    sys.exit(main())
