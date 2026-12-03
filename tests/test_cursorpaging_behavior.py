"""游标分页六项修复的仓库内行为测试（在 15 个契约用例之外补充真实断言）。

运行：python -m pytest -q

这些用例既验证 ``fn(1)`` 的确定性演示证据，也直接驱动核心引擎，
对应题目给出的六条修复要求：
去重按稳定键 / 游标按位置快照 / 刷新按整表替换 /
请求按游标串行 / 总数按响应刷新 / 跳过按边界兜底。
"""

import json

import pytest

import fullstack.cursorpaging as mod

ENTRIES = [
    "cpg_dedupe_key",
    "cpg_cursor_snapshot",
    "cpg_refresh_replace",
    "cpg_serial_request",
    "cpg_total_refresh",
    "cpg_boundary_guard",
    "load_cursorpaging",
    "build_cursorpaging",
    "render_cursorpaging",
    "validate_cursorpaging",
    "metrics_cursorpaging",
    "audit_cursorpaging",
    "fallback_cursorpaging",
    "determinism_cursorpaging",
    "replay_cursorpaging",
]


# ---------------------------------------------------------------- 契约健壮性

@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_demo_return_ok_dict(name):
    result = getattr(mod, name)(1)
    assert isinstance(result, dict)
    assert result.get("ok") is True


@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_tolerate_empty_none_and_garbage(name):
    fn = getattr(mod, name)
    assert isinstance(fn(), dict)
    assert isinstance(fn(None), dict)
    assert isinstance(fn({"x": [None, 1, object()], "value": object()}), dict)


# ---------------------------------------------------------------- 1. 去重按稳定键

def test_dedupe_reproduces_insert_shift_overlap():
    r = mod.cpg_dedupe_key(1)
    assert r["ok"] is True and r["fix_verified"] is True
    assert r["stable_key"] == "id" and r["key_fields"] == ["id"]
    leg = r["legacy"]
    # 插入 3 条新数据块于第二页边界，裸 offset 游标 10 平移后取回第二页末尾 3 条
    assert leg["request_cursor_offset"] == 10
    assert leg["shift_window_ids"] == ["item-008", "item-009", "item-010"]
    assert leg["duplicate_rows"] == 3
    assert leg["duplicate_ids"] == ["item-008", "item-009", "item-010"]
    assert leg["rendered_row_count"] == 13
    assert leg["unique_count"] == 10
    # 新插入的 3 条落在平移窗口之外，旧实现永远取不到
    assert leg["missed_new_ids"] == ["new-001", "new-002", "new-003"]


def test_dedupe_fixed_merge_commits_zero_duplicates():
    r = mod.cpg_dedupe_key(1)
    fx = r["fixed"]
    assert fx["strategy"] == "stable-key-dedupe-merge"
    assert fx["appended_ids"] == []
    assert fx["duplicate_skipped"] == 3
    assert fx["duplicate_keys"] == ["item-008", "item-009", "item-010"]
    assert fx["committed_unique"] == 10
    assert fx["duplicate_rows_committed"] == 0
    # 混合批次：重叠键丢弃，真正的新键提交
    mp = r["mixed_probe"]
    assert mp["appended_ids"] == ["mix-new-01", "mix-new-02"]
    assert mp["duplicate_skipped"] == 3
    # 按位置去重的对照策略被判定为错误
    compare = {c["strategy"]: c for c in r["strategy_compare"]}
    assert compare["stable-key:id"]["correct"] is True
    assert compare["array-position"]["correct"] is False


def test_dedupe_custom_page_size_runs():
    r = mod.cpg_dedupe_key({"page_size": 2})
    assert r["ok"] is True and r["fix_verified"] is True
    assert r["legacy"]["duplicate_rows"] >= 1
    assert r["fixed"]["duplicate_rows_committed"] == 0


# ---------------------------------------------------------------- 2. 游标按位置快照

