"""增量建树 update_levels 的纯函数测试。

核心性质:增量树与整棵重建的树逐层字节一致(含根),且只重算变化部分;
旧树入参不被修改;日末抵消但中途累计值变化的边界仍被识别重算。
"""

from __future__ import annotations

import random

import pytest

from app.merkle import (
    BOUNDARY_POINTS,
    MINUTES_PER_DAY,
    TREE_DEPTH,
    build_levels,
    leaf_hash,
    node_hash,
    prefix_aggregates,
    tree_root,
    update_levels,
)


def make_buckets(rng: random.Random) -> list[tuple[int, int]]:
    buckets = [(0, 0)] * MINUTES_PER_DAY
    for minute in rng.sample(range(MINUTES_PER_DAY), rng.randrange(0, 400)):
        buckets[minute] = (rng.randrange(1, 6), rng.randrange(1, 50_000))
    return list(buckets)


def perturb(rng: random.Random,
            buckets: list[tuple[int, int]]) -> list[tuple[int, int]]:
    new = list(buckets)
    for minute in rng.sample(range(MINUTES_PER_DAY), rng.randrange(1, 8)):
        new[minute] = (rng.randrange(0, 6), rng.randrange(0, 50_000))
    return new


def test_incremental_equals_full_build_randomized():
    rng = random.Random(20261129)
    for seed in range(60):
        rng.seed(1000 + seed)
        old_buckets = make_buckets(rng)
        new_buckets = perturb(rng, old_buckets)
        old_prefix = prefix_aggregates(old_buckets)
        new_prefix = prefix_aggregates(new_buckets)
        old_levels = build_levels(old_prefix)
        full_levels = build_levels(new_prefix)

        new_levels, stats = update_levels(old_prefix, new_prefix, old_levels)

        # 与整棵重建逐层字节一致
        assert len(new_levels) == TREE_DEPTH + 1
        for layer_a, layer_b in zip(new_levels, full_levels):
            assert layer_a == layer_b
        assert tree_root(new_levels) == tree_root(full_levels)
        # 统计为非全量重建,且重算叶子数等于实际变化的边界数
        assert stats["full_rebuild"] is False
        changed = [k for k in range(BOUNDARY_POINTS)
                   if old_prefix[k] != new_prefix[k]]
        assert stats["rebuilt_leaves"] == len(changed)
        assert stats["rebuilt_nodes"] >= 1


def test_update_keeps_old_tree_immutable():
    rng = random.Random(7)
    old_buckets = make_buckets(rng)
    new_buckets = perturb(rng, old_buckets)
    old_prefix = prefix_aggregates(old_buckets)
    new_prefix = prefix_aggregates(new_buckets)
    old_levels = build_levels(old_prefix)
    snapshot = [list(layer) for layer in old_levels]

    new_levels, _ = update_levels(old_prefix, new_prefix, old_levels)

    # 入参旧树逐字节不变(新版建树期间旧树仍可出证)
    assert old_levels == snapshot
    assert new_levels is not old_levels
    assert all(a is not b for a, b in zip(new_levels, old_levels))


def test_identical_prefix_recomputes_nothing():
    rng = random.Random(11)
    buckets = make_buckets(rng)
    prefix = prefix_aggregates(buckets)
    levels = build_levels(prefix)

    new_levels, stats = update_levels(prefix, prefix, levels)

    assert stats == {"full_rebuild": False,
                     "rebuilt_leaves": 0, "rebuilt_nodes": 0}
    assert tree_root(new_levels) == tree_root(levels)
    assert new_levels == levels


def test_end_of_day_cancelling_change_still_rebuilds_midday_boundaries():
    # 两个分钟桶一增一减,日末总车次/总净重完全相同,
    # 但两桶之间的所有累计边界值都发生了变化,必须重算。
    old_buckets = [(0, 0)] * MINUTES_PER_DAY
    old_buckets[100] = (2, 2000)
    old_buckets[200] = (1, 1000)
    new_buckets = list(old_buckets)
    new_buckets[100] = (1, 1000)   # 100 处减 1 车 / 1000 kg
    new_buckets[200] = (2, 2000)   # 200 处加回,日末抵消

    old_prefix = prefix_aggregates(old_buckets)
    new_prefix = prefix_aggregates(new_buckets)
    old_levels = build_levels(old_prefix)
    full_levels = build_levels(new_prefix)
    new_levels, stats = update_levels(old_prefix, new_prefix, old_levels)

    # 日末边界 P[1440] 相同,但 101..200 的边界全部变化
    assert old_prefix[MINUTES_PER_DAY] == new_prefix[MINUTES_PER_DAY]
    assert old_prefix[150] != new_prefix[150]
    assert stats["rebuilt_leaves"] == 100
    assert tree_root(new_levels) == tree_root(full_levels)
    assert tree_root(new_levels) != tree_root(old_levels)


def test_localized_change_is_cheap():
    # 仅日末附近一个桶变化:重算叶子只覆盖尾部少量边界与对数级父节点
    old_buckets = [(0, 0)] * MINUTES_PER_DAY
    old_buckets[1438] = (1, 100)
    new_buckets = list(old_buckets)
    new_buckets[1438] = (1, 250)

    old_prefix = prefix_aggregates(old_buckets)
    new_prefix = prefix_aggregates(new_buckets)
    levels = build_levels(old_prefix)
    _, stats = update_levels(old_prefix, new_prefix, levels)

    # 只有边界 1439、1440 两个累计值变化;两叶在叶层并非兄弟,
    # 上溯几层后才合并,受影响父节点仍为对数级(远少于全树 2047 个)
    assert stats["rebuilt_leaves"] == 2
    assert stats["rebuilt_nodes"] == 16
    assert stats["rebuilt_nodes"] < 2 * TREE_DEPTH


def test_update_levels_validates_inputs():
    prefix = prefix_aggregates([(0, 0)] * MINUTES_PER_DAY)
    levels = build_levels(prefix)
    with pytest.raises(ValueError):
        update_levels(prefix, prefix[:-1], levels)
    with pytest.raises(ValueError):
        update_levels(prefix, prefix, levels[:-1])


def test_single_changed_boundary_walks_all_levels_to_root():
    # 仅日末边界 P[1440] 变化:最后一个桶改值,P[0..1439] 不变
    old_buckets = [(0, 0)] * MINUTES_PER_DAY
    old_buckets[1439] = (1, 10)
    new_buckets = list(old_buckets)
    new_buckets[1439] = (2, 20)
    old_prefix = prefix_aggregates(old_buckets)
    new_prefix = prefix_aggregates(new_buckets)
    assert old_prefix[:MINUTES_PER_DAY] == new_prefix[:MINUTES_PER_DAY]

    levels = build_levels(old_prefix)
    full_levels = build_levels(new_prefix)
    new_levels, stats = update_levels(old_prefix, new_prefix, levels)

    assert stats["rebuilt_leaves"] == 1
    assert stats["rebuilt_nodes"] == TREE_DEPTH
    assert tree_root(new_levels) == tree_root(full_levels)


def test_hashes_are_deterministic_primitives():
    # 守护:叶子/节点哈希为确定性纯函数(缓存复用的前提)
    assert leaf_hash(3, 9, 800) == leaf_hash(3, 9, 800)
    a, b = leaf_hash(1, 1, 1), leaf_hash(2, 2, 2)
    assert node_hash(a, b) == node_hash(a, b)
