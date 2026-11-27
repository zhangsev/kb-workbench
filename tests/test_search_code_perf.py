"""Targeted regressions for search_code performance, intra-query reuse without git,
explicit repo scoping, metadata-prioritized batched routing, and time budgets."""
from __future__ import annotations

import asyncio
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

import kbw.code as code_mod
from kbw import examples
from kbw.config import load_config
from kbw.gateway import Gateway

STUB = str(Path(__file__).with_name("stub_codegraph.py"))


def _make_multi_repo_project(tmp_path: Path, *, use_codegraph_stub: bool = True,
                             route_batch_size: int = 3, search_code_seconds: float = 25.0) -> Path:
    cfg_path = tmp_path / "kbw.yaml"
    examples.create(tmp_path, cfg_path)
    repos_root = tmp_path / "examples" / "repos"

    # Extra repositories to exercise batched candidate routing, secondary fallback,
    # unindexed text fallback, and non-existent configured paths.
    extra_specs = [
        ("neteco-modeling-service", ["com.huawei.neteco.modeling"], ["动态建模", "虚拟测点"], [], ["modeling.point.changed"], True, {
            "src/modeling/VirtualPointService.java": (
                "package com.huawei.neteco.modeling;\n\n"
                "/** 动态建模新增虚拟测点：写入 t_mdl_virtual_point 与 t_mdl_point_expr 表。 */\n"
                "public class VirtualPointService {\n"
                "    public void createVirtualPoint(String modelId, String expr) {}\n"
                "}\n"
            ),
            "resources/db/virtual_point_tables.sql": (
                "CREATE TABLE t_mdl_virtual_point (point_id VARCHAR(64) PRIMARY KEY, model_id VARCHAR(64));\n"
                "CREATE TABLE t_mdl_point_calc_rule (rule_id VARCHAR(64) PRIMARY KEY, point_id VARCHAR(64));\n"
            ),
        }),
        ("alarm-center-service", ["com.huawei.neteco.alarm"], ["告警", "屏蔽"], [], [], True, {
            "src/alarm/AlarmRuleEngine.java": (
                "package com.huawei.neteco.alarm;\npublic class AlarmRuleEngine {}\n"
            ),
        }),
        ("collector-gateway", ["com.huawei.neteco.collector"], ["采集", "北向"], [], [], True, {
            "src/collector/CollectorDispatcher.java": (
                "package com.huawei.neteco.collector;\npublic class CollectorDispatcher {}\n"
            ),
        }),
        ("report-export-service", ["com.huawei.neteco.report"], ["报表", "导出"], [], [], False, {
            "src/report/ReportBuilder.java": (
                "package com.huawei.neteco.report;\npublic class ReportBuilder {}\n"
            ),
        }),
        ("energy-topology-service", ["com.huawei.neteco.topology"], ["拓扑"], ["neteco-modeling-service"], [], False, {
            "src/topology/SubarrayOverviewController.java": (
                "package com.huawei.neteco.topology;\n"
                "/** 子阵概览接口实现 */\n"
                "public class SubarrayOverviewController {\n"
                "    public String querySubarrayOverview() { return \"ok\"; }\n"
                "}\n"
            ),
        }),
        # Secondary unindexed tail repo with zero metadata keywords: tests full batch fallback
        ("legacy-archive-service", ["com.huawei.neteco.archive"], [], [], [], False, {
            "src/archive/DeepSecondaryHandler.java": (
                "package com.huawei.neteco.archive;\n"
                "// 只在次级冷门仓库正文出现的特殊标记词\n"
                "public class DeepSecondaryHandler {\n"
                "    public void archivePoint() {}\n"
                "}\n"
            ),
            "resources/only-in-filename-marker.yaml": "schema: v1\nkind: archive\n",
        }),
    ]

    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    for name, prefixes, keywords, deps, topics, indexed, files in extra_specs:
        rdir = repos_root / name
        for rel, text in files.items():
            fp = rdir / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(text, encoding="utf-8")
        if indexed and use_codegraph_stub:
            cg = rdir / ".codegraph"
            cg.mkdir(parents=True, exist_ok=True)
            (cg / "codegraph.db").write_bytes(b"stub")
        raw["repos"].append({
            "name": name,
            "path": f"examples/repos/{name}",
            "package_prefixes": prefixes,
            "keywords": keywords,
            "depends_on": deps,
            "topics": topics,
        })

    # Also add non-existent configured repos (mirrors intranet 54 configured / ~11 existing)
    for i in range(4):
        raw["repos"].append({
            "name": f"missing-service-{i}",
            "path": f"examples/repos/does-not-exist-{i}",
            "package_prefixes": [f"com.huawei.missing{i}"],
            "keywords": ["动态建模", "订单"] if i == 0 else [],
            "depends_on": [],
            "topics": [],
        })

    if use_codegraph_stub:
        for base_name in ("order-service", "inventory-service"):
            cg = repos_root / base_name / ".codegraph"
            cg.mkdir(parents=True, exist_ok=True)
            (cg / "codegraph.db").write_bytes(b"stub")
        cg_cfg = {"command": sys.executable, "args": [STUB]}
    else:
        cg_cfg = {"command": "kbw-codegraph-not-installed"}

    raw["downstream"] = {"llmwiki": {"enabled": False}, "codegraph": cg_cfg}
    raw["search"] = {"min_results": 3, "expand_top_n": 3, "route_batch_size": route_batch_size, "top_k": 8, "rrf_k": 60}
    raw["timeouts"] = {"call_seconds": 10, "start_seconds": 15, "idle_seconds": 0,
                       "search_code_seconds": search_code_seconds}
    cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return tmp_path