def test_cursor_snapshot_path_and_coverage():
    r = mod.cpg_cursor_snapshot(1)
    assert r["fix_verified"] is True
    assert r["cursor_path_committed"] == [0, 4, 8, 12]
    assert [s["batch_ids"] for s in r["steps"]] == [
        [f"item-{i:03d}" for i in range(1, 5)],
        [f"item-{i:03d}" for i in range(5, 9)],
        [f"item-{i:03d}" for i in range(9, 13)],
    ]
    for step in r["steps"]:
        assert step["cursor_after_issue"] == step["cursor_before"]
        assert step["cursor_after_commit"] == step["cursor_before"] + step["actual_count"]
        assert step["advanced_on_commit_only"] is True
    # 快照隔离：实时表变异造成旧 offset 漂移/重叠/遗漏，快照窗口不受影响
    leg = r["legacy_live_offset"]
    assert leg["duplicate_ids"] == ["item-004"]
    assert leg["missed_live_ids"] == ["ins-a", "item-012"]
    assert leg["shifted"] is True


def test_cursor_failure_keeps_position_and_retry_succeeds():
    r = mod.cpg_cursor_snapshot(1)
    fp = r["failure_probe"]
    assert fp["failure_did_not_advance_cursor"] is True
    assert fp["cursor_after_failed_response"] == 4
    assert fp["retry_target_cursor"] == 4
    assert fp["retry_succeeded"] is True
    assert fp["cursor_after_retry"] == 8
    assert fp["retry_batch_ids"] == [f"item-{i:03d}" for i in range(5, 9)]


def test_cursor_custom_variable_batches():
    r = mod.cpg_cursor_snapshot({"batches": [2, 2, 3]})
    assert r["ok"] is True and r["fix_verified"] is True
    assert r["cursor_path_committed"] == [0, 2, 4, 7]


def test_cursor_token_codec_roundtrip():
    token = mod.encode_cursor(gen=2, pos=7, anchor="item-007")
    decoded = mod.decode_cursor(token)
    assert decoded == {"gen": 2, "pos": 7, "anchor": "item-007", "raw": token}
    assert mod.decode_cursor(mod.encode_cursor(1, 0, None))["anchor"] is None
    assert mod.decode_cursor("not-a-cursor") is None
    assert mod.decode_cursor(None) is None


# ---------------------------------------------------------------- 3. 刷新按整表替换

def test_refresh_legacy_mixes_old_and_new_rows():
    r = mod.cpg_refresh_replace(1)
    assert r["fix_verified"] is True
    leg = r["legacy"]
    assert leg["strategy"] == "reset-cursor-but-append-rows"
    assert leg["cursor_after_refresh"] == 0
    assert leg["old_rows_retained"] == 10
    assert leg["appended_new_rows"] == 5
    assert leg["rows_after_refresh_count"] == 15
    assert leg["mixed_generations"] is True
    assert leg["rows_after_refresh"][:10] == [f"item-{i:03d}" for i in range(1, 11)]
    assert leg["rows_after_refresh"][10:] == [f"new-{i:03d}" for i in range(1, 6)]


def test_refresh_fixed_replaces_table_and_drops_stale_generation():
    r = mod.cpg_refresh_replace(1)
    fx = r["fixed"]
    assert fx["commit_mode"] == "replace-whole-table"
    assert fx["rows_after_refresh"] == [f"new-{i:03d}" for i in range(1, 6)]
    assert fx["rows_after_refresh_count"] == 5
    assert fx["old_rows_cleared"] is True
    assert fx["cursor_after_refresh"] == 5
    assert fx["total_after_refresh"] == 8
    assert fx["final_ids"] == [f"new-{i:03d}" for i in range(1, 9)]
    assert fx["ended"] is True and fx["end_reason"] == "loaded>=total"
    race = r["race"]
    assert race["stale_response_dropped"] is True
    assert race["drop_reason"] == "stale-generation"
    assert race["stale_payload_ids"] == [f"item-{i:03d}" for i in range(6, 11)]
    assert race["stale_payload_committed"] is False


