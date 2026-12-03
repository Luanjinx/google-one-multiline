import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import multiline_ultra as mu

BASE = "g1.30gb"
GMAIL = "g1.workspace_addon"
ULTRA = "g1.ai.pro"


def phase(micros, period="P1M"):
    return {"micros": str(micros), "period": period, "cycles": 1, "formatted": str(micros)}


def offer(product, offer_id, token, phases):
    return {"product": product, "id": offer_id, "token": token, "phases": phases}


def purchase(products, token, when=100):
    return {
        "products": list(products),
        "purchaseToken": token,
        "purchaseTime": when,
        "purchaseState": 1,
    }


def state_for(stage, products, token):
    state = mu.StateStore.empty()
    state.update({
        "last_stage": stage,
        "products": list(products),
        "latest_token": token,
        "offer_tokens": {BASE: "base-offer", GMAIL: "gmail-offer", ULTRA: "ultra-offer"},
    })
    return state


def build_message(stage, offers, state):
    try:
        return mu.build_launch_message(stage, offers, state)
    except (TypeError, mu.OfferSelectionError) as exc:
        raise AssertionError("build_launch_message rejected the fixed Plan A input: %s" % exc) from exc


class FakeBridge:
    def __init__(self, offers, extra_offers=None):
        self.offers = list(offers)
        self.extra_offers = list(extra_offers or [])
        self.stages = []
        self.queries = []
        self.messages = []

    def query(self, products):
        requested = list(products)
        self.queries.append(requested)
        pool = self.offers + self.extra_offers
        return [row for row in pool if row.get("product") in requested]

    def launch(self, message):
        self.stages.append(message["stage"])
        self.messages.append(message)
        return {"code": 0, "message": ""}

    def verify(self):
        if not self.stages:
            return []
        last = self.messages[-1]
        base = last.get("baseSku") or BASE
        shapes = {
            mu.STAGE_INITIAL: ([base, GMAIL], "p0"),
            mu.STAGE_ADD_ULTRA: ([base, ULTRA], "p1"),
            mu.STAGE_STRIP_BASE: ([ULTRA], "p2"),
        }
        products, token = shapes[last["stage"]]
        return [purchase(products, token, 100 + len(self.stages))]


class FakeDevice:
    MODULE_REMOTE = "/data/local/tmp/module_910.apk"

    def __init__(self):
        self.default_installs = 0
        self.pushes = []

    def ensure_module_apk(self):
        self.default_installs += 1

    def sh(self, *args, **kwargs):
        self.pushes.append((args, kwargs))
        return ""


