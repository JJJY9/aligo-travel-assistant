"""
短期记忆（进程内实现）测试（无需 Redis / API Key）

运行：python tests/test_short_term_memory.py
"""
import json
import os
import sys

import pytest

project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, project_root)

from context.short_term_memory import ShortTermMemory, _iso_order_key


@pytest.fixture(autouse=True)
def _isolated_short_term_state():
    """隔离进程级状态：注册表与降级冷却不能跨用例泄漏。"""
    from context import short_term_memory as module

    with module._PENDING_JOURNALS_LOCK:
        module._PENDING_JOURNALS.clear()
    module._redis_degraded_until = 0.0
    yield
    with module._PENDING_JOURNALS_LOCK:
        module._PENDING_JOURNALS.clear()
    module._redis_degraded_until = 0.0


def _seeded() -> ShortTermMemory:
    memory = ShortTermMemory()
    for role, content in [
        ("user", "问题 1"),
        ("assistant", "回答 1"),
        ("user", "问题 2"),
        ("assistant", "回答 2"),
    ]:
        memory.add_message(role, content)
    return memory


def test_truncate_pair():
    memory = _seeded()
    assert memory.truncate_last_turn() == 2
    assert [item["content"] for item in memory.messages] == ["问题 1", "回答 1"]
    print("✓ 删除最后一轮（成对）")


def test_truncate_expect_mismatch_keeps_history():
    memory = _seeded()
    assert memory.truncate_last_turn("其它问题") == 0
    assert len(memory.messages) == 4, "内容不一致时不应删除任何消息"
    print("✓ expect 不一致时保留历史")


def test_truncate_turn_id_mismatch_keeps_history():
    """回合 id 不一致时不删除：跨实例同文本提问不会被误删。"""
    memory = ShortTermMemory()
    memory.add_message(
        "user", "同一句提问", metadata={"client_turn_id": "t-other"}
    )
    memory.add_message("assistant", "回答")
    assert memory.truncate_last_turn("同一句提问", "t-mine") == 0
    assert len(memory.messages) == 2, "回合 id 不一致时不应删除"
    assert memory.truncate_last_turn("同一句提问", "t-other") == 2
    assert memory.messages == []
    print("✓ 回合 id 不一致时保留历史")


def test_note_redis_operation_success_resets_availability():
    """成功操作复位 Redis 可用性标记（天气 / 偏好版本路径与失败标记对称）。"""
    from context import short_term_memory as module

    module.note_redis_operation_failure(ConnectionError("down"))
    assert module.redis_short_term_available() is False
    module.note_redis_operation_success()
    assert module.redis_short_term_available() is True
    print("✓ Redis 成功操作复位可用性标记")


def test_truncate_turn_id_falls_back_without_metadata():
    """消息没有回合 id（回填 / 旧数据）时退回内容匹配，不能因缺 id 拒删。"""
    memory = ShortTermMemory()
    memory.add_message("user", "回填提问")
    assert memory.truncate_last_turn("回填提问", "t1") == 1
    assert memory.messages == []
    print("✓ 缺少回合 id 时退回内容匹配")


def test_truncate_empty_turn_id_skips_check():
    """空串 turn_id 视为「无回合 id」（与 Redis Lua 口径一致）。"""
    memory = ShortTermMemory()
    memory.add_message("user", "问", metadata={"client_turn_id": "t1"})
    assert memory.truncate_last_turn("问", "") == 1
    print("✓ 空串回合 id 按无 id 处理")


def test_seed_fallback_carries_turn_ids():
    """回填到影子缓存时，用户消息从紧随其后的助手 _meta 补回合 id。"""
    from context import short_term_memory as module

    memory = module.RedisShortTermMemory(
        _BrokenRedis(), "s-seed", max_turns=5, user_id="u1"
    )
    assistant = json.dumps(
        {"answer": "好的", "_meta": {"client_turn_id": "t-seed"}},
        ensure_ascii=False,
    )
    memory.seed_fallback_context(
        [
            {"role": "user", "content": "帮我改行程"},
            {"role": "assistant", "content": assistant},
        ]
    )
    recent = memory.get_recent_context()
    assert recent[0]["metadata"] == {"client_turn_id": "t-seed"}, recent[0]
    assert recent[1]["metadata"] == {}, recent[1]
    print("✓ 回填影子缓存携带回合 id")


def test_truncate_trailing_user_only():
    memory = ShortTermMemory()
    memory.add_message("user", "只有提问")
    assert memory.truncate_last_turn("只有提问") == 1
    assert memory.messages == []
    print("✓ 只剩提问时只删除提问")


def test_inprocess_truncate_rejects_future_timestamp():
    """cutoff 守卫与 Lua 同口径：未来时间戳拒删，但精确匹配的回合 id 例外。"""
    from datetime import datetime, timedelta

    memory = ShortTermMemory(max_turns=10)
    future = (datetime.now() + timedelta(hours=1)).isoformat()
    memory.add_message("user", "未来的提问", timestamp=future)
    memory.add_message("assistant", "回答", timestamp=future)
    # 无回合 id / 回合 id 不匹配：cutoff 拒删（校验顺序与 Lua 一致）
    assert memory.truncate_last_turn("未来的提问") == 0
    assert memory.truncate_last_turn("未来的提问", turn_id="t-other") == 0
    assert len(memory.messages) == 2

    # 完全匹配的回合 id 是精确身份：跳过 cutoff（显式删除不被时钟超前
    # 挡住——长期记忆已删、短期留着会让旧问答继续进入模型上下文）
    identified = ShortTermMemory(max_turns=10)
    identified.add_message(
        "user",
        "未来的提问",
        metadata={"client_turn_id": "t1"},
        timestamp=future,
    )
    identified.add_message("assistant", "回答", timestamp=future)
    assert identified.truncate_last_turn("未来的提问", turn_id="t1") == 2

    # 过去时间戳照常删除
    past = (datetime.now() - timedelta(hours=1)).isoformat()
    normal = ShortTermMemory(max_turns=10)
    normal.add_message("user", "正常提问", timestamp=past)
    normal.add_message("assistant", "回答", timestamp=past)
    assert normal.truncate_last_turn("正常提问") == 2
    print("✓ 进程内截断与 Lua 同口径（未来时间戳拒删 / 精确回合 id 例外）")


def test_truncate_empty():
    assert ShortTermMemory().truncate_last_turn() == 0
    print("✓ 空历史返回 0")


def test_truncate_expect_without_user_message_returns_zero():
    """末尾只有助手消息（无用户提问可校验）时 expect 截断返回 0。"""
    memory = ShortTermMemory()
    memory.add_message("assistant", "只有回答")
    assert memory.truncate_last_turn("问") == 0
    assert len(memory.messages) == 1
    print("✓ 无用户提问时 expect 截断返回 0")


def test_get_context_string_formats_and_skips_bad_entries(monkeypatch):
    """上下文文本：空历史提示、角色格式化；Redis 路径跳过形状非法的条目。"""
    memory = ShortTermMemory()
    assert memory.get_context_string() == "无历史对话"
    memory.add_message("user", "你好")
    memory.add_message("assistant", "您好")
    assert memory.get_context_string() == "用户: 你好\n助手: 您好"

    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    redis_memory = module.RedisShortTermMemory(
        client, "s-ctx", max_turns=5, user_id="u1"
    )
    assert redis_memory.get_context_string() == "无历史对话"
    redis_memory.add_message("user", "你好")
    redis_memory.add_message("assistant", "您好")
    assert redis_memory.get_context_string() == "用户: 你好\n助手: 您好"
    client.data.append("null")
    client.data.append(json.dumps({"role": 1, "content": "x"}))
    client.data.append(json.dumps({"role": "user", "content": None}))
    assert redis_memory.get_context_string() == "用户: 你好\n助手: 您好"
    print("✓ 上下文文本格式化与非法条目跳过")


def test_reset_redis_degraded_clears_cooldown(monkeypatch):
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 12345.0)
    module.reset_redis_degraded()
    assert module._redis_degraded_until == 0.0
    print("✓ reset_redis_degraded 清空降级冷却")


def test_max_turns_evicts_oldest():
    memory = ShortTermMemory(max_turns=2)
    for index in range(3):
        memory.add_message("user", f"问题 {index}")
        memory.add_message("assistant", f"回答 {index}")
    assert len(memory.messages) == 4
    assert memory.messages[0]["content"] == "问题 1"
    print("✓ max_turns 滑动窗口淘汰最旧消息")


def test_recent_context_and_string():
    memory = _seeded()
    recent = memory.get_recent_context(1)
    assert [item["content"] for item in recent] == ["问题 2", "回答 2"]
    text = memory.get_context_string(1)
    assert "用户: 问题 2" in text and "助手: 回答 2" in text
    assert "问题 1" not in text
    print("✓ get_recent_context / get_context_string 按轮截取")


def test_statistics_and_clear():
    memory = _seeded()
    stats = memory.get_statistics()
    assert stats["total_messages"] == 4
    assert stats["max_turns"] == 10
    assert stats["oldest_message_time"] and stats["newest_message_time"]
    memory.clear()
    assert memory.messages == []
    assert memory.get_statistics()["total_messages"] == 0
    assert memory.get_context_string() == "无历史对话"
    print("✓ 统计信息与 clear")


class _BrokenRedis:
    """所有操作都抛连接错误的 Redis 桩。"""

    def pipeline(self):
        raise ConnectionError("redis down")

    def lrange(self, *args, **kwargs):
        raise ConnectionError("redis down")

    def delete(self, *args, **kwargs):
        raise ConnectionError("redis down")

    def eval(self, *args, **kwargs):
        raise ConnectionError("redis down")

    def llen(self, *args, **kwargs):
        raise ConnectionError("redis down")

    def lindex(self, *args, **kwargs):
        raise ConnectionError("redis down")


def test_redis_failure_falls_back_to_memory(monkeypatch):
    """Redis 运行中故障时短期记忆回退进程内缓存，对话不应 500。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    memory = module.RedisShortTermMemory(
        _BrokenRedis(), "s1", max_turns=2, user_id="u1"
    )
    memory.add_message("user", "问题")
    memory.add_message("assistant", "回答")
    assert [m["content"] for m in memory.get_recent_context()] == ["问题", "回答"]
    assert memory.get_statistics()["total_messages"] == 2
    assert memory.truncate_last_turn("问题") == 2
    assert memory.get_recent_context() == []
    assert module.redis_short_term_degraded() is True
    print("✓ Redis 短期记忆故障回退进程内缓存")


def test_redis_recovery_resets_degraded(monkeypatch):
    """冷却结束后一次成功的 Redis 调用应清除降级标记。"""
    import time

    from context import short_term_memory as module

    memory = module.RedisShortTermMemory(_BrokenRedis(), "s1")
    # 冷却结束（标记为过去）后走 Redis 成功路径，降级标记保持清除
    monkeypatch.setattr(module, "_redis_degraded_until", time.monotonic() - 1)
    assert memory._redis(lambda: "ok", lambda: "fallback") == "ok"
    assert module.redis_short_term_degraded() is False
    print("✓ Redis 恢复后清除降级标记")


def test_none_client_recovers_via_factory(monkeypatch):
    """构造时拿不到客户端（工厂冷却）：恢复后自动重新接入共享 Redis。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = object()
    state = {"calls": 0}

    def factory():
        state["calls"] += 1
        return client if state["calls"] >= 2 else None

    memory = module.RedisShortTermMemory(
        None, "s-factory", user_id="u-factory", client_factory=factory
    )
    result, used = memory._call_redis(lambda: "ok", lambda: "fb")
    assert (result, used) == ("fb", False), "工厂未恢复：走影子缓存"
    assert module.redis_short_term_degraded() is False, (
        "没有客户端不应置位进程级降级标志（会拖累其它健康会话）"
    )
    result, used = memory._call_redis(lambda: "ok", lambda: "fb")
    assert (result, used) == ("ok", True)
    assert memory.client is client
    print("✓ client=None 的实例在工厂恢复后重新接入")