def test_refresh_custom_config():
    r = mod.cpg_refresh_replace({"page_size": 2, "old_total": 4, "new_total": 3})
    assert r["ok"] is True and r["fix_verified"] is True
    assert r["fixed"]["rows_after_refresh"] == ["new-001", "new-002"]
    assert r["fixed"]["final_ids"] == ["new-001", "new-002", "new-003"]


# ---------------------------------------------------------------- 4. 请求按游标串行

def test_serial_each_cursor_issued_once_in_order():
    r = mod.cpg_serial_request(1)
    assert r["fix_verified"] is True
    assert r["issued_cursor_path"] == [0, 5, 10, 15, 20]
    assert r["request_count"] == 5
    assert len(set(r["issued_cursor_path"])) == 5
    assert r["blocked_count"] == 3
    labels = [(e["label"], e["issued"], e["reason"]) for e in r["burst_events"]]
    assert labels == [
        ("double-1", True, None),
        ("double-2", False, "same-cursor-in-flight"),
        ("triple-1", True, None),
        ("triple-2", False, "same-cursor-in-flight"),
        ("triple-3", False, "same-cursor-in-flight"),
    ]
    assert r["double_trigger"] == {"triggers": 2, "issued": 1, "blocked": 1,
                                  "shared_cursor": 5}
    assert r["triple_queue"] == {"triggers": 3, "issued": 1, "blocked": 2}
    assert r["fixed_final"] == {"item_count": 23, "unique_count": 23,
                                 "ended": True, "end_reason": "loaded>=total"}


def test_serial_legacy_requests_page2_twice_and_duplicates_rows():
    r = mod.cpg_serial_request(1)
    leg = r["legacy"]
    assert leg["request_pages"] == [2, 2]
    assert leg["request_cursors"] == [5, 5]
    assert leg["page2_request_count"] == 2
    assert leg["page3_request_count"] == 0
    assert leg["duplicate_page_requests"] == 1
    assert leg["responses_applied"] == 2
    assert leg["duplicate_rows"] == 5
    assert leg["rendered_row_count"] == 15
    assert leg["unique_row_count"] == 10


def test_serial_gate_unit_and_custom_path():
    r = mod.cpg_serial_request(1)
    gate = r["gate_unit"]
    assert gate["first_issued"] is True
    assert gate["second_coalesced"] is True
    assert gate["second_reason"] == "same-cursor-in-flight"
    assert gate["next_after_commit_issued"] is True
    assert gate["snapshot"]["issued_count"] == 2
    assert gate["snapshot"]["blocked_count"] == 1

    custom = mod.cpg_serial_request({"total": 6, "page_size": 2})
    assert custom["ok"] is True and custom["fix_verified"] is True
    assert custom["issued_cursor_path"] == [0, 2, 4]
    assert custom["blocked_count"] == 3


# ---------------------------------------------------------------- 5. 总数按响应刷新

def test_total_header_refreshed_from_responses():
    r = mod.cpg_total_refresh(1)
    assert r["fix_verified"] is True
    leg = r["legacy"]
    assert leg["header_total"] == 23
    assert leg["latest_response_total"] == 21
    assert leg["stale"] is True
    assert leg["mismatch_delta"] == 2
    fx = r["fixed"]
    assert fx["header_history"] == [23, 23, 23, 21, 21]
    assert fx["header_total"] == 21
    assert fx["header_text"] == "共 21 条"
    assert fx["total_updates"] == 5
    assert fx["total_changes"] == 1
    assert fx["change_events"] == [{"after_response": 4, "from": 23, "to": 21}]
    assert fx["matches_latest_response"] is True
    assert r["engine_probe"]["ended"] is True
    assert r["engine_probe"]["header_after_second_response"] == 10


def test_total_custom_change():
    r = mod.cpg_total_refresh({"initial_total": 12, "changed_total": 9})
    assert r["ok"] is True and r["fix_verified"] is True
    assert r["fixed"]["header_history"] == [12, 12, 12, 9, 9]
    assert r["fixed"]["header_total"] == 9
    assert r["legacy"]["mismatch_delta"] == 3


# ---------------------------------------------------------------- 6. 跳过按边界兜底

