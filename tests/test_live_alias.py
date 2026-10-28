from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from lmo.auth import AuthCache
from lmo.config import ModelAlias, load_config
from lmo.live_alias import discover_live_alias
from lmo.server import LMOHTTPServer, LMOHandler, _effective_max_concurrent
from lmo.state import StateStore


class LiveAliasTests(unittest.TestCase):
    def setUp(self):
        # Single-flight discovery keeps a short-lived shared result keyed by
        # alias id at module scope; reset it so each test starts clean.
        from lmo import live_alias as _live_alias
        with _live_alias._DISCOVERY_LOCK:
            _live_alias._DISCOVERY_INFLIGHT.clear()
            _live_alias._DISCOVERY_LASTGOOD.clear()
            _live_alias._DISCOVERY_LASTFAIL.clear()

    def test_staged_discovery_knob_names_load_and_translate(self):
        # The operator-staged runtime config spells the knobs
        # discovery_timeout_seconds / discovery_fallback_seconds / discovery_retries
        # directly on the alias; the parser must absorb them without error.
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.json"
            config_path.write_text(json.dumps({
                "state_path": str(Path(directory) / "state.sqlite"),
                "endpoints": [{"name": "lane0", "base_url": "http://127.0.0.1:9/v1", "enabled": True}],
                "model_aliases": {"citadel/staged": {
                    "target": "live:unavailable",
                    "live_endpoints": ["lane0"],
                    "fail_closed": True,
                    "discovery_timeout_seconds": 5,
                    "discovery_fallback_seconds": 120,
                    "discovery_retries": 1,
                }},
            }))
            cfg = load_config(config_path)
            alias = cfg.model_aliases["citadel/staged"]
            self.assertEqual(alias.live_discovery_timeout_seconds, 5.0)
            self.assertEqual(alias.live_discovery_stale_seconds, 120.0)
            self.assertEqual(alias.discovery_retries, 1)

    def test_refused_connection_invalidates_saved_route(self):
        from lmo import live_alias as live
        with self.fleet() as (servers, config, store, proxy):
            alias = replace(config.model_aliases["citadel/dgx"], live_discovery_stale_seconds=60)
            self.assertIsNotNone(discover_live_alias(alias, config, AuthCache())[0])
            servers[0].shutdown()
            servers[0].server_close()
            record, resolved = discover_live_alias(alias, config, AuthCache())
            self.assertIsNone(record)
            self.assertEqual(resolved.target, "live:unavailable")
            self.assertNotIn((id(config), alias.id), live._DISCOVERY_LASTGOOD)

    def test_timeout_fallback_releases_all_concurrent_callers(self):
        import time
        from unittest.mock import patch
        from lmo import live_alias as live
        with self.fleet() as (servers, config, store, proxy):
            alias = replace(config.model_aliases["citadel/dgx"], live_discovery_stale_seconds=60)
            expected = discover_live_alias(alias, config, AuthCache())
            started, release = threading.Event(), threading.Event()
            results, errors = [], []
            def slow_round(*args):
                started.set()
                self.assertTrue(release.wait(2))
                raise live._DiscoveryTimeout()
            def call():
                try:
                    results.append(discover_live_alias(alias, config, AuthCache()))
                except BaseException as exc:
                    errors.append(exc)
            with patch.object(live, "_run_discovery", side_effect=slow_round) as probe:
                threads = [threading.Thread(target=call, daemon=True) for _ in range(6)]
                threads[0].start()
                self.assertTrue(started.wait(2))
                for thread in threads[1:]:
                    thread.start()
                time.sleep(0.05)
                release.set()
                for thread in threads:
                    thread.join(2)
                self.assertFalse(any(t.is_alive() for t in threads), "discovery waiters stranded")
                self.assertFalse(errors, errors)
                self.assertEqual(results, [expected] * 6)
                # A backoff return also completes its single-flight round.
                self.assertEqual(discover_live_alias(alias, config, AuthCache()), expected)
                self.assertEqual(probe.call_count, 1)

    def test_saved_route_expires_during_probe_and_stays_expired(self):
        from unittest.mock import patch
        from lmo import live_alias as live
        with self.fleet() as (servers, config, store, proxy):
            alias = replace(config.model_aliases["citadel/dgx"], live_discovery_stale_seconds=30)
            self.assertIsNotNone(discover_live_alias(alias, config, AuthCache())[0])
            key = (id(config), alias.id)
            def expire(*args):
                timestamp, record, resolved = live._DISCOVERY_LASTGOOD[key]
                live._DISCOVERY_LASTGOOD[key] = (timestamp - 31, record, resolved)
                raise live._DiscoveryTimeout()
            with patch.object(live, "_run_discovery", side_effect=expire):
                for _ in range(2):
                    record, resolved = discover_live_alias(alias, config, AuthCache())
                    self.assertIsNone(record)
                    self.assertEqual(resolved.target, "live:unavailable")

    def test_positive_rejections_clear_saved_route_even_with_fallback(self):
        from lmo import live_alias as live
        from unittest.mock import patch
        cases = [
            {"models": []},
            {"models": ["ablit", "other"]},
            {"models_status": 503},
            {"listing": {"invalid": []}},
            {"health": {"status": "ok", "warming": True}},
            {"health": {"status": "ok", "model": "wrong"}},
            {"health_status": 503},
        ]
        with self.fleet() as (servers, config, store, proxy):
            alias = replace(config.model_aliases["citadel/dgx"], live_discovery_stale_seconds=60)
            for state in cases:
                with self.subTest(state=state):
                    servers[0].state = {"models": ["ablit"]}
                    self.assertIsNotNone(discover_live_alias(alias, config, AuthCache())[0])
                    servers[0].state = {"models": ["ablit"], **state}
                    self.assertIsNone(discover_live_alias(alias, config, AuthCache())[0])
                    self.assertNotIn((id(config), alias.id), live._DISCOVERY_LASTGOOD)
                    # A later timeout must not resurrect the rejected model.
                    with patch.object(live, "_run_discovery", side_effect=live._DiscoveryTimeout):
                        self.assertIsNone(discover_live_alias(alias, config, AuthCache())[0])

    def test_timeout_retry_is_bounded_and_recovery_is_fresh(self):
        from unittest.mock import patch
        from lmo import live_alias as live
        with self.fleet() as (servers, config, store, proxy):
            alias = replace(config.model_aliases["citadel/dgx"], discovery_retries=1)
            expected = live._run_discovery(alias, config, AuthCache(), 2)
            with patch.object(live, "_run_discovery", side_effect=[live._DiscoveryTimeout(), expected]) as probe:
                self.assertEqual(discover_live_alias(alias, config, AuthCache()), expected)
                self.assertEqual(probe.call_count, 2)
            with patch.object(live, "_run_discovery", side_effect=live._DiscoveryTimeout) as probe:
                self.assertIsNone(discover_live_alias(alias, config, AuthCache())[0])
                self.assertEqual(probe.call_count, 2)
            servers[0].state["models"] = ["replacement"]
            record, resolved = discover_live_alias(alias, config, AuthCache())
            self.assertEqual(resolved.target, "lane0/replacement")

    def test_timeouts_classified_at_both_probe_stages(self):
        from unittest.mock import patch
        from lmo import live_alias as live
        with self.fleet() as (servers, config, store, proxy):
            endpoint = config.endpoints[0]
            for responses in [
                [TimeoutError()],
                [{"data": [{"id": "ablit"}]}, urllib.error.URLError(TimeoutError())],
            ]:
                with patch.object(live, "_read", side_effect=responses):
                    with self.assertRaises(live._DiscoveryTimeout):
                        live._probe(endpoint, AuthCache(), 0.05)

    @contextmanager
    def fleet(self):
        class Upstream(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                state = self.server.state
                log = state.get("probe_log")
                if log is not None:
                    log.append(self.path)
                delay = state.get("delay")
                if delay:
                    import time as _t
                    _t.sleep(float(delay))
                if state.get("truncate") == self.path:
                    # Advertise more bytes than we send, then close.
                    raw = json.dumps({"data": [{"id": "ghost"}]}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw) + 64))
                    self.end_headers()
                    self.wfile.write(raw[:8])
                    return
                if self.path == "/v1/models":
                    payload = state.get("listing", {"data": [{"id": m} for m in state["models"]]})
                    status = state.get("models_status", 200)
                elif self.path == "/health":
                    status = state.get("health_status", 200)
                    payload = state.get("health", {"status": "ok", "model": state["models"][0] if state["models"] else "",
                                                  "max_batch_size": state.get("capacity", 4)})
                else:
                    status, payload = 404, {}
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                self.server.calls.append(body)
                payload = {"id": "test", "object": "chat.completion", "model": body["model"],
                           "choices": [{"index": 0, "message": {"role": "assistant", "content": body["model"]},
                                        "finish_reason": "stop"}]}
                raw = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        servers = []
        for models in (["ablit"], []):
            server = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
            server.state = {"models": models}
            server.calls = []
            threading.Thread(target=server.serve_forever, daemon=True).start()
            servers.append(server)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.json"
            config_path.write_text(json.dumps({
                "state_path": str(root / "state.sqlite"), "idle_reaper_interval_seconds": 0,
                "concurrency_floor": 20,
                "endpoints": [{"name": f"lane{i}", "base_url": f"http://127.0.0.1:{s.server_port}/v1",
                               "requires_auth": False, "local_inference": True}
                              for i, s in enumerate(servers)],
                "model_aliases": {"citadel/dgx": {"target": "live:unavailable", "live_endpoints": ["lane0", "lane1"],
                                                 "fail_closed": True}},
                "policies": {"default": {"max_concurrent_requests": 10, "min_free_ram_gb": 0}}
            }))
            config = load_config(config_path)
            store = StateStore(config.state_path)
            proxy = LMOHTTPServer(("127.0.0.1", 0), config, store, proxy_timeout=2)
            threading.Thread(target=proxy.serve_forever, daemon=True).start()
            try:
                yield servers, config, store, proxy
            finally:
                proxy.shutdown()
                proxy.server_close()
                store.close()
                for server in servers:
                    server.shutdown()
                    server.server_close()

    def discover(self, config):
        return discover_live_alias(config.model_aliases["citadel/dgx"], config, AuthCache())

    def request(self, proxy, model="citadel/dgx", path="/v1/chat/completions"):
        data = json.dumps({"model": model, "messages": [{"role": "user", "content": "hi"}], "max_tokens": 8}).encode()
        req = urllib.request.Request(f"http://127.0.0.1:{proxy.server_port}" + path,
                                     data=None if path == "/v1/models" else data,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=8) as response:
                return response.status, json.load(response)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def test_request_follows_model_and_lane_switch_without_restart(self):
        with self.fleet() as (servers, config, store, proxy):
            self.assertEqual(self.request(proxy)[1]["choices"][0]["message"]["content"], "ablit")
            servers[0].state["models"] = []
            servers[1].state.update(models=["replacement"], capacity=2)
            status, payload = self.request(proxy)
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["model"], "replacement")
            status, listing = self.request(proxy, path="/v1/models")
            alias = next(m for m in listing["data"] if m["id"] == "citadel/dgx")
            self.assertEqual(alias["max_concurrent_requests"], 2)
            self.assertEqual(alias["metadata"]["target"], "lane1/replacement")
            self.assertEqual(alias["metadata"]["upstream_model"], "replacement")
            self.assertEqual(self.request(proxy, "lane0/ablit")[0], 404)

    def test_empty_ambiguous_and_recovered_routes(self):
        with self.fleet() as (servers, config, store, proxy):
            self.assertEqual(self.request(proxy)[0], 200)
            servers[0].state["models"] = []
            self.assertEqual(self.request(proxy)[0], 404)
            servers[0].state["models"] = ["ablit"]
            servers[1].state["models"] = ["staging"]
            self.assertEqual(self.request(proxy)[0], 404)
            servers[1].state["models"] = []
            store.update_model_payload("lane0/ablit", healthy=False, loaded=False, state="failed")
            self.assertEqual(self.request(proxy)[0], 200)
            servers[0].state["models"] = ["ablit", "other"]
            self.assertEqual(self.request(proxy)[0], 404)

    def test_capacity_is_model_bound_and_not_widened_by_floor(self):
        with self.fleet() as (servers, config, store, proxy):
            record, alias = self.discover(config)
            self.assertEqual(alias.max_concurrent_requests, 4)
            self.assertEqual(_effective_max_concurrent(10, alias, 20), 4)
            for health, expected in [
                ({"status": "ok"}, 1),
                ({"status": "ok", "max_batch_size": 99}, 1),
                ({"status": "ok", "model": "ablit", "max_batch_size": True}, 1),
                ({"status": "ok", "model": "ablit", "max_batch_size": 2}, 2),
            ]:
                servers[0].state["health"] = health
                self.assertEqual(self.discover(config)[1].max_concurrent_requests, expected)
            servers[0].state.pop("health")
            servers[0].state["health_status"] = 404
            self.assertEqual(self.discover(config)[1].max_concurrent_requests, 1)

    def test_malformed_unready_and_disagreeing_metadata_fail_closed(self):
        with self.fleet() as (servers, config, store, proxy):
            for state in [
                {"listing": {"data": [False]}},
                {"listing": {"invalid": []}},
                {"listing": []},
                {"models_status": 503},
                {"health": {"status": "ok", "model": "wrong"}},
                {"health": {"status": "ok", "warming": True}},
                {"health_status": 503},
            ]:
                servers[0].state = {"models": ["ablit"], **state}
                self.assertIsNone(self.discover(config)[0], state)
                self.assertEqual(self.request(proxy)[0], 404, state)

    def test_discovery_preserves_leases_and_enforces_direct_request_cap(self):
        with self.fleet() as (servers, config, store, proxy):
            self.assertEqual(self.request(proxy)[0], 200)
            record = store.get_model("lane0/ablit")
            for i in range(4):
                self.assertTrue(store.try_begin_request(record["id"], 99, {"trace_id": f"held{i}"})["ok"])
            self.assertFalse(store.try_begin_request(record["id"], 99)["ok"])
            # Refresh discovery while four requests remain in flight.
            status, listing = self.request(proxy, path="/v1/models")
            self.assertEqual(store.get_model(record["id"])["active_requests"], 4)
            self.assertEqual(self.request(proxy, record["id"])[0], 429)
            for i in range(4):
                store.end_request(record["id"], ok=True, request_id=f"held{i}")
            self.assertEqual(self.request(proxy)[0], 200)

    def test_lane_reset_mid_body_skips_lane_not_route(self):
        with self.fleet() as (servers, config, store, proxy):
            servers[0].state["truncate"] = "/v1/models"
            servers[1].state.update(models=["spare"], capacity=2)
            record, alias = self.discover(config)
            self.assertIsNotNone(record)
            self.assertEqual(alias.target, "lane1/spare")
            self.assertEqual(alias.max_concurrent_requests, 2)
            status, payload = self.request(proxy)
            self.assertEqual(status, 200, payload)
            self.assertEqual(payload["model"], "spare")
            # A reset during the serving lane's health probe also skips it;
            # with no other lane serving, discovery fails closed.
            servers[0].state.pop("truncate")
            servers[0].state["models"] = []
            servers[1].state["truncate"] = "/health"
            record, alias = self.discover(config)
            self.assertIsNone(record)
            self.assertEqual(alias.target, "live:unavailable")
            self.assertEqual(self.request(proxy)[0], 404)

    def test_discovery_deadline_is_configurable_both_directions(self):
        import dataclasses
        with self.fleet() as (servers, config, store, proxy):
            base = config.model_aliases["citadel/dgx"]
            # Default deadline (2.0s) stays the library default when unset.
            self.assertIsNone(base.live_discovery_timeout_seconds)
            # A lane that answers slower than the deadline is skipped at 2.0s
            # but discovered at 8.0s.
            servers[0].state["delay"] = 3.0
            
            record, alias = self.discover(config)
            self.assertIsNone(record)
            wide = dataclasses.replace(base, live_discovery_timeout_seconds=8.0)
            record, alias = discover_live_alias(wide, config, AuthCache())
            self.assertIsNotNone(record)
            self.assertEqual(alias.target, "lane0/ablit")

    def test_concurrent_discovery_shares_one_round(self):
        import concurrent.futures
        with self.fleet() as (servers, config, store, proxy):
            servers[0].state["count"] = 0
            servers[0].state["lock"] = __import__("threading").Lock()
            record, alias = self.discover(config)
            self.assertIsNotNone(record)
            servers[0].state["models"] = []
            servers[1].state.update(models=["ablit"], capacity=4)
            # Both lanes count probes; with a 2s shared window only one round
            # of /models+/health per lane should occur for 6 concurrent calls.
            for server in servers:
                server.state["probe_log"] = []
            alias_obj = config.model_aliases["citadel/dgx"]
            import dataclasses
            shared = dataclasses.replace(
                alias_obj, live_discovery_cache_seconds=2.0
            )
            dataclasses.replace(config)
            calls = []
            def call():
                return discover_live_alias(shared, config, AuthCache())
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                for record, resolved in pool.map(lambda _: call(), range(6)):
                    calls.append((record, resolved))
            self.assertTrue(all(r is not None for r, _ in calls))
            self.assertEqual(len({a.target for _, a in calls}), 1)
            total_model_listings = sum(
                1 for s in servers for entry in s.state["probe_log"] if entry == "/v1/models"
            )
            self.assertLessEqual(total_model_listings, 4)

    def test_config_rejects_unknown_or_unsafe_live_endpoints(self):
        for kwargs in ({"live_endpoints": "lane"}, {"live_endpoints": ["a", "a"]},
                       {"live_endpoints": ["a"], "fail_closed": False}):
            with self.assertRaises(ValueError):
                ModelAlias("dgx", "live:unavailable", **kwargs)