def test_broken_client_re_resolved_after_failure(monkeypatch):
    """有工厂时操作失败丢弃坏客户端：冷却结束经由工厂拿到健康客户端。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    healthy = object()
    memory = module.RedisShortTermMemory(
        _BrokenRedis(),
        "s-heal",
        user_id="u-heal",
        client_factory=lambda: healthy,
    )

    def broken_op():
        raise ConnectionError("redis down")

    memory._call_redis(broken_op, lambda: "fb")
    assert memory.client is None, "失败后应丢弃坏客户端"
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    result, used = memory._call_redis(lambda: "ok", lambda: "fb")
    assert (result, used) == ("ok", True)
    assert memory.client is healthy
    print("✓ 故障后经工厂重新解析客户端")


class _FlakyRedis:
    """可切换故障的假 Redis（实现短期记忆用到的最小命令集）。"""

    def __init__(self):
        self.fail = False
        self.fail_after_apply = False
        self.data: list[str] = []
        self.applied: dict[str, set[str]] = {}
        self.seen: dict[str, set[str]] = {}
        self.seenq: dict[str, list[str]] = {}
        self.tomb: dict[str, set[str]] = {}
        self.markers: dict[str, str] = {}
        self.marker_ttls: list[str] = []
        self.tomb_ttls: list[int] = []
        self.eval_calls = 0
        # 会话删除墓碑（ADD 脚本 KEYS[6]）：命中时脚本拒绝追加
        self.deleted_sessions: set[str] = set()

    def _check(self):
        if self.fail:
            raise ConnectionError("redis down")

    def lrange(self, key, start, end):
        # Redis 的 end 是闭区间，-1 表示最后一条（Python 切片 end 是开区间）
        self._check()
        data = list(self.data)
        return data[start:] if end == -1 else data[start:end + 1]

    def delete(self, *keys):
        self._check()
        for key in keys:
            if key.endswith(":applied"):
                self.applied.pop(key, None)
            elif key.endswith(":seenq"):
                self.seenq.pop(key, None)
            elif key.endswith(":seen"):
                self.seen.pop(key, None)
            elif key.endswith(":tomb"):
                self.tomb.pop(key, None)
            elif ":op:" in key:
                self.markers.pop(key, None)
            else:
                self.data.clear()
        return len(keys)

    def _bucket(self, key):
        if key.endswith(":seen"):
            return self.seen
        if key.endswith(":tomb"):
            return self.tomb
        return self.applied

    def sadd(self, key, *members):
        self._check()
        bucket = self._bucket(key).setdefault(key, set())
        bucket.update(members)
        return len(members)

    def srem(self, key, *members):
        self._check()
        store = self._bucket(key)
        bucket = store.get(key)
        if bucket is None:
            return 0
        removed = 0
        for member in members:
            if member in bucket:
                bucket.remove(member)
                removed += 1
        if not bucket:
            store.pop(key, None)
        return removed

    def expire(self, key, ttl):
        self._check()
        return 1

    def eval(self, script, numkeys, *keys_and_args):
        """按 redis-py 的 eval(script, numkeys, *keys_and_args) 解析。"""
        self._check()
        self.eval_calls += 1
        keys = list(keys_and_args[:numkeys])
        args = list(keys_and_args[numkeys:]) or [""]
        if "local tomb = KEYS[1]" in script:
            # 墓碑原子写入：SADD 指纹 + EXPIRE + SREM seen + 按原文 LREM
            # 间隙复活副本（ARGV: TTL, 条数, tombq 上限, 指纹…, 删除明细…）
            tomb = self.tomb.setdefault(keys[0], set())
            count = int(args[1]) if len(args) > 1 and args[1] else 0
            ids = list(args[3 : 3 + count])
            raws = list(args[3 + count :])
            tomb.update(ids)
            self.tomb_ttls.append(int(args[0]) if args and args[0] else 0)
            seen = self.seen.get(keys[1])
            if seen is not None:
                for member in ids:
                    seen.discard(member)
                if not seen:
                    self.seen.pop(keys[1], None)
            if len(keys) > 2:
                queue = self.seenq.get(keys[2])
                if queue is not None:
                    self.seenq[keys[2]] = [
                        item for item in queue if item not in set(ids)
                    ]
                    if not self.seenq[keys[2]]:
                        self.seenq.pop(keys[2], None)
            if raws:
                self.data = [item for item in self.data if item not in set(raws)]
            return 1
        if "ipairs(stale)" in script:
            # 条件清空：只删除 cutoff 之前写入的消息；时间戳两侧按
            # _iso_order_key 归一（与真实 Lua 的 timestamp_key 同口径）；
            # 列表删空时清 seen 与 tomb（KEYS[2] / KEYS[3]）
            cut_key = _iso_order_key(args[0] if args else "")

            def _drop_if_empty() -> None:
                if not self.data:
                    if len(keys) > 1:
                        self.seen.pop(keys[1], None)
                    if len(keys) > 3:
                        self.seenq.pop(keys[3], None)
                    if len(keys) > 2:
                        self.tomb.pop(keys[2], None)

            if not cut_key:
                count = len(self.data)
                self.data.clear()
                _drop_if_empty()
                return count
            stale = 0
            kept = []
            for raw in self.data:
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    msg = None
                timestamp = (
                    _iso_order_key(msg.get("timestamp"))
                    if isinstance(msg, dict)
                    else ""
                )
                if timestamp and timestamp <= cut_key:
                    stale += 1
                else:
                    kept.append(raw)
            self.data = kept
            _drop_if_empty()
            return stale
        if "SADD" in script:
            # 幂等追加：按 op_id / 内容指纹 / 删除墓碑去重后 RPUSH，
            # 窗口裁剪与 TTL 略去。KEYS[6]（会话删除墓碑）命中时整批拒绝：
            # 与真实 Lua 的原子 EXISTS 检查同语义
            if len(keys) > 5 and keys[5] in self.deleted_sessions:
                return 0
            applied = self.applied.setdefault(keys[1], set())
            seen = self.seen.setdefault(keys[2], set())
            tomb = self.tomb.setdefault(keys[3], set())
            queue = self.seenq.setdefault(keys[4], []) if len(keys) > 4 else None
            window = int(args[0])
            pushed = 0
            # ARGV：窗口、消息 TTL、墓碑 TTL，随后每 4 个一组
            for index in range(3, len(args) - 3, 4):
                op_id = args[index]
                content_id = args[index + 1]
                # args[index + 2] 是模式（append / ordered）：桩不做时间序
                # 插入，统一按追加处理
                payload = args[index + 3]
                if op_id in applied:
                    continue
                if content_id and content_id in seen:
                    continue
                if content_id and content_id in tomb:
                    # 已删除消息的墓碑：重放 / 回填不能写回窗口
                    continue
                applied.add(op_id)
                if content_id:
                    seen.add(content_id)
                    if queue is not None:
                        queue.append(content_id)
                self.data.append(payload)
                pushed += 1
            if pushed:
                self.data = self.data[-window:]
                if queue is not None and len(queue) > window * 4:
                    evicted = queue[: len(queue) - window * 4]
                    self.seenq[keys[4]] = queue[len(queue) - window * 4:]
                    for item in evicted:
                        seen.discard(item)
            return pushed
        if "LREM" in script:
            removed = 0
            for payload in args:
                kept = []
                for item in self.data:
                    if item == payload:
                        removed += 1
                    else:
                        kept.append(item)
                self.data = kept
            # 与真实 Lua 一致：删空时清 seen（回填恢复窗口外更早轮次；
            # 已删除内容由 :tomb 墓碑挡住）
            if not self.data and len(keys) > 1:
                self.seen.pop(keys[1], None)
                if len(keys) > 2:
                    self.seenq.pop(keys[2], None)
            return removed
        # 截断脚本：角色判断、内容校验、一次性标记与 cutoff 与 Lua 对应
        marker = keys[1] if len(keys) > 1 else None
        check = args[0] if args else "0"
        expected = args[1] if len(args) > 1 else ""
        marker_ttl = args[2] if len(args) > 2 else ""
        cutoff = args[3] if len(args) > 3 else ""
        if marker is not None:
            if marker in self.markers:
                # 与真实 Lua 一致：标记只存计数，删除明细在短 TTL 的
                # ``:del`` 旁键里（重放据此补写墓碑）；旁键已过期则只回计数
                detail = self.markers.get(f"{marker}:del")
                if detail is not None:
                    return detail
                return self.markers[marker]
            self.markers[marker] = '{"count": -1, "deleted": []}'
            self.marker_ttls.append(marker_ttl)
        if not self.data:
            return 0
        count = 1
        user_raw = None
        try:
            last = json.loads(self.data[-1])
        except json.JSONDecodeError:
            last = None
        if isinstance(last, dict) and last.get("role") == "assistant" and len(self.data) >= 2:
            try:
                prev = json.loads(self.data[-2])
            except json.JSONDecodeError:
                prev = None
            if isinstance(prev, dict) and prev.get("role") == "user":
                count = 2
                user_raw = self.data[-2]
        elif isinstance(last, dict) and last.get("role") == "user":
            user_raw = self.data[-1]
        # 回合 id 校验在前（与真实脚本一致）：完全匹配是精确身份，跳过
        # cutoff 守卫；归一化比较（空格 → 'T'、截断 26 字符）与 Lua 同口径
        turn_id = args[4] if len(args) > 4 else ""
        identified = False
        if turn_id:
            if user_raw is None:
                return 0
            try:
                tid_user = json.loads(user_raw)
            except json.JSONDecodeError:
                return 0
            if not isinstance(tid_user, dict):
                return 0
            meta = tid_user.get("metadata")
            got = ""
            if isinstance(meta, dict) and isinstance(
                meta.get("client_turn_id"), str
            ):
                got = meta["client_turn_id"]
            if got and got != turn_id:
                return 0
            identified = bool(got)
        # cutoff 对有无内容校验的删除都生效（与真实脚本一致）；精确回合
        # id 不参与 cutoff 判定
        if not identified and cutoff and user_raw is not None:
            try:
                cut_user = json.loads(user_raw)
            except json.JSONDecodeError:
                cut_user = None
            if isinstance(cut_user, dict):
                timestamp = _iso_order_key(cut_user.get("timestamp"))
                cutoff_key = _iso_order_key(cutoff)
                if timestamp and cutoff_key and timestamp > cutoff_key:
                    return 0
        if check == "1":
            if user_raw is None:
                return 0
            try:
                user = json.loads(user_raw)
            except json.JSONDecodeError:
                return 0
            if not isinstance(user, dict) or user.get("role") != "user":
                return 0
            content = user.get("content")
            if not isinstance(content, str):
                return 0
            if content.strip() != expected:
                return 0
        deleted = list(self.data[-count:])
        del self.data[-count:]
        if not self.data:
            # 与真实 Lua 一致：删空整键清 seen（回填恢复窗口外更早轮次；
            # 本次删除的条目由 _remember_deleted 写入 :tomb 墓碑）
            seen_key_name = args[5] if len(args) > 5 else ""
            if seen_key_name:
                self.seen.pop(seen_key_name, None)
        # 与真实 Lua 一致返回删除明细（调用方据此写墓碑），并把明细写进
        # ``:del`` 旁键（标记只留计数）——响应丢失后的重放从旁键取明细
        result = json.dumps({"count": count, "deleted": deleted}, ensure_ascii=False)
        if marker is not None:
            self.markers[f"{marker}:del"] = result
            self.markers[marker] = json.dumps({"count": count}, ensure_ascii=False)
        return result

    def llen(self, key):
        self._check()
        return len(self.data)

    def lindex(self, key, index):
        self._check()
        return self.data[index]


def test_shadow_cache_mirrors_truncate(monkeypatch):
    """Redis 截断成功时影子缓存同步删除，故障回退不会读回已删除的一轮。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    for role, content in [
        ("user", "Q1"),
        ("assistant", "A1"),
        ("user", "Q2"),
        ("assistant", "A2"),
    ]:
        memory.add_message(role, content)
    assert memory.truncate_last_turn("Q2") == 2

    client.fail = True
    messages = memory.get_recent_context()
    assert [item["content"] for item in messages] == ["Q1", "A1"]
    print("✓ 影子缓存镜像截断，故障时不复活已删除轮次")


def test_truncate_last_turn_skips_turns_written_after_cutoff(monkeypatch):
    """另一实例在删除发起之后写入的同文本新轮次不能被在线截断误删。"""
    from datetime import datetime, timedelta

    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    memory.add_message("user", "Q")
    memory.add_message("assistant", "A")
    # 模拟另一实例在本实例发起删除之后写入的新一轮（时间戳晚于 cutoff）
    future = (datetime.now() + timedelta(minutes=5)).isoformat()
    client.data.append(
        json.dumps({"role": "user", "content": "Q", "timestamp": future},
                   ensure_ascii=False)
    )
    client.data.append(
        json.dumps({"role": "assistant", "content": "A2", "timestamp": future},
                   ensure_ascii=False)
    )
    assert memory.truncate_last_turn("Q") == 0, "cutoff 之后写入的新轮次不能被删"
    assert len(client.data) == 4, "新写入的一轮必须原样保留"
    print("✓ 在线截断带 cutoff，不误删发起之后写入的同文本新轮次")


def test_shadow_cache_mirrors_clear(monkeypatch):
    """清空对话后 Redis 故障回退，影子缓存不能把已清空的对话读回来。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")
    memory.clear()

    client.fail = True
    assert memory.get_recent_context() == []
    print("✓ 影子缓存镜像清空")


def test_outage_writes_replayed_after_recovery(monkeypatch):
    """故障期间新增的消息在 Redis 恢复后补写，上下文不丢轮次。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")

    client.fail = True
    memory.add_message("user", "Q2")
    memory.add_message("assistant", "A2")
    assert [item["content"] for item in memory.get_recent_context()] == [
        "Q1",
        "A1",
        "Q2",
        "A2",
    ]

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    messages = memory.get_recent_context()
    assert [item["content"] for item in messages] == ["Q1", "A1", "Q2", "A2"]
    assert module.redis_short_term_degraded() is False
    print("✓ 故障期消息在恢复后补写")


class _EvalApplyThenFailRedis(_FlakyRedis):
    """截断脚本已执行但响应丢失：eval 生效后抛连接错误（只丢一次）。"""

    def eval(self, script, numkeys, *keys_and_args):
        result = super().eval(script, numkeys, *keys_and_args)
        if self.fail_after_apply:
            self.fail_after_apply = False
            raise ConnectionError("response lost after script")
        return result


def _message(role: str, content: str, timestamp: str) -> str:
    return json.dumps(
        {"role": role, "content": content, "timestamp": timestamp, "metadata": {}},
        ensure_ascii=False,
    )


def test_outage_backlog_is_bounded(monkeypatch):
    """长时间故障时操作日志有界，进程内存不会无限增长。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=2, user_id="u1")

    client.fail = True
    for index in range(200):
        memory.add_message("user" if index % 2 == 0 else "assistant", f"m{index}")
    assert len(memory._pending_ops) <= max(64, 2 * 8), "操作日志应有上界"

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    messages = memory.get_recent_context()
    assert [item["content"] for item in messages] == ["m196", "m197", "m198", "m199"]
    assert len(client.data) == 4
    print("✓ 故障期操作日志有界（重放后仍只保留最近窗口）")


def test_replay_dedupes_committed_payload(monkeypatch):
    """写入已在 Redis 生效但响应丢失时，恢复补写不能重复追加同一条消息。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _EvalApplyThenFailRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")

    client.fail_after_apply = True
    memory.add_message("user", "Q2")
    assert memory._pending_ops, "响应丢失时消息应进入操作日志"
    assert len(client.data) == 3, "写入本身已在服务端生效"

    client.fail_after_apply = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    messages = memory.get_recent_context()
    assert [item["content"] for item in messages] == ["Q1", "A1", "Q2"], "补写不能重复"
    assert memory._pending_ops == []
    print("✓ 补写按已提交内容去重（至少一次语义不重复）")


def test_outage_truncate_replays_on_recovery(monkeypatch):
    """故障期间删除的轮次不能在恢复后从 Redis 复活（按完整消息项精确删除）。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    for role, content in [
        ("user", "Q1"),
        ("assistant", "A1"),
        ("user", "Q2"),
        ("assistant", "A2"),
    ]:
        memory.add_message(role, content)

    client.fail = True
    assert memory.truncate_last_turn("Q2") == 2
    assert [item["content"] for item in memory.get_recent_context()] == ["Q1", "A1"]

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    messages = memory.get_recent_context()
    assert [item["content"] for item in messages] == ["Q1", "A1"], (
        "恢复后已删除的轮次不能从 Redis 复活"
    )
    assert len(client.data) == 2
    print("✓ 故障期截断在恢复后精确删除")


def test_outage_clear_replay_clears_seen_fingerprints(monkeypatch):
    """故障期清空恢复后重放：seen 指纹必须一并清掉（否则回填被永久跳过）。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")
    seen = module.seen_key(memory.key)
    assert client.seen.get(seen), "写入后应有 seen 指纹"

    client.fail = True
    memory.clear()

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert memory.get_recent_context() == []
    assert client.data == []
    assert not client.seen.get(seen), (
        "清空重放必须删除 seen 指纹，否则回填 / 重放的同批历史被永久跳过"
    )
    print("✓ 故障期清空重放同时清 seen 指纹")


def test_outage_truncate_replay_records_tombstones(monkeypatch):
    """故障期截断删空：重放清 seen（回填可恢复更早轮次）并写 :tomb 墓碑。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")
    seen = module.seen_key(memory.key)
    tomb = module.tomb_key(memory.key)
    original = list(client.data)
    assert client.seen.get(seen)

    client.fail = True
    assert memory.truncate_last_turn("Q1") == 2

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert memory.get_recent_context() == []
    assert client.data == []
    assert not client.seen.get(seen), "删空时 seen 应清（回填恢复更早轮次）"
    assert client.tomb.get(tomb), "被删除消息必须写入 :tomb 墓碑"

    # 同一内容重放：被墓碑拦截（不能复活已删除的问答）
    message = json.loads(original[0])
    client.eval(
        module._ADD_MESSAGES_LUA,
        5,
        memory.key,
        module.applied_key(memory.key),
        seen,
        tomb,
        module.seen_queue_key(memory.key),
        "10",
        "3600",
        "3600",
        "op-replay",
        module.message_content_id(message),
        "append",
        original[0],
    )
    assert client.data == [], "已删除内容不能被重放写回"
    print("✓ 故障期截断删空重放写墓碑，重放不复活")


def test_outage_truncate_replay_records_tombstones_from_other_instance(monkeypatch):
    """影子缓存没有该轮时走「条件截断」重放：删空清 seen 并写墓碑。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    alice = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    bob = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    bob.add_message("user", "Q1", metadata={"client_turn_id": "t1"})
    bob.add_message("assistant", "A1")
    seen = module.seen_key(alice.key)
    tomb = module.tomb_key(alice.key)
    original = list(client.data)
    assert client.seen.get(seen)

    client.fail = True
    # alice 的影子缓存没有这一轮：登记条件截断重放（带回合 id）
    assert alice.truncate_last_turn("Q1", turn_id="t1") == 0

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    alice.get_recent_context()
    assert client.data == []
    assert not client.seen.get(seen), "删空时 seen 应清"
    assert client.tomb.get(tomb), "条件截断重放必须为被删除消息写墓碑"

    message = json.loads(original[0])
    client.eval(
        module._ADD_MESSAGES_LUA,
        5,
        alice.key,
        module.applied_key(alice.key),
        seen,
        tomb,
        module.seen_queue_key(alice.key),
        "10",
        "3600",
        "3600",
        "op-replay",
        module.message_content_id(message),
        "append",
        original[0],
    )
    assert client.data == [], "已删除内容不能被重放写回"
    print("✓ 条件截断重放写墓碑，重放不复活")


def test_outage_add_then_truncate_replays_in_order(monkeypatch):
    """故障期先新增再截断：重放顺序保证新增项先补写、随后被精确删除。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")

    client.fail = True
    memory.add_message("user", "Q2")
    memory.add_message("assistant", "A2")
    assert memory.truncate_last_turn("Q2") == 2

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    messages = memory.get_recent_context()
    assert [item["content"] for item in messages] == ["Q1", "A1"]
    assert len(client.data) == 2
    assert memory._pending_ops == []
    print("✓ 故障期新增 + 截断按顺序重放")


def test_outage_truncate_keeps_other_instance_messages(monkeypatch):
    """故障期截断的重放只能删除本对象删掉的消息，不能整体重写其它实例的轮次。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    alice = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    bob = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    alice.add_message("user", "Q1")
    alice.add_message("assistant", "A1")
    # 另一实例（另一个 worker）写入新的一轮：alice 的影子缓存里没有它
    bob.add_message("user", "Q2")
    bob.add_message("assistant", "A2")

    client.fail = True
    assert alice.truncate_last_turn("Q1") == 2

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [item["content"] for item in alice.get_recent_context()]
    assert contents == ["Q2", "A2"], "恢复重放不能丢掉其它实例写入的轮次"
    print("✓ 故障期截断只精确删除本对象删掉的消息")