def test_explicit_repos_strict_scope_and_segmented_timings(tmp_path, monkeypatch):
    """When `repos` is explicitly specified, routing, CJK retry, CodeGraph expansion,
    and cross-service expansion must strictly stay inside `repos`."""
    proj = _make_multi_repo_project(tmp_path, use_codegraph_stub=True)
    touched_rg: list[str] = []
    touched_git: list[str] = []

    real_run_proc = code_mod.run_proc
    real_git_state = code_mod.git_state

    def spy_run_proc(cmd, *a, **kw):
        cwd = kw.get("cwd")
        repo_name = Path(cwd).name if cwd else Path(cmd[-1]).name
        touched_rg.append(repo_name)
        return real_run_proc(cmd, *a, **kw)

    def spy_git_state(path):
        touched_git.append(Path(path).name)
        return real_git_state(path)

    monkeypatch.setattr(code_mod, "run_proc", spy_run_proc)
    monkeypatch.setattr(code_mod, "git_state", spy_git_state)

    async def go():
        gw = Gateway(load_config(str(proj / "kbw.yaml")))
        try:
            # Query contains CROSS_HINTS ("下游", "跨服务") and order-service depends_on inventory-service,
            # yet repos=["order-service"] must forbid touching inventory-service or any other repo.
            res = await gw.search_code(
                "OrderService cancelOrder 订单未支付自动取消页面 下游跨服务怎么处理",
                repos=["order-service"],
            )
            assert res["results"]
            assert {r["repo"] for r in res["results"]} == {"order-service"}
            assert {q["repo"] for q in res["repos_queried"]} == {"order-service"}
            assert set(touched_rg) == {"order-service"}
            assert set(touched_git) == {"order-service"}

            scope = res["search_scope"]
            assert scope["mode"] == "explicit_repos"
            assert scope["partial"] is False
            assert scope["candidate_repos"] == 1
            assert scope["scanned_repos"] == ["order-service"]
            assert scope["unscanned_repos"] == []

            tm = res["timings"]
            for key in (
                "total_ms", "route_ms", "rg_ms", "rg_calls", "rg_cache_hits",
                "rg_files_ms", "rg_files_calls", "rg_files_cache_hits",
                "cjk_retry_ms", "cjk_retry_calls", "codegraph_ms", "codegraph_calls",
                "assemble_ms", "assemble_calls", "candidate_repos", "scanned_repos",
                "timeouts", "expansions",
            ):
                assert key in tm, f"missing timing field {key}"
            assert tm["candidate_repos"] == 1 and tm["scanned_repos"] == 1
            assert tm["rg_files_calls"] == 1  # reused across initial route, CJK retry, and assembly
            assert tm["cjk_retry_calls"] == 1
        finally:
            await gw.close()

    asyncio.run(go())


