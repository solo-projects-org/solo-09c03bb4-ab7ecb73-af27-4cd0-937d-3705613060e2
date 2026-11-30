"""巡天叠加图重建取图方案服务。

在同一网格上登记原片 / 叠加图及其所含原始曝光的整数权重;
针对"旧图剔除坏曝光"的目标,从当前可读图中做有理数域精确试算,
返回用图图号与精确分数系数;方案签发前复核用图可读性,
任一用图已下线则退回重算,无关图下线不影响签发。

标签归并:同一原始曝光的多个已登记标签可并入一个保留标签。曝光表以自引用
canonical_id 构成并集查找结构,旧标签在归并后仍可解析到最终保留标签;
图权重不做物理改写,读取 / 试算时按保留标签聚合并省略零和项,图号沿用。
方案在试算时快照标签与目标权重,已签发方案永远按试算时标签返回;
每次归属变化后,本网格未签发方案一律置为 invalidated 退回重算。
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from fractions import Fraction

from fastapi import FastAPI, HTTPException

from .db import db_session, init_db
from .schemas import (
    ExposureOut,
    ExposuresCreate,
    ExposuresOut,
    GridCreate,
    GridOut,
    ImageCreate,
    ImageOut,
    ImagesOut,
    LabelMappingOut,
    LabelMergeOut,
    LabelMergeRequest,
    PlanOut,
    PlanTermOut,
    ReadabilityUpdate,
    ReconstructionRequest,
)
from .solver import solve_combination


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    yield


app = FastAPI(title="叠加图重建取图方案", version="1.1.0", lifespan=lifespan)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _get_grid(conn: sqlite3.Connection, grid_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM grids WHERE id = ?", (grid_id,)).fetchone()
    if row is None:
        raise HTTPException(404, detail={"error": "grid_not_found", "grid_id": grid_id})
    return row


def _get_image(conn: sqlite3.Connection, image_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
    if row is None:
        raise HTTPException(404, detail={"error": "image_not_found", "image_id": image_id})
    return row


def _canonical_map(
    conn: sqlite3.Connection, grid_id: int
) -> tuple[dict[int, int], dict[int, sqlite3.Row]]:
    """返回 (曝光 id → 根曝光 id, 曝光 id → 行)。

    根曝光(保留标签)的 canonical_id 为 NULL;被归并标签沿链走到根。
    归并时会把整棵树拍平到新根,这里仍带防环遍历以兜底数据异常。
    """
    rows = conn.execute(
        "SELECT id, label, canonical_id FROM exposures WHERE grid_id = ? ORDER BY id",
        (grid_id,),
    ).fetchall()
    row_by_id = {r["id"]: r for r in rows}
    parent = {r["id"]: r["canonical_id"] for r in rows}

    def root_of(eid: int) -> int:
        seen: set[int] = set()
        cur = eid
        while parent.get(cur) is not None:
            if cur in seen:
                raise HTTPException(
                    500, detail={"error": "canonical_cycle", "exposure_id": eid}
                )
            seen.add(cur)
            cur = parent[cur]
        return cur

    return {r["id"]: root_of(r["id"]) for r in rows}, row_by_id


def _label_to_root(
    canon: dict[int, int], row_by_id: dict[int, sqlite3.Row]
) -> dict[str, int]:
    """本网格全部标签(含已归并的旧标签)→ 根曝光 id。"""
    return {r["label"]: canon[r["id"]] for r in row_by_id.values()}


def _image_canonical_weights(
    conn: sqlite3.Connection,
    image_id: int,
    canon: dict[int, int],
    row_by_id: dict[int, sqlite3.Row],
) -> dict[str, int]:
    """图中归到同一曝光(保留标签)的权重相加,省略和为零的项,标签沿用保留标签。"""
    agg: dict[int, int] = {}
    for w in conn.execute(
        "SELECT exposure_id, weight FROM image_weights WHERE image_id = ?",
        (image_id,),
    ).fetchall():
        root = canon[w["exposure_id"]]
        agg[root] = agg.get(root, 0) + w["weight"]
    return {
        row_by_id[root]["label"]: total
        for root, total in agg.items()
        if total != 0
    }


def _image_out(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    canon: dict[int, int] | None = None,
    row_by_id: dict[int, sqlite3.Row] | None = None,
) -> ImageOut:
    if canon is None:
        canon, row_by_id = _canonical_map(conn, row["grid_id"])
    return ImageOut(
        id=row["id"],
        grid_id=row["grid_id"],
        name=row["name"],
        kind=row["kind"],
        readable=bool(row["readable"]),
        weights=_image_canonical_weights(conn, row["id"], canon, row_by_id),
    )


def _plan_out(conn: sqlite3.Connection, plan_id: int) -> PlanOut:
    plan = conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    if plan is None:
        raise HTTPException(404, detail={"error": "plan_not_found", "plan_id": plan_id})
    old = conn.execute(
        "SELECT name FROM images WHERE id = ?", (plan["old_image_id"],)
    ).fetchone()
    # 坏曝光与目标权重均取试算时刻快照:已签发方案不随后续归并改写
    bad = conn.execute(
        "SELECT label FROM plan_bad_exposures WHERE plan_id = ? ORDER BY label",
        (plan_id,),
    ).fetchall()
    target = conn.execute(
        "SELECT label, weight FROM plan_target_weights WHERE plan_id = ? ORDER BY label",
        (plan_id,),
    ).fetchall()
    terms = conn.execute(
        """
        SELECT pt.image_id AS image_id, i.name AS name, pt.num AS num, pt.den AS den
        FROM plan_terms pt JOIN images i ON i.id = pt.image_id
        WHERE pt.plan_id = ? ORDER BY pt.image_id
        """,
        (plan_id,),
    ).fetchall()
    return PlanOut(
        id=plan["id"],
        grid_id=plan["grid_id"],
        old_image_id=plan["old_image_id"],
        old_image_name=old["name"],
        status=plan["status"],
        bad_exposures=[b["label"] for b in bad],
        target_weights={w["label"]: w["weight"] for w in target},
        terms=[
            PlanTermOut(
                image_id=t["image_id"],
                image_name=t["name"],
                numerator=t["num"],
                denominator=t["den"],
                coefficient=str(Fraction(t["num"], t["den"])),
            )
            for t in terms
        ],
    )


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


# ---------------------------------------------------------------- 网格与曝光


@app.post("/grids", status_code=201, response_model=GridOut)
def create_grid(body: GridCreate) -> GridOut:
    with db_session(immediate=True) as conn:
        try:
            cur = conn.execute("INSERT INTO grids (name) VALUES (?)", (body.name,))
        except sqlite3.IntegrityError:
            raise HTTPException(
                409, detail={"error": "grid_exists", "name": body.name}
            )
        return GridOut(id=cur.lastrowid, name=body.name)


@app.get("/grids/{grid_id}", response_model=GridOut)
def get_grid(grid_id: int) -> GridOut:
    with db_session() as conn:
        row = _get_grid(conn, grid_id)
        return GridOut(id=row["id"], name=row["name"])


@app.post("/grids/{grid_id}/exposures", status_code=201, response_model=ExposuresOut)
def register_exposures(grid_id: int, body: ExposuresCreate) -> ExposuresOut:
    """登记网格内的原始曝光(幂等:已存在的标签原样返回)。

    新登记的曝光自成保留标签(canonical_id 为 NULL);归并过的旧标签仍可在此
    查到,并标明其当前归属的保留标签。
    """
    with db_session(immediate=True) as conn:
        _get_grid(conn, grid_id)
        for label in body.labels:
            conn.execute(
                "INSERT OR IGNORE INTO exposures (grid_id, label) VALUES (?, ?)",
                (grid_id, label),
            )
        return _exposures_out(conn, grid_id)


def _exposures_out(conn: sqlite3.Connection, grid_id: int) -> ExposuresOut:
    canon, row_by_id = _canonical_map(conn, grid_id)
    return ExposuresOut(
        grid_id=grid_id,
        exposures=[
            ExposureOut(
                id=r["id"],
                label=r["label"],
                canonical_id=canon[r["id"]],
                canonical_label=row_by_id[canon[r["id"]]]["label"],
                is_canonical=canon[r["id"]] == r["id"],
            )
            for r in row_by_id.values()
        ],
    )


@app.get("/grids/{grid_id}/exposures", response_model=ExposuresOut)
def list_exposures(grid_id: int) -> ExposuresOut:
    with db_session() as conn:
        _get_grid(conn, grid_id)
        return _exposures_out(conn, grid_id)


# ---------------------------------------------------------------- 标签归并


@app.post("/grids/{grid_id}/label-merges", response_model=LabelMergeOut)
def merge_labels(grid_id: int, body: LabelMergeRequest) -> LabelMergeOut:
    """把 merge_labels 所指已登记曝光并入 keep_label 所指曝光(保留标签)。

    - 归并在单事务内完成:任一标签未登记则整体失败,目录与方案保持原样;
    - 旧标签不删除,canonical_id 重指到保留曝光,多次归并后仍解析到最终根;
    - 图权重不物理改写,查图 / 试算按保留标签聚合(求和、省略零和),图号沿用;
    - 归并生效后本网格所有未签发(computed)方案退回为 invalidated;
      已签发方案是历史事实,按试算时标签与目标权重原样保留;
    - merge_labels 已与 keep_label 同属一个曝光时视为幂等空操作,不退回方案。
    """
    with db_session(immediate=True) as conn:
        _get_grid(conn, grid_id)
        canon, row_by_id = _canonical_map(conn, grid_id)
        label_roots = _label_to_root(canon, row_by_id)

        missing = [
            label
            for label in [body.keep_label, *body.merge_labels]
            if label not in label_roots
        ]
        if missing:
            raise HTTPException(
                404,
                detail={"error": "label_not_found", "grid_id": grid_id, "labels": missing},
            )

        keep_root = label_roots[body.keep_label]
        merge_roots: set[int] = set()
        merged_labels: list[str] = []
        for label in body.merge_labels:
            root = label_roots[label]
            if root == keep_root:
                continue  # 已同属一个曝光:幂等跳过
            merge_roots.add(root)
            merged_labels.append(label)

        invalidated: list[int] = []
        if merge_roots:
            # 把所有以待并入根为归属的曝光(含其旧别名)整体拍平到保留根
            for eid, root in canon.items():
                if root in merge_roots:
                    conn.execute(
                        "UPDATE exposures SET canonical_id = ? WHERE id = ?",
                        (keep_root, eid),
                    )
            # 归属有变化:本网格未签发方案一律退回重算
            stale = conn.execute(
                "SELECT id FROM plans WHERE grid_id = ? AND status = 'computed' ORDER BY id",
                (grid_id,),
            ).fetchall()
            for r in stale:
                conn.execute(
                    "UPDATE plans SET status = 'invalidated' WHERE id = ?", (r["id"],)
                )
            invalidated = [r["id"] for r in stale]

        canon_after, rows_after = _canonical_map(conn, grid_id)
        keep_canonical_label = rows_after[keep_root]["label"]
        mappings = [
            LabelMappingOut(
                label=r["label"],
                canonical_label=rows_after[canon_after[r["id"]]]["label"],
                is_canonical=canon_after[r["id"]] == r["id"],
            )
            for r in rows_after.values()
        ]
        return LabelMergeOut(
            grid_id=grid_id,
            keep_label=keep_canonical_label,
            merged_labels=merged_labels,
            mappings=mappings,
            invalidated_plan_ids=invalidated,
        )


# -------------------------------------------------------------------- 图登记


@app.post("/grids/{grid_id}/images", status_code=201, response_model=ImageOut)
def register_image(grid_id: int, body: ImageCreate) -> ImageOut:
    """登记原片 / 叠加图,weights 为 {曝光标签: 非零整数权重}。

    标签可使用保留标签或已归并的旧标签,均解析到同一曝光;同一次登记中
    多个别名指向同一曝光时先求和,零和项不写入。
    """
    with db_session(immediate=True) as conn:
        _get_grid(conn, grid_id)
        canon, row_by_id = _canonical_map(conn, grid_id)
        label_roots = _label_to_root(canon, row_by_id)
        missing = [label for label in sorted(body.weights) if label not in label_roots]
        if missing:
            raise HTTPException(
                422, detail={"error": "unknown_exposures", "labels": missing}
            )
        try:
            cur = conn.execute(
                "INSERT INTO images (grid_id, name, kind, readable) VALUES (?, ?, ?, ?)",
                (grid_id, body.name, body.kind, int(body.readable)),
            )
        except sqlite3.IntegrityError:
            raise HTTPException(
                409, detail={"error": "image_exists", "name": body.name}
            )
        image_id = cur.lastrowid
        root_weights: dict[int, int] = {}
        for label, weight in body.weights.items():
            root = label_roots[label]
            root_weights[root] = root_weights.get(root, 0) + weight
        for root_id, total in root_weights.items():
            if total == 0:
                continue  # 省略和为零的项
            conn.execute(
                "INSERT INTO image_weights (image_id, exposure_id, weight)"
                " VALUES (?, ?, ?)",
                (image_id, root_id, total),
            )
        return _image_out(conn, _get_image(conn, image_id), canon, row_by_id)


@app.get("/grids/{grid_id}/images", response_model=ImagesOut)
def list_images(grid_id: int) -> ImagesOut:
    with db_session() as conn:
        _get_grid(conn, grid_id)
        canon, row_by_id = _canonical_map(conn, grid_id)
        rows = conn.execute(
            "SELECT * FROM images WHERE grid_id = ? ORDER BY id", (grid_id,)
        ).fetchall()
        return ImagesOut(
            grid_id=grid_id,
            images=[_image_out(conn, r, canon, row_by_id) for r in rows],
        )


@app.get("/images/{image_id}", response_model=ImageOut)
def get_image(image_id: int) -> ImageOut:
    with db_session() as conn:
        return _image_out(conn, _get_image(conn, image_id))


@app.patch("/images/{image_id}", response_model=ImageOut)
def update_readability(image_id: int, body: ReadabilityUpdate) -> ImageOut:
    """更新可读状态(上线 / 下线)。"""
    with db_session(immediate=True) as conn:
        _get_image(conn, image_id)
        conn.execute(
            "UPDATE images SET readable = ? WHERE id = ?",
            (int(body.readable), image_id),
        )
        return _image_out(conn, _get_image(conn, image_id))


# -------------------------------------------------------------------- 试算


@app.post("/grids/{grid_id}/reconstructions", status_code=201, response_model=PlanOut)
def reconstruct(grid_id: int, body: ReconstructionRequest) -> PlanOut:
    """指定旧图与要剔除的曝光,从本网格可读图中精确试算取图方案。

    全部计算在保留标签(根曝光)空间进行:图中同一曝光的各标签权重先聚合,
    零和项自然省略。目标向量为旧图聚合权重中坏曝光置零,网格内其余曝光
    (额外曝光)目标为 0。候选图为本网格全部可读图(含旧图自身,若仍可读)。
    系数为精确分数,允许负值(减图)。无可行组合时返回 422 no_solution。
    坏曝光标签接受保留标签或任一旧标签。试算结果(标签、目标权重)写入
    快照,已签发方案此后不受归并影响。
    """
    with db_session(immediate=True) as conn:
        _get_grid(conn, grid_id)
        old = conn.execute(
            "SELECT * FROM images WHERE id = ?", (body.old_image_id,)
        ).fetchone()
        if old is None or old["grid_id"] != grid_id:
            raise HTTPException(
                404,
                detail={
                    "error": "old_image_not_in_grid",
                    "old_image_id": body.old_image_id,
                    "grid_id": grid_id,
                },
            )

        canon, row_by_id = _canonical_map(conn, grid_id)
        label_roots = _label_to_root(canon, row_by_id)

        bad_labels = list(dict.fromkeys(body.bad_exposures))
        missing = [label for label in bad_labels if label not in label_roots]
        if missing:
            raise HTTPException(
                422, detail={"error": "unknown_exposures", "labels": missing}
            )
        bad_roots = {label_roots[label] for label in bad_labels}

        # 根曝光空间:每个保留标签一个维度,顺序按曝光 id 确定
        roots = sorted(set(canon.values()))
        index = {root: i for i, root in enumerate(roots)}

        def image_column(image_id: int) -> list[int]:
            col = [0] * len(roots)
            for w in conn.execute(
                "SELECT exposure_id, weight FROM image_weights WHERE image_id = ?",
                (image_id,),
            ).fetchall():
                col[index[canon[w["exposure_id"]]]] += w["weight"]
            return col

        # 目标向量:旧图聚合权重,坏曝光置零
        target = image_column(old["id"])
        for root in bad_roots:
            target[index[root]] = 0

        # 候选图:本网格全部可读图
        candidates = conn.execute(
            "SELECT * FROM images WHERE grid_id = ? AND readable = 1 ORDER BY id",
            (grid_id,),
        ).fetchall()
        columns = [image_column(cand["id"]) for cand in candidates]

        solution = solve_combination(columns, target)
        if solution is None:
            raise HTTPException(
                422,
                detail={
                    "error": "no_solution",
                    "message": "无法重建:当前可读图无法在不引入坏曝光 / 额外曝光的前提下组合出旧图权重",
                },
            )

        used = [
            (candidates[j], solution[j], columns[j])
            for j in range(len(candidates))
            if solution[j] != 0
        ]

        # 自检:组合结果必须逐曝光等于目标(坏曝光与额外曝光均为 0)
        check = [Fraction(0)] * len(roots)
        for _, coef, col in used:
            for i, w in enumerate(col):
                if w:
                    check[i] += coef * w
        assert check == [Fraction(t) for t in target], "试算结果自检失败"

        cur = conn.execute(
            "INSERT INTO plans (grid_id, old_image_id, status, created_at)"
            " VALUES (?, ?, 'computed', ?)",
            (grid_id, old["id"], _now()),
        )
        plan_id = cur.lastrowid
        for root in bad_roots:
            conn.execute(
                "INSERT INTO plan_bad_exposures (plan_id, exposure_id, label)"
                " VALUES (?, ?, ?)",
                (plan_id, root, row_by_id[root]["label"]),
            )
        for root, t in zip(roots, target):
            if t != 0:
                conn.execute(
                    "INSERT INTO plan_target_weights (plan_id, exposure_id, label, weight)"
                    " VALUES (?, ?, ?, ?)",
                    (plan_id, root, row_by_id[root]["label"], t),
                )
        for cand, coef, _ in used:
            conn.execute(
                "INSERT INTO plan_terms (plan_id, image_id, num, den)"
                " VALUES (?, ?, ?, ?)",
                (plan_id, cand["id"], coef.numerator, coef.denominator),
            )
        return _plan_out(conn, plan_id)


# -------------------------------------------------------------------- 方案


@app.get("/plans/{plan_id}", response_model=PlanOut)
def get_plan(plan_id: int) -> PlanOut:
    with db_session() as conn:
        return _plan_out(conn, plan_id)


@app.post("/plans/{plan_id}/issue", response_model=PlanOut)
def issue_plan(plan_id: int) -> PlanOut:
    """签发试算方案。

    - 已签发(issued)是历史事实:幂等返回,不再复核;
    - 已被标签归并退回(invalidated)→ 409 stale_plan(reason=label_merged),
      须按归并后的目录重新试算;
    -  computed 方案复核全部用图仍可读,任一已下线 → 409 stale_plan
      (reason=image_offline,退回重算);无关图下线不影响签发。
    """
    with db_session(immediate=True) as conn:
        plan = conn.execute(
            "SELECT * FROM plans WHERE id = ?", (plan_id,)
        ).fetchone()
        if plan is None:
            raise HTTPException(
                404, detail={"error": "plan_not_found", "plan_id": plan_id}
            )
        if plan["status"] == "issued":
            return _plan_out(conn, plan_id)
        if plan["status"] == "invalidated":
            raise HTTPException(
                409,
                detail={
                    "error": "stale_plan",
                    "reason": "label_merged",
                    "message": "标签归属已变化,方案须按归并后的目录重新试算",
                    "plan_id": plan_id,
                },
            )
        used = conn.execute(
            """
            SELECT i.id AS id, i.name AS name, i.readable AS readable
            FROM plan_terms pt JOIN images i ON i.id = pt.image_id
            WHERE pt.plan_id = ? ORDER BY i.id
            """,
            (plan_id,),
        ).fetchall()
        offline = [r for r in used if not r["readable"]]
        if offline:
            raise HTTPException(
                409,
                detail={
                    "error": "stale_plan",
                    "reason": "image_offline",
                    "message": "方案用图已下线,退回重算",
                    "offline_images": [
                        {"image_id": r["id"], "name": r["name"]} for r in offline
                    ],
                },
            )
        conn.execute(
            "UPDATE plans SET status = 'issued', issued_at = ? WHERE id = ?",
            (_now(), plan_id),
        )
        return _plan_out(conn, plan_id)