def test_online_truncate_refreshes_stale_shadow(monkeypatch):
    """在线截断成功：影子缓存过期时按 Redis 整体刷新，不按文本误删旧轮次。"""
    from context import short_term_memory as module
    from datetime import datetime as _real_datetime

    # 文本相同的两轮必须有不同的时间戳：内容指纹（角色+内容+时间戳）
    # 落进同一微秒会被视为同一条消息
    ticks = iter(range(1, 1000))

    class _Clock:
        @classmethod
        def now(cls):
            return _real_datetime(2026, 11, 14, 12, 0, 0, next(ticks))

    monkeypatch.setattr(module, "datetime", _Clock)
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    alice = module.RedisShortTermMemory(
        client, "s-refresh", max_turns=5, user_id="u1"
    )
    bob = module.RedisShortTermMemory(
        client, "s-refresh", max_turns=5, user_id="u1"
    )
    alice.add_message("user", "同一句话")
    alice.add_message("assistant", "A1")
    # 另一实例写入文本相同的下一轮：alice 的影子缓存里看不到它
    bob.add_message("user", "同一句话")
    bob.add_message("assistant", "A2")

    assert alice.truncate_last_turn("同一句话") == 2
    # Redis 删的是 bob 的最后一轮；alice 的影子必须与 Redis 一致（保留第一轮），
    # 不能按 expect 文本把仍在 Redis 的第一轮也删掉
    shadow = [item["content"] for item in alice._fallback.messages]
    assert shadow == ["同一句话", "A1"], shadow

    client.fail = True
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [item["content"] for item in alice.get_recent_context()]
    assert contents == ["同一句话", "A1"], contents
    client.fail = False
    print("✓ 在线截断后影子缓存按 Redis 整体刷新（多实例不误删）")


def test_outage_transient_truncate_queues_conditional_delete(monkeypatch):
    """临时对象影子缓存为空时，故障期截断也要记录，恢复后条件删除仍生效。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    owner = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    owner.add_message("user", "Q1")
    owner.add_message("assistant", "A1")
    # 新建同键对象模拟临时实例（重启 / 会话缓存未命中）：影子缓存为空
    transient = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")

    client.fail = True
    assert transient.truncate_last_turn("Q1") == 0, "影子缓存为空，内存里删不掉"

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert transient.get_recent_context() == [], "恢复后条件删除应清掉 Redis 里的最后一轮"
    print("✓ 临时对象故障期截断在恢复后条件删除")


def test_transient_object_truncate_replays_after_discard(monkeypatch):
    """临时对象用完即弃（生产路径）：排队的删除由后续实例重放，旧轮不会复活。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    owner = module.RedisShortTermMemory(client, "s-discard", max_turns=5, user_id="u1")
    owner.add_message("user", "Q1")
    owner.add_message("assistant", "A1")

    transient = module.RedisShortTermMemory(
        client, "s-discard", max_turns=5, user_id="u1"
    )
    client.fail = True
    assert transient.truncate_last_turn("Q1") == 0
    # webapp 对未命中会话缓存的会话：create_short_term_memory(...) 调用后即丢弃。
    # 操作日志按会话键共享，后续任何实例都能重放
    del transient

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    reader = module.RedisShortTermMemory(client, "s-discard", max_turns=5, user_id="u1")
    assert reader.get_recent_context() == [], "丢弃临时对象后，排队的删除仍要生效"
    print("✓ 临时对象丢弃后删除操作由后续实例重放")


def test_truncate_replay_marker_prevents_double_delete(monkeypatch):
    """截断已执行但响应丢失时，重试凭一次性标记跳过，不会删掉上一轮同文本对话。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _EvalApplyThenFailRedis()
    client.data = [
        _message("user", "同一个问题", "2000-01-01T10:00:00"),
        _message("assistant", "回答一", "2000-01-01T10:00:01"),
        _message("user", "同一个问题", "2000-01-01T10:01:00"),
        _message("assistant", "回答二", "2000-01-01T10:01:01"),
    ]
    memory = module.RedisShortTermMemory(client, "s-marker", max_turns=5, user_id="u1")
    client.fail = True
    assert memory.truncate_last_turn("同一个问题") == 0  # 影子为空，记入共享日志

    client.fail = False
    client.fail_after_apply = True
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    reader = module.RedisShortTermMemory(client, "s-marker", max_turns=5, user_id="u1")
    reader.get_recent_context()  # 首次重放：脚本已生效，响应丢失
    assert [json.loads(item)["content"] for item in client.data] == [
        "同一个问题",
        "回答一",
    ]
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    reader.get_recent_context()  # 冷却后重试：标记命中，不再删第二轮
    assert [json.loads(item)["content"] for item in client.data] == [
        "同一个问题",
        "回答一",
    ]
    assert reader._pending_ops == []
    print("✓ 截断重放凭一次性标记避免重复删除")


def test_truncate_replay_cutoff_skips_newer_same_text_turn(monkeypatch):
    """故障期间其它实例写入的同文本新轮次晚于 cutoff，重放不能误删。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        _message("user", "同一个问题", "2026-11-06T10:00:00"),
        _message("assistant", "回答一", "2026-11-06T10:00:01"),
    ]
    memory = module.RedisShortTermMemory(client, "s-cutoff", max_turns=5, user_id="u1")
    client.fail = True
    assert memory.truncate_last_turn("同一个问题") == 0  # cutoff = 当前时刻

    # 故障期间另一实例写入同文本的新一轮：时间戳晚于 cutoff
    client.data.extend(
        [
            _message("user", "同一个问题", "2099-01-01T00:00:00"),
            _message("assistant", "回答二", "2099-01-01T00:00:01"),
        ]
    )
    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["同一个问题", "回答一", "同一个问题", "回答二"], (
        "cutoff 之后写入的同文本轮次不能被重放误删"
    )
    assert client.markers == {}, "重放（未匹配）后标记也要清理"
    print("✓ 截断重放用 cutoff 排除故障期新写入的同文本轮次")


def test_truncate_replay_mismatch_logs_warning(monkeypatch, caplog):
    """条件截断重放未匹配时不能静默丢弃，要留下日志便于排查。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [_message("user", "旧问题", "2026-11-06T10:00:00")]
    memory = module.RedisShortTermMemory(client, "s-warn", max_turns=5, user_id="u1")
    client.fail = True
    assert memory.truncate_last_turn("旧问题") == 0
    # 恢复前列表末尾已换成别的提问（时间早于 cutoff）：内容校验不成立
    client.data = [_message("user", "新问题", "2000-01-01T00:00:00")]
    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert [item["content"] for item in memory.get_recent_context()] == ["新问题"]
    assert "截断重放未匹配" in caplog.text
    print("✓ 截断重放未匹配时记录日志")


def test_delete_ops_cap_does_not_drop_new_adds(monkeypatch):
    """删除类操作占满上限时，新的新增消息仍要能入队（不能把消息静默丢掉）。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-cap", max_turns=2, user_id="u1")
    try:
        client.fail = True
        for _ in range(300):
            memory.truncate_last_turn("同一提问")
        memory.add_message("user", "关键消息")
        ops = memory._pending_ops
        assert sum(1 for kind, _ in ops if kind == "add") == 1, (
            "新增消息不能被删除类操作挤掉"
        )
        assert sum(1 for kind, _ in ops if kind == "truncate") == 64, (
            "删除类操作应有独立上限（默认 max(64, max_turns*8)）"
        )
    finally:
        with module._PENDING_JOURNALS_LOCK:
            module._PENDING_JOURNALS.pop(memory.key, None)
    print("✓ 删除类操作占满上限时新增消息仍能入队")