def test_boundary_legacy_skips_segment_after_missing_anchor():
    r = mod.cpg_boundary_guard(1)
    assert r["fix_verified"] is True
    setup = r["setup"]
    assert setup["cursor_pos"] == 10
    assert setup["cursor_anchor"] == "item-010"
    assert setup["deleted_ids"] == ["item-008", "item-009", "item-010"]
    leg = r["legacy"]
    assert leg["anchor_present"] is False
    assert leg["window_ids"] == []
    assert leg["empty_response"] is True
    assert leg["skipped_ids"] == ["item-011", "item-012"]
    assert leg["skipped_count"] == 2
    assert leg["segment_skipped"] is True


def test_boundary_snapshot_and_lower_bound_recover():
    r = mod.cpg_boundary_guard(1)
    assert r["snapshot_fix"]["returned_ids"] == ["item-011", "item-012"]
    assert r["snapshot_fix"]["skipped_ids"] == []
    assert r["snapshot_fix"]["snapshot_isolation"] is True
    fx = r["boundary_fix"]
    assert fx["fallback_used"] is True
    assert fx["reason"] == "cursor-anchor-missing"
    assert fx["strategy"] == "stable-order-lower-bound"
    assert fx["start_index"] == 7
    assert fx["recovered_start_id"] == "item-011"
    assert fx["returned_ids"] == ["item-011", "item-012"]
    assert fx["merged_added_ids"] == ["item-011", "item-012"]
    assert fx["merged_duplicate_count"] == 0
    assert fx["client_unique_count"] == 12
    assert fx["skipped_ids"] == []
    # 锚点仍在时无需兜底
    probe = r["anchor_present_probe"]
    assert probe["fallback_used"] is False
    assert probe["returned_ids"] == ["item-011", "item-012"]


def test_boundary_custom_delete_runs():
    r = mod.cpg_boundary_guard(
        {"total": 8, "page_size": 2, "delete_ids": ["item-004"]})
    assert r["ok"] is True and r["fix_verified"] is True
    assert r["boundary_fix"]["returned_ids"] == r["snapshot_fix"]["returned_ids"]


# ---------------------------------------------------------------- 生命周期流水线

def test_load_demo_and_json_file(tmp_path):
    ld = mod.load_cursorpaging(1)
    assert ld["ok"] is True
    assert ld["total"] == 23 and ld["item_count"] == 23
    assert [b["count"] for b in ld["batch_plan"]] == [5, 5, 5, 5, 3]

    feed = tmp_path / "feed.json"
    feed.write_text(json.dumps({"total": 2, "page_size": 1,
                                "items": [{"id": "z1", "kind": "text"},
                                          {"id": "z2", "kind": "image"}]}),
                    encoding="utf-8")
    loaded = mod.load_cursorpaging({"path": str(feed)})
    assert loaded["ok"] is True
    assert loaded["item_count"] == 2 and loaded["total"] == 2
    assert loaded["page_size"] == 1
    assert [i["id"] for i in loaded["items"]] == ["z1", "z2"]

    missing = mod.load_cursorpaging({"path": str(tmp_path / "nope.json")})
    assert missing["ok"] is False and isinstance(missing["error"], str)


def test_build_pipeline_all_six_requirements():
    b = mod.build_cursorpaging(1)
    assert b["ok"] is True and b["pipeline_ok"] is True
    assert b["all_requirements_met"] is True
    assert b["summary"]["requirements_met"] == 6
    assert b["summary"]["requirements_total"] == 6
    assert b["summary"]["canonical_events"] == 26
    assert b["summary"]["canonical_transitions"] == 26
    assert all(c["met"] for c in b["canonical_checks"])
    assert {r["id"] for r in b["requirements"]} == set(mod.REQUIREMENT_IDS)


def test_render_produces_26_frames_through_end():
    r = mod.render_cursorpaging(1)
    assert r["ok"] is True
    assert r["frame_count"] == 26
    assert r["rendered_rows"] == 23
    assert "end" in r["footer_states"]
    assert r["skeleton_frames"] >= 1
    last = r["frames"][-1]["view"]
    assert last["count"] == 23 and last["footer_state"] == "end"


