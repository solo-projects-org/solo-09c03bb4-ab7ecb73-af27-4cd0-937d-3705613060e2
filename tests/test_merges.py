"""标签归并端到端测试:聚合、旧标签、链式归并、事务回滚、方案退回与历史快照。"""
from fractions import Fraction

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    with TestClient(app) as c:
        yield c


def make_grid(client, name="field-merge"):
    r = client.post("/grids", json={"name": name})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def add_exposures(client, grid_id, labels):
    r = client.post(f"/grids/{grid_id}/exposures", json={"labels": labels})
    assert r.status_code == 201, r.text
    return r.json()["exposures"]


def add_image(client, grid_id, name, weights, kind="stack", readable=True):
    r = client.post(
        f"/grids/{grid_id}/images",
        json={"name": name, "kind": kind, "readable": readable, "weights": weights},
    )
    assert r.status_code == 201, r.text
    return r.json()


def merge(client, grid_id, keep, merge_labels):
    return client.post(
        f"/grids/{grid_id}/label-merges",
        json={"keep_label": keep, "merge_labels": merge_labels},
    )


def reconstruct(client, grid_id, old_image_id, bad=None):
    return client.post(
        f"/grids/{grid_id}/reconstructions",
        json={"old_image_id": old_image_id, "bad_exposures": bad or []},
    )


def combined(client, terms):
    """按方案系数合成查图(聚合后)权重 {标签: Fraction}。"""
    total = {}
    for t in terms:
        img = client.get(f"/images/{t['image_id']}").json()
        coef = Fraction(t["numerator"], t["denominator"])
        for label, w in img["weights"].items():
            total[label] = total.get(label, Fraction(0)) + coef * w
    return {k: v for k, v in total.items() if v != 0}


# ------------------------------------------------------------- 归并语义