def test_no_git_intra_query_reuse_and_file_change_visibility(tmp_path, monkeypatch):
    """Without git (`git_state` -> None), a single search must not repeat `rg --files`
    or duplicate content scans, warm repeat hits exact cache, and the next request after
    adding/modifying files immediately sees the changes."""
    proj = _make_multi_repo_project(tmp_path, use_codegraph_stub=True, route_batch_size=10)
    monkeypatch.setattr(code_mod, "git_state", lambda _p: {"head": None, "dirty": None, "dirty_digest": None})

    proc_calls: list[tuple[str, str]] = []
    real_run_proc = code_mod.run_proc

    def spy_run_proc(cmd, *a, **kw):
        kind = "rg_files" if "--files" in cmd else ("rg_gb18030" if "gb18030" in cmd else "rg_utf8")
        cwd = kw.get("cwd")
        repo_name = Path(cwd).name if cwd else Path(cmd[-1]).name
        proc_calls.append((kind, repo_name))
        return real_run_proc(cmd, *a, **kw)

    monkeypatch.setattr(code_mod, "run_proc", spy_run_proc)

    async def go():
        gw = Gateway(load_config(str(proj / "kbw.yaml")))
        try:
            # Query triggers class definition lookup ("StockService") + CJK retry ("库存预占释放页面")
            q = "库存预占释放页面 StockService"
            proc_calls.clear()
            r1 = await gw.search_code(q, repos=["inventory-service"])
            assert r1["cache"]["hit"] is False
            assert any(x["path"].endswith("StockService.java") for x in r1["results"])
            files_calls = [c for c in proc_calls if c[0] == "rg_files"]
            assert files_calls == [("rg_files", "inventory-service")]
            assert r1["timings"]["rg_files_calls"] == 1
            assert r1["timings"]["rg_files_cache_hits"] >= 2

            # Warm repeat in no-git environment hits exact cache with zero subprocesses
            proc_calls.clear()
            r2 = await gw.search_code(q, repos=["inventory-service"])
            assert r2["cache"]["hit"] is True
            assert proc_calls == []

            # Modify an existing file and add a brand-new file in no-git environment
            inv_src = proj / "examples/repos/inventory-service/src/main/java/com/example/inventory"
            new_file = inv_src / "DynamicPointBuffer.java"
            new_file.write_text(
                "package com.example.inventory;\n"
                "public class DynamicPointBuffer {\n"
                "    // 库存预占释放页面新增缓冲\n"
                "    public void flushBuffer() {}\n"
                "}\n",
                encoding="utf-8",
            )

            # Next request with same query must invalidate cache and see the new file!
            r3 = await gw.search_code(q, repos=["inventory-service"])
            assert r3["cache"]["hit"] is False
            assert any(x["path"].endswith("DynamicPointBuffer.java") for x in r3["results"])

            # File-name query must also see the newly added file on the next request without git
            r4 = await gw.search_code("DynamicPointBuffer", repos=["inventory-service"])
            assert r4["results"][0]["path"].endswith("DynamicPointBuffer.java")
            assert r4["results"][0]["definition_of"] == "DynamicPointBuffer"
        finally:
            await gw.close()

    asyncio.run(go())


def test_batched_routing_fast_path_and_secondary_fallback(tmp_path):
    """Unscoped queries scan metadata-matched candidates first and stop early on effective
    hits, while still expanding to tail batches for content-only, filename-only, or
    secondary-repo symbols."""
    proj = _make_multi_repo_project(tmp_path, use_codegraph_stub=True, route_batch_size=2)

    async def go():
        gw = Gateway(load_config(str(proj / "kbw.yaml")))
        try:
            # 1. Fast path: acceptance question matches `neteco-modeling-service` keyword "动态建模"
            # Missing repo `missing-service-0` also has keyword "动态建模" and must NOT steal batch slots.
            r = await gw.search_code("我需要在动态建模里加一个虚拟测点，请问涉及哪些表的改动？")
            assert r["results"]
            paths = [x["path"] for x in r["results"]]
            assert any("VirtualPointService.java" in p or "virtual_point_tables.sql" in p for p in paths)
            assert r["search_scope"]["mode"] == "batched"
            assert r["timings"]["scanned_repos"] <= 2
            assert r["timings"]["candidate_repos"] == 8  # 8 existing repos (4 missing excluded from scan candidates)
            assert r["timings"]["route_expansions"] == 0

            # 2. Primary keyword matched `order-service`, but symbol lives in tail repo `legacy-archive-service`
            r2 = await gw.search_code("订单 DeepSecondaryHandler")
            assert any(x["path"].endswith("DeepSecondaryHandler.java") for x in r2["results"])
            assert r2["timings"]["route_expansions"] >= 1

            # 3. Phrase appears ONLY in content of tail unindexed repo (`legacy-archive-service`)
            r3 = await gw.search_code("只在次级冷门仓库正文出现的特殊标记词")
            assert r3["results"][0]["repo"] == "legacy-archive-service"
            assert r3["results"][0]["path"].endswith("DeepSecondaryHandler.java")

            # 4. Term appears ONLY in filename of tail unindexed repo
            r4 = await gw.search_code("only-in-filename-marker")
            assert r4["results"][0]["repo"] == "legacy-archive-service"
            assert r4["results"][0]["path"].endswith("only-in-filename-marker.yaml")

            # 5. Exact Chinese phrase "子阵概览" + cross-repo / search_all compatibility
            r5 = await gw.search_code("子阵概览")
            assert any(x["path"].endswith("SubarrayOverviewController.java") for x in r5["results"])
            assert r5["term_mode"] == "phrases"

            all_res = await gw.search_all("订单超时取消 OrderService")
            assert "search_scope" in all_res["code"]
            assert "rg_calls" in all_res["code"]["timings"]
            assert {x["kind"] for x in all_res["results"]} == {"knowledge", "code"}
        finally:
            await gw.close()

    asyncio.run(go())


