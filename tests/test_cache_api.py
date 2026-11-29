"""进程内单条树缓存与连续更正的 API 级测试。

覆盖:
* 首次整建、再次更正走增量,且出证结果与离线复核不变;
* 日末抵消的中途变化、分时汇总相同仍发新版;
* 单条缓存的替换/驱逐;入库失败不改变缓存;
* 出证命中缓存与未命中(旧版)两条路径结果一致;
* 并发连续更正的版本完整性与缓存按提交顺序更新(真实 uvicorn 服务)。
"""

from __future__ import annotations

import json
import random
import threading
import time

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.main import create_app

WH = "weighhouse-01"
OTHER_WH = "weighhouse-02"
DAY = "2026-11-28"
OTHER_DAY = "2026-11-29"


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def slip(ticket, hh, mm, net, day=DAY, tz="Z"):
    return {"ticket_no": ticket,
            "weighed_at": f"{day}T{hh:02d}:{mm:02d}:00{tz}",
            "net_kg": net}


def publish(client, slips, wh=WH, day=DAY):
    return client.post(f"/api/weighhouses/{wh}/days/{day}/batches",
                       json={"slips": slips})


def get_window(client, start, end, wh=WH, day=DAY, version=None):
    params = {"start": start, "end": end}
    if version is not None:
        params["version"] = version
    return client.get(f"/api/weighhouses/{wh}/days/{day}/window",
                      params=params)


def verify_window(client, receipt, wresp):
    body = {
        "receipt": {k: receipt[k]
                    for k in ("weighhouse", "day", "version", "digest")},
        "window": wresp["window"],
        "trip_count": wresp["trip_count"],
        "net_kg": wresp["net_kg"],
        "proof": wresp["proof"],
    }
    return client.post("/api/verify", json=body)


class LeafHashCounter:
    """统计一次测试窗口内叶子哈希的实际计算次数(整建 vs 增量)。"""

    def __init__(self, monkeypatch):
        import app.merkle as merkle
        self.merkle = merkle
        self.count = 0
        self._orig_leaf = merkle.leaf_hash
        monkeypatch.setattr(merkle, "leaf_hash", self._wrapped)
        # update_levels / build_levels 内部按模块全局名引用 leaf_hash,
        # 补丁 merkle.leaf_hash 即可同时覆盖增量与整建两条路径。

    def _wrapped(self, *args, **kwargs):
        self.count += 1
        return self._orig_leaf(*args, **kwargs)

    def reset(self):
        self.count = 0


# ---------------------------------------------------------------------------
# 建树路径:首次整建,连续更正走增量
# ---------------------------------------------------------------------------

def test_first_publish_full_then_correction_incremental(client, monkeypatch):
    counter = LeafHashCounter(monkeypatch)

    counter.reset()
    r1 = publish(client, [slip("A1", 8, 0, 1000), slip("A2", 9, 0, 2000)])
    assert r1.status_code == 201, r1.text
    full_leaf_hashes = counter.count
    # 整建:全部 1441 个数据叶都要算(填充叶用 pad_hash,不计入)
    assert full_leaf_hashes == 1441

    # 只改一张磅单(分钟桶 08:00 的净重)
    counter.reset()
    r2 = publish(client, [slip("A1", 8, 0, 1500), slip("A2", 9, 0, 2000)])
    assert r2.status_code == 201
    incremental_leaf_hashes = counter.count
    # 增量:仅受影响的累计边界(08:01 起到日末)重算,远少于整建
    assert 0 < incremental_leaf_hashes < full_leaf_hashes

    # 缓存登记为最新版 v2
    cache = client.app.state.tree_cache
    entry = cache.get(WH, DAY)
    assert entry is not None and entry.version == 2

    # 两版出证 + 在线复核均通过,且数据符合各自版本
    w1 = get_window(client, "08:00", "09:00", version=1).json()
    w2 = get_window(client, "08:00", "09:00", version=2).json()
    assert (w1["trip_count"], w1["net_kg"]) == (1, 1000)
    assert (w2["trip_count"], w2["net_kg"]) == (1, 1500)
    receipt1 = client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts?version=1").json()[
        "receipts"][0]
    receipt2 = client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts?version=2").json()[
        "receipts"][0]
    assert verify_window(client, receipt1, w1).json()["valid"]
    assert verify_window(client, receipt2, w2).json()["valid"]


