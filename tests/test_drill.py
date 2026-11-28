"""端到端 API 测试：覆盖安装失败、暂停/恢复、跨换代排队发送、承诺期限与撤路。"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)

OLD = "2001:db8:10:1::/64"
NEW = "2001:db8:20:2::/64"
OLD_HOST = "2001:db8:10:1::23"
NEW_HOST = "2001:db8:20:2::1234"
ALPHA = "uplink-alpha"
BETA = "uplink-beta"
USUAL_VALID = 86_400


@pytest.fixture(autouse=True)
def _reset():
    r = client.post("/api/demo/reset")
    assert r.status_code == 200
    yield


def submit(**overrides):
    body = {
        "new_prefix": NEW,
        "new_uplink": BETA,
        "valid_lifetime_seconds": 7200,
    }
    body.update(overrides)
    return client.post("/api/renumbering", json=body)


def latest_ra():
    r = client.get("/api/advertisements")
    assert r.status_code == 200
    return r.json()["advertisements"][-1]


def advance(seconds=None, to=None):
    body = {"seconds": seconds} if seconds is not None else {"to": to}
    r = client.post("/api/clock/advance", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def query(source):
    r = client.get("/api/routes/query", params={"source": source})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------------- #
# 预置状态
# ---------------------------------------------------------------------- #
def test_seed_lan_and_baseline_promise():
    state = client.get("/api/state").json()
    assert state["lan"]["original_prefix"] == OLD
    assert state["preferred_prefix"] == OLD
    assert state["generation"] == 1
    # 基线 RA 在 t=0 承诺原前缀到 86400
    assert state["original_prefix_deadline"] == USUAL_VALID
    assert len(state["advertisements_sent"]) == 1
    baseline = state["advertisements_sent"][0]
    assert baseline["baseline"] is True
    assert baseline["prefixes"][0]["valid_until"] == USUAL_VALID

    q = query(OLD_HOST)
    assert q["disposition"] == "forward"
    assert q["uplink"] == ALPHA
    assert q["route_state"] == "active"


def test_invalid_source_rejected():
    r = client.get("/api/routes/query", params={"source": "not-an-ipv6"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "invalid_source"


def test_unmatched_source_has_no_managed_route():
    q = query("2001:db8:99:99::1")
    assert q["disposition"] == "no_managed_route"
    assert q["uplink"] is None


# ---------------------------------------------------------------------- #
# 提交校验
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "prefix,expected_code",
    [
        ("2001:db8:20:2::/63", "not_slash_64"),
        ("2001:db8:20:2::/65", "not_slash_64"),
        ("192.0.2.0/24", "not_ipv6"),
        ("garbage", "invalid_prefix"),
        (OLD, "same_prefix"),
    ],
)
def test_prefix_validation(prefix, expected_code):
    r = submit(new_prefix=prefix)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == expected_code


def test_prefix_with_host_bits_is_canonicalized():
    r = submit(new_prefix="2001:db8:20:2::10/64")
    assert r.status_code == 201, r.text
    order = r.json()["order"]
    assert order["new_prefix"] == NEW
    assert order["host_bits_warning"] is not None


def test_lifetime_validation():
    r = submit(valid_lifetime_seconds=0)
    assert r.status_code == 422
    r = submit(valid_lifetime_seconds=10, preferred_lifetime_seconds=20)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "bad_preferred_lifetime"


def test_only_one_active_order():
    assert submit().status_code == 201
    r = submit(new_prefix="2001:db8:30:3::/64", new_uplink="uplink-gamma")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "order_active"


# ---------------------------------------------------------------------- #
# 安装失败：沿用原配置
# ---------------------------------------------------------------------- #
def test_install_failure_keeps_original_config():
    oid = submit().json()["order"]["id"]

    r = client.post(f"/api/renumbering/{oid}/fail", json={"reason": "上联认证失败"})
    assert r.status_code == 200
    assert r.json()["order"]["status"] == "failed"

    state = client.get("/api/state").json()
    assert state["preferred_prefix"] == OLD
    assert state["generation"] == 1

    # 失败后发送的 RA 仍然只通告原前缀，且使用“照常”的完整有效期
    r = client.post("/api/ra/send", json={"note": "失败后尝试通告"})
    assert r.status_code == 201
    ra = r.json()["advertisement"]
    assert ra["generation"] == 1
    assert len(ra["prefixes"]) == 1
    entry = ra["prefixes"][0]
    assert entry["prefix"] == OLD
    assert entry["valid_lifetime_seconds"] == USUAL_VALID
    assert entry["recommended"] is True

    # 旧址仍走原上联
    q = query(OLD_HOST)
    assert q["disposition"] == "forward"
    assert q["uplink"] == ALPHA

    # 新址候选路由安装失败，没有可用上联
    qn = query(NEW_HOST)
    assert qn["disposition"] == "install_failed"
    assert qn["uplink"] is None


def test_new_submission_after_failure_supersedes_and_works():
    oid = submit().json()["order"]["id"]
    client.post(f"/api/renumbering/{oid}/fail")
    # 失败后允许重新提交
    r = submit(valid_lifetime_seconds=1800)
    assert r.status_code == 201
    new_oid = r.json()["order"]["id"]
    assert new_oid == "rn-2"
    # 新工单可以完成换代
    assert client.post(f"/api/renumbering/{new_oid}/complete").status_code == 200
    assert query(NEW_HOST)["uplink"] == BETA


# ---------------------------------------------------------------------- #
# 暂停 / 恢复 / 自动安装进度
# ---------------------------------------------------------------------- #
def test_pause_blocks_complete_and_resume_restores():
    oid = submit().json()["order"]["id"]
    assert client.post(f"/api/renumbering/{oid}/pause").json()["order"]["status"] == "paused"

    # 暂停状态下不允许直接 complete
    r = client.post(f"/api/renumbering/{oid}/complete")
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "install_paused"

    # 暂停期间新址查询为 install_paused
    q = query(NEW_HOST)
    assert q["disposition"] == "install_paused"

    assert client.post(f"/api/renumbering/{oid}/resume").status_code == 200
    assert client.post(f"/api/renumbering/{oid}/complete").status_code == 200
    assert query(NEW_HOST)["disposition"] == "forward"


def test_paused_clock_does_not_accumulate_install_work():
    oid = submit(install_delay_seconds=30).json()["order"]["id"]

    advance(seconds=20)
    order = client.get("/api/renumbering/current").json()["order"]
    assert order["status"] == "installing"
    assert order["install_elapsed_seconds"] == 20

    client.post(f"/api/renumbering/{oid}/pause")
    advance(seconds=100)
    order = client.get("/api/renumbering/current").json()["order"]
    assert order["status"] == "paused"
    assert order["install_elapsed_seconds"] == 20  # 暂停期间不增长

    client.post(f"/api/renumbering/{oid}/resume")
    advance(seconds=10)
    state = client.get("/api/state").json()
    assert state["order"]["status"] == "ready"
    assert state["preferred_prefix"] == NEW


def test_invalid_transitions_return_409():
    oid = submit().json()["order"]["id"]
    # 不能 resume 一个没暂停的
    assert client.post(f"/api/renumbering/{oid}/resume").status_code == 409
    client.post(f"/api/renumbering/{oid}/complete")
    # 完成后不能 pause
    assert client.post(f"/api/renumbering/{oid}/pause").status_code == 409
    # 未知工单 404
    assert client.post("/api/renumbering/rn-999/complete").status_code == 404


# ---------------------------------------------------------------------- #
# 换代后的 RA：只推荐新前缀，旧前缀按剩余有效期截断
# ---------------------------------------------------------------------- #
def test_cutover_ra_recommends_new_and_caps_old():
    # t=100 再发一次“照常”RA，把旧前缀承诺截止推到 100+86400
    advance(to=100)
    client.post("/api/ra/send")
    deadline = 100 + USUAL_VALID

    oid = submit(valid_lifetime_seconds=7200, preferred_lifetime_seconds=3600).json()["order"]["id"]
    advance(to=200)
    client.post(f"/api/renumbering/{oid}/complete")

    body = client.post("/api/ra/send", json={"note": "换代后首条 RA"}).json()
    ra = body["advertisement"]
    assert ra["generation"] == 2
    assert ra["preferred_prefix"] == NEW

    new_entry = ra["prefixes"][0]
    assert new_entry["prefix"] == NEW
    assert new_entry["recommended"] is True
    assert new_entry["valid_lifetime_seconds"] == 7200
    assert new_entry["preferred_lifetime_seconds"] == 3600
    assert new_entry["valid_until"] == 200 + 7200

    old_entry = ra["prefixes"][1]
    assert old_entry["prefix"] == OLD
    assert old_entry["recommended"] is False
    assert old_entry["preferred_lifetime_seconds"] == 0
    assert old_entry["capped"] is True
    assert old_entry["valid_until"] == deadline
    assert old_entry["valid_lifetime_seconds"] == deadline - 200

    # 截断通告不会把截止时刻继续往后推
    state = client.get("/api/state").json()
    assert state["original_prefix_deadline"] == deadline


# ---------------------------------------------------------------------- #
# 跨换代发送：换代前排队，换代后才发
# ---------------------------------------------------------------------- #
def test_queued_before_cutover_uses_new_preferred_when_flushed():
    advance(to=60)
    q = client.post("/api/ra/queue", json={"note": "换代前排队"})
    assert q.status_code == 201
    assert q.json()["queue_length"] == 1

    oid = submit().json()["order"]["id"]
    advance(to=120)
    client.post(f"/api/renumbering/{oid}/complete")
    advance(to=200)

    # 队列里仍然是那条旧请求，没有被提前改写成 RA
    queue = client.get("/api/ra/queue").json()
    assert queue["queue_length"] == 1
    assert queue["queued"][0]["queued_at"] == 60

    flushed = client.post("/api/ra/flush").json()
    assert len(flushed["sent"]) == 1
    ra = flushed["sent"][0]
    # 实际发送时采用了换代后的首选前缀
    assert ra["generation"] == 2
    assert ra["preferred_prefix"] == NEW
    assert ra["queued_at"] == 60
    assert ra["sent_at"] == 200
    assert ra["queue_wait_seconds"] == 140

    prefixes = {p["prefix"]: p for p in ra["prefixes"]}
    assert NEW in prefixes and OLD in prefixes
    # 基线承诺到 86400，t=200 时旧前缀最多通告 86200
    assert prefixes[OLD]["valid_lifetime_seconds"] == USUAL_VALID - 200
    assert prefixes[OLD]["valid_until"] == USUAL_VALID

    assert client.get("/api/ra/queue").json()["queue_length"] == 0


def test_flush_sends_all_queued_in_order():
    client.post("/api/ra/queue", json={"count": 3})
    assert client.get("/api/ra/queue").json()["queue_length"] == 3
    sent = client.post("/api/ra/flush").json()["sent"]
    assert [ra["sequence"] for ra in sent] == [2, 3, 4]  # baseline 是 1
    assert client.post("/api/ra/flush").json()["sent"] == []


# ---------------------------------------------------------------------- #
# 旧路由保留与到期撤回
# ---------------------------------------------------------------------- #
def test_old_route_retained_until_latest_promise_then_withdrawn():
    oid = submit(valid_lifetime_seconds=7200).json()["order"]["id"]
    advance(to=10)
    client.post(f"/api/renumbering/{oid}/complete")

    # t=10：旧地址仍走 alpha，剩余 86390
    q = query(OLD_HOST)
    assert q["disposition"] == "forward"
    assert q["uplink"] == ALPHA
    assert q["remaining_seconds"] == USUAL_VALID - 10

    # 在到期前 60s 发 RA：旧前缀只能通告 60s，valid_until 正好等于截止时刻
    advance(to=USUAL_VALID - 60)
    ra = client.post("/api/ra/send").json()["advertisement"]
    old_entry = [p for p in ra["prefixes"] if p["prefix"] == OLD][0]
    assert old_entry["valid_lifetime_seconds"] == 60
    assert old_entry["valid_until"] == USUAL_VALID

    q = query(OLD_HOST)
    assert q["route_state"] == "retained"
    assert q["remaining_seconds"] == 60

    # 推进到承诺最晚时刻：撤路
    result = advance(to=USUAL_VALID)
    assert OLD in result["withdrawn_prefixes"]

    q = query(OLD_HOST)
    assert q["disposition"] == "withdrawn"
    assert q["uplink"] is None
    assert q["route_state"] == "withdrawn"

    # 新前缀业务不受影响，仍走 beta
    qn = query(NEW_HOST)
    assert qn["disposition"] == "forward"
    assert qn["uplink"] == BETA

    # 换代后的 RA 不再包含已撤回的旧前缀
    ra = client.post("/api/ra/send").json()["advertisement"]
    assert all(p["prefix"] != OLD for p in ra["prefixes"])

    # 撤路事件存在且只有一次
    events = client.get("/api/events").json()["events"]
    withdrawals = [e for e in events if e["type"] == "route_withdrawn"]
    assert len(withdrawals) == 1
    assert withdrawals[0]["deadline"] == USUAL_VALID


def test_clock_cannot_go_backwards():
    advance(to=100)
    r = client.post("/api/clock/advance", json={"to": 50})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "clock_monotonic"
    r = client.post("/api/clock/advance", json={"seconds": -5})
    assert r.status_code == 422


def test_reset_restores_seed():
    submit()
    advance(seconds=50)
    r = client.post("/api/demo/reset")
    assert r.status_code == 200
    state = client.get("/api/state").json()
    assert state["clock"]["now_seconds"] == 0
    assert state["preferred_prefix"] == OLD
    assert state["order"] is None
    assert len(state["advertisements_sent"]) == 1


def test_one_big_jump_can_auto_cutover_and_withdraw_together():
    # install_delay=10：一次跳到 90000，先在 t=10 自动换代，
    # 随后旧前缀在 t=86400 到期撤路；advance 响应必须同时报告两者。
    submit(install_delay_seconds=10)
    body = advance(to=90_000)

    assert body["auto_completed_at"] == 10
    assert body["withdrawn_prefixes"] == [OLD]
    types = [e["type"] for e in body["events"]]
    assert "cutover" in types and "route_withdrawn" in types

    state = client.get("/api/state").json()
    assert state["order"]["status"] == "ready"
    assert state["preferred_prefix"] == NEW
    assert query(OLD_HOST)["disposition"] == "withdrawn"
    assert query(NEW_HOST)["uplink"] == BETA
    # 事件流中撤路仍只发生一次（嵌套 _settle_due_withdrawals 不得重复记录）
    withdrawals = [
        e for e in client.get("/api/events").json()["events"] if e["type"] == "route_withdrawn"
    ]
    assert len(withdrawals) == 1


# ---------------------------------------------------------------------- #
# 换代时间线修复：晚到换代 / 同秒换代 / 承诺期内换代
# ---------------------------------------------------------------------- #
def _timeline_events():
    events = client.get("/api/events").json()["events"]
    return [
        (e["type"], e["at"], e.get("processed_at"))
        for e in events
        if e["type"] in ("cutover", "route_withdrawn")
    ]


def test_late_cutover_records_cutover_before_withdrawal():
    # 新路 t=90000 才就绪，晚于旧前缀承诺期限 t=86400。
    # 修复前：撤路事件被记成 at=86400，在事件流里倒挂到换代之前。
    submit(install_delay_seconds=90_000)
    body = advance(to=90_000)

    timeline = _timeline_events()
    assert [e[0] for e in timeline] == ["cutover", "route_withdrawn"]
    cutover, withdrawal = timeline
    # 换代逻辑时刻就是就绪时刻
    assert cutover[1] == 90_000
    # 撤路逻辑时刻仍是它所兑现的承诺 deadline，但标记为换代当秒补处理
    assert withdrawal[1] == USUAL_VALID
    assert withdrawal[2] == 90_000
    assert body["withdrawn_prefixes"] == [OLD]
    # 旧路在换代前一直 active；换代同秒撤回，终态 withdrawn
    routes = {r["prefix"]: r["route_state"] for r in client.get("/api/routes").json()["routes"]}
    assert routes[OLD] == "withdrawn"
    assert routes[NEW] == "active"


def test_manual_late_cutover_same_second_ordering():
    # 手动完成安装且时钟已越过 deadline：同一秒先换代、再撤路。
    oid = submit().json()["order"]["id"]
    advance(to=90_000)
    # 完成前旧路仍然 active（旧地址至少沿原上联用到换代）
    assert query(OLD_HOST)["route_state"] == "active"
    client.post(f"/api/renumbering/{oid}/complete")

    timeline = _timeline_events()
    assert [e[0] for e in timeline] == ["cutover", "route_withdrawn"]
    assert timeline[0][1] == 90_000
    assert timeline[1][1] == USUAL_VALID
    assert timeline[1][2] == 90_000  # 补处理时刻 = 换代时刻
    assert query(OLD_HOST)["disposition"] == "withdrawn"
    assert query(NEW_HOST)["uplink"] == BETA


def test_cutover_exactly_at_deadline_withdraws_same_second():
    # 换代与 deadline 落在同一秒：先 cutover 再 route_withdrawn，
    # 二者逻辑时刻相同，且都不带 processed_at（准点发生，不是补处理）。
    submit(install_delay_seconds=USUAL_VALID)
    advance(to=USUAL_VALID)

    timeline = _timeline_events()
    assert [e[0] for e in timeline] == ["cutover", "route_withdrawn"]
    assert timeline[0][1] == USUAL_VALID
    assert timeline[1][1] == USUAL_VALID
    assert timeline[0][2] is None
    assert timeline[1][2] is None


def test_cutover_inside_promise_window_retains_until_deadline():
    # 换代时仍在承诺期内（t=10 < 86400）：旧路 retained，到期当刻才撤。
    oid = submit().json()["order"]["id"]
    advance(to=10)
    client.post(f"/api/renumbering/{oid}/complete")

    assert query(OLD_HOST)["route_state"] == "retained"
    # 停在 deadline 前一秒，任何只读操作都不应触发撤路
    advance(to=USUAL_VALID - 1)
    assert query(OLD_HOST)["route_state"] == "retained"
    assert query(OLD_HOST)["uplink"] == ALPHA

    advance(to=USUAL_VALID)
    timeline = _timeline_events()
    assert [e[0] for e in timeline] == ["cutover", "route_withdrawn"]
    assert timeline[0][1] == 10
    assert timeline[1] == ("route_withdrawn", USUAL_VALID, None)
    assert query(OLD_HOST)["disposition"] == "withdrawn"


def test_old_route_stays_active_before_cutover_even_past_deadline():
    # 旧地址沿原上联至少用到换代：换代前时钟越过 deadline，旧路也不得提前撤。
    submit(install_delay_seconds=90_000)
    advance(to=USUAL_VALID + 100)
    routes = client.get("/api/routes").json()["routes"]
    old = next(r for r in routes if r["prefix"] == OLD)
    assert old["route_state"] == "active"
    assert query(OLD_HOST)["disposition"] == "forward"
    assert query(OLD_HOST)["uplink"] == ALPHA
    # 此时事件流里还不能出现撤路
    assert _timeline_events() == []


def test_read_only_queries_never_trigger_withdrawal():
    # 推进时钟或手动完成安装之外，路由表/事件/快照查询都是纯只读，不触发撤路。
    oid = submit().json()["order"]["id"]
    advance(to=10)
    client.post(f"/api/renumbering/{oid}/complete")
    advance(to=USUAL_VALID)  # 已到 deadline 当刻：advance 负责结算撤路
    events_after_advance = len(client.get("/api/events").json()["events"])

    # 之后大量只读调用：事件数与路由状态保持不变
    for _ in range(3):
        client.get("/api/routes")
        client.get("/api/state")
        client.get("/api/events")
        query(OLD_HOST)
        query(NEW_HOST)
    assert len(client.get("/api/events").json()["events"]) == events_after_advance
    assert query(OLD_HOST)["route_state"] == "withdrawn"


def test_reads_do_not_settle_due_withdrawal_before_write():
    # retained 旧路停在 deadline 前一秒：反复只读查询，状态保持 retained、
    # 不提前产生撤路事件；撤路只能由下一次时钟推进结算。
    oid = submit().json()["order"]["id"]
    advance(to=10)
    client.post(f"/api/renumbering/{oid}/complete")
    advance(to=USUAL_VALID - 1)
    assert query(OLD_HOST)["route_state"] == "retained"
    client.get("/api/routes")
    client.get("/api/state")
    client.get("/api/events")
    assert query(OLD_HOST)["route_state"] == "retained"
    assert all(e[0] != "route_withdrawn" for e in _timeline_events())
    # 下一次时钟推进到 deadline 才结算，且只撤一次
    advance(to=USUAL_VALID)
    assert query(OLD_HOST)["route_state"] == "withdrawn"
    assert [e[0] for e in _timeline_events()].count("route_withdrawn") == 1


def test_big_jump_matches_stepwise_timeline_and_routes():
    # 一次跨过换代与到期，与按关键时刻逐步推进相比：事件类型/顺序/逻辑时刻、
    # 最终路由、cutover 时刻必须一致（逐秒级别的生效秒数等价见引擎级测试）。
    checkpoints = [
        1,
        9,
        10,
        11,
        1000,
        USUAL_VALID - 1,
        USUAL_VALID,
        USUAL_VALID + 1,
        89_999,
        90_000,
        95_000,
    ]

    def scenario(big_jump: bool, delay: int):
        client.post("/api/demo/reset")
        submit(install_delay_seconds=delay)
        if big_jump:
            advance(to=95_000)
        else:
            for t in checkpoints:
                advance(to=t)
                # 每步都只读查询，确认查询不改变时间线
                query(OLD_HOST)
        timeline = _timeline_events()
        routes = {r["prefix"]: r["route_state"] for r in client.get("/api/routes").json()["routes"]}
        return timeline, routes, client.get("/api/state").json()["cutover_at"]

    for delay in (10, USUAL_VALID, 90_000):
        big_timeline, big_routes, big_cutover = scenario(True, delay)
        small_timeline, small_routes, small_cutover = scenario(False, delay)
        # 逻辑时间线（类型/顺序/at）一致；processed_at 属于观测时刻，允许不同
        assert [(t, a) for (t, a, _) in big_timeline] == [(t, a) for (t, a, _) in small_timeline]
        assert big_routes == small_routes
        assert big_cutover == small_cutover
        # 两种推进方式下撤路都只发生一次
        assert [t for (t, _, _) in big_timeline].count("route_withdrawn") == 1
        assert [t for (t, _, _) in small_timeline].count("route_withdrawn") == 1


def test_engine_second_by_second_state_matches_big_jump():
    # 引擎级（不走 HTTP）逐秒推进，逐秒比对旧路由状态，覆盖“生效秒数一致”。
    from app.engine import DrillStore

    def build(delay: int):
        store = DrillStore()
        store.reset()
        store.submit_renumbering(
            new_prefix=NEW,
            new_uplink=BETA,
            valid_lifetime_seconds=7200,
            install_delay_seconds=delay,
        )
        return store

    end = 95_000
    for delay in (10, USUAL_VALID, 90_000):
        step = build(delay)
        step_states = {0: step.prefixes[OLD]["route_state"]}
        for t in range(1, end + 1):
            step.advance_clock(to=t)
            step_states[t] = step.prefixes[OLD]["route_state"]

        jump = build(delay)
        jump.advance_clock(to=end)
        cut = jump.cutover_at
        # 由终态时间线反推大跳在每个虚拟秒应有的状态
        jump_states = {
            t: ("active" if t < cut else "retained" if t < USUAL_VALID else "withdrawn")
            for t in range(0, end + 1)
        }
        assert step_states == jump_states
        # 各状态生效秒数
        for state in ("active", "retained", "withdrawn"):
            assert sum(1 for v in step_states.values() if v == state) == sum(
                1 for v in jump_states.values() if v == state
            )
        assert jump.prefixes[OLD]["route_state"] == "withdrawn"
        assert jump.prefixes[NEW]["route_state"] == "active"


def test_withdrawal_event_count_remains_single_under_interleaved_queries():
    # 推进时钟的同时反复查路由，任何情况下撤路记录都只能有一条。
    oid = submit().json()["order"]["id"]
    advance(to=10)
    client.post(f"/api/renumbering/{oid}/complete")
    for t in (USUAL_VALID - 2, USUAL_VALID - 1, USUAL_VALID, USUAL_VALID + 1, USUAL_VALID + 100):
        advance(to=t)
        query(OLD_HOST)
        client.get("/api/routes")
        client.get("/api/events")
    withdrawals = [
        e for e in client.get("/api/events").json()["events"] if e["type"] == "route_withdrawn"
    ]
    assert len(withdrawals) == 1
    assert withdrawals[0]["at"] == USUAL_VALID