def test_slow_rg_subprocess_and_worker_budget_partial_not_cached(tmp_path):
    """When a slow `rg` subprocess or worker exceeds `search_code_seconds`:
    1) Request returns promptly without waiting for child process or thread pool shutdown.
    2) Hits already collected from fast repos are preserved.
    3) Result scope and degraded status mark partial completion.
    4) Partial results are NEVER cached as complete results."""
    proj = _make_multi_repo_project(
        tmp_path, use_codegraph_stub=True, route_batch_size=4, search_code_seconds=0.45
    )

    # Create a real wrapper script for `rg` that sleeps 6s on `alarm-center-service`
    # while delegating immediately to real `rg` for all other repositories.
    gw_probe = Gateway(load_config(str(proj / "kbw.yaml")))
    real_rg = gw_probe.code._rg
    asyncio.run(gw_probe.close())
    assert real_rg is not None

    flag_file = tmp_path / "slow_enabled.flag"
    flag_file.write_text("1", encoding="utf-8")
    slow_rg = tmp_path / "slow_rg_wrapper.py"
    slow_rg.write_text(
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        f"REAL_RG = { [real_rg[0], *real_rg[1]] !r}\n"
        f"FLAG = Path({str(flag_file)!r})\n"
        "args = sys.argv[1:]\n"
        "target = ' '.join(args) + ' ' + str(Path.cwd())\n"
        "if FLAG.exists() and 'alarm-center-service' in target:\n"
        "    time.sleep(6.0)\n"
        "p = subprocess.run(REAL_RG + args, stdin=subprocess.DEVNULL)\n"
        "sys.exit(p.returncode)\n",
        encoding="utf-8",
    )

    async def go():
        gw = Gateway(load_config(str(proj / "kbw.yaml")))
        gw.code._rg = (sys.executable, [str(slow_rg)])
        try:
            q = "OrderService AlarmRuleEngine"
            t0 = time.perf_counter()
            partial_res = await gw.search_code(q, repos=["order-service", "alarm-center-service"])
            elapsed = time.perf_counter() - t0

            # Must not wait 6s for the slow rg subprocess
            assert elapsed < 2.0, f"budget did not bound slow rg: took {elapsed:.2f}s"
            # Existing hits from fast `order-service` must be preserved
            assert any(x["repo"] == "order-service" and x["path"].endswith("OrderService.java")
                       for x in partial_res["results"])
            assert partial_res["search_scope"]["partial"] is True
            assert "alarm-center-service" in partial_res["search_scope"]["timed_out_repos"]
            assert any("partial results" in d for d in partial_res["degraded"])
            assert partial_res["timings"]["timeouts"] >= 1
            # Partial result must NOT be stored in exact cache
            assert gw.store.cache_size() == 0

            # Once slowness clears, the same query recomputes, gets BOTH repos, and caches!
            flag_file.unlink()
            gw.cfg.search_code_timeout = 10.0
            full_res = await gw.search_code(q, repos=["order-service", "alarm-center-service"])
            assert full_res["cache"]["hit"] is False
            assert full_res["search_scope"]["partial"] is False
            repos_hit = {x["repo"] for x in full_res["results"]}
            assert {"order-service", "alarm-center-service"} <= repos_hit
            assert gw.store.cache_size() == 1
            assert (await gw.search_code(q, repos=["order-service", "alarm-center-service"]))["cache"]["hit"] is True

            # Also verify a stuck Python worker thread inside routing never blocks pool teardown
            blocker = threading.Event()
            gw.cfg.search_code_timeout = 0.35
            real_score = gw.code._score_repo

            def slow_worker(repo, ql, terms, ctx=None):
                if repo.name == "collector-gateway":
                    blocker.wait(6.0)
                return real_score(repo, ql, terms, ctx=ctx)

            gw.code._score_repo = slow_worker
            t1 = time.perf_counter()
            res_worker = await gw.search_code(
                "OrderService CollectorDispatcher",
                repos=["order-service", "collector-gateway"],
            )
            worker_elapsed = time.perf_counter() - t1
            blocker.set()
            assert worker_elapsed < 1.5, f"thread pool teardown blocked for {worker_elapsed:.2f}s"
            assert any(x["repo"] == "order-service" for x in res_worker["results"])
            assert res_worker["search_scope"]["partial"] is True
        finally:
            await gw.close()

    asyncio.run(go())