def test_replay_batches_adds_in_one_pipeline(monkeypatch):
    """恢复重放把连续新增合并为一次 pipeline，不随积压条数放大往返次数。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-batch", max_turns=10, user_id="u1")
    client.fail = True
    for index in range(10):
        memory.add_message("user" if index % 2 == 0 else "assistant", f"m{index}")
    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    before = client.eval_calls
    messages = memory.get_recent_context()
    assert client.eval_calls - before == 1, "连续新增应合并为一次脚本调用"
    assert [item["content"] for item in messages] == [f"m{i}" for i in range(10)]
    print("✓ 连续新增合并为一次 pipeline")


def test_replay_skips_committed_add_pushed_out_by_newer_messages(monkeypatch):
    """响应丢失的消息若已写入又被新消息挤出窗口，凭 applied 集合去重不再追加。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _EvalApplyThenFailRedis()
    memory = module.RedisShortTermMemory(client, "s-stale", max_turns=2, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")

    client.fail_after_apply = True
    memory.add_message("user", "Q2")  # 已写入 Redis，但响应丢失
    assert len(memory._pending_ops) == 1

    # 模拟另一实例在其后写入 4 条更新的消息：Q2 被挤出 4 条滑动窗口
    client.data = [
        _message("user", "B1", "2099-01-01T00:00:00"),
        _message("assistant", "B1a", "2099-01-01T00:00:01"),
        _message("user", "B2", "2099-01-01T00:00:02"),
        _message("assistant", "B2a", "2099-01-01T00:00:03"),
    ]
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["B1", "B1a", "B2", "B2a"], (
        "已被更新的内容挤出窗口的旧消息不能以最新身份复活"
    )
    assert memory._pending_ops == []
    print("✓ 重放跳过已被更新消息挤出窗口的过期新增")


def test_replay_keeps_uncommitted_message_despite_newer_messages(monkeypatch):
    """从未写入 Redis 的故障期消息必须补写，不能被过期判断静默丢弃。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-keep", max_turns=2, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")

    client.fail = True
    memory.add_message("user", "Q2")  # 从未写入 Redis
    # 故障期间另一实例写入更新的消息
    client.data.extend(
        [
            _message("user", "B1", "2099-01-01T00:00:00"),
            _message("assistant", "B1a", "2099-01-01T00:00:01"),
        ]
    )
    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [item["content"] for item in memory.get_recent_context()]
    assert "Q2" in contents, "未写入的故障期消息不能被静默丢弃"
    assert memory._pending_ops == []
    print("✓ 未写入的故障期消息在恢复后补写")


def test_online_truncate_response_lost_does_not_double_delete(monkeypatch):
    """在线截断已执行但响应丢失：排队的同 op_id 重放凭标记跳过，不能删两轮。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _EvalApplyThenFailRedis()
    client.data = [
        _message("user", "同一个问题", "2000-01-01T10:00:00"),
        _message("assistant", "回答一", "2000-01-01T10:00:01"),
        _message("user", "同一个问题", "2000-01-01T10:01:00"),
        _message("assistant", "回答二", "2000-01-01T10:01:01"),
    ]
    memory = module.RedisShortTermMemory(client, "s-online", max_turns=5, user_id="u1")
    client.fail_after_apply = True
    assert memory.truncate_last_turn("同一个问题") == 0  # 在线脚本生效，响应丢失
    assert [json.loads(item)["content"] for item in client.data] == [
        "同一个问题",
        "回答一",
    ]

    client.fail_after_apply = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    reader = module.RedisShortTermMemory(client, "s-online", max_turns=5, user_id="u1")
    contents = [item["content"] for item in reader.get_recent_context()]
    assert contents == ["同一个问题", "回答一"], "响应丢失后重放不能多删一轮"
    assert reader._pending_ops == []
    assert client.markers == {}, "标记命中（-1）后也要清理"
    print("✓ 在线截断响应丢失后重放不多删")


def test_online_truncate_response_lost_after_empty_records_tombstones(monkeypatch):
    """截断删空且响应丢失：恢复重放从 :op 标记取删除明细补写墓碑。

    Lua 删空时已清 seen（回填恢复更早轮次），墓碑只能由重放补写——否则
    另一实例故障期排队的同指纹 add 重放会把已删除问答写回窗口。
    """
    from context import short_term_memory as module
    from context.short_term_memory import _ADD_MESSAGES_LUA

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _EvalApplyThenFailRedis()
    user = _message("user", "要删除的问题", "2000-01-01T10:00:00")
    answer = _message("assistant", "要删除的回答", "2000-01-01T10:00:01")
    client.data = [user, answer]
    memory = module.RedisShortTermMemory(client, "s-lost", max_turns=5, user_id="u1")
    client.fail_after_apply = True
    assert memory.truncate_last_turn("要删除的问题") == 0  # 脚本已执行，响应丢失
    assert client.data == []
    assert client.tomb == {}, "在线路径拿不到删除明细，墓碑只能由重放补写"
    assert client.seen == {}, "删空时 Lua 清 seen（回填恢复更早轮次）"

    client.fail_after_apply = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    reader = module.RedisShortTermMemory(client, "s-lost", max_turns=5, user_id="u1")
    reader.get_recent_context()  # 触发重放：命中标记取删除明细 → 补写墓碑
    assert [json.loads(item)["content"] for item in client.data] == []
    tomb = client.tomb.get(module.tomb_key(reader.key), set())
    assert len(tomb) == 2, "重放必须为被删的两条消息补写墓碑"
    assert client.tomb_ttls == [3600], "墓碑 TTL 应取消息 TTL 与重放窗口的较大者"
    assert reader._pending_ops == []

    # REDIS_TTL_SEC 调小于排队重放窗口（3600s）时，墓碑不能被消息 TTL
    # 拖短——否则迟到的重放会在墓碑过期后复活已删除轮次
    short_ttl = module.RedisShortTermMemory(
        client, "s-ttl-floor", max_turns=5, ttl_sec=600, user_id="u1"
    )
    short_ttl._remember_deleted([user, answer])
    assert client.tomb_ttls[-1] == int(module.DEFAULT_TOMBSTONE_TTL_SEC) == 3600

    # 另一实例故障期排队的同指纹 add 重放：被墓碑挡住，不复活
    for index, raw in enumerate((user, answer)):
        pushed = client.eval(
            _ADD_MESSAGES_LUA,
            5,
            reader.key,
            module.applied_key(reader.key),
            module.seen_key(reader.key),
            module.tomb_key(reader.key),
            module.seen_queue_key(reader.key),
            "10",
            "3600",
            "3600",
            f"op-other-{index}",
            module.message_content_id(json.loads(raw)),
            "append",
            raw,
        )
        assert pushed == 0, "已删除的轮次不能被另一实例的重放复活"
    print("✓ 截断删空响应丢失后重放补写墓碑，重放不复活")


def test_online_truncate_tombstone_failure_replays_write(monkeypatch):
    """在线删空后墓碑写入失败：删除明细必须登记重放，恢复后补写、不复活。

    删空分支已在 Lua 内清掉 seen、``:op`` 标记随后也被清理——墓碑不补写，
    被删消息就再也没有任何防复活记录。
    """
    from context import short_term_memory as module

    class _TombFailRedis(_FlakyRedis):
        fail_tomb = False

        def eval(self, script, numkeys, *keys_and_args):
            if self.fail_tomb and "local tomb = KEYS[1]" in script:
                raise ConnectionError("tomb write failed")
            return super().eval(script, numkeys, *keys_and_args)

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _TombFailRedis()
    user = _message("user", "要删除的问题", "2000-01-01T10:00:00")
    answer = _message("assistant", "要删除的回答", "2000-01-01T10:00:01")
    client.data = [user, answer]
    memory = module.RedisShortTermMemory(
        client, "s-tomb-lost", max_turns=5, user_id="u1"
    )
    client.fail_tomb = True
    assert memory.truncate_last_turn("要删除的问题") == 2
    assert client.data == []
    assert not client.tomb, "本用例模拟墓碑写入失败"
    assert [kind for kind, _ in memory._pending_ops] == ["tombstone"], (
        "删除明细必须登记重放，否则删空的问答没有任何防复活记录"
    )

    client.fail_tomb = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    memory.get_recent_context()  # 触发重放：补写墓碑
    tomb = client.tomb.get(module.tomb_key(memory.key), set())
    assert len(tomb) == 2, "重放必须补写两条被删消息的墓碑"
    assert memory._pending_ops == []

    # 另一实例排队的同指纹 add 重放：被墓碑挡住，不复活
    for index, raw in enumerate((user, answer)):
        pushed = client.eval(
            module._ADD_MESSAGES_LUA,
            5,
            memory.key,
            module.applied_key(memory.key),
            module.seen_key(memory.key),
            module.tomb_key(memory.key),
            module.seen_queue_key(memory.key),
            "10",
            "3600",
            "3600",
            f"op-revive-{index}",
            module.message_content_id(json.loads(raw)),
            "append",
            raw,
        )
        assert pushed == 0, "已删除的轮次不能被重放复活"
    print("✓ 在线截断墓碑写失败登记重放，恢复后补写、不复活")


def test_tombstone_replay_clears_copy_readded_in_gap(monkeypatch):
    """删除与墓碑写入之间被重放写回的副本，补写墓碑时必须一并清掉。

    两次 EVAL 非原子：删空分支已清 seen、墓碑尚未写入；间隙里另一实例
    排队的同内容 add 重放（新 op_id，内容指纹与时间戳一致）会把刚删除的
    问答写回窗口。墓碑事后补写只挡未来写入，不清理已溜进来的副本——已
    删除内容会持续进入模型上下文。
    """
    from context import short_term_memory as module

    class _TombFailRedis(_FlakyRedis):
        fail_tomb = False

        def eval(self, script, numkeys, *keys_and_args):
            if self.fail_tomb and "local tomb = KEYS[1]" in script:
                raise ConnectionError("tomb write failed")
            return super().eval(script, numkeys, *keys_and_args)

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _TombFailRedis()
    user = _message("user", "要删除的问题", "2000-01-01T10:00:00")
    answer = _message("assistant", "要删除的回答", "2000-01-01T10:00:01")
    client.data = [user, answer]
    memory = module.RedisShortTermMemory(
        client, "s-tomb-gap", max_turns=5, user_id="u1"
    )
    client.fail_tomb = True
    assert memory.truncate_last_turn("要删除的问题") == 2
    assert client.data == []
    assert [kind for kind, _ in memory._pending_ops] == ["tombstone"]

    # 间隙内：另一实例的同内容 add 重放（新 op_id）把删除的问答写回
    for index, raw in enumerate((user, answer)):
        pushed = client.eval(
            module._ADD_MESSAGES_LUA,
            5,
            memory.key,
            module.applied_key(memory.key),
            module.seen_key(memory.key),
            module.tomb_key(memory.key),
            module.seen_queue_key(memory.key),
            "10",
            "3600",
            "3600",
            f"op-gap-{index}",
            module.message_content_id(json.loads(raw)),
            "append",
            raw,
        )
        assert pushed == 1, "间隙内墓碑未写入，重放会写回（用例前提）"
    assert len(client.data) == 2

    # 恢复：补写墓碑的同一脚本按删除明细原文清掉间隙副本
    client.fail_tomb = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert memory.get_recent_context() == []
    assert memory._pending_ops == []
    assert client.data == [], "补写墓碑时必须清掉间隙里被写回的副本"
    assert len(client.tomb.get(module.tomb_key(memory.key), set())) == 2
    print("✓ 补写墓碑原子清理间隙里被重放写回的副本")


def test_clear_then_add_replays_in_order(monkeypatch):
    """故障期先清空再新增：重放顺序为删除后写入，旧对话不会复活。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-order", max_turns=5, user_id="u1")
    memory.add_message("user", "旧消息")
    memory.add_message("assistant", "旧回答")

    client.fail = True
    memory.add_message("user", "清空前的消息")
    memory.clear()  # 丢弃更早的排队操作
    memory.add_message("user", "清空后的消息")
    ops = memory._pending_ops
    assert [kind for kind, _ in ops] == ["clear", "add"], ops
    assert isinstance(ops[0][1], str) and ops[0][1], "clear 必须携带发起时刻"

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["清空后的消息"]
    print("✓ 故障期清空 + 新增按调用顺序重放")


def test_discard_pending_ops_clears_shared_journal(monkeypatch):
    """会话删除时丢弃该键排队的操作，复用的 session_id 不会重放旧会话内容。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-discard2", max_turns=5, user_id="u1")
    client.fail = True
    memory.add_message("user", "待删除会话的私密内容")
    assert len(memory._pending_ops) == 1

    assert module.discard_pending_ops(memory.key) == 1
    assert memory._pending_ops == []
    print("✓ discard_pending_ops 清空会话排队操作")


def test_applied_set_does_not_grow_with_normal_adds(monkeypatch):
    """成功写入后 op_id 从 applied 集合移除，集合大小不随正常消息量增长。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _EvalApplyThenFailRedis()
    memory = module.RedisShortTermMemory(client, "s-applied", max_turns=5, user_id="u1")
    for index in range(20):
        memory.add_message("user" if index % 2 == 0 else "assistant", f"m{index}")
    bucket = client.applied.get(module.applied_key(memory.key), set())
    assert bucket == set(), "成功写入的 op_id 应立即清理"

    client.fail_after_apply = True
    memory.add_message("user", "响应丢失")
    bucket = client.applied.get(module.applied_key(memory.key), set())
    assert len(bucket) == 1, "响应丢失的 op_id 需要保留用于去重"
    print("✓ applied 集合只保留不确定结果的消息")


def test_truncate_marker_cleaned_after_success(monkeypatch):
    """成功截断后一次性标记被删除；响应丢失时标记保留供重放使用。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-marker2", max_turns=5, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")
    assert memory.truncate_last_turn("Q1") == 2
    assert client.markers == {}, "成功截断后标记应被清理"

    memory.add_message("user", "Q2")
    memory.add_message("assistant", "A2")
    client = _EvalApplyThenFailRedis()
    memory = module.RedisShortTermMemory(client, "s-marker3", max_turns=5, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")
    client.fail_after_apply = True
    assert memory.truncate_last_turn("Q1") == 2  # 回退到影子缓存删除
    assert len(client.markers) == 2, (
        "响应丢失时标记与删除明细旁键都保留（只在拿到响应 / 重放后清理）"
    )
    print("✓ 截断标记成功即清理、失败时保留")


def test_queue_clear_replays_on_next_access(monkeypatch):
    """会话删除时 Redis 清理失败会登记整键删除，下次访问先重放它。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-qclear", max_turns=5, user_id="u1")
    memory.add_message("user", "旧对话")
    module.queue_clear(memory.key)
    reader = module.RedisShortTermMemory(client, "s-qclear", max_turns=5, user_id="u1")
    assert reader.get_recent_context() == []
    print("✓ queue_clear 在下次访问时重放删除")


def test_clear_short_term_session_discards_and_clears_applied(monkeypatch):
    """删除会话丢弃排队操作并清理 applied 集合（复用 session_id 不重放旧内容）。"""
    from context import short_term_memory as module
    from context import storage

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    monkeypatch.setitem(storage.STORAGE_CONFIG, "redis_url", "redis://fake")
    monkeypatch.setattr(storage, "_get_redis_client", lambda url: client)
    key = module.session_key("s-storage", "u-storage")
    client.applied[module.applied_key(key)] = {"x"}
    client.seenq[module.seen_queue_key(key)] = ["hash-x"]
    memory = module.RedisShortTermMemory(client, "s-storage", user_id="u-storage")
    client.fail = True
    memory.add_message("user", "待删除会话的内容")
    assert memory._pending_ops

    client.fail = False
    storage.clear_short_term_session("s-storage", "u-storage")
    assert memory._pending_ops == []
    assert module.applied_key(key) not in client.applied
    assert module.seen_queue_key(key) not in client.seenq, (
        "seen 顺序队列必须随会话删除一并清理"
    )
    print("✓ 会话删除清理排队操作与 applied 集合")


def test_clear_short_term_session_failure_queues_clear(monkeypatch):
    """会话删除时 Redis 不可用：登记整键删除，恢复后旧对话不会复活。"""
    from context import short_term_memory as module
    from context import storage

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [_message("user", "旧对话", "2000-01-01T00:00:00")]
    monkeypatch.setitem(storage.STORAGE_CONFIG, "redis_url", "redis://fake")
    monkeypatch.setattr(storage, "_get_redis_client", lambda url: client)
    client.fail = True
    try:
        storage.clear_short_term_session("s-fail", "u-fail")
        assert module.redis_short_term_available() is False, (
            "真实删除失败必须反映到健康接口的可用性标志"
        )
        assert module.redis_short_term_degraded() is True
    finally:
        module.reset_redis_degraded()
    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    reader = module.RedisShortTermMemory(client, "s-fail", user_id="u-fail")
    assert reader.get_recent_context() == []
    print("✓ 会话删除失败时登记整键删除")


class _PipelineRedis:
    """解禁墓碑用的假客户端：pipeline 内命令记录并延迟执行。

    只实现 SREM / LREM 最小命令集；普通直达调用与 pipeline 内命令分别
    记账，回归断言「N+1 次往返」已合并为一次。
    """

    def __init__(self):
        self.tomb: dict[str, set[str]] = {}
        self.queues: dict[str, list[str]] = {}
        self.direct_commands: list[tuple] = []
        self.pipeline_commands: list[tuple] = []
        self.transactions: list[bool] = []
        self.executes = 0

    def pipeline(self, transaction=True):
        self.transactions.append(bool(transaction))
        return _PipelineRecorder(self)

    def srem(self, key, *members):
        if not getattr(self, "_in_pipeline", False):
            self.direct_commands.append(("srem", key))
        bucket = self.tomb.get(key)
        if bucket is None:
            return 0
        removed = 0
        for member in members:
            if member in bucket:
                bucket.remove(member)
                removed += 1
        if not bucket:
            self.tomb.pop(key, None)
        return removed

    def lrem(self, key, count, value):
        if not getattr(self, "_in_pipeline", False):
            self.direct_commands.append(("lrem", key))
        queue = self.queues.get(key) or []
        kept = [item for item in queue if item != value]
        removed = len(queue) - len(kept)
        if kept:
            self.queues[key] = kept
        else:
            self.queues.pop(key, None)
        return removed


class _PipelineRecorder:
    def __init__(self, client):
        self._client = client
        self._commands: list[tuple] = []

    def srem(self, key, *members):
        self._commands.append(("srem", key, members))

    def lrem(self, key, count, value):
        self._commands.append(("lrem", key, value))

    def execute(self):
        self._client.executes += 1
        self._client.pipeline_commands.extend(self._commands)
        results = []
        self._client._in_pipeline = True
        try:
            for command in self._commands:
                if command[0] == "srem":
                    results.append(self._client.srem(command[1], *command[2]))
                else:
                    results.append(self._client.lrem(command[1], 0, command[2]))
        finally:
            self._client._in_pipeline = False
        return results


def test_discard_short_term_tombstones_batches_lrem_into_one_pipeline(monkeypatch):
    """备份恢复解禁墓碑：SREM + 全部 LREM 合并为一次 pipeline 往返。"""
    from context import storage
    from context.storage import session_key, tomb_key, tomb_queue_key

    client = _PipelineRedis()
    monkeypatch.setitem(storage.STORAGE_CONFIG, "redis_url", "redis://fake")
    monkeypatch.setattr(storage, "_get_redis_client", lambda url: client)
    key = session_key("s-tomb", "u-tomb")
    ids = [f"fingerprint-{index}" for index in range(50)]
    client.tomb[tomb_key(key)] = set(ids)
    client.queues[tomb_queue_key(key)] = list(reversed(ids))

    storage.discard_short_term_tombstones("s-tomb", "u-tomb", ids)

    assert client.direct_commands == [], "不应再有逐条直达 Redis 的命令"
    assert client.transactions == [False], "pipeline 不能开启事务（尽力而为）"
    assert client.executes == 1, "SREM + N 个 LREM 必须合并为一次往返"
    assert [name for name, *_ in client.pipeline_commands] == [
        "srem"
    ] + ["lrem"] * len(ids)
    assert tomb_key(key) not in client.tomb
    assert tomb_queue_key(key) not in client.queues

    # 空指纹不产生任何往返（未配置 Redis 的既有空操作语义不变）
    client.executes = 0
    client.pipeline_commands.clear()
    storage.discard_short_term_tombstones("s-tomb", "u-tomb", [])
    assert client.executes == 0 and client.pipeline_commands == []
    print("✓ 解禁墓碑的 SREM + LREM 合并为一次 pipeline")


class _NoReloadRedis(_FlakyRedis):
    """截断脚本生效，但随后刷新影子缓存的 lrange 失败（连接两次调用间中断）。"""

    def __init__(self):
        super().__init__()
        self.fail_lrange = False

    def lrange(self, key, start, end):
        if self.fail_lrange:
            raise ConnectionError("lrange down")
        return super().lrange(key, start, end)


def test_truncate_refresh_failure_clears_shadow(monkeypatch):
    """在线截断成功但影子刷新失败时清空影子，Redis 降级期不回放已删轮次。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _NoReloadRedis()
    memory = module.RedisShortTermMemory(client, "s-shadow", max_turns=5, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")
    assert [m["content"] for m in memory._fallback.messages] == ["Q1", "A1"]

    client.fail_lrange = True
    assert memory.truncate_last_turn("Q1") == 2
    assert client.data == [], "截断应在 Redis 生效"
    assert memory._fallback.messages == [], "刷新失败时影子不能保留已删除轮次"

    # Redis 随后整体不可用：回退影子不能把已删除对话送回模型
    client.fail = True
    client.fail_lrange = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    try:
        assert memory.get_recent_context() == []
    finally:
        module.reset_redis_degraded()
    print("✓ 截断刷新失败时清空影子缓存")


def test_eviction_prefers_add_only_journals(monkeypatch, caplog):
    """注册表满额时优先淘汰只含新增的日志，含删除操作的日志留到最后。"""
    from context import short_term_memory as module

    saved = dict(module._PENDING_JOURNALS)
    try:
        with module._PENDING_JOURNALS_LOCK:
            module._PENDING_JOURNALS.clear()
        with module._pending_journal("del-keep") as journal:
            journal.ops.append(("clear", None))
        for index in range(module._PENDING_JOURNALS_MAX - 1):
            with module._pending_journal(f"adds-{index}") as journal:
                journal.ops.append(("add", ("payload", "id")))
        with module._pending_journal("newcomer"):
            pass
        assert "del-keep" in module._PENDING_JOURNALS, "含删除的日志应最后淘汰"
        assert len(module._PENDING_JOURNALS) <= module._PENDING_JOURNALS_MAX
        assert "丢弃会话" in caplog.text, "淘汰待重放消息必须记录警告"
    finally:
        with module._PENDING_JOURNALS_LOCK:
            module._PENDING_JOURNALS.clear()
            module._PENDING_JOURNALS.update(saved)
    print("✓ 淘汰优先选择只含新增的日志")


def test_clear_op_survives_journal_trim(monkeypatch):
    """日志裁剪永不丢弃 clear：删除类操作保留，新增/截断各自限额。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-cleartrim", max_turns=2, user_id="u1")
    client.fail = True
    memory.add_message("user", "清空前的消息")
    memory.clear()
    for _ in range(300):
        memory.truncate_last_turn("同一提问")
    kinds = [kind for kind, _ in memory._pending_ops]
    assert kinds[0] == "clear", "clear 必须在日志首位且不被裁剪"
    assert kinds.count("clear") == 1
    assert kinds.count("truncate") == 64
    with module._PENDING_JOURNALS_LOCK:
        module._PENDING_JOURNALS.pop(memory.key, None)
    print("✓ clear 操作不参与日志裁剪")


def test_clear_replay_keeps_messages_written_after_cutoff(monkeypatch):
    """迟到的清空只删 cutoff 之前的消息，墓碑过期后复用的新会话消息保留。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        _message("user", "已删除会话的旧内容", "2000-01-01T00:00:00"),
        _message("assistant", "旧回答", "2000-01-01T00:00:01"),
        _message("user", "复用后的新会话", "2099-01-01T00:00:00"),
    ]
    memory = module.RedisShortTermMemory(client, "s-cutclear", max_turns=5, user_id="u1")
    module.queue_clear(memory.key)

    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["复用后的新会话"], "新会话消息不能被迟到的清空删掉"
    assert memory._pending_ops == []
    print("✓ 迟到的清空保留新会话消息、删除旧内容")


def test_replay_cleans_applied_ids_and_markers(monkeypatch):
    """重放成功后回收 applied 记录与截断标记，键空间不随故障次数增长。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-reclaim", max_turns=5, user_id="u1")
    client.fail = True
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")
    module.RedisShortTermMemory(client, "s-reclaim", max_turns=5, user_id="u1").truncate_last_turn("Q1")

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    memory.get_recent_context()
    assert client.applied.get(module.applied_key(memory.key), set()) == set(), (
        "重放成功的 op_id 应被回收"
    )
    assert client.markers == {}, "重放成功的截断标记应被删除"
    print("✓ 重放成功后回收 applied 与标记")


def test_clear_short_term_session_without_client_queues_clear(monkeypatch):
    """Redis 客户端不可用（冷却期）时删除会话也要登记整键删除。"""
    from context import short_term_memory as module
    from context import storage

    client = _FlakyRedis()
    monkeypatch.setitem(storage.STORAGE_CONFIG, "redis_url", "redis://fake")
    monkeypatch.setattr(storage, "_get_redis_client", lambda url: None)
    storage.clear_short_term_session("s-noclient", "u-noclient")
    key = module.session_key("s-noclient", "u-noclient")
    probe = module.RedisShortTermMemory(client, "s-noclient", user_id="u-noclient")
    assert [kind for kind, _ in probe._pending_ops] == ["clear"]
    with module._PENDING_JOURNALS_LOCK:
        module._PENDING_JOURNALS.pop(key, None)
        module._PENDING_JOURNALS.pop(module.session_key("s-noclient"), None)
    assert module.session_key("s-noclient") not in module._PENDING_JOURNALS, (
        "旧格式键没有重放者，不应登记"
    )
    print("✓ 客户端不可用时删除会话登记整键删除")


def test_read_hydrates_shadow_from_redis(monkeypatch):
    """读路径用 Redis 的真实内容校正影子缓存：重启 / LRU 淘汰后的新实例
    在 Redis 再次故障时不会丢掉既有对话。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        _message("user", "历史问题", "2000-01-01T00:00:00"),
        _message("assistant", "历史回答", "2000-01-01T00:00:01"),
    ]
    memory = module.RedisShortTermMemory(client, "s-hydrate", max_turns=5, user_id="u1")
    assert [item["content"] for item in memory.get_recent_context()] == [
        "历史问题",
        "历史回答",
    ]
    assert [item["content"] for item in memory._fallback.messages] == [
        "历史问题",
        "历史回答",
    ]
    client.fail = True
    assert [item["content"] for item in memory.get_recent_context()] == [
        "历史问题",
        "历史回答",
    ]
    print("✓ 读路径校正影子缓存")