def test_validate_defaults_and_bad_configs():
    v = mod.validate_cursorpaging(1)
    assert v["ok"] is True and v["valid_config"] is True
    assert v["checks_passed"] == v["checks_total"] == 7
    assert v["bad_config_rejected"] is True
    assert v["bad_probe_count"] == 10
    assert len(v["bad_config_issues"]) >= 9

    bad = mod.validate_cursorpaging({"page_size": 0, "total": -1})
    assert bad["ok"] is False
    assert bad["valid_config"] is False
    assert bad["issues"]


def test_metrics_counters_consistent():
    m = mod.metrics_cursorpaging(1)
    assert m["ok"] is True and m["all_requirements_met"] is True
    assert m["requirements_met"] == 6 and m["requirements_total"] == 6
    c = m["counters"]
    assert c["items_committed_final"] == 23
    assert c["unique_items_final"] == 23
    assert c["requests_issued_total"] == 12
    assert c["coalesced_with_refresh"] == 1
    assert c["duplicate_enqueues_blocked"] == 3
    assert c["stale_generation_dropped"] == 1
    assert c["end_attempts_blocked"] == 3
    assert c["snapshot_restores"] == 1
    assert c["refresh_retries"] == 1
    assert c["empty_page_requests"] == 0
    assert c["total_refresh_updates"] == 10
    assert c["refresh_replace_count"] == 3
    assert c["dedupe_legacy_duplicate_rows"] == 3
    assert c["dedupe_fixed_duplicate_rows_committed"] == 0
    assert c["cursor_snapshot_path"] == [0, 4, 8, 12]
    assert c["refresh_legacy_mixed_rows"] == 15
    assert c["refresh_fixed_replaced_rows"] == 5
    assert c["serial_issued_cursor_path"] == [0, 5, 10, 15, 20]
    assert c["serial_blocked_bursts"] == 3
    assert c["serial_legacy_page2_requests"] == 2
    assert c["total_header_legacy"] == 23
    assert c["total_header_fixed_final"] == 21
    assert c["boundary_legacy_skipped"] == 2
    assert c["boundary_recovery_start_id"] == "item-011"
    assert c["boundary_client_unique_count"] == 12


def test_audit_eight_stages_all_ok():
    a = mod.audit_cursorpaging(1)
    assert a["ok"] is True and a["passed"] is True
    assert a["all_stages_ran"] is True and a["stage_count"] == 8
    assert a["violations"] == []
    assert [e["stage"] for e in a["events"]] == [
        "load", "build", "dedupe_key", "cursor_snapshot",
        "refresh_replace", "serial_request", "total_refresh", "boundary_guard"]
    assert all(e["status"] == "ok" for e in a["events"])


def test_fallback_garbage_battery_and_error_state():
    f = mod.fallback_cursorpaging(1)
    assert f["ok"] is True
    assert f["all_safe"] is True
    assert f["all_errors_structured"] is True
    assert f["probes_ok"] == f["probes_total"] == 14
    assert f["raised_probes"] == []

    e = mod.fallback_cursorpaging({"error": "网络断了"})
    assert e["ok"] is True
    assert e["fallback_state"]["user_can_retry"] is True
    assert e["fallback_state"]["retry_button"] is not None
    assert e["structured_error"]["recoverable"] is True


def test_determinism_hashes_identical():
    d = mod.determinism_cursorpaging(1)
    assert d["ok"] is True
    assert d["deterministic"] is True and d["identical"] is True
    assert d["hashes"][0] == d["hashes"][1]
    assert len(d["hash"]) == 64
    # 第三次运行仍然一致
    assert mod.determinism_cursorpaging(1)["hash"] == d["hash"]