def test_incremental_root_matches_full_rebuild_over_many_corrections(
        client, monkeypatch):
    """对同一日连续随机更正,每次增量树根必须等于独立整建的树根。"""
    import app.merkle as merkle
    rng = random.Random(424242)

    def random_slips(n):
        tickets = rng.sample(range(100_000), n)
        return [slip(f"T{t:05d}", rng.randrange(24), rng.randrange(60),
                     rng.randrange(1, 30_000)) for t in tickets]

    expected_roots = []
    for v in range(1, 7):
        slips_ = random_slips(rng.randrange(0, 25))
        r = publish(client, slips_)
        assert r.status_code == 201, r.text
        # 独立按原法整建,与响应里的树根比对
        buckets = [[0, 0] for _ in range(1440)]
        for s in slips_:
            hh, mm = int(s["weighed_at"][11:13]), int(s["weighed_at"][14:16])
            buckets[hh * 60 + mm][0] += 1
            buckets[hh * 60 + mm][1] += s["net_kg"]
        prefix = merkle.prefix_aggregates([(c, n) for c, n in buckets])
        full_root = merkle.tree_root(merkle.build_levels(prefix)).hex()
        expected_roots.append(full_root)
        assert r.json()["tree_root"] == full_root

    # 每个版本的回执树根都与独立整建一致
    receipts = client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts").json()["receipts"]
    assert [x["tree_root"] for x in receipts] == expected_roots


# ---------------------------------------------------------------------------
# 日末抵消 / 汇总相同
# ---------------------------------------------------------------------------

def test_end_of_day_cancelling_correction_changes_root(client):
    # v1: 08:00 两车 2000kg,10:00 一车 1000kg
    publish(client, [slip("C1", 8, 0, 2000), slip("C2", 8, 0, 0),
                     slip("C3", 10, 0, 1000)])
    r1 = client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts?version=1").json()[
        "receipts"][0]

    # v2: 08:00 减为一车 1000kg,10:00 增为两车 2000kg —— 日末总量相同
    r2 = publish(client, [slip("C1", 8, 0, 1000),
                          slip("C3", 10, 0, 1000),
                          slip("C4", 10, 0, 1000)])
    receipt2 = r2.json()
    assert r2.json()["version"] == 2
    assert r2.json()["slip_count"] == 3
    assert r2.json()["net_kg_total"] == r1["net_kg_total"] == 3000
    # 中途累计值变化 -> 树根变化(但日末边界相同)
    assert receipt2["tree_root"] != r1["tree_root"]

    # 两版时窗出证反映中途差异,且各自复核通过
    w1 = get_window(client, "08:00", "09:00", version=1).json()
    w2 = get_window(client, "08:00", "09:00", version=2).json()
    assert (w1["trip_count"], w1["net_kg"]) == (2, 2000)
    assert (w2["trip_count"], w2["net_kg"]) == (1, 1000)
    assert verify_window(client, r1, w1).json()["valid"]
    assert verify_window(client, receipt2, w2).json()["valid"]


def test_identical_summary_publishes_new_receipt_without_hashing(
        client, monkeypatch):
    slips_ = [slip("S1", 8, 0, 1000), slip("S2", 9, 30, 700)]
    r1 = publish(client, slips_).json()
    counter = LeafHashCounter(monkeypatch)
    counter.reset()

    # 完全相同的分时汇总再发一次
    r2 = publish(client, slips_).json()
    assert r2["version"] == r1["version"] + 1
    assert r2["tree_root"] == r1["tree_root"]          # 树根相同
    assert r2["digest"] != r1["digest"]                # 版号不同 -> 新回执
    assert counter.count == 0                          # 无叶子需要重算

    cache = client.app.state.tree_cache
    assert cache.get(WH, DAY).version == 2
    # 新版照常出证、复核
    w = get_window(client, "08:00", "24:00").json()
    assert w["version"] == 2 and w["net_kg"] == 1700
    assert verify_window(client, r2, w).json()["valid"]