def test_read_skips_unparsable_entries(monkeypatch):
    """列表中的坏元素不能把整次读取升级为 Redis 故障（进程级冷却）。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        "not-json",
        _message("user", "正常消息", "2000-01-01T00:00:00"),
    ]
    memory = module.RedisShortTermMemory(client, "s-badjson", max_turns=5, user_id="u1")
    assert [item["content"] for item in memory.get_recent_context()] == ["正常消息"]
    assert module.redis_short_term_degraded() is False
    print("✓ 读取跳过无法解析的条目")


def test_read_skips_malformed_message_objects(monkeypatch):
    """可解析但缺 role/content 的条目同样跳过（否则下游 KeyError 每轮 500）。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        '{"foo": 1}',
        '{"role": "user"}',
        _message("user", "正常消息", "2000-01-01T00:00:00"),
    ]
    memory = module.RedisShortTermMemory(client, "s-badshape", max_turns=5, user_id="u1")
    assert [item["content"] for item in memory.get_recent_context()] == ["正常消息"]
    assert module.redis_short_term_degraded() is False
    print("✓ 读取跳过形状非法的条目")


def test_statistics_tolerates_non_object_entries(monkeypatch):
    """可解析但非对象的条目不能让 get_statistics 误判 Redis 故障（进程级冷却）。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = ["null", _message("user", "正常", "2000-01-01T00:00:00")]

    def lindex(key, index):
        client._check()
        return client.data[index]

    client.lindex = lindex  # type: ignore[method-assign]
    memory = module.RedisShortTermMemory(client, "s-stat", max_turns=5, user_id="u1")
    stats = memory.get_statistics()
    assert stats["total_messages"] == 2
    assert stats["oldest_message_time"] is None
    assert stats["newest_message_time"] == "2000-01-01T00:00:00"
    assert module.redis_short_term_degraded() is False
    print("✓ 统计口径容忍非对象条目且不触发降级")


def test_read_corrects_shadow_cache_with_external_writes(monkeypatch):
    """读路径用 Redis 全窗口校正影子缓存：外部实例新写入的消息要进入影子。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [_message("user", "A", "2000-01-01T00:00:00")]
    memory = module.RedisShortTermMemory(client, "s-correct", max_turns=10, user_id="u1")
    assert [item["content"] for item in memory.get_recent_context()] == ["A"]
    client.data.append(_message("assistant", "B", "2000-01-01T00:00:01"))
    assert [item["content"] for item in memory.get_recent_context()] == ["A", "B"]
    assert [item["content"] for item in memory._fallback.get_recent_context()] == [
        "A",
        "B",
    ]
    print("✓ 读路径校正影子缓存（外部写入可见）")


def test_pending_journal_eviction_tiers(monkeypatch):
    """注册表淘汰优先级：空日志 → 只含新增 → 任意（含删除类）最后牺牲。"""
    import threading

    from context import short_term_memory as module

    class _Journal:
        def __init__(self, ops):
            self.lock = threading.Lock()
            self.ops = list(ops)

    saved = dict(module._PENDING_JOURNALS)
    try:
        module._PENDING_JOURNALS.clear()
        module._PENDING_JOURNALS["empty"] = _Journal([])
        assert module._evict_journal_locked() is None
        assert "empty" not in module._PENDING_JOURNALS

        module._PENDING_JOURNALS["adds"] = _Journal([("add", ("x", "op1"))])
        assert module._evict_journal_locked() == ("adds", 1, "消息")

        module._PENDING_JOURNALS["dels"] = _Journal(
            [("truncate", ("q", "op2", "cut"))]
        )
        assert module._evict_journal_locked() == ("dels", 1, "操作")

        # 被占用的日志跳过，优先淘汰可拿锁的
        locked = _Journal([("add", ("y", "op3"))])
        module._PENDING_JOURNALS["locked"] = locked
        module._PENDING_JOURNALS["free"] = _Journal([("add", ("z", "op4"))])
        locked.lock.acquire()
        try:
            assert module._evict_journal_locked() == ("free", 1, "消息")
            assert "locked" in module._PENDING_JOURNALS
        finally:
            locked.lock.release()
    finally:
        module._PENDING_JOURNALS.clear()
        module._PENDING_JOURNALS.update(saved)
    print("✓ 延迟操作日志淘汰优先级")


def test_pending_journal_eviction_is_user_fair(caplog):
    """注册表满额时优先牺牲会话最多的用户自己的最旧日志，不跨用户挤占。

    故障期日志按会话键共享、有全局上限：若只按全局插入序淘汰，单个用户
    持续新建会话就会把其他用户仍在故障窗口内的新增 / 删除操作挤掉，恢复
    后这些用户的删除不会被重放（已删轮次复活）或新增静默缺失。
    """
    from context import short_term_memory as module

    bob_add = module.session_key("s-b1", "bob")
    bob_del = module.session_key("s-b2", "bob")
    alice_oldest = module.session_key("s-a0", "alice")
    saved = dict(module._PENDING_JOURNALS)
    try:
        # 场景一：其他用户待重放的新增，不被本用户的大量新增挤掉
        with module._PENDING_JOURNALS_LOCK:
            module._PENDING_JOURNALS.clear()
        with module._pending_journal(bob_add) as journal:
            journal.ops.append(("add", ("payload", "op-bob")))
        for index in range(module._PENDING_JOURNALS_MAX - 1):
            with module._pending_journal(
                module.session_key(f"s-a{index}", "alice")
            ) as journal:
                journal.ops.append(("add", ("payload", f"op-a{index}")))
        with module._pending_journal(module.session_key("s-new", "alice")):
            pass
        assert bob_add in module._PENDING_JOURNALS, (
            "其他用户的待重放新增不应被单用户的大量会话挤掉"
        )
        assert alice_oldest not in module._PENDING_JOURNALS, (
            "应淘汰条目最多的用户自己的最旧日志"
        )
        assert len(module._PENDING_JOURNALS) <= module._PENDING_JOURNALS_MAX

        # 场景二：删除类操作同样按用户公平淘汰（复活风险不能被他人负载放大）
        with module._PENDING_JOURNALS_LOCK:
            module._PENDING_JOURNALS.clear()
        with module._pending_journal(bob_del) as journal:
            journal.ops.append(("truncate", ("q", "op-bob", "cut")))
        for index in range(module._PENDING_JOURNALS_MAX - 1):
            with module._pending_journal(
                module.session_key(f"s-a{index}", "alice")
            ) as journal:
                journal.ops.append(("clear", None))
        with module._pending_journal(module.session_key("s-new", "alice")):
            pass
        assert bob_del in module._PENDING_JOURNALS, (
            "其他用户的待重放删除不应被单用户的故障期会话挤出"
        )
        assert alice_oldest not in module._PENDING_JOURNALS, (
            "删除类日志同层内仍应淘汰条目最多的用户自己的最旧日志"
        )
        assert "丢弃会话" in caplog.text
    finally:
        with module._PENDING_JOURNALS_LOCK:
            module._PENDING_JOURNALS.clear()
            module._PENDING_JOURNALS.update(saved)
    print("✓ 故障期日志按用户公平淘汰")


def test_pending_journal_eviction_single_user_fifo():
    """单用户场景仍按全局最旧淘汰：公平性不改变既有 FIFO 顺序。"""
    from context import short_term_memory as module

    saved = dict(module._PENDING_JOURNALS)
    try:
        with module._PENDING_JOURNALS_LOCK:
            module._PENDING_JOURNALS.clear()
        for index in range(module._PENDING_JOURNALS_MAX):
            with module._pending_journal(
                module.session_key(f"s-a{index}", "alice")
            ) as journal:
                journal.ops.append(("add", ("payload", f"op-a{index}")))
        assert module._evict_journal_locked() == (
            module.session_key("s-a0", "alice"),
            1,
            "消息",
        )
    finally:
        with module._PENDING_JOURNALS_LOCK:
            module._PENDING_JOURNALS.clear()
            module._PENDING_JOURNALS.update(saved)
    print("✓ 单用户日志淘汰保持 FIFO")


def test_outage_truncate_without_expect_replays(monkeypatch):
    """未提供 expect 的最后一轮删除在故障期也要登记，恢复后补删。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        _message("user", "Q1", "2000-01-01T00:00:00"),
        _message("assistant", "A1", "2000-01-01T00:00:01"),
    ]
    memory = module.RedisShortTermMemory(client, "s-noexpect", max_turns=5, user_id="u1")
    client.fail = True
    assert memory.truncate_last_turn() == 0
    assert [kind for kind, _ in memory._pending_ops] == ["truncate"]

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert memory.get_recent_context() == []
    print("✓ 无 expect 的故障期删除在恢复后补删")


def test_expired_truncate_op_not_replayed(monkeypatch):
    """一次性标记过期后不能再重放截断：expect=None 时无法区分「未执行」
    与「已执行但响应丢失」，重放会多删一轮并写墓碑。"""
    import time as _time

    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        _message("user", "Q1", "2000-01-01T00:00:00"),
        _message("assistant", "A1", "2000-01-01T00:00:01"),
    ]
    memory = module.RedisShortTermMemory(client, "s-expired-op", max_turns=5, user_id="u1")
    old = _time.monotonic() - module._OP_MARKER_TTL_SEC - 60
    with module._pending_journal(memory.key) as journal:
        journal.started_at = old
        journal.ops.append(
            ("truncate", (None, "op-expired", "", None, old))
        )
    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["Q1", "A1"], "超窗截断重放不能误删消息"
    assert client.tomb == {}, "被丢弃的重放不能写墓碑"
    assert memory._pending_ops == []
    print("✓ 标记过期的截断重放被丢弃，不误删")

    # 未超窗的截断仍照常重放（保留「故障期未执行」的补删语义）
    memory2 = module.RedisShortTermMemory(
        client, "s-fresh-op", max_turns=5, user_id="u1"
    )
    fresh = _time.monotonic()
    with module._pending_journal(memory2.key) as journal:
        journal.started_at = fresh
        journal.ops.append(("truncate", (None, "op-fresh", "", None, fresh)))
    contents = [item["content"] for item in memory2.get_recent_context()]
    assert contents == [], "未超窗的截断应正常补删"
    print("✓ 未超窗截断重放保持原语义")


def test_unconditional_truncate_replay_respects_cutoff(monkeypatch):
    """无条件删除的重放同样受 cutoff 保护：不误删故障期新写入的轮次。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        _message("user", "旧问题", "2000-01-01T00:00:00"),
        _message("assistant", "旧回答", "2000-01-01T00:00:01"),
    ]
    memory = module.RedisShortTermMemory(client, "s-nocut", max_turns=5, user_id="u1")
    client.fail = True
    assert memory.truncate_last_turn() == 0  # cutoff = 当前时刻

    client.data = [
        _message("user", "新问题", "2099-01-01T00:00:00"),
        _message("assistant", "新回答", "2099-01-01T00:00:01"),
    ]
    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["新问题", "新回答"]
    print("✓ 无条件删除重放受 cutoff 保护")


def test_poison_op_dropped_after_repeated_failures(monkeypatch):
    """确定性失败的操作连续三次后丢弃，后续操作仍能重放（日志不会卡死）。"""
    from context import short_term_memory as module

    class _PoisonError(Exception):
        """确定性错误（对应 redis ResponseError / WRONGTYPE 之类）。

        不能用 ConnectionError：连接类故障不代表操作有毒，必须保留重放。
        """

    class _PoisonRedis(_FlakyRedis):
        def eval(self, script, numkeys, *keys_and_args):
            if any("POISON" in str(arg) for arg in keys_and_args):
                raise _PoisonError("deterministic failure")
            return super().eval(script, numkeys, *keys_and_args)

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _PoisonRedis()
    memory = module.RedisShortTermMemory(client, "s-poison", max_turns=5, user_id="u1")
    client.fail = True
    memory.add_message("user", "POISON")
    memory.add_message("assistant", "正常回复")
    assert [kind for kind, _ in memory._pending_ops] == ["add", "add"]

    client.fail = False
    for _ in range(3):
        monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
        memory.get_recent_context()
    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["正常回复"], "毒操作应被丢弃，正常操作继续重放"
    assert memory._pending_ops == []
    print("✓ 连续失败的毒操作最终被丢弃")


def test_poison_warning_redacts_message_content(monkeypatch, caplog):
    """毒操作告警只记操作类型：消息正文 / 提问原文不能进日志。"""
    import logging

    from context import short_term_memory as module

    class _PoisonError(Exception):
        pass

    class _PoisonRedis(_FlakyRedis):
        def eval(self, script, numkeys, *keys_and_args):
            if any("POISON" in str(arg) for arg in keys_and_args):
                raise _PoisonError("WRONGTYPE Operation against a key")
            return super().eval(script, numkeys, *keys_and_args)

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _PoisonRedis()
    memory = module.RedisShortTermMemory(client, "s-poison-log", max_turns=5, user_id="u1")
    client.fail = True
    memory.add_message("user", "我的护照号是 E12345678 POISON")
    client.fail = False
    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
            memory.get_recent_context()
    assert "护照" not in caplog.text and "E12345678" not in caplog.text
    assert "丢弃队首 add 操作" in caplog.text
    print("✓ 毒操作告警不泄露消息内容")


def test_redis_failure_warning_redacts_connection_uri(monkeypatch, caplog):
    """Redis 连接异常可能带完整 URI（含密码）：降级告警必须先脱敏。"""
    import logging

    from context import short_term_memory as module

    class _LeakyRedis(_FlakyRedis):
        def _check(self):
            raise ConnectionError(
                "Error connecting to redis://alice:S3cr3tPw@cache.internal:6379/0"
            )

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    memory = module.RedisShortTermMemory(
        _LeakyRedis(), "s-leak", max_turns=5, user_id="u1"
    )
    with caplog.at_level(logging.WARNING, logger="context.short_term_memory"):
        memory.get_recent_context()
    assert "S3cr3tPw" not in caplog.text, caplog.text
    assert "redis://***@" in caplog.text, caplog.text
    assert "Redis 短期记忆不可用" in caplog.text, caplog.text
    print("✓ Redis 降级告警脱敏连接 URI")


def test_replay_discards_queue_when_session_deleted(monkeypatch):
    """另一进程删除会话后：排队的故障期新增不能再重放回 Redis。"""
    from context import short_term_memory as module
    from utils import tombstones

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(
        client, "s-deleted-elsewhere", max_turns=5, user_id="u1"
    )
    client.fail = True
    memory.add_message("user", "删除前的提问")
    memory.add_message("assistant", "删除前的回答")
    assert memory._pending_ops, "故障期新增应进入重放队列"

    client.fail = False
    monkeypatch.setattr(
        tombstones, "is_session_deleted", lambda user_id, session_id, force=False: True
    )
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert memory.get_recent_context() == []
    assert memory._pending_ops == [], "已删除会话的排队操作必须整体丢弃"
    assert client.data == [], "不能把已删除会话的消息写回 Redis"
    print("✓ 已删除会话的故障期新增不重放")


def test_parse_skips_huge_int_literal_without_degrading(monkeypatch):
    """超 4300 位整数字面量（普通 ValueError）按坏条目跳过，不算 Redis 故障。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        _message("user", "保留", "2026-01-01T00:00:00"),
        '{"role":"user","content":"x","timestamp":' + "9" * 5000 + "}",
    ]
    memory = module.RedisShortTermMemory(client, "s-bigint", max_turns=5, user_id="u1")
    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["保留"]
    assert module.redis_short_term_degraded() is False, "坏条目不能触发进程级降级"
    print("✓ 超长整数坏条目按数据问题跳过")


def test_statistics_tolerates_missing_timestamp_in_fallback(monkeypatch):
    """影子缓存里的无 timestamp 条目不能让降级统计抛 KeyError。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = ['{"role": "user", "content": "旧条目"}']
    memory = module.RedisShortTermMemory(client, "s-no-ts", max_turns=5, user_id="u1")
    memory.get_recent_context()  # 成功读取并把无 timestamp 条目灌入影子缓存

    client.fail = True
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    stats = memory.get_statistics()
    assert stats["total_messages"] == 1
    assert stats["oldest_message_time"] is None
    assert stats["newest_message_time"] is None
    print("✓ 缺 timestamp 的影子条目统计不崩溃")


def test_health_tracks_real_success_not_cooldown_window(monkeypatch):
    """健康状态看最近一次操作结果：冷却到期但从未成功时仍报不可用。"""
    from context import short_term_memory as module

    module.reset_redis_degraded()
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-health", max_turns=5, user_id="u1")
    client.fail = True
    memory.add_message("user", "故障期消息")
    assert module.redis_short_term_available() is False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert module.redis_short_term_degraded() is False, "冷却窗口已到期"
    assert module.redis_short_term_available() is False, (
        "冷却到期不等于恢复：期间没有任何成功操作"
    )
    client.fail = False
    memory.get_recent_context()
    assert module.redis_short_term_available() is True
    print("✓ 健康状态按真实成功而非冷却窗口")