def test_replay_canonical_and_custom_script():
    rp = mod.replay_cursorpaging(1)
    assert rp["ok"] is True
    assert rp["events"] == 26 and rp["transitions"] == 26
    assert rp["canonical"] is True
    assert rp["all_requirements_met"] is True
    assert rp["final"]["counters"]["items_committed_final"] == 23
    assert len(rp["transition_records"]) == rp["events"]

    custom = [
        {"type": "entry"},
        {"type": "resolve", "seq": 1, "ok": True,
         "items": [{"id": "x1", "kind": "text"}], "total": 1, "next_pos": 1},
    ]
    cr = mod.replay_cursorpaging(custom)
    assert cr["events"] == 2 and cr["transitions"] == 2
    assert cr["final"]["item_ids"] == ["x1"]
    assert cr["final"]["ended"] is True


# ---------------------------------------------------------------- 引擎直接不变量

def test_controller_serial_cursor_and_total_end_invariants():
    ctrl = mod.CursorPagingController(total=6, page_size=2)
    r1 = ctrl.begin_refresh()
    assert r1["request"]["seq"] == 1 and ctrl.generation == 1
    ctrl.resolve({"seq": 1, "ok": True,
                  "items": mod.demo_catalog(6)[0:2], "total": 6, "next_pos": 2})
    lm = ctrl.request_load_more()
    assert lm["issued"] is True and lm["request"]["cursor"] == 2
    again = ctrl.request_load_more()
    assert again["issued"] is False and again["reason"] == "same-cursor-in-flight"
    ctrl.resolve({"seq": lm["request"]["seq"], "ok": True,
                  "items": mod.demo_catalog(6)[2:4], "total": 6, "next_pos": 4})
    last = ctrl.request_load_more()
    assert last["issued"] is True and last["request"]["cursor"] == 4
    ctrl.resolve({"seq": last["request"]["seq"], "ok": True,
                  "items": mod.demo_catalog(6)[4:6], "total": 6, "next_pos": 6})
    assert ctrl.ended is True and ctrl.end_reason == "loaded>=total"
    blocked = ctrl.request_load_more()
    assert blocked["issued"] is False and blocked["reason"] == "ended-by-total"


def test_controller_stale_generation_and_refresh_replace():
    ctrl = mod.CursorPagingController(total=23, page_size=5)
    ctrl.begin_refresh()  # seq1 gen1
    ctrl.resolve({"seq": 1, "ok": True, "items": mod.slice_items(0, 5),
                  "total": 23, "next_pos": 5})
    pending = ctrl.request_load_more()  # seq2 gen1 pos5
    ctrl.begin_refresh()  # gen2 seq3
    dropped = ctrl.resolve({"seq": pending["request"]["seq"], "ok": True,
                            "items": [{"id": "STALE", "kind": "text"}]})
    assert dropped["dropped"] is True and dropped["reason"] == "stale-generation"
    ctrl.resolve({"seq": 3, "ok": True, "items": mod.slice_items(0, 5),
                  "total": 23, "next_pos": 5})
    assert [it["id"] for it in ctrl.items] == [f"item-{i:03d}" for i in range(1, 6)]
    assert ctrl.counters()["stale_generation_dropped"] == 1
    assert ctrl.counters()["refresh_replace_count"] == 2


def test_stable_key_merger_dedupes_within_and_across_batches():
    merger = mod.StableKeyMerger()
    first = merger.merge([{"id": "a"}, {"id": "a"}, {"id": "b"}])
    assert first["added_ids"] == ["a", "b"] and first["duplicate_count"] == 1
    second = merger.merge([{"id": "b"}, {"id": "c"}])
    assert second["added_ids"] == ["c"] and second["duplicate_keys"] == ["b"]
    assert merger.unique_count == 3


def test_boundary_guard_lower_bound_on_deleted_anchor():
    live = [mod.make_named_item(f"item-{i:03d}") for i in range(1, 8)]
    live += [mod.make_named_item("item-011"), mod.make_named_item("item-012")]
    rec = mod.BoundaryGuard.recover(live, anchor="item-010", pos_hint=10)
    assert rec["fallback_used"] is True
    assert rec["strategy"] == "stable-order-lower-bound"
    assert rec["recovered_start_id"] == "item-011"
    assert [it["id"] for it in rec["window"]] == ["item-011", "item-012"]
