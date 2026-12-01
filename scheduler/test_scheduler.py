"""Drive the same exported plugin API as the v8 host with synthetic candidates."""
import base64
import ctypes as c
import json
import pathlib
import tempfile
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

    def intercept(self, body_tier, selected, initial_tier="auto", to_format="codex", model=None):
        body = {} if body_tier is None else {"service_tier": body_tier}
        if model:
            body["model"] = model
        return self.call("request.intercept_after", {
            "ToFormat": to_format,
            "Metadata": {"service_tier": initial_tier, "selected_auth_id": selected},
            "Body": base64.b64encode(json.dumps(body).encode()).decode(),
        })

    def test_uses_native_strategy_for_standard_and_fast_without_policy(self):
        self.assertTrue(self.registration["capabilities"]["scheduler_across_priorities"])
        self.assertTrue(self.registration["capabilities"]["request_interceptor"])
        for tier in ["auto", "default", "standard", "priority", "fast"]:
            self.assertEqual(self.select(tier, [("ordinary", "codex", 0)]), {"handled": False})

    def strict(self, **extra):
        self.policy.write_text(json.dumps({"ultrafast_auth_id": "reserve-special", "ultrafast_fallback": False, **extra}))

    def body(self, result):
        return json.loads(base64.b64decode(result["Body"]))

    def test_ultrafast_can_select_only_exact_eligible_reserved_credential(self):
        self.strict()
        candidates = [("ordinary", "codex", 0), ("reserve-special", "codex", -100)]
        self.assertEqual(self.select(" ULTRAFAST ", candidates),
                         {"auth_id": "reserve-special", "handled": True})
        self.assertTrue(self.select("ultrafast", candidates[:1])["reject"])
        self.assertTrue(self.select("ultrafast", [("reserve-special", "claude", 0)])["reject"])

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

    def test_duplex_guard_checks_each_body_not_the_initial_turn_tier(self):
        self.strict()
        self.assertEqual(self.intercept("ultrafast", "reserve-special"), {})
        self.assertEqual(self.intercept("default", "ordinary", initial_tier="ultrafast"), {})
        self.assertEqual(self.intercept("priority", "ordinary"), {})
        self.assertEqual(self.intercept("ultrafast", "ordinary")["StatusCode"], 409)
        self.assertTrue(self.intercept("ultrafast", "reserve-special", to_format="claude")["Terminate"])
        self.assertTrue(self.intercept(None, "ordinary", initial_tier="ultrafast")["Terminate"])

    def test_detected_ultrafast_list_prefers_priority_then_list_order(self):
        self.policy.write_text(json.dumps({"ultrafast_auth_ids": ["second", "first"], "ultrafast_auth_id": "second", "ultrafast_fallback": False}))
        candidates = [("ordinary", "codex", 0), ("first", "codex", -100), ("second", "codex", -100)]
        self.assertEqual(self.select("ultrafast", candidates)["auth_id"], "second")
        self.assertEqual(self.select("ultrafast", candidates[:2])["auth_id"], "first")
        self.assertEqual(self.select("ultrafast", [("first", "codex", 5), ("second", "codex", 0)])["auth_id"], "first")
        self.assertTrue(self.select("ultrafast", candidates[:1])["reject"])
        self.assertEqual(self.intercept("ultrafast", "first"), {})
        self.assertEqual(self.intercept("ultrafast", "ordinary")["StatusCode"], 409)
        self.policy.write_text('{"ultrafast_auth_ids": []}')
        self.assertTrue(self.select("ultrafast", candidates)["reject"])

    def test_ultrafast_falls_back_to_fast_when_the_entitled_credential_is_missing(self):
        candidates = [("ordinary", "codex", 0), ("reserve-special", "codex", -100)]
        self.assertEqual(self.select("ultrafast", candidates)["auth_id"], "reserve-special")
        self.assertEqual(self.select("ultrafast", candidates[:1]), {"handled": False})
        self.assertTrue(self.select("ultrafast", [("other", "claude", 0)])["handled"] is False)
        rewritten = self.intercept("ultrafast", "ordinary")
        self.assertNotIn("Terminate", rewritten)
        self.assertEqual(self.body(rewritten), {"service_tier": "priority"})
        self.assertEqual(self.body(self.intercept(None, "ordinary", initial_tier="ultrafast")), {"service_tier": "priority"})
        self.assertEqual(self.intercept("ultrafast", "reserve-special"), {})
        self.assertTrue(self.intercept("ultrafast", "ordinary", to_format="claude")["Terminate"])

    def test_fallback_respects_a_restricted_fast_list(self):
        self.policy.write_text(json.dumps({"ultrafast_auth_id": "reserve-special", "fast_auth_ids": ["fast-one"]}))
        candidates = [("ordinary", "codex", 0), ("fast-one", "codex", 0)]
        self.assertEqual(self.select("ultrafast", candidates)["auth_id"], "fast-one")
        self.assertTrue(self.select("ultrafast", candidates[:1])["reject"])
        self.assertEqual(self.body(self.intercept("ultrafast", "fast-one")), {"service_tier": "priority"})
        self.assertEqual(self.body(self.intercept("ultrafast", "ordinary")), {})

    def test_fallback_keeps_the_rest_of_the_body(self):
        result = self.call("request.intercept_after", {
            "ToFormat": "codex", "Metadata": {"selected_auth_id": "ordinary"},
            "Body": base64.b64encode(json.dumps({"model": "gpt-6.1-sol", "service_tier": "ultrafast", "stream": True,
                                                 "input": [{"role": "user", "content": "a/b"}]}).encode()).decode()})
        self.assertEqual(self.body(result), {"model": "gpt-6.1-sol", "service_tier": "priority", "stream": True,
                                             "input": [{"role": "user", "content": "a/b"}]})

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

    def test_credential_listed_with_no_models_is_skipped_and_keeps_fallback_on(self):
        # The dashboard lists an account its speed check found isn't served at Ultrafast with an empty model list.
        self.policy.write_text(json.dumps({"ultrafast_auth_ids": ["pro", "promax"], "ultrafast_auth_id": "pro",
                                           "ultrafast_models": {"promax": [], "pro": ["gpt-6.2-sol"]}}))
        everyone = [("business", "codex", 0), ("promax", "codex", 0), ("pro", "codex", -100)]
        self.assertEqual(self.select("ultrafast", everyone, "gpt-6.2-sol")["auth_id"], "pro")
        # No account left for this model: Fast on the native pick, never the skipped credential at Ultrafast.
        self.assertEqual(self.select("ultrafast", everyone, "gpt-6.2-astra"), {"handled": False})
        self.assertEqual(self.body(self.intercept("ultrafast", "promax", model="gpt-6.2-sol")),
                         {"model": "gpt-6.2-sol", "service_tier": "priority"})
        # Every account failing the check still falls back instead of rejecting.
        self.policy.write_text(json.dumps({"ultrafast_auth_ids": ["promax", "pro"], "ultrafast_auth_id": "promax",
                                           "ultrafast_models": {"promax": [], "pro": []}}))
        self.assertEqual(self.select("ultrafast", everyone, "gpt-6.2-sol"), {"handled": False})
        self.assertEqual(self.body(self.intercept("ultrafast", "business", model="gpt-6.2-sol")),
                         {"model": "gpt-6.2-sol", "service_tier": "priority"})

    def test_missing_policy_fails_closed_for_ultrafast(self):
        self.policy.unlink()
        self.assertTrue(self.select("ultrafast", [("reserve-special", "codex", -100)])["reject"])
        self.assertTrue(self.intercept("ultrafast", "reserve-special")["Terminate"])


if __name__ == "__main__":
    unittest.main()