def test_deterministic_error_does_not_degrade_process(monkeypatch):
    """WRONGTYPE 这类会话级确定性错误不能把整个进程拖入 60 秒降级。"""
    from context import short_term_memory as module

    class _WrongType(Exception):
        pass

    class _PoisonRedis(_FlakyRedis):
        def eval(self, script, numkeys, *keys_and_args):
            raise _WrongType("WRONGTYPE Operation against a key")

    module.reset_redis_degraded()
    client = _PoisonRedis()
    memory = module.RedisShortTermMemory(client, "s-dtype", max_turns=5, user_id="u1")
    memory.add_message("user", "中毒会话")
    assert module.redis_short_term_degraded() is False, (
        "确定性错误只降级当前会话，不触发进程级冷却"
    )
    assert module.redis_short_term_available() is True, (
        "确定性错误不是可用性问题"
    )
    print("✓ 确定性错误不触发进程级降级")


def test_non_positive_ttl_is_clamped():
    """REDIS_TTL_SEC=0/负数会被钳制到 1：EXPIRE 非正数会直接删键。"""
    from context import short_term_memory as module

    client = _FlakyRedis()
    assert module.RedisShortTermMemory(client, "s-ttl", ttl_sec=0).ttl_sec == 1
    assert module.RedisShortTermMemory(client, "s-ttl", ttl_sec=-5).ttl_sec == 1
    print("✓ 非正 TTL 钳制为 1 秒")


def test_replay_failure_still_registers_current_add(monkeypatch):
    """重放中途失败时本次新增也要登记，恢复后按顺序补写。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-replayfail", max_turns=5, user_id="u1")
    client.fail = True
    memory.add_message("user", "M1")
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    memory.add_message("user", "M2")
    assert [kind for kind, _ in memory._pending_ops] == ["add", "add"]

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["M1", "M2"]
    print("✓ 重放失败时本次操作仍登记")


def test_connection_failure_during_replay_keeps_queue(monkeypatch):
    """连接类故障不消耗毒操作次数：长时间断连后故障期消息仍能重放。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-transient", max_turns=5, user_id="u1")
    client.fail = True
    memory.add_message("user", "故障期提问")
    memory.add_message("assistant", "故障期回答")
    assert [kind for kind, _ in memory._pending_ops] == ["add", "add"]

    # 故障持续超过三轮冷却重试：每次重放都因连接失败，操作必须保留
    for _ in range(6):
        monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
        memory.get_recent_context()
    assert [kind for kind, _ in memory._pending_ops] == ["add", "add"], (
        "连接类故障不能计入连续失败次数，消息必须等恢复后重放"
    )
    assert module.redis_short_term_degraded() is True

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["故障期提问", "故障期回答"], "恢复后故障期消息不能永久缺失"
    print("✓ 长时间连接故障后故障期消息仍被重放")


def test_truncate_marker_outlives_message_ttl(monkeypatch):
    """截断一次性标记的 TTL 必须远长于消息 TTL（操作日志在进程内不过期）。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        _message("user", "问题", "2000-01-01T00:00:00"),
        _message("assistant", "回答", "2000-01-01T00:00:01"),
    ]
    memory = module.RedisShortTermMemory(
        client, "s-marker-ttl", max_turns=5, ttl_sec=60, user_id="u1"
    )
    assert memory.truncate_last_turn("问题") == 2
    ttl = [int(value) for value in client.marker_ttls if value]
    assert ttl and ttl[0] >= 2 * int(module._PENDING_MAX_AGE_SEC), (
        f"标记 TTL={ttl} 不能短于故障重放的等待窗口（消息 TTL={memory.ttl_sec}s）"
    )
    print("✓ 截断标记 TTL 覆盖故障重放窗口")


def test_named_connection_error_is_transient():
    """redis-py 的 ConnectionError / TimeoutError 不是内置异常子类，按类名归类。"""
    from context import short_term_memory as module

    class _PoisonError(Exception):
        pass

    named_conn = type("ConnectionError", (Exception,), {})("redis down")
    named_timeout = type("TimeoutError", (Exception,), {})("read timeout")
    assert module._is_transient_redis_error(named_conn) is True
    assert module._is_transient_redis_error(named_timeout) is True
    assert module._is_transient_redis_error(_PoisonError("bad payload")) is False

    try:
        import redis
    except ImportError:  # pragma: no cover - requirements 固定安装 redis
        pass
    else:
        # 真实 redis-py 异常走同一名字分支（继承 RedisError 而非内置异常）
        assert module._is_transient_redis_error(redis.exceptions.ConnectionError("down"))
        assert module._is_transient_redis_error(redis.exceptions.TimeoutError("slow"))
    print("✓ redis-py 同名连接 / 超时异常按暂时故障处理")


def test_named_connection_error_during_replay_keeps_queue(monkeypatch):
    """重放遇到 redis-py 式连接异常：不计毒、队列保留，恢复后按序生效。"""
    from context import short_term_memory as module

    class _NamedDownRedis(_FlakyRedis):
        def _check(self):
            if self.fail:
                raise type("ConnectionError", (Exception,), {})("redis down")

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _NamedDownRedis()
    memory = module.RedisShortTermMemory(
        client, "s-named-transient", max_turns=5, user_id="u1"
    )
    client.fail = True
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")
    # 影子缓存里删掉这一轮：排队按具体消息删除，恢复后重放不得复活
    assert memory.truncate_last_turn("Q1") == 2
    snapshot = memory._pending_ops
    assert [kind for kind, _ in snapshot] == ["add", "add", "remove"]

    # 连续 6 轮重试都因同名连接异常失败：超过毒操作阈值也不能丢队列
    for _ in range(6):
        monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
        memory.get_recent_context()
        assert memory._pending_ops == snapshot, "暂时故障不能丢弃排队操作"
        with module._PENDING_JOURNALS_LOCK:
            journal = module._PENDING_JOURNALS[memory.key]
        assert journal.stuck == ("", 0), "暂时故障不能计入毒操作"

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert memory.get_recent_context() == [], "重放顺序：先补写故障期消息，再删除已截断轮次"
    assert memory._pending_ops == []
    assert client.data == []
    print("✓ 重放中的 redis-py 连接异常保留队列且恢复后按序生效")


def _server_state_error(name: str, message: str):
    """真实的 redis-py 服务端状态错误；未安装时退回同名异常。"""
    try:
        import redis
    except ImportError:  # pragma: no cover - requirements 固定安装 redis
        return type(name, (Exception,), {})(message)
    return getattr(redis.exceptions, name)(message)


def test_server_state_errors_are_transient():
    """READONLY / OOM / 集群下线 / MISCONF / BUSY 等服务端状态错误按暂时故障处理。"""
    from context import short_term_memory as module

    for name, message in (
        ("ReadOnlyError", "READONLY You can't write against a read only replica."),
        ("OutOfMemoryError", "OOM command not allowed when used memory > 'maxmemory'."),
        ("ClusterDownError", "CLUSTERDOWN The cluster is down"),
        ("MasterDownError", "MASTERDOWN Link with MASTER is down"),
        ("TryAgainError", "TRYAGAIN Multiple keys request during rehashing"),
        # 无专用异常类：redis-py 落成通用 ResponseError，只能按错误码前缀识别
        (
            "ResponseError",
            "MISCONF Redis is configured to save RDB snapshots, but it is "
            "currently not able to persist on disk.",
        ),
        ("ResponseError", "BUSY Redis is busy running a script."),
        ("ResponseError", "LOADING Redis is loading the dataset in memory"),
    ):
        assert module._is_transient_redis_error(
            _server_state_error(name, message)
        ), name + ": " + message

    # 载荷 / 命令错误仍是永久毒操作（重放不会成功）
    assert (
        module._is_transient_redis_error(
            _server_state_error("ResponseError", "WRONGTYPE Operation against a key")
        )
        is False
    )
    print("✓ READONLY / OOM / CLUSTERDOWN / MISCONF / BUSY 等按暂时故障处理")


def test_server_state_error_during_replay_keeps_queue(monkeypatch):
    """重放遇到 READONLY：不计毒、队列保留，恢复后按序生效。"""
    from context import short_term_memory as module

    error = _server_state_error(
        "ReadOnlyError", "READONLY You can't write against a read only replica."
    )

    class _ReadOnlyRedis(_FlakyRedis):
        def _check(self):
            if self.fail:
                raise error

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _ReadOnlyRedis()
    memory = module.RedisShortTermMemory(
        client, "s-readonly-replay", max_turns=5, user_id="u1"
    )
    client.fail = True
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")
    # 影子缓存里删掉这一轮：排队按具体消息删除，恢复后重放不得复活
    assert memory.truncate_last_turn("Q1") == 2
    snapshot = memory._pending_ops
    assert [kind for kind, _ in snapshot] == ["add", "add", "remove"]

    # 连续 6 轮重试都因 READONLY 失败：超过毒操作阈值也不能丢队列
    for _ in range(6):
        monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
        memory.get_recent_context()
        assert memory._pending_ops == snapshot, "服务端状态错误不能丢弃排队操作"
        with module._PENDING_JOURNALS_LOCK:
            journal = module._PENDING_JOURNALS[memory.key]
        assert journal.stuck == ("", 0), "服务端状态错误不能计入毒操作"

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert memory.get_recent_context() == [], "重放顺序：先补写故障期消息，再删除已截断轮次"
    assert memory._pending_ops == []
    assert client.data == []
    print("✓ 重放中的 READONLY 错误保留队列且恢复后按序生效")


def test_misconf_error_during_replay_keeps_delete_ops(monkeypatch):
    """重放遇到 MISCONF（RDB 持久化失败 / 磁盘满）：删除类操作不能被丢弃。

    磁盘写故障期间读仍可用，若按永久毒操作处理，同一队首连续 3 次失败后
    会被静默丢弃——恢复后已删除的轮次重新进入模型上下文。
    """
    from context import short_term_memory as module

    error = _server_state_error(
        "ResponseError",
        "MISCONF Redis is configured to save RDB snapshots, but it is "
        "currently not able to persist on disk.",
    )

    class _MisconfRedis(_FlakyRedis):
        def _check(self):
            if self.fail:
                raise error

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _MisconfRedis()
    memory = module.RedisShortTermMemory(
        client, "s-misconf-replay", max_turns=5, user_id="u1"
    )
    client.fail = True
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")
    assert memory.truncate_last_turn("Q1") == 2
    snapshot = memory._pending_ops
    assert [kind for kind, _ in snapshot] == ["add", "add", "remove"]

    for _ in range(6):
        monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
        memory.get_recent_context()
        assert memory._pending_ops == snapshot, (
            "MISCONF 服务端写故障不能丢弃排队操作（含删除）"
        )
        with module._PENDING_JOURNALS_LOCK:
            journal = module._PENDING_JOURNALS[memory.key]
        assert journal.stuck == ("", 0), "服务端状态错误不能计入毒操作"

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert memory.get_recent_context() == [], "恢复后按序：补写后再删除"
    assert memory._pending_ops == []
    assert client.data == []
    print("✓ 重放中的 MISCONF 错误保留删除类队列")


def test_truncate_replay_marker_uses_long_ttl(monkeypatch):
    """重放路径传给截断脚本的标记 TTL 与在线路径一致（30 天，非消息 TTL）。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(
        client, "s-marker-ttl-replay", max_turns=5, ttl_sec=60, user_id="u1"
    )
    client.fail = True
    assert memory.truncate_last_turn("Q1") == 0
    assert [kind for kind, _ in memory._pending_ops] == ["truncate"]

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    memory.get_recent_context()
    assert client.marker_ttls == [str(module._OP_MARKER_TTL_SEC)]
    assert (
        int(client.marker_ttls[0]) >= 2 * int(module._PENDING_MAX_AGE_SEC)
    ), "标记必须覆盖进程内日志的整个等待窗口并留一倍余量"
    assert client.marker_ttls[0] != "60", "不能用消息 TTL（本实例 60 秒）"
    assert client.markers == {}, "重放（含未匹配）后标记要清理"
    print("✓ 截断重放路径的标记 TTL 与在线路径一致")


def test_read_skips_deeply_nested_entries(monkeypatch):
    """深嵌套 JSON 条目的 RecursionError 按坏条目跳过，不能当成 Redis 故障。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        "[" * 3000 + "]" * 3000,
        _message("user", "正常消息", "2026-01-01T00:00:00"),
    ]
    memory = module.RedisShortTermMemory(client, "s-deep", max_turns=5, user_id="u1")
    contents = [item["content"] for item in memory.get_recent_context()]
    assert contents == ["正常消息"], "深嵌套坏条目不能拖垮整次读取"
    assert module.redis_short_term_degraded() is False, (
        "数据问题不能被当成 Redis 不可用触发进程级降级"
    )
    stats = memory.get_statistics()
    assert stats["total_messages"] == 2, "统计信息同样要容忍深嵌套条目"
    print("✓ 深嵌套短期记忆条目被跳过")


def test_pending_journal_registry_is_bounded(monkeypatch):
    """进程级日志注册表有总量上限，不会随会话数无界增长。"""
    from context import short_term_memory as module

    saved = dict(module._PENDING_JOURNALS)
    try:
        with module._PENDING_JOURNALS_LOCK:
            module._PENDING_JOURNALS.clear()
        for index in range(module._PENDING_JOURNALS_MAX):
            with module._pending_journal(f"cap-{index}"):
                pass
        with module._pending_journal("cap-new"):
            pass
        assert len(module._PENDING_JOURNALS) <= module._PENDING_JOURNALS_MAX
        assert "cap-new" in module._PENDING_JOURNALS
    finally:
        with module._PENDING_JOURNALS_LOCK:
            module._PENDING_JOURNALS.clear()
            module._PENDING_JOURNALS.update(saved)
    print("✓ 故障期日志注册表有上限")


def test_replay_batch_failure_retries_without_duplicates(monkeypatch):
    """重放批次已生效但响应丢失：重试按已提交内容去重，不重复追加。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _EvalApplyThenFailRedis()
    memory = module.RedisShortTermMemory(client, "s-retry", max_turns=5, user_id="u1")
    client.fail = True
    memory.add_message("user", "Q2")
    memory.add_message("assistant", "A2")

    client.fail = False
    client.fail_after_apply = True
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    memory.get_recent_context()  # 重放已写入，响应丢失
    assert len(client.data) == 2
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    messages = memory.get_recent_context()
    assert [item["content"] for item in messages] == ["Q2", "A2"]
    assert len(client.data) == 2, "重试不能重复追加"
    assert memory._pending_ops == []
    print("✓ 重放批次响应丢失后重试不重复")


def test_outage_clear_rewrites_on_recovery(monkeypatch):
    """故障期间清空的会话不能在恢复后从 Redis 复活（重放一次删除）。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")

    client.fail = True
    memory.clear()
    assert client.data, "故障期内 Redis 里的旧内容无法删除"

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    assert memory.get_recent_context() == []
    assert client.data == []
    print("✓ 故障期清空在恢复后整体重写")


def test_rollback_staged_message_only_removes_matching_tail():
    """暂存提问回滚只删未回答的同文本末条，带回答的轮次不受影响。"""
    import tempfile

    from context.memory_manager import MemoryManager

    manager = MemoryManager(
        "u-rollback", "s-rollback", storage_path=tempfile.mkdtemp()
    )
    manager.stage_message("user", "问题")
    assert manager.rollback_staged_message("问题") is True
    assert manager.short_term.get_recent_context() == []

    manager.stage_message("user", "问题")
    manager.stage_message("assistant", "回答")
    assert manager.rollback_staged_message("问题") is False, "已回答的轮次不能删"
    assert [m["content"] for m in manager.short_term.get_recent_context()] == [
        "问题",
        "回答",
    ]
    assert manager.rollback_staged_message("别的提问") is False
    print("✓ 暂存提问回滚只删匹配的未回答末条")


def test_outage_ops_expire_after_tombstone_window(monkeypatch):
    """排队超过删除保护窗口（墓碑 TTL）的操作在重放时被丢弃，不复活已删会话。"""
    from context import short_term_memory as module

    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s-age", max_turns=5, user_id="u1")
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")

    client.fail = True
    memory.add_message("user", "Q2-queued")
    client.fail = False
    # 窗口内重放：正常补写
    clock[0] += module._PENDING_MAX_AGE_SEC - 60
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [m["content"] for m in memory.get_recent_context()]
    assert contents == ["Q1", "A1", "Q2-queued"], contents

    # 再次故障入队，超过窗口后重放必须丢弃
    client.fail = True
    memory.add_message("user", "Q3-stale")
    client.fail = False
    clock[0] += module._PENDING_MAX_AGE_SEC + 1
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [m["content"] for m in memory.get_recent_context()]
    assert "Q3-stale" not in contents, contents
    assert memory._pending_ops == [], memory._pending_ops
    print("✓ 超过墓碑窗口的排队操作被丢弃，不复活已删会话")


def test_fallback_context_prunes_expired_rounds(monkeypatch):
    """Redis 降级时影子按「闲置超过 ttl」清空（与 Redis 键 TTL 语义对齐）。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(
        client, "s-shadow-ttl", max_turns=5, ttl_sec=60, user_id="u1"
    )
    memory.add_message("user", "fresh")
    assert [m["content"] for m in memory._fallback.messages] == ["fresh"]

    # 模拟影子真正闲置超过 ttl：既无 Redis 成功交互、也无降级期本地写入
    memory._shadow_touched -= 120
    memory._shadow_last_activity -= 120
    client.fail = True
    try:
        contents = [m["content"] for m in memory.get_recent_context()]
    finally:
        module.reset_redis_degraded()
    assert contents == [], contents
    assert memory._fallback.messages == []
    print("✓ 降级影子按闲置时长与 Redis TTL 对齐")