# ---------------------------------------------------------------------------
# 单条缓存:替换、驱逐、失败不污染
# ---------------------------------------------------------------------------

def test_cache_holds_single_entry_and_evicts(client):
    publish(client, [slip("D1", 8, 0, 100)], wh=WH, day=DAY)
    cache = client.app.state.tree_cache
    assert cache.stats()["weighhouse"] == WH

    # 同一磅房另一日发布 -> 单条缓存被替换
    publish(client, [slip("D2", 8, 0, 200, day=OTHER_DAY)],
            wh=WH, day=OTHER_DAY)
    stats = cache.stats()
    assert (stats["weighhouse"], stats["day"], stats["version"]) == (
        WH, OTHER_DAY, 1)
    # 被驱逐的日仍可出证:缓存未命中,按原法由入库数据重建
    w = get_window(client, "08:00", "09:00", wh=WH, day=DAY, version=1)
    assert w.status_code == 200
    assert w.json()["trip_count"] == 1 and w.json()["net_kg"] == 100

    # 另一磅房同日发布 -> 同样整体替换
    publish(client, [slip("D3", 8, 0, 300)], wh=OTHER_WH, day=DAY)
    stats = cache.stats()
    assert stats["weighhouse"] == OTHER_WH and stats["day"] == DAY
    assert cache.get(WH, DAY) is None


def test_failed_publish_does_not_touch_cache(client):
    r1 = publish(client, [slip("F1", 8, 0, 1000)])
    assert r1.status_code == 201
    cache = client.app.state.tree_cache
    before = cache.stats()
    assert before["version"] == 1

    # 批内重单 409、越日 400:均在校验阶段失败,事务回滚
    r = publish(client, [slip("DUP", 9, 0, 1), slip("DUP", 9, 1, 2)])
    assert r.status_code == 409
    r = publish(client, [slip("OUT", 8, 0, 1, day=OTHER_DAY)])
    assert r.status_code == 400

    # 缓存仍是 v1,默认出证数据不变
    assert cache.stats() == before
    entry = cache.get(WH, DAY)
    assert entry.version == 1
    w = get_window(client, "08:00", "09:00").json()
    assert w["version"] == 1 and w["net_kg"] == 1000

    # 模拟入库阶段失败:包装 Database.publish 使其在写事务内抛错,
    # 模拟存储层故障 -> 事务回滚,且提交回调不会执行
    db = client.app.state.db
    orig_publish = db.publish

    def broken_publish(weighhouse, day, slips, make_commitment,
                       on_commit=None):
        def broken_commitment(version):
            raise RuntimeError("injected storage failure")
        return orig_publish(weighhouse, day, slips, broken_commitment,
                            on_commit=on_commit)

    db.publish = broken_publish  # type: ignore[method-assign]
    # TestClient 默认把服务端异常抛到调用方;这里需要观察 500 响应
    with TestClient(client.app, raise_server_exceptions=False) as quiet:
        r = quiet.post(f"/api/weighhouses/{WH}/days/{DAY}/batches",
                       json={"slips": [slip("F2", 8, 0, 2000)]})
        assert r.status_code == 500
    db.publish = orig_publish  # type: ignore[method-assign]
    assert cache.get(WH, DAY).version == 1
    # 回滚后库中仍只有 v1,服务可继续正常发布
    assert publish(client, [slip("F3", 8, 0, 3000)]).status_code == 201
    assert cache.get(WH, DAY).version == 2


def test_window_cache_hit_and_miss_return_identical_proof(client):
    publish(client, [slip("P1", 7, 30, 900), slip("P2", 8, 15, 1100)])
    publish(client, [slip("P1", 7, 30, 950), slip("P2", 8, 15, 1100),
                     slip("P3", 9, 0, 400)])
    cache = client.app.state.tree_cache
    assert cache.get(WH, DAY).version == 2

    # 命中:最新版直接用缓存
    w_hit = get_window(client, "07:00", "10:00", version=2).json()
    # 未命中:显式清空进程缓存(等效进程重启/被驱逐),
    # 旧版与最新版都走原法由入库数据重建
    cache.clear()
    assert cache.get(WH, DAY) is None
    w_miss = get_window(client, "07:00", "10:00", version=2).json()
    w_old = get_window(client, "07:00", "10:00", version=1).json()

    assert w_hit == w_miss
    receipts = {r["version"]: r for r in client.get(
        f"/api/weighhouses/{WH}/days/{DAY}/receipts").json()["receipts"]}
    assert verify_window(client, receipts[2], w_miss).json()["valid"]
    assert verify_window(client, receipts[1], w_old).json()["valid"]
    # 读路径不回填缓存
    assert cache.get(WH, DAY) is None