def test_merge_aggregates_weights_and_keeps_image_ids(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    a = add_image(client, gid, "img-a", {"E1": 2, "E2": 1})
    b = add_image(client, gid, "img-b", {"E2": 3})

    r = merge(client, gid, "E1", ["E2"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["keep_label"] == "E1"
    assert body["merged_labels"] == ["E2"]
    mapping = {m["label"]: m for m in body["mappings"]}
    assert mapping["E1"]["canonical_label"] == "E1" and mapping["E1"]["is_canonical"]
    assert mapping["E2"]["canonical_label"] == "E1" and not mapping["E2"]["is_canonical"]

    # 图号沿用,权重按保留标签相加
    got_a = client.get(f"/images/{a['id']}").json()
    assert got_a["id"] == a["id"]
    assert got_a["weights"] == {"E1": 3}
    got_b = client.get(f"/images/{b['id']}").json()
    assert got_b["id"] == b["id"]
    assert got_b["weights"] == {"E1": 3}
    # 列表接口同样聚合
    listed = client.get(f"/grids/{gid}/images").json()["images"]
    assert {i["name"]: i["weights"] for i in listed} == {
        "img-a": {"E1": 3},
        "img-b": {"E1": 3},
    }


def test_merge_omits_zero_sum_terms(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    img = add_image(client, gid, "cancel", {"E1": 1, "E2": -1})
    r = merge(client, gid, "E1", ["E2"])
    assert r.status_code == 200
    # 和为零的项省略,图仍在
    got = client.get(f"/images/{img['id']}").json()
    assert got["weights"] == {}
    assert client.get(f"/grids/{gid}/images").json()["images"][0]["name"] == "cancel"


def test_exposure_listing_shows_canonical_after_merge(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    merge(client, gid, "E1", ["E2"])
    exps = {e["label"]: e for e in client.get(f"/grids/{gid}/exposures").json()["exposures"]}
    assert exps["E1"]["canonical_label"] == "E1"
    assert exps["E2"]["canonical_label"] == "E1"
    assert exps["E1"]["canonical_id"] == exps["E1"]["id"]
    assert exps["E2"]["canonical_id"] == exps["E1"]["id"]


def test_old_label_still_usable_after_merge(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    merge(client, gid, "E1", ["E2"])
    # 归并后用旧标签登记新图
    img = add_image(client, gid, "late", {"E2": 4, "E1": 1})
    assert img["weights"] == {"E1": 5}
    # 旧标签再登记曝光(幂等),仍解析到保留标签
    add_exposures(client, gid, ["E2"])
    exps = {e["label"]: e for e in client.get(f"/grids/{gid}/exposures").json()["exposures"]}
    assert exps["E2"]["canonical_label"] == "E1"


def test_chained_merges_resolve_to_final_keep(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2", "E3"])
    assert merge(client, gid, "E2", ["E3"]).status_code == 200
    assert merge(client, gid, "E1", ["E2"]).status_code == 200
    exps = {e["label"]: e for e in client.get(f"/grids/{gid}/exposures").json()["exposures"]}
    # 多次归并后旧标签都指向最终保留标签
    assert exps["E3"]["canonical_label"] == "E1"
    assert exps["E2"]["canonical_label"] == "E1"
    assert exps["E1"]["is_canonical"] is True

    add_image(client, gid, "chain", {"E3": 2, "E2": 3, "E1": 4})
    got = client.get(f"/grids/{gid}/images").json()["images"][0]
    assert got["weights"] == {"E1": 9}


def test_merge_idempotent_for_same_root(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2", "E3"])
    merge(client, gid, "E1", ["E2"])
    plan = reconstruct(
        client, gid, add_image(client, gid, "old", {"E1": 1})["id"]
    ).json()
    # 把已同根的标签再次并入:完全空操作,merged 为空,方案不退回
    r = merge(client, gid, "E1", ["E2"])
    assert r.status_code == 200
    assert r.json()["merged_labels"] == []
    assert r.json()["invalidated_plan_ids"] == []
    assert client.get(f"/plans/{plan['id']}").json()["status"] == "computed"
    # 同一请求里混入一个真正需要归并的新标签:只归并新标签,旧标签幂等跳过
    r = merge(client, gid, "E1", ["E2", "E3"])
    assert r.json()["merged_labels"] == ["E3"]
    assert r.json()["invalidated_plan_ids"] == [plan["id"]]


def test_merge_request_validation(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    # keep 出现在 merge 列表
    r = merge(client, gid, "E1", ["E1"])
    assert r.status_code == 422
    # merge 列表重复
    r = client.post(
        f"/grids/{gid}/label-merges",
        json={"keep_label": "E1", "merge_labels": ["E2", "E2"]},
    )
    assert r.status_code == 422
    # 未登记标签:404
    r = merge(client, gid, "E1", ["NOPE"])
    assert r.status_code == 404
    assert r.json()["detail"]["error"] == "label_not_found"
    r = merge(client, gid, "NOPE", ["E1"])
    assert r.status_code == 404
    # 网格不存在
    assert client.post(
        "/grids/9999/label-merges",
        json={"keep_label": "E1", "merge_labels": ["E2"]},
    ).status_code == 404


def test_failed_merge_changes_nothing(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    a = add_image(client, gid, "img-a", {"E1": 2, "E2": 1})
    plan = reconstruct(
        client, gid, add_image(client, gid, "old", {"E1": 1})["id"]
    ).json()

    r = merge(client, gid, "E1", ["E2", "GHOST"])
    assert r.status_code == 404
    # 目录保持原样:图权重仍是两个标签,方案仍 computed,曝光归属不变
    got = client.get(f"/images/{a['id']}").json()
    assert got["weights"] == {"E1": 2, "E2": 1}
    assert client.get(f"/plans/{plan['id']}").json()["status"] == "computed"
    exps = client.get(f"/grids/{gid}/exposures").json()["exposures"]
    assert all(e["canonical_label"] == e["label"] for e in exps)


# ------------------------------------------------------------- 方案退回与历史


def test_merge_invalidates_unissued_plans_and_issue_rejects(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    old = add_image(client, gid, "stack-old", {"E1": 1, "E2": 1}, readable=False)
    add_image(client, gid, "orig-e1", {"E1": 1}, kind="original")
    add_image(client, gid, "orig-e2", {"E2": 1}, kind="original")
    plan = reconstruct(client, gid, old["id"], ["E2"]).json()
    assert plan["status"] == "computed"
    assert plan["bad_exposures"] == ["E2"]
    assert plan["target_weights"] == {"E1": 1}

    r = merge(client, gid, "E1", ["E2"])
    assert r.status_code == 200
    assert r.json()["invalidated_plan_ids"] == [plan["id"]]

    got = client.get(f"/plans/{plan['id']}").json()
    assert got["status"] == "invalidated"
    # 快照保留试算时的标签与目标权重
    assert got["bad_exposures"] == ["E2"]
    assert got["target_weights"] == {"E1": 1}

    r = client.post(f"/plans/{plan['id']}/issue")
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error"] == "stale_plan"
    assert detail["reason"] == "label_merged"

    # 重新试算后新方案可签发
    new_plan = reconstruct(client, gid, old["id"], ["E2"]).json()
    assert new_plan["status"] == "computed"
    assert client.post(f"/plans/{new_plan['id']}/issue").status_code == 200


def test_issued_plan_keeps_pre_merge_snapshot_and_stays_issuable(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    old = add_image(client, gid, "stack-old", {"E1": 1, "E2": 1}, readable=False)
    add_image(client, gid, "orig-e1", {"E1": 1}, kind="original")
    add_image(client, gid, "orig-e2", {"E2": 1}, kind="original")
    plan = reconstruct(client, gid, old["id"], ["E2"]).json()
    assert client.post(f"/plans/{plan['id']}/issue").status_code == 200

    merge(client, gid, "E1", ["E2"])
    # 已签发方案按试算时的标签和目标权重查询,状态不变
    got = client.get(f"/plans/{plan['id']}").json()
    assert got["status"] == "issued"
    assert got["bad_exposures"] == ["E2"]
    assert got["target_weights"] == {"E1": 1}
    # 重复签发幂等,不因归并被退回
    assert client.post(f"/plans/{plan['id']}/issue").status_code == 200


def test_merge_only_invalidates_plans_of_same_grid(client):
    g1 = make_grid(client, "g1")
    g2 = make_grid(client, "g2")
    for gid in (g1, g2):
        add_exposures(client, gid, ["E1", "E2"])
        old = add_image(client, gid, f"old-{gid}", {"E1": 1}, readable=False)
        add_image(client, gid, "orig", {"E1": 1}, kind="original")
        reconstruct(client, gid, old["id"])
    merge(client, g1, "E1", ["E2"])
    assert client.get("/plans/1").json()["status"] == "invalidated"
    assert client.get("/plans/2").json()["status"] == "computed"


# ------------------------------------------------------------- 归并后试算


def test_reconstruct_after_merge_combines_in_canonical_space(client):
    gid = make_grid(client)
    # 两个保留标签 E1、E3;E2 是 E1 的旧标签
    add_exposures(client, gid, ["E1", "E2", "E3"])
    old = add_image(
        client, gid, "stack-old", {"E1": 1, "E2": 1, "E3": 1}, readable=False
    )
    # 可读图在保留标签空间中构成非奇异列,解唯一
    a = add_image(client, gid, "img-a", {"E1": 1}, kind="original")
    b = add_image(client, gid, "img-b", {"E1": 1, "E3": 1})
    merge(client, gid, "E1", ["E2"])

    # 旧图聚合后为 {E1:2, E3:1};a={E1:1}、b={E1:1,E3:1}
    # 唯一解:b×1 + a×1 → E3=1、E1=2
    r = reconstruct(client, gid, old["id"])
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["target_weights"] == {"E1": 2, "E3": 1}
    terms = {
        t["image_name"]: Fraction(t["numerator"], t["denominator"])
        for t in plan["terms"]
    }
    assert terms == {"img-a": Fraction(1), "img-b": Fraction(1)}
    assert combined(client, plan["terms"]) == {"E1": Fraction(2), "E3": Fraction(1)}
    assert {a["id"], b["id"]} == {t["image_id"] for t in plan["terms"]}


def test_reconstruct_accepts_old_label_as_bad_exposure(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    # 旧图两个标签同属一次曝光,权重 2 + 3;用旧标签 E2 剔除 → 整曝光置零
    old = add_image(client, gid, "stack-old", {"E1": 2, "E2": 3}, readable=False)
    add_image(client, gid, "other", {"E1": 5}, kind="original")
    merge(client, gid, "E1", ["E2"])

    r = reconstruct(client, gid, old["id"], ["E2"])
    assert r.status_code == 201, r.text
    plan = r.json()
    assert plan["bad_exposures"] == ["E1"]  # 快照写保留标签
    assert plan["target_weights"] == {}
    assert plan["terms"] == []  # 零目标 → 零组合


def test_reconstruct_unknown_old_label_still_rejected(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    old = add_image(client, gid, "stack-old", {"E1": 1})
    merge(client, gid, "E1", ["E2"])
    r = reconstruct(client, gid, old["id"], ["GHOST"])
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "unknown_exposures"


def test_register_image_sums_aliases_in_one_request(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2"])
    merge(client, gid, "E1", ["E2"])
    img = add_image(client, gid, "mix", {"E1": 5, "E2": -2})
    assert img["weights"] == {"E1": 3}
    # 全部抵消:零和项不写入,图仍登记成功
    zero = add_image(client, gid, "zero", {"E1": 5, "E2": -5})
    assert zero["weights"] == {}


def test_no_solution_after_merge_still_422(client):
    gid = make_grid(client)
    add_exposures(client, gid, ["E1", "E2", "E3"])
    old = add_image(client, gid, "stack-old", {"E1": 1, "E2": 1}, readable=False)
    add_image(client, gid, "orig-e3", {"E3": 1}, kind="original")
    merge(client, gid, "E1", ["E2"])
    # 可读图只含 E3,目标 E1=2 无法凑出
    r = reconstruct(client, gid, old["id"])
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "no_solution"


def test_concurrent_opposite_merges_never_form_cycle(client):
    """互逆归并并发:写事务 BEGIN IMMEDIATE 串行化,最终状态必须自洽。"""
    import threading

    gid = make_grid(client, "field-concurrent")
    add_exposures(client, gid, ["E1", "E2"])
    failures: list[dict] = []

    def worker(keep: str, other: str) -> None:
        for _ in range(3):
            r = merge(client, gid, keep, [other])
            if r.status_code not in (200, 404):
                failures.append({"status": r.status_code, "body": r.json()})

    threads = [
        threading.Thread(target=worker, args=("E1", "E2")),
        threading.Thread(target=worker, args=("E2", "E1")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert failures == []
    exps = client.get(f"/grids/{gid}/exposures").json()["exposures"]
    roots = {e["canonical_label"] for e in exps}
    assert len(roots) == 1  # 只能有一个保留标签,不存在 canonical 环
    add_image(client, gid, "after", {"E1": 1, "E2": 1})
    got = client.get(f"/grids/{gid}/images").json()["images"][-1]
    assert list(got["weights"]) == [next(iter(roots))]
    assert got["weights"][next(iter(roots))] == 2