def test_fallback_shadow_survives_long_outage_with_activity(monkeypatch):
    """降级期持续写入的会话不按「最后一次 Redis 成功」整段清空影子。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(
        client, "s-shadow-active", max_turns=5, ttl_sec=60, user_id="u1"
    )
    memory.add_message("user", "Q1")
    client.fail = True
    try:
        # 故障持续远超 ttl，但期间一直有本地活动（新的降级写入）
        memory._shadow_touched -= 120
        memory.add_message("assistant", "A1")
        contents = [m["content"] for m in memory.get_recent_context()]
        assert contents == ["Q1", "A1"], contents
    finally:
        module.reset_redis_degraded()
    print("✓ 降级期活跃会话的影子缓存不被整段清空")


def test_backfill_and_replay_share_timestamps_dedupe_once(monkeypatch):
    """回填与故障重放使用同一存储时间戳时，内容指纹命中、只保留一份。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    a = module.RedisShortTermMemory(client, "s-ts", max_turns=5, user_id="u1")
    client.fail = True
    try:
        a.add_message("user", "Q", timestamp="2026-11-01T10:00:00")
        a.add_message("assistant", "A", timestamp="2026-11-01T10:00:05")
    finally:
        client.fail = False
        module.reset_redis_degraded()
    # 另一实例按长期记忆里的同一时间戳回填
    b = module.RedisShortTermMemory(client, "s-ts", max_turns=5, user_id="u1")
    b.add_message("user", "Q", timestamp="2026-11-01T10:00:00")
    b.add_message("assistant", "A", timestamp="2026-11-01T10:00:05")
    assert [json.loads(raw)["content"] for raw in client.data] == ["Q", "A"]
    # A 恢复后重放：同一指纹已在 seen 集合，不再重复追加
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [m["content"] for m in a.get_recent_context()]
    assert contents == ["Q", "A"], contents
    print("✓ 共享时间戳的回填与重放只保留一份")


def test_canonical_timestamp_aligns_backfill_with_realtime(monkeypatch):
    """带偏移时间戳经入口折算为本地 naive ISO。强制非 UTC 本地时区
    （Asia/Shanghai）：UTC 归一化实现会保留偏移后缀 / UTC 墙钟，
    逐字节断言必失败；纯 UTC 容器不再恒真。"""
    import os
    import time as _time
    from datetime import datetime, timedelta, timezone

    from context import short_term_memory as module

    restore = None
    if not hasattr(_time, "tzset"):
        local_offset = datetime.now().astimezone().utcoffset()
        if not local_offset:
            pytest.skip("需要非 UTC 本地时区或 time.tzset 才能区分 UTC 归一化")
    if hasattr(_time, "tzset"):
        previous_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Asia/Shanghai"
        _time.tzset()

        def restore():
            if previous_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous_tz
            _time.tzset()

    try:
        aware = datetime(
            2026,
            11,
            1,
            10,
            0,
            0,
            123456,
            tzinfo=timezone(timedelta(hours=5, minutes=30)),
        )
        canonical = module._canonical_timestamp(aware.isoformat())
        expected = aware.astimezone().replace(tzinfo=None).isoformat()
        assert canonical == expected
        assert "+" not in canonical and "Z" not in canonical, canonical
        assert module._canonical_timestamp(canonical) == canonical
        assert module._canonical_timestamp(None) is None
        assert module._canonical_timestamp("") is None

        # 实时副本（naive）与回填副本（同一时刻的带偏移串）只落一份
        monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
        client = _FlakyRedis()
        realtime = module.RedisShortTermMemory(
            client, "s-canon", max_turns=5, user_id="u1"
        )
        realtime.add_message("user", "Q", timestamp=canonical)
        backfill = module.RedisShortTermMemory(
            client, "s-canon", max_turns=5, user_id="u1"
        )
        backfill.add_message("user", "Q", timestamp=aware.isoformat())
        monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
        contents = [json.loads(raw)["content"] for raw in client.data]
        assert contents == ["Q"], contents
        # 正常重复提问（内容相同、时间不同）不会被误判为同一条
        realtime.add_message(
            "user", "Q", timestamp="2026-11-01T10:00:01.123456"
        )
        assert [json.loads(raw)["content"] for raw in client.data] == ["Q", "Q"]
    finally:
        if restore is not None:
            restore()
    print("✓ 带偏移时间戳归一后跨表示去重生效")


def test_canonical_timestamp_normalizes_basic_iso():
    """naive 基本格式 / 空格分隔时间戳归一为扩展格式，排序键同口径。

    ISO 基本格式（20261202T163641）在同一天按字典序恒大于扩展格式，
    Lua 排序键 / 截断守卫会把过去的消息误判为未来。
    """
    from context import short_term_memory as module

    assert (
        module._canonical_timestamp("20261202T163641")
        == "2026-12-02T16:36:41"
    )
    assert (
        module._canonical_timestamp("2026-12-02 16:36:41")
        == "2026-12-02T16:36:41"
    )
    # 已是扩展格式的实时串逐字节不变（指纹跨来源对齐的前提）
    assert (
        module._canonical_timestamp("2026-12-02T16:36:41.123456")
        == "2026-12-02T16:36:41.123456"
    )
    print("✓ 基本格式时间戳归一为扩展格式")


def test_canonical_timestamp_keeps_dst_fold_hour_distinct():
    """DST 回拨的重复小时保留偏移：两个绝对时刻不能折叠成同一指纹。"""
    import os
    import time as _time

    from context import short_term_memory as module

    if not hasattr(_time, "tzset"):
        pytest.skip("需要 time.tzset 才能模拟有夏令时的本地时区")
    previous_tz = os.environ.get("TZ")
    os.environ["TZ"] = "Europe/Berlin"
    _time.tzset()
    try:
        first = module._canonical_timestamp("2026-10-25T02:30:00+02:00")
        second = module._canonical_timestamp("2026-10-25T02:30:00+01:00")
        assert first == "2026-10-25T02:30:00", first
        assert second == "2026-10-25T02:30:00+01:00", second
        assert first != second
        id_first = module.message_content_id(
            {"role": "user", "content": "Q", "timestamp": first}
        )
        id_second = module.message_content_id(
            {"role": "user", "content": "Q", "timestamp": second}
        )
        assert id_first != id_second, "重复小时的两条消息不能被当成同一条"
    finally:
        if previous_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = previous_tz
        _time.tzset()
    print("✓ DST 重复小时指纹可区分")


def test_append_op_starts_new_window_after_drain(monkeypatch):
    """重放清空后新入队的操作开启新计速窗口（不继承旧起点被整体丢弃）。"""
    from context import short_term_memory as module

    times = {"now": 100.0}
    monkeypatch.setattr(module.time, "monotonic", lambda: times["now"])
    memory = module.RedisShortTermMemory(None, "s-window", max_turns=2, user_id="u1")
    with module._pending_journal(memory.key) as journal:
        memory._append_op(journal, "add", ("p1", "op1", "cid1"))
        assert journal.started_at == 100.0
        # 模拟队列在本次调用的重放阶段成功清空，随后真实操作失败
        journal.ops.clear()
        times["now"] = 3900.0
        memory._append_op(journal, "add", ("p2", "op2", "cid2"))
        assert journal.started_at == 3900.0, "新操作不能继承 65 分钟前的起点"
    module.discard_pending_ops(memory.key)
    print("✓ 日志排空后的新操作重新计速")


def test_seed_fallback_context_persists_to_redis(monkeypatch):
    """故障期回填的历史在恢复后进入 Redis；重复回填按内容指纹去重。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(
        client, "s-seed", max_turns=5, user_id="u1"
    )
    batch = [
        {"role": "user", "content": "Q0", "timestamp": "2026-11-01T10:00:00"},
        {"role": "assistant", "content": "A0", "timestamp": "2026-11-01T10:00:05"},
    ]
    client.fail = True
    try:
        memory.seed_fallback_context(batch)
        assert [m["content"] for m in memory._fallback.messages] == ["Q0", "A0"]
    finally:
        client.fail = False
        module.reset_redis_degraded()
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [m["content"] for m in memory.get_recent_context()]
    assert contents == ["Q0", "A0"], "回填历史必须在恢复后进入 Redis"

    # 同一批消息再次回填（例如另一实例）：内容指纹去重，不重复 RPUSH
    memory.seed_fallback_context(batch)
    assert [m["content"] for m in memory.get_recent_context()] == ["Q0", "A0"]
    assert [
        m["content"] for m in memory._fallback.messages
    ] == ["Q0", "A0"], "影子缓存也不能堆出重复历史"
    print("✓ 回填历史持久化到 Redis 且重复回填幂等")


def test_replay_skips_messages_backfilled_by_other_instance(monkeypatch):
    """跨实例：另一实例已回填的同一批消息，本实例重放时不再推一遍。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    alice = module.RedisShortTermMemory(
        client, "s-multi", max_turns=5, user_id="u1"
    )
    bob = module.RedisShortTermMemory(client, "s-multi", max_turns=5, user_id="u1")
    client.fail = True
    try:
        alice.add_message("user", "Q1")
        alice.add_message("assistant", "A1")
    finally:
        client.fail = False
        module.reset_redis_degraded()
    # A 的消息只进了重放日志（Redis 从未写入）：B 从长期记忆回填同一批
    seeds = [
        json.loads(payload[0])
        for kind, payload in alice._pending_ops
        if kind == "add"
    ]
    assert [item["content"] for item in seeds] == ["Q1", "A1"]
    bob.seed_fallback_context(seeds)
    assert [json.loads(raw)["content"] for raw in client.data] == ["Q1", "A1"]
    # A 恢复后重放：内容指纹命中，同一批消息不再重复追加
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [m["content"] for m in alice.get_recent_context()]
    assert contents == ["Q1", "A1"], contents
    print("✓ 跨实例回填与重放不重复追加")




def test_direct_run_caplog_shim_captures_logs():
    """直跑 caplog 替身（tests/_caplog_shim.py）必须真正捕获日志，
    否则日志脱敏 / 告警断言在直跑清单上会被静默跳过。"""
    import logging

    from _caplog_shim import CaplogShim

    shim = CaplogShim()
    try:
        with shim.at_level(logging.WARNING):
            logging.getLogger("aligo.directrun").warning("shim-marker-内容")
        assert "shim-marker-内容" in shim.text
        assert any(
            record.getMessage() == "shim-marker-内容"
            for record in shim.records
        )
        # 与 pytest 夹具一致：进入 at_level 不清空块外记录；logger= 兼容
        shim.clear()
        logging.getLogger("aligo.outside").warning("块外日志")
        with shim.at_level(logging.ERROR, logger="aligo.target"):
            logging.getLogger("aligo.target").warning("应被 ERROR 级别过滤")
            logging.getLogger("aligo.outside").warning("跨 logger 警告")
        assert "块外日志" in shim.text
        assert "应被 ERROR 级别过滤" not in shim.text
        # 与 pytest 一致：at_level 同时抬高捕获 handler 级别，跨 logger
        # 的 WARNING 在 ERROR 窗口内同样被过滤
        assert "跨 logger 警告" not in shim.text
        # set_level（非上下文持久级别）：与 pytest 同语义
        shim.clear()
        shim.set_level(logging.ERROR, logger="aligo.setlevel")
        logging.getLogger("aligo.setlevel").warning("set_level 过滤")
        logging.getLogger("aligo.setlevel").error("set_level 捕获")
        assert "set_level 过滤" not in shim.text
        assert "set_level 捕获" in shim.text
    finally:
        shim.close()
    print("✓ 直跑 caplog 替身捕获日志")

def test_recent_context_aligns_turn_boundaries():
    """编排前暂存的本轮提问使窗口为奇数：切片首条必须回到用户提问。"""
    from context.short_term_memory import ShortTermMemory

    memory = ShortTermMemory(max_turns=10)
    for index in range(1, 4):
        memory.add_message("user", f"U{index}")
        memory.add_message("assistant", f"A{index}")
    memory.add_message("user", "U4-当前提问")
    contents = [m["content"] for m in memory.get_recent_context(3)]
    assert contents == ["U1", "A1", "U2", "A2", "U3", "A3", "U4-当前提问"], contents
    assert memory.get_context_string(3).splitlines()[0].startswith("用户:")

    # 窗口起点是失去提问的助手回答（提问已被裁剪）：跳过孤儿回答
    windowed = ShortTermMemory(max_turns=3)
    for index in range(1, 4):
        windowed.add_message("user", f"U{index}")
        windowed.add_message("assistant", f"A{index}")
    windowed.add_message("user", "U4-当前提问")
    contents = [m["content"] for m in windowed.get_recent_context(3)]
    assert contents[0] == "U2", contents
    assert contents == ["U2", "A2", "U3", "A3", "U4-当前提问"], contents

    # 偶数窗口（无在途提问）保持原口径
    even = ShortTermMemory(max_turns=10)
    for index in range(1, 4):
        even.add_message("user", f"U{index}")
        even.add_message("assistant", f"A{index}")
    assert [m["content"] for m in even.get_recent_context(3)] == [
        "U1",
        "A1",
        "U2",
        "A2",
        "U3",
        "A3",
    ]
    print("✓ get_recent_context 按用户提问对齐回合")


def test_redis_and_fallback_recent_context_turn_aligned(monkeypatch):
    """Redis 窗口与降级影子使用同一回合对齐切片。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(
        client, "s-align", max_turns=10, user_id="u1"
    )
    for index in range(1, 4):
        memory.add_message("user", f"U{index}")
        memory.add_message("assistant", f"A{index}")
    memory.add_message("user", "U4-当前提问")
    contents = [m["content"] for m in memory.get_recent_context(3)]
    assert contents == ["U1", "A1", "U2", "A2", "U3", "A3", "U4-当前提问"], contents

    # 降级影子：同一窗口同样对齐
    client.fail = True
    monkeypatch.setattr(module, "_redis_degraded_until", module.time.monotonic() + 60)
    contents = [m["content"] for m in memory.get_recent_context(3)]
    assert contents[-1] == "U4-当前提问" and contents[0] == "U1", contents
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    print("✓ Redis 与影子缓存读取同样按回合对齐")


def test_tomb_skipped_push_does_not_mirror_shadow(monkeypatch):
    """墓碑命中（Redis 明确未写入）时影子缓存不得镜像已删除消息。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(
        client, "s-tomb-shadow", max_turns=5, user_id="u1"
    )
    q_ts = memory.add_message("user", "已删除的提问")
    a_ts = memory.add_message("assistant", "已删除的回答")
    assert memory.truncate_last_turn("已删除的提问") == 2
    assert client.data == []

    # 另一实例用同一内容 / 时间戳回填：墓碑命中，Redis 与影子都不能有
    other = module.RedisShortTermMemory(
        client, "s-tomb-shadow", max_turns=5, user_id="u1"
    )
    other.seed_fallback_context(
        [
            {"role": "user", "content": "已删除的提问", "timestamp": q_ts},
            {"role": "assistant", "content": "已删除的回答", "timestamp": a_ts},
        ]
    )
    assert client.data == [], "墓碑命中不能写回 Redis"
    assert other._fallback.messages == [], "墓碑命中不能镜像进影子缓存"

    # 故障降级读取同样不能复活已删除内容
    client.fail = True
    monkeypatch.setattr(module, "_redis_degraded_until", module.time.monotonic() + 60)
    assert other.get_recent_context() == []
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    print("✓ 墓碑命中不镜像影子，降级读取不复活已删内容")