def test_cached_tree_is_immutable_across_corrections(client):
    publish(client, [slip("I1", 8, 0, 1000)])
    entry_v1 = client.app.state.tree_cache.get(WH, DAY)
    v1_levels = [list(layer) for layer in entry_v1.levels]
    v1_prefix = list(entry_v1.prefix)

    publish(client, [slip("I1", 8, 0, 1777), slip("I2", 9, 0, 222)])

    # 旧缓存对象内容不被增量建树改写(旧版出证材料稳定)
    assert list(entry_v1.levels[0]) == v1_levels[0]
    assert [list(layer) for layer in entry_v1.levels] == v1_levels
    assert list(entry_v1.prefix) == v1_prefix
    w1 = get_window(client, "08:00", "09:00", version=1).json()
    assert w1["net_kg"] == 1000


# ---------------------------------------------------------------------------
# 并发连续更正:真实 uvicorn 服务,缓存按实际提交顺序更新
# ---------------------------------------------------------------------------

def test_concurrent_corrections_keep_cache_coherent(tmp_path):
    db_path = str(tmp_path / "conc.db")
    app = create_app(db_path)
    config = uvicorn.Config(app, host="127.0.0.1", port=0,
                            log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.time() + 15
        while time.time() < deadline and not server.started:
            time.sleep(0.05)
        assert server.started, "uvicorn 未能在时限内启动"
        port = server.servers[0].sockets[0].getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        # 先建立 v1
        with httpx.Client(base_url=base, timeout=30) as http:
            r = http.post(f"/api/weighhouses/{WH}/days/{DAY}/batches",
                          json={"slips": [slip("K0", 8, 0, 100)]})
            assert r.status_code == 201

            errors = []

            def worker(wid: int):
                try:
                    body = {"slips": [
                        slip(f"K{wid}-{i}", 8 + (i % 12), i % 60,
                             100 + wid * 10 + i)
                        for i in range(20)]}
                    resp = http.post(
                        f"/api/weighhouses/{WH}/days/{DAY}/batches",
                        json=body)
                    if resp.status_code != 201:
                        errors.append((wid, resp.status_code, resp.text))
                except Exception as exc:  # pragma: no cover - 诊断用
                    errors.append((wid, "exc", repr(exc)))

            threads = [threading.Thread(target=worker, args=(i,))
                       for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert not errors, errors

            receipts = http.get(
                f"/api/weighhouses/{WH}/days/{DAY}/receipts").json()[
                "receipts"]
            versions = [x["version"] for x in receipts]
            assert versions == list(range(1, 10))

            # 缓存中的版必须就是库中最新版,且其树根与该版回执一致
            latest = receipts[-1]
            cache_stats = app.state.tree_cache.stats()
            assert cache_stats["version"] == latest["version"] == 9
            entry = app.state.tree_cache.get(WH, DAY)
            assert entry is not None
            from app.merkle import tree_root
            assert tree_root(entry.levels).hex() == latest["tree_root"]

            # 每个旧版都仍能出证并通过无状态复核
            for receipt in receipts:
                v = receipt["version"]
                w = http.get(
                    f"/api/weighhouses/{WH}/days/{DAY}/window",
                    params={"start": "00:00", "end": "24:00",
                            "version": v}).json()
                body = {
                    "receipt": {k: receipt[k] for k in
                                ("weighhouse", "day", "version", "digest")},
                    "window": w["window"],
                    "trip_count": w["trip_count"],
                    "net_kg": w["net_kg"],
                    "proof": w["proof"],
                }
                verdict = http.post("/api/verify", json=body).json()
                assert verdict["valid"], (v, verdict)
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        assert not thread.is_alive()