class PlanATests(unittest.TestCase):
    def setUp(self):
        self.offers = [
            offer(BASE, "regular", "base-regular", [phase(13000)]),
            offer(GMAIL, "regular", "gmail-regular", [phase(29000)]),
            offer(ULTRA, "regular", "ultra-regular", [phase(3200000)]),
        ]

    def test_initial_builds_30gb_and_gmail_order(self):
        message = build_message(mu.STAGE_INITIAL, self.offers, mu.StateStore.empty())
        self.assertEqual(message["oldToken"], "")
        self.assertEqual(message["items"], [
            {"product": BASE, "offerToken": "base-regular", "keep": False},
            {"product": GMAIL, "offerToken": "gmail-regular", "keep": False},
        ])
        self.assertEqual(message["expectedProducts"], [BASE, GMAIL])

    def test_add_ultra_keeps_30gb_and_replaces_gmail(self):
        state = state_for(mu.STAGE_INITIAL, [BASE, GMAIL], "p0")
        message = build_message(mu.STAGE_ADD_ULTRA, self.offers, state)
        self.assertEqual(message["oldToken"], "p0")
        self.assertEqual(message["items"], [
            {"product": BASE, "offerToken": "base-offer", "keep": True},
            {"product": ULTRA, "offerToken": "ultra-regular", "keep": False,
             "replaceFrom": GMAIL, "replacementMode": 3},
        ])
        self.assertNotIn("replacementMode", message)

    def test_strip_base_and_auto_leave_only_ultra(self):
        state = state_for(mu.STAGE_ADD_ULTRA, [BASE, ULTRA], "p1")
        message = build_message(mu.STAGE_STRIP_BASE, self.offers, state)
        self.assertEqual(message["oldToken"], "p1")
        self.assertEqual(message["items"], [
            {"product": ULTRA, "offerToken": "ultra-offer", "keep": True},
        ])
        self.assertNotIn("replacementMode", message)
        self.assertEqual(message["expectedProducts"], [ULTRA])
        self.assertEqual(
            mu.auto_stages(),
            [mu.STAGE_INITIAL, mu.STAGE_ADD_ULTRA, mu.STAGE_STRIP_BASE],
        )

    def test_invalid_resume_state_stops_before_query(self):
        bridge = FakeBridge(self.offers)
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            store.save(state_for(mu.STAGE_INITIAL, [BASE, GMAIL], "p0"))
            try:
                controller = mu.StageController(bridge, store, confirm=lambda _message: True)
            except TypeError as exc:
                self.fail("StageController must use the fixed Plan A signature: %s" % exc)
            with self.assertRaises(mu.StateError):
                controller.run(mu.STAGE_STRIP_BASE)
            self.assertEqual(bridge.queries, [])
            self.assertEqual(bridge.stages, [])

    def test_purchase_must_be_new_and_exact_shape(self):
        combined = purchase([BASE, ULTRA], "p1", 200)
        ultra_only = purchase([ULTRA], "p2", 300)
        existing_initial = purchase([BASE, GMAIL], "existing", 100)
        self.assertIsNone(mu.select_stage_purchase([combined], {ULTRA}, "p0"))
        self.assertIsNone(mu.select_stage_purchase(
            [existing_initial], {BASE, GMAIL}, {"existing"},
        ))
        self.assertEqual(
            mu.select_stage_purchase([combined, ultra_only], {ULTRA}, "p1")["purchaseToken"],
            "p2",
        )
        deferred = getattr(mu, "select_deferred_strip_purchase", None)
        self.assertIsNotNone(deferred, "deferred strip-base must accept a confirmed plan change")
        self.assertEqual(deferred([combined], "p1")["purchaseToken"], "p1")
        self.assertEqual(deferred([ultra_only], "p1")["purchaseToken"], "p2")

    def test_library_json_maps_products_and_purchased_state(self):
        parser = getattr(mu, "library_row_to_purchase", None)
        self.assertIsNotNone(parser, "library JSON parser must exist")
        raw = json.dumps({
            "productIds": [BASE, ULTRA],
            "purchaseToken": "db-token",
            "purchaseTime": 123456,
            "purchaseState": 0,
            "orderId": "SOP.test",
        })
        self.assertEqual(parser(raw), {
            "products": [BASE, ULTRA],
            "purchaseToken": "db-token",
            "purchaseTime": 123456,
            "purchaseState": 1,
            "orderId": "SOP.test",
        })

    def test_frida_event_arriving_before_wait_is_not_lost(self):
        bridge = mu.FridaBridge(timeout=0)
        bridge._on_message({"type": "send", "payload": {"ev": "ready"}}, None)
        try:
            payload = bridge._wait("ready")
        except mu.StateError as exc:
            self.fail("an event received before _wait must not time out: %s" % exc)
        self.assertEqual(payload["ev"], "ready")

    def test_controller_runs_three_stages_and_saves_latest_token(self):
        bridge = FakeBridge(self.offers)
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            try:
                controller = mu.StageController(bridge, store, confirm=lambda _message: True)
            except TypeError as exc:
                self.fail("StageController must use the fixed Plan A signature: %s" % exc)
            controller.run_auto()
            self.assertEqual(
                bridge.stages,
                [mu.STAGE_INITIAL, mu.STAGE_ADD_ULTRA, mu.STAGE_STRIP_BASE],
            )
            state = store.load()
            self.assertEqual(state["latest_token"], "p2")
            self.assertEqual(state["products"], [ULTRA])
            self.assertEqual(len(state["history"]), 3)

    def test_billing_module_requires_local_apk_and_pushes_it(self):
        device = FakeDevice()
        with self.assertRaises(mu.StateError):
            mu.ensure_billing_module(device, device.MODULE_REMOTE, "")
        self.assertEqual(device.default_installs, 0)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "module_910.apk"
            source.write_bytes(b"apk")
            mu.ensure_billing_module(device, device.MODULE_REMOTE, str(source))
            self.assertEqual(device.pushes, [
                (("push", str(source), device.MODULE_REMOTE), {"timeout": 120, "check": True}),
            ])
        with self.assertRaises(mu.StateError):
            mu.ensure_billing_module(device, device.MODULE_REMOTE, "missing.apk")

    def test_manual_confirm_covers_all_plan_a_stages(self):
        expected = {
            mu.STAGE_INITIAL: ("g1.100gb", "今日应付", "后续总价"),
            mu.STAGE_ADD_ULTRA: ("保留 g1.100gb", "替换 Gmail", "Ultra 立即生效", "首次合单扣款日期"),
            mu.STAGE_STRIP_BASE: ("移除 g1.100gb", "只保留 Ultra"),
        }
        for stage, phrases in expected.items():
            with self.subTest(stage=stage):
                message = {"stage": stage, "baseSku": "g1.100gb", "items": []}
                output = io.StringIO()
                with patch("builtins.input", return_value="n"):
                    with redirect_stdout(output):
                        confirmed = mu.manual_confirm(message)
                self.assertFalse(confirmed)
                for phrase in phrases:
                    self.assertIn(phrase, output.getvalue())
                self.assertNotIn("每项 $0 试用", output.getvalue())

    def test_non_30gb_base_sku_runs_full_three_stages_and_persists_base(self):
        offers = [
            offer("g1.100gb", "regular", "100gb-regular", [phase(1990000)]),
            offer("g1.200gb", "regular", "200gb-regular", [phase(2990000)]),
            offer(GMAIL, "regular", "gmail-regular", [phase(2000000)]),
            offer(ULTRA, "regular", "ultra-regular", [phase(199990000)]),
        ]
        bridge = FakeBridge(offers)
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            controller = mu.StageController(
                bridge, store, confirm=lambda _message: True,
                select_base=lambda _offers: "g1.200gb",
            )
            controller.run_auto()
            self.assertEqual(bridge.queries[0], list(mu.BASE_SKU_CANDIDATES) + [GMAIL])
            self.assertEqual(bridge.queries[1], ["g1.200gb", ULTRA])
            self.assertEqual(bridge.queries[2], [ULTRA])
            self.assertEqual(bridge.messages[0]["expectedProducts"], ["g1.200gb", GMAIL])
            self.assertEqual(bridge.messages[1]["items"][0], {
                "product": "g1.200gb", "offerToken": "200gb-regular", "keep": True,
            })
            state = store.load()
            self.assertEqual(state["base_sku"], "g1.200gb")
            self.assertEqual(state["latest_token"], "p2")
            self.assertEqual(state["products"], [ULTRA])

    def test_custom_base_sku_input_triggers_requery_for_pdmap(self):
        offers = [
            offer("g1.100gb", "regular", "100gb-regular", [phase(1990000)]),
            offer(GMAIL, "regular", "gmail-regular", [phase(2000000)]),
        ]
        extra = [offer("g1.50gb", "regular", "50gb-regular", [phase(1200000)])]
        bridge = FakeBridge(offers, extra_offers=extra)
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            controller = mu.StageController(
                bridge, store, confirm=lambda _message: True,
                select_base=lambda _offers: "g1.50gb",
            )
            controller.run(mu.STAGE_INITIAL)
            self.assertEqual(bridge.queries, [
                list(mu.BASE_SKU_CANDIDATES) + [GMAIL],
                ["g1.50gb", GMAIL],
            ])
            self.assertEqual(store.load()["base_sku"], "g1.50gb")

    def test_prompt_base_sku_lists_sorted_options_and_accepts_selection(self):
        offers = [
            offer("g1.2tb", "regular", "2tb-token", [phase(9990000)]),
            offer("g1.100gb", "yearly", "100gb-y", [phase(19990000, "P1Y")]),
            offer("g1.100gb", "regular", "100gb-token", [phase(1990000)]),
            offer("g1.200gb", "regular", "200gb-token", [phase(2990000)]),
            offer(GMAIL, "regular", "gmail-token", [phase(2000000)]),
        ]
        available = mu.list_regular_base_offers(offers)
        self.assertEqual([row["product"] for row in available], ["g1.100gb", "g1.200gb", "g1.2tb"])

        with patch("builtins.input", return_value=""), redirect_stdout(io.StringIO()):
            self.assertEqual(mu.prompt_base_sku(offers), "g1.100gb")
        with patch("builtins.input", return_value="2"), redirect_stdout(io.StringIO()):
            self.assertEqual(mu.prompt_base_sku(offers), "g1.200gb")
        with patch("builtins.input", return_value="g1.50gb"), redirect_stdout(io.StringIO()):
            self.assertEqual(mu.prompt_base_sku(offers), "g1.50gb")
        with patch("builtins.input", return_value="q"), redirect_stdout(io.StringIO()):
            self.assertEqual(mu.prompt_base_sku(offers), "")

    def test_legacy_state_without_base_sku_and_conflict_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.json"
            path.write_text(json.dumps({
                "version": 1,
                "latest_token": "p0",
                "products": ["g1.100gb", GMAIL],
                "offer_tokens": {"g1.100gb": "100gb-offer", GMAIL: "gmail-offer"},
                "last_stage": mu.STAGE_INITIAL,
                "history": [],
            }), encoding="utf-8")
            store = mu.StateStore(path)
            loaded = store.load()
            self.assertEqual(mu.resolve_base_sku_from_state(loaded), "g1.100gb")
            mu.validate_stage_state(mu.STAGE_ADD_ULTRA, loaded)
            with self.assertRaises(mu.StateError):
                mu.validate_stage_state(mu.STAGE_ADD_ULTRA, loaded, base_sku="g1.200gb")
            with self.assertRaises(mu.StateError):
                mu.validate_stage_state(mu.STAGE_INITIAL, loaded, base_sku=GMAIL)

        deferred_100gb = purchase(["g1.100gb", ULTRA], "p1", 200)
        self.assertEqual(
            mu.select_deferred_strip_purchase([deferred_100gb], "p1", base_sku="g1.100gb")["purchaseToken"],
            "p1",
        )
        self.assertIsNone(
            mu.select_deferred_strip_purchase([deferred_100gb], "p1", base_sku="g1.200gb")
        )

    def test_adb_subprocesses_detach_stdin(self):
        import subprocess
        import plan_a_device as device

        recorded = []

        class FakeProc:
            def poll(self):
                return None

            def terminate(self):
                pass

            def wait(self, timeout=None):
                pass

        def fake_popen(cmd, **kwargs):
            recorded.append(("Popen", cmd, kwargs))
            return FakeProc()

        def fake_sh(*args, **kwargs):
            if args and "ss -ltnp" in args[-1]:
                return "LISTEN 0 128 0.0.0.0:27042"
            if args and args[0] == "shell" and "ls " in args[1]:
                return "/data/local/tmp/frida-server-16.0.0"
            return ""

        fake_frida = type("FakeFrida", (), {"__version__": "16.0.0"})()
        with patch.object(device, "ADB", "adb"), \
             patch.object(device, "SERIAL", "dev1"), \
             patch.object(device, "stop_frida_server"), \
             patch.object(device, "sh", side_effect=fake_sh), \
             patch.object(device.subprocess, "Popen", side_effect=fake_popen), \
             patch.dict("sys.modules", {"frida": fake_frida}), \
             redirect_stdout(io.StringIO()):
            device.ensure_frida_server(27042)

        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0][2].get("stdin"), subprocess.DEVNULL)

    def test_add_ultra_can_start_directly_from_existing_device_subscription(self):
        offers = [
            offer("g1.100gb", "regular", "100gb-regular", [phase(2790000)]),
            offer(ULTRA, "regular", "ultra-regular", [phase(199990000)]),
        ]

        class ExistingSubBridge(FakeBridge):
            def verify(self):
                if not self.stages:
                    return [purchase(["g1.100gb", GMAIL], "existing-p0", 100)]
                return super().verify()

        bridge = ExistingSubBridge(offers)
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            controller = mu.StageController(bridge, store, confirm=lambda _message: True)
            with redirect_stdout(io.StringIO()):
                controller.run(mu.STAGE_ADD_ULTRA)
            self.assertEqual(bridge.queries, [["g1.100gb", ULTRA]])
            self.assertEqual(bridge.messages[0]["oldToken"], "existing-p0")
            self.assertEqual(bridge.messages[0]["items"], [
                {"product": "g1.100gb", "offerToken": "", "keep": True},
                {
                    "product": ULTRA,
                    "offerToken": "ultra-regular",
                    "keep": False,
                    "replaceFrom": GMAIL,
                    "replacementMode": mu.WITHOUT_PRORATION,
                },
            ])
            state = store.load()
            self.assertEqual(state["last_stage"], mu.STAGE_ADD_ULTRA)
            self.assertEqual(state["base_sku"], "g1.100gb")
            self.assertEqual(state["latest_token"], "p1")

    def test_strip_base_can_start_directly_from_existing_device_subscription(self):
        offers = [
            offer(ULTRA, "regular", "ultra-regular", [phase(199990000)]),
        ]

        class ExistingUltraBridge(FakeBridge):
            def verify(self):
                if not self.stages:
                    return [purchase(["g1.100gb", ULTRA], "existing-p1", 200)]
                return super().verify()

        bridge = ExistingUltraBridge(offers)
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            controller = mu.StageController(bridge, store, confirm=lambda _message: True)
            with redirect_stdout(io.StringIO()):
                controller.run(mu.STAGE_STRIP_BASE)
            self.assertEqual(bridge.queries, [[ULTRA]])
            self.assertEqual(bridge.messages[0]["oldToken"], "existing-p1")
            self.assertEqual(bridge.messages[0]["items"], [
                {"product": ULTRA, "offerToken": "", "keep": True},
            ])
            self.assertNotIn("replacementMode", bridge.messages[0])
            state = store.load()
            self.assertEqual(state["last_stage"], mu.STAGE_STRIP_BASE)
            self.assertEqual(state["base_sku"], "g1.100gb")
            self.assertEqual(state["latest_token"], "p2")

    def test_strip_base_allows_retry_when_base_is_still_present(self):
        deferred_state = state_for(mu.STAGE_STRIP_BASE, ["g1.100gb", ULTRA], "p1")
        deferred_state["base_sku"] = "g1.100gb"
        mu.validate_stage_state(mu.STAGE_STRIP_BASE, deferred_state)

        done_state = state_for(mu.STAGE_STRIP_BASE, [ULTRA], "p2")
        done_state["base_sku"] = "g1.100gb"
        with self.assertRaises(mu.StateError):
            mu.validate_stage_state(mu.STAGE_STRIP_BASE, done_state)


if __name__ == "__main__":
    unittest.main()
