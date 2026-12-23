"""Drive the same exported plugin API as the v8 host with synthetic candidates."""
import base64
import ctypes as c
import json
import os
import pathlib
import tempfile
import time
import unittest

HERE = pathlib.Path(__file__).resolve().parent


class Buffer(c.Structure):
    _fields_ = [("ptr", c.c_void_p), ("length", c.c_size_t)]


class Host(c.Structure):
    _fields_ = [("abi_version", c.c_uint32), ("context", c.c_void_p),
                ("call", c.c_void_p), ("free", c.c_void_p)]


class Plugin(c.Structure):
    _fields_ = [
        ("abi_version", c.c_uint32),
        ("call", c.CFUNCTYPE(c.c_int, c.c_char_p, c.c_char_p, c.c_size_t, c.POINTER(Buffer))),
        ("free", c.CFUNCTYPE(None, c.c_void_p, c.c_size_t)),
        ("shutdown", c.CFUNCTYPE(None)),
    ]


class RoutingTest(unittest.TestCase):
    def setUp(self):
        self.lib = c.CDLL(str(HERE / "poolpilot-tier.dylib"))
        self.lib.cliproxy_plugin_init.argtypes = [c.POINTER(Host), c.POINTER(Plugin)]
        self.lib.cliproxy_plugin_init.restype = c.c_int
        self.plugin = Plugin()
        self.assertEqual(self.lib.cliproxy_plugin_init(c.byref(Host(1)), c.byref(self.plugin)), 0)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.plugin.shutdown)
        self.policy = pathlib.Path(self.directory.name) / "policy.json"
        self.policy.write_text('{"ultrafast_auth_id":"reserve-special"}')
        encoded = base64.b64encode(f"enabled: true\npolicy_path: {self.policy}\n".encode()).decode()
        self.registration = self.call("plugin.register", {"config_yaml": encoded})

    def call(self, method, request):
        raw = json.dumps(request).encode()
        output = Buffer()
        self.assertEqual(self.plugin.call(method.encode(), raw, len(raw), c.byref(output)), 0)
        try:
            response = json.loads(c.string_at(output.ptr, output.length))
        finally:
            self.plugin.free(output.ptr, output.length)
        if response["ok"]:
            return response["result"]
        self.assertEqual(response["error"]["code"], "poolpilot_tier_unavailable")
        self.assertEqual(response["error"]["http_status"], 409)
        return {"reject": True}

    def select(self, tier, candidates, model=None):
        return self.call("scheduler.pick", {
            **({"Model": model} if model else {}),
            "Options": {"Metadata": {"service_tier": tier}},
            "Candidates": [
                {"ID": name, "Provider": provider, "Priority": priority, "Status": "active"}
                for name, provider, priority in candidates
            ],
        })

    def intercept(self, body_tier, selected, initial_tier="auto", to_format="codex", model=None,
                  request_model=None, body_extra=None, omit_body=False):
        request = {
            "ToFormat": to_format,
            "Metadata": {"service_tier": initial_tier, "selected_auth_id": selected},
        }
        if request_model is not None:
            request["Model"] = request_model
        if not omit_body:
            body = {} if body_tier is None else {"service_tier": body_tier}
            if model is not None:
                body["model"] = model
            if body_extra:
                body.update(body_extra)
            request["Body"] = base64.b64encode(json.dumps(body).encode()).decode()
        return self.call("request.intercept_after", request)

    def test_uses_native_strategy_for_standard_and_fast_without_policy(self):
        self.assertTrue(self.registration["capabilities"]["scheduler_across_priorities"])
        self.assertTrue(self.registration["capabilities"]["request_interceptor"])
        for tier in ["auto", "default", "standard", "priority", "fast"]:
            self.assertEqual(self.select(tier, [("ordinary", "codex", 0)]), {"handled": False})

    def body(self, result):
        return json.loads(base64.b64decode(result["Body"]))

    def test_fast_policy_does_not_authorize_ultrafast_or_bypass_priority(self):
        self.policy.write_text(json.dumps({
            "ultrafast_auth_id": "reserve-special",
            "fast_auth_ids": ["reserve-special", "ordinary"],
        }))
        candidates = [("ordinary", "codex", 0), ("reserve-special", "codex", -100)]
        self.assertEqual(self.select("fast", candidates)["auth_id"], "ordinary")
        self.assertEqual(self.select("ultrafast", candidates)["auth_id"], "reserve-special")
        self.policy.write_text('{"fast_auth_ids":[]}')
        self.assertTrue(self.select("fast", candidates)["reject"])
        self.assertTrue(self.select("ultrafast", candidates)["reject"])

    def test_ultrafast_goes_only_to_credentials_entitled_for_the_model(self):
        # A Pro seat whose catalog offers Ultrafast for gpt-6.2-sol only, ranked below the Pro Max seat.
        self.policy.write_text(json.dumps({"ultrafast_auth_ids": ["promax", "pro"],
                                           "ultrafast_models": {"pro": ["gpt-6.2-sol"]}}))
        both = [("business", "codex", 0), ("pro", "codex", -100)]
        self.assertEqual(self.select("ultrafast", both, "gpt-6.2-sol")["auth_id"], "pro")
        self.assertEqual(self.select("ultrafast", both, "GPT-6.2-sol(high)")["auth_id"], "pro")
        # Not entitled for this model: falls back to Fast on the native pick instead of a silent Standard.
        self.assertEqual(self.select("ultrafast", both, "gpt-6.1-sol"), {"handled": False})
        self.assertEqual(self.select("ultrafast", both + [("promax", "codex", 0)], "gpt-6.1-sol")["auth_id"], "promax")
        self.assertEqual(self.select("ultrafast", both), {"auth_id": "pro", "handled": True})
        self.assertEqual(self.intercept("ultrafast", "pro", model="gpt-6.2-sol"), {})
        self.assertEqual(self.body(self.intercept("ultrafast", "pro", model="gpt-6.1-sol")),
                         {"model": "gpt-6.1-sol", "service_tier": "priority"})
        self.assertEqual(self.intercept("ultrafast", "promax", model="gpt-6.1-sol"), {})
        self.policy.write_text(json.dumps({"ultrafast_auth_ids": ["pro"], "ultrafast_fallback": False,
                                           "ultrafast_models": {"pro": ["gpt-6.2-sol"]}}))
        self.assertTrue(self.select("ultrafast", both, "gpt-6.1-sol")["reject"])
        self.assertEqual(self.intercept("ultrafast", "pro", model="gpt-6.1-sol")["StatusCode"], 409)

    def test_missing_policy_fails_closed_for_ultrafast(self):
        self.policy.unlink()
        self.assertTrue(self.select("ultrafast", [("reserve-special", "codex", -100)])["reject"])
        self.assertTrue(self.intercept("ultrafast", "reserve-special")["Terminate"])

    def test_guard_falls_back_to_request_model_when_body_model_is_empty(self):
        self.policy.write_text(json.dumps({
            "ultrafast_auth_ids": ["pro"],
            "ultrafast_models": {"pro": ["gpt-6.2-sol"]},
        }))
        # Duplex WS response.append frames can omit model from the JSON body.
        self.assertEqual(
            self.body(self.intercept("ultrafast", "pro", request_model="gpt-6.1-sol")),
            {"service_tier": "priority"},
        )
        self.assertEqual(
            self.body(self.intercept("ultrafast", "pro", model="", request_model="GPT-6.1-sol(high)")),
            {"model": "", "service_tier": "priority"},
        )
        self.assertEqual(self.intercept("ultrafast", "pro", request_model="gpt-6.2-sol"), {})
        self.policy.write_text(json.dumps({
            "ultrafast_auth_ids": ["pro"],
            "ultrafast_fallback": False,
            "ultrafast_models": {"pro": ["gpt-6.2-sol"]},
        }))
        rejected = self.intercept("ultrafast", "pro", request_model="gpt-6.1-sol")
        self.assertTrue(rejected["Terminate"])
        self.assertEqual(rejected["StatusCode"], 409)

    def test_guard_ignores_stale_metadata_tier_when_body_omits_service_tier(self):
        # Standard turn in a duplex WS session whose Turn 1 fell back from Ultrafast.
        self.assertEqual(
            self.intercept(None, "ordinary", initial_tier="ultrafast",
                           model="gpt-6.2-sol", body_extra={"input": "follow-up"}),
            {},
        )
        self.policy.write_text(json.dumps({
            "ultrafast_auth_id": "reserve-special",
            "ultrafast_fallback": False,
        }))
        self.assertEqual(
            self.intercept(None, "ordinary", initial_tier="ultrafast",
                           model="gpt-6.2-sol", body_extra={"input": "follow-up"}),
            {},
        )
        # Without a decoded JSON body, metadata.service_tier still acts as fallback.
        empty_body = self.intercept(None, "ordinary", initial_tier="ultrafast",
                                    request_model="gpt-6.2-sol", omit_body=True)
        self.assertTrue(empty_body["Terminate"])
        self.assertEqual(empty_body["StatusCode"], 409)

    def test_register_accepts_indented_policy_path_yaml(self):
        self.assertEqual(self.registration["metadata"]["version"], "0.3.1")
        indented_policy = pathlib.Path(self.directory.name) / "indented.json"
        indented_policy.write_text('{"ultrafast_auth_id":"indented-seat"}')
        indented = base64.b64encode(f"  enabled: true\n  policy_path: {indented_policy}\n".encode()).decode()
        self.call("plugin.register", {"config_yaml": indented})
        self.assertEqual(
            self.select("ultrafast", [("indented-seat", "codex", -100)]),
            {"handled": True, "auth_id": "indented-seat"},
        )

    def test_standard_downgrade_removes_only_top_level_service_tier(self):
        self.policy.write_text(json.dumps({
            "ultrafast_auth_id": "reserve-special",
            "fast_auth_ids": ["fast-seat"],
        }))
        for body_extra in (
            None,
            {"model": "gpt-6.2-sol"},
            {"a": [1, {"service_tier": "keep"}], "model": "gpt-6.2-sol", "z": 2},
        ):
            res = self.intercept("ultrafast", "ordinary", body_extra=body_extra)
            decoded = self.body(res)
            self.assertNotIn("service_tier", decoded)
            if body_extra:
                for k, v in body_extra.items():
                    self.assertEqual(decoded[k], v)

    def test_whitespace_only_body_downgrades_like_missing_body(self):
        self.policy.write_text(json.dumps({"ultrafast_auth_id": "reserve-special"}))
        res = self.call("request.intercept_after", {
            "ToFormat": "codex",
            "Metadata": {"service_tier": "ultrafast", "selected_auth_id": "ordinary"},
            "Body": base64.b64encode(b"   \t\n").decode(),
        })
        self.assertEqual(self.body(res), {"service_tier": "priority"})

        self.policy.write_text(json.dumps({"ultrafast_auth_id": "reserve-special", "fast_auth_ids": ["fast-only"]}))
        res_std = self.call("request.intercept_after", {
            "ToFormat": "codex",
            "Metadata": {"service_tier": "ultrafast", "selected_auth_id": "ordinary"},
            "Body": base64.b64encode(b"   ").decode(),
        })
        self.assertEqual(self.body(res_std), {})

    def test_unicode_escaped_service_tier_key_and_non_ascii_model(self):
        long_model = "gpt-6.2-sol-日本語-" + ("x" * 300)
        long_auth = "seat-" + ("a" * 300)
        self.policy.write_text(json.dumps({
            "ultrafast_auth_ids": [long_auth],
            "ultrafast_models": {long_auth: [long_model]},
        }))
        # Exact long auth & non-ASCII unicode-escaped model matches without truncation.
        raw_body = ('{"model":"gpt-6.2-sol-\\u65e5\\u672c\\u8a9e-' + ("x" * 300) + '","service\\u005ftier":"ultrafast"}').encode()
        res_ok = self.call("request.intercept_after", {
            "ToFormat": "codex",
            "Metadata": {"service_tier": "auto", "selected_auth_id": long_auth},
            "Body": base64.b64encode(raw_body).decode(),
        })
        self.assertEqual(res_ok, {})

        # Unentitled seat with unicode-escaped service\u005ftier downgrades cleanly to priority.
        res_down = self.call("request.intercept_after", {
            "ToFormat": "codex",
            "Metadata": {"service_tier": "auto", "selected_auth_id": "ordinary"},
            "Body": base64.b64encode(raw_body).decode(),
        })
        decoded = self.body(res_down)
        self.assertEqual(decoded["service_tier"], "priority")
        self.assertEqual(decoded["model"], long_model)

        # Long auth & long model also work in scheduler.pick without 256-byte truncation.
        self.assertEqual(
            self.select("ultrafast", [(long_auth, "codex", -100)], long_model),
            {"handled": True, "auth_id": long_auth},
        )

    def test_fast_auth_ids_null_is_managed_empty(self):
        self.policy.write_text('{"ultrafast_auth_id":"reserve-special","fast_auth_ids":null}')
        candidates = [("ordinary", "codex", 0), ("reserve-special", "codex", -100)]
        self.assertTrue(self.select("fast", candidates)["reject"])

    def test_vnode_live_reload_in_steady_state(self):
        # Wait past the 2s burst window so acquirePolicy() runs with 0 syscalls and
        # relies exclusively on DISPATCH_SOURCE_TYPE_VNODE live reload.
        self.policy.write_text('{"ultrafast_auth_id":"seat-a"}')
        cands = [("seat-a", "codex", -100), ("seat-b", "codex", -100), ("seat-c", "codex", -100)]
        self.assertEqual(self.select("ultrafast", cands)["auth_id"], "seat-a")
        time.sleep(2.15)

        # Atomic rename (as used by dashboard.py).
        tmp = self.policy.with_name("policy.json.tmp")
        tmp.write_text('{"ultrafast_auth_id":"seat-b"}')
        os.replace(tmp, self.policy)
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            res = self.select("ultrafast", cands)
            if res.get("auth_id") == "seat-b":
                break
            time.sleep(0.01)
        self.assertEqual(self.select("ultrafast", cands)["auth_id"], "seat-b")

        # In-place O_TRUNC overwrite after waiting past burst window again.
        time.sleep(2.15)
        self.policy.write_text('{"ultrafast_auth_id":"seat-c"}')
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            res = self.select("ultrafast", cands)
            if res.get("auth_id") == "seat-c":
                break
            time.sleep(0.01)
        self.assertEqual(self.select("ultrafast", cands)["auth_id"], "seat-c")


if __name__ == "__main__":
    unittest.main()