def test_replay_age_gate_keeps_fresh_adds_and_delete_ops(monkeypatch):
    """超窗丢弃只针对超龄新增；冷却窗口内新入队的消息与删除操作保留重放。"""
    from context import short_term_memory as module

    clock = [1000.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(
        client, "s-age-fresh", max_turns=5, user_id="u1"
    )
    memory.add_message("user", "Q1")
    memory.add_message("assistant", "A1")

    # 故障起点入队一条旧新增（开始计速）
    client.fail = True
    memory.add_message("user", "Q2-old")
    # 冷却窗口内再入队一条新鲜新增与一条删除
    clock[0] = 4540.0
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    memory.add_message("user", "Q3-fresh")
    assert memory.truncate_last_turn("Q3-fresh") == 1

    # 恢复后首次访问：只丢超龄的 Q2-old，保留并重放 Q3-fresh 与删除
    clock[0] = 4640.0
    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    contents = [m["content"] for m in memory.get_recent_context()]
    assert contents == ["Q1", "A1"], contents
    assert memory._pending_ops == [], memory._pending_ops
    print("✓ 年龄门只丢超龄新增，新鲜消息与删除操作照常重放")


def test_replay_deleted_session_keeps_delete_ops(monkeypatch):
    """会话已被删除时保留排队的清空操作重放，避免 Redis 残留内容复活。"""
    from context import short_term_memory as module
    from utils import tombstones

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    client.data = [
        _message("user", "SECRET-Q", "2026-01-01T00:00:00"),
        _message("assistant", "SECRET-A", "2026-01-01T00:00:01"),
    ]
    memory = module.RedisShortTermMemory(
        client, "s-del-clear", max_turns=5, user_id="u1"
    )
    client.fail = True
    memory.clear()
    assert [kind for kind, _ in memory._pending_ops] == ["clear"]

    client.fail = False
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    monkeypatch.setattr(
        tombstones,
        "is_session_deleted",
        lambda user_id, session_id, force=False: True,
    )
    assert memory.get_recent_context() == []
    assert client.data == [], "排队的清空操作必须重放，Redis 不能残留旧内容"
    assert memory._pending_ops == []
    print("✓ 已删除会话保留删除类操作重放")


def test_cross_module_success_keeps_redis_cooldown(monkeypatch):
    """偏好 / 天气等跨模块成功只复位可达标志，不能清零短期记忆冷却。"""
    from context import short_term_memory as module

    try:
        module.reset_redis_degraded()
        module.note_redis_operation_failure(ConnectionError("redis down"))
        assert module.redis_short_term_degraded() is True
        module.note_redis_operation_success()
        assert module.redis_short_term_available() is True
        assert module.redis_short_term_degraded() is True, (
            "跨模块读成功不能把短期记忆的降级冷却清零"
        )
    finally:
        module.reset_redis_degraded()
    print("✓ 跨模块成功不清零短期记忆重试冷却")


def test_degraded_shadow_drops_deleted_session(monkeypatch):
    """Redis 冷却期读取影子前先查会话墓碑：已删除会话的旧对话不再回放。"""
    from context import short_term_memory as module
    from utils import tombstones

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(
        client, "s-shadow-deleted", max_turns=5, user_id="u1"
    )
    memory.add_message("user", "删除前的提问")
    memory.add_message("assistant", "删除前的回答")
    assert memory._fallback.messages, "在线写入应镜像进影子缓存"

    client.fail = True
    monkeypatch.setattr(module, "_redis_degraded_until", module.time.monotonic() + 60)
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        tombstones,
        "is_session_deleted",
        lambda user_id, session_id, force=False: (
            calls.append((user_id, session_id)) or True
        ),
    )
    assert memory.get_recent_context() == []
    assert memory._fallback.messages == []
    assert calls == [("u1", "s-shadow-deleted")]
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    print("✓ 降级影子读取前检查跨实例删除墓碑")


def test_shadow_deleted_check_first_call_after_boot(monkeypatch):
    """monotonic 从开机起算：首次降级读取必须查墓碑，不能按 0.0 哨兵跳过。"""
    from context import short_term_memory as module
    from utils import tombstones

    clock = {"t": 5.0}

    class _Clock:
        @staticmethod
        def monotonic():
            return clock["t"]

    monkeypatch.setattr(module, "time", _Clock)
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(
        client, "s-shadow-boot", max_turns=5, user_id="u1"
    )
    memory.add_message("user", "删除前的提问")
    memory.add_message("assistant", "删除前的回答")
    client.fail = True
    monkeypatch.setattr(module, "_redis_degraded_until", 10_000.0)
    calls: list[tuple[str, str]] = []
    deleted = {"v": False}
    monkeypatch.setattr(
        tombstones,
        "is_session_deleted",
        lambda user_id, session_id, force=False: (
            calls.append((user_id, session_id)) or deleted["v"]
        ),
    )
    assert memory.get_recent_context() != []
    assert calls == [("u1", "s-shadow-boot")], "首次降级读取必须查墓碑"

    clock["t"] = 6.0
    memory.get_recent_context()
    assert len(calls) == 1, "60 秒节流窗口内不重复检查"

    clock["t"] = 70.0
    memory.get_recent_context()
    assert len(calls) == 2, "节流到期后重新检查"

    deleted["v"] = True
    clock["t"] = 140.0
    assert memory.get_recent_context() == [], "查询到删除后影子对话不再进入上下文"
    assert len(calls) == 3
    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    print("✓ 开机后首次降级读取检查墓碑（0.0 哨兵不再跳过）")


def test_remove_turn_by_turn_id_mid_window(monkeypatch):
    """长期删除后并发追加：按回合 id 精确删除中间轮次，保留新末尾。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    memory.add_message(
        "user", "Q1", metadata={"client_turn_id": "t1"},
        timestamp="2000-01-01T10:00:00",
    )
    memory.add_message("assistant", "A1", timestamp="2000-01-01T10:00:01")
    memory.add_message(
        "user", "Q2", metadata={"client_turn_id": "t2"},
        timestamp="2000-01-01T10:00:02",
    )
    memory.add_message("assistant", "A2", timestamp="2000-01-01T10:00:03")
    assert memory.remove_turn("Q1", "t1") == 2
    contents = [json.loads(item)["content"] for item in client.data]
    assert contents == ["Q2", "A2"], "只删目标轮次，不能多删并发追加的新一轮"
    tomb = client.tomb.get(module.tomb_key(memory.key), set())
    assert len(tomb) == 2, "精确删除必须写 :tomb 指纹防止重放复活"
    assert [m["content"] for m in memory._fallback.messages] == ["Q2", "A2"]
    print("✓ 按回合 id 精确删除窗口中间的已删轮次")


def test_remove_turn_requires_matching_turn_id(monkeypatch):
    """同文本的不同回合不能被删；回合 id 缺失时保守跳过。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    memory.add_message(
        "user", "同一问题", metadata={"client_turn_id": "t-other"},
        timestamp="2000-01-01T10:00:00",
    )
    memory.add_message("assistant", "A1", timestamp="2000-01-01T10:00:01")
    assert memory.remove_turn("同一问题", "t-target") == 0
    assert len(client.data) == 2
    # 回合 id 为空：不按文本猜测删除
    assert memory.remove_turn("同一问题", "") == 0
    assert len(client.data) == 2
    print("✓ 精确删除按回合 id 校验，不误删同文本轮次")


def test_inprocess_remove_turn_mid_window():
    """进程内短期记忆同样支持按回合 id 精确删除（影子一致性）。"""
    from context.short_term_memory import ShortTermMemory

    memory = ShortTermMemory(max_turns=5)
    memory.add_message(
        "user", "Q1", metadata={"client_turn_id": "t1"},
        timestamp="2000-01-01T10:00:00",
    )
    memory.add_message("assistant", "A1", timestamp="2000-01-01T10:00:01")
    memory.add_message(
        "user", "Q2", metadata={"client_turn_id": "t2"},
        timestamp="2000-01-01T10:00:02",
    )
    memory.add_message("assistant", "A2", timestamp="2000-01-01T10:00:03")
    assert memory.remove_turn("Q1", "t1") == 2
    assert [m["content"] for m in memory.messages] == ["Q2", "A2"]
    print("✓ 进程内短期记忆按回合 id 精确删除")


def test_add_script_rejects_deleted_session_atomically(monkeypatch):
    """ADD 脚本自带会话墓碑检查：检查与写入之间被删除也不会写回。"""
    from context import short_term_memory as module

    monkeypatch.setattr(module, "_redis_degraded_until", 0.0)
    client = _FlakyRedis()
    memory = module.RedisShortTermMemory(client, "s1", max_turns=5, user_id="u1")
    client.deleted_sessions.add(memory._session_deleted_key())
    memory.add_message("user", "Q1", timestamp="2000-01-01T10:00:00")
    assert client.data == [], "会话已删除时脚本必须拒绝追加"
    assert memory._fallback.messages == [], "被脚本拒绝的消息不能镜像进影子缓存"
    # 墓碑消失后（删除回滚 / 过期）恢复可写
    client.deleted_sessions.clear()
    memory.add_message("user", "Q2", timestamp="2000-01-01T10:00:01")
    assert [json.loads(item)["content"] for item in client.data] == ["Q2"]
    print("✓ ADD 脚本原子检查会话删除墓碑")


def test_inprocess_short_term_serializes_concurrent_mutation():
    """追加 + 裁剪重绑与按索引删除在实例锁内完成：并发写者不得丢消息。"""
    import threading

    memory = ShortTermMemory(max_turns=5)
    start = threading.Barrier(2)

    def writer(prefix):
        start.wait()
        for index in range(200):
            memory.add_message("user", f"{prefix}-{index}")

    threads = [
        threading.Thread(target=writer, args=(prefix,)) for prefix in ("a", "b")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert all(not thread.is_alive() for thread in threads)
    window = memory.get_recent_context()
    assert len(window) == 10
    assert all(isinstance(item, dict) for item in window)
    print("✓ 短期记忆并发追加保持窗口一致")


def test_inprocess_short_term_append_waits_for_instance_lock():
    """_append_message 必须持实例锁：持有时写入不能越过锁完成。"""
    import threading

    memory = ShortTermMemory()
    holder_ready = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with memory._lock:
            holder_ready.set()
            release.wait(5)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    assert holder_ready.wait(2)
    done = threading.Event()

    try:
        writer = threading.Thread(
            target=lambda: (memory.add_message("user", "x"), done.set()),
            daemon=True,
        )
        writer.start()
        assert not done.wait(0.2), "写入绕过了实例锁"
    finally:
        release.set()
        holder.join(2)
    assert done.wait(2)
    assert memory.get_recent_context()[0]["content"] == "x"
    print("✓ 短期记忆追加受实例锁串行化")


def test_replay_budget_yields_lock_after_budget(monkeypatch):
    """故障期积压重放超出时间预算时让出 journal 锁并保留队列顺序。"""
    from context import short_term_memory as module

    memory = module.RedisShortTermMemory.__new__(module.RedisShortTermMemory)
    memory.max_turns = 10
    memory.key = "aligo:session:s-budget:messages"
    memory.user_id = ""
    memory.session_id = ""
    memory._fallback = ShortTermMemory()
    journal = module._PendingJournal()
    journal.ops.append(("clear", None))
    monkeypatch.setattr(module, "_REPLAY_BUDGET_SEC", 0.0)
    with pytest.raises(module._ReplayBudgetExceeded):
        memory._replay_ops(journal)
    assert journal.ops == [("clear", None)], "剩余操作必须保留原顺序"
    print("✓ 重放预算耗尽时保留队列并让出锁")


if __name__ == "__main__":
    # 用例常用 tempfile.mkdtemp() 自建记忆目录：直跑没有 pytest 的
    # conftest 回收，登记后在进程退出时统一清理
    import _tmp_registry

    _tmp_registry.install()
    # 直跑模式自动发现全部用例：monkeypatch / tmp_path 自动提供，
    # 可选 caplog（默认 None，用例自带无 caplog 分支）按 None 传入；
    # 其余需 pytest 专用夹具的用例计入跳过数并明确报告
    import asyncio
    import inspect
    import sys

    # Windows 控制台 / 重定向管道默认 GBK：✓ 等字符会抛 UnicodeEncodeError
    # 把清单截断在第一个用例；先切 UTF-8（不支持时保持原状）
    try:
        for _stream in (sys.stdout, sys.stderr):
            _reconfigure = getattr(_stream, "reconfigure", None)
            if callable(_reconfigure):
                _reconfigure(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        pass
    import pathlib
    import shutil
    import tempfile

    ran = 0
    skipped = 0
    skipped_names: list[str] = []
    for name, func in sorted(globals().items()):
        if not name.startswith("test_") or not callable(func):
            continue
        params = inspect.signature(func).parameters
        fixture = None
        caplog_shim = None
        kwargs: dict = {}
        tmp_dir_paths: list[pathlib.Path] = []
        unsupported = False
        for param, spec in params.items():
            if param == "monkeypatch":
                fixture = pytest.MonkeyPatch()
                kwargs[param] = fixture
            elif param == "tmp_path":
                _tmp_dir = pathlib.Path(tempfile.mkdtemp())
                tmp_dir_paths.append(_tmp_dir)
                kwargs[param] = _tmp_dir
            elif param == "caplog":
                # pytest 夹具只在 pytest 内注入：直跑用最小替身真正执行
                # 日志断言，不能静默跳过（否则脱敏回归在直跑清单上假绿）
                import _caplog_shim

                caplog_shim = _caplog_shim.CaplogShim()
                kwargs[param] = caplog_shim
            else:
                unsupported = True
                break
        if unsupported:
            if caplog_shim is not None:
                caplog_shim.close()
            if fixture is not None:
                fixture.undo()
            for _tmp_dir in tmp_dir_paths:
                shutil.rmtree(_tmp_dir, ignore_errors=True)
            skipped += 1
            skipped_names.append(f"{name}（需 pytest 专用夹具）")
            continue
        # helper 导入必须在兜底 try 之外：_direct_run_kb 缺失 / 隔离装配
        # 失败要显式中止，不能被「user_import 不可用」的兜底吞掉后
        # 静默跑真实知识库
        import _direct_run_kb

        kb_fixture: pytest.MonkeyPatch | None = None
        try:
            from utils import user_import as _ui_for_kb

            kb_fixture = pytest.MonkeyPatch()
            kb_fixture.setattr(
                _ui_for_kb, "_existing_knowledge_rows", lambda: []
            )
            # 预览的知识可用性探针会加载真实嵌入模型：直跑默认 no-op
            kb_fixture.setattr(
                _ui_for_kb, "_knowledge_ready_probe", lambda: None
            )
        except Exception:  # noqa: BLE001 - 模块不可用时不补丁
            if kb_fixture is not None:
                kb_fixture.undo()
            kb_fixture = None
        else:
            # 与 pytest conftest 同口径：规划 / 布局扫描也不能打开真实
            # Milvus（与 CI「无库」结论一致）
            _direct_run_kb.isolate(kb_fixture)
        storage_snapshot: dict | None = None
        try:
            from config import STORAGE_CONFIG

            storage_snapshot = dict(STORAGE_CONFIG)
        except Exception:  # noqa: BLE001 - 配置不可用时不快照
            storage_snapshot = None
        # 直跑不执行 @pytest.fixture(autouse=True)（那是 pytest 注入）：
        # 手动隔离进程级日志 / 冷却状态，避免跨用例泄漏
        # （对应 _isolated_short_term_state 的 setup 部分）
        from context import short_term_memory as _stm

        with _stm._PENDING_JOURNALS_LOCK:
            _stm._PENDING_JOURNALS.clear()
        _stm._redis_degraded_until = 0.0
        try:
            # async def 用例同样要真正执行：直接调用只创建 coroutine，
            # 断言从不运行，直跑清单会给出假绿
            if inspect.iscoroutinefunction(func):
                asyncio.run(func(**kwargs))
            else:
                func(**kwargs)
            ran += 1
        except pytest.skip.Exception as exc:
            skipped += 1
            skipped_names.append(f"{name}（条件跳过：{exc}）")
        finally:
            if caplog_shim is not None:
                caplog_shim.close()
            with _stm._PENDING_JOURNALS_LOCK:
                _stm._PENDING_JOURNALS.clear()
            _stm._redis_degraded_until = 0.0
            if storage_snapshot is not None:
                from typing import cast

                from config import STORAGE_CONFIG

                _cfg = cast(dict, STORAGE_CONFIG)
                _cfg.clear()
                _cfg.update(storage_snapshot)
            if fixture is not None:
                fixture.undo()
            if kb_fixture is not None:
                kb_fixture.undo()
            # 直跑模式自建的临时目录要自己清：否则每跑一次清单就在系统
            # 临时目录里留下一批带记忆文件的目录
            for _tmp_dir in tmp_dir_paths:
                shutil.rmtree(_tmp_dir, ignore_errors=True)
    total = sum(
        1
        for name, func in globals().items()
        if name.startswith("test_") and callable(func)
    )
    if skipped_names:
        print("直跑跳过：" + "、".join(skipped_names))
    if skipped:
        print(
            f"\n执行完成（{ran} 个通过；{skipped} 个按条件跳过 / "
            "需 pytest 专用夹具）"
        )
    else:
        print(f"\n全部通过（{ran}/{total} 个用例）")
