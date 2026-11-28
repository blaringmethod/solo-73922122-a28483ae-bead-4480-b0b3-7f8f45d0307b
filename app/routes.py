"""HTTP 路由：馆员工作台 + 游客查号页。"""

from __future__ import annotations

from flask import (
    Blueprint,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from . import service
from .db import get_db
from .service import BusinessError

bp = Blueprint("main", __name__)

MAX_EXHIBITS = service.MAX_EXHIBITS


def _wants_json() -> bool:
    if request.args.get("format") == "json":
        return True
    if request.is_json:
        return True
    best = request.accept_mimetypes.best_match(["text/html", "application/json"])
    return best == "application/json"


def _plan_context(conn, plan) -> dict:
    state = service.compute_state(conn, plan)
    exhibits = service.get_exhibits(conn, plan.id)
    publications = service.latest_publication_map(conn, plan.id)
    rows = [
        {
            "id": int(e["id"]),
            "position": int(e["position"]),
            "explanation": e["explanation"],
            "initial": int(e["initial_number"]),
            "target": int(e["target_number"]),
            "current": state.exhibit_numbers[int(e["id"])],
            "publication": publications.get(int(e["id"])),
        }
        for e in exhibits
    ]
    confirmed = [
        ins
        for ins in service.get_instructions(conn, plan.id)
        if ins["status"] == "confirmed"
    ]
    return {
        "plan": plan,
        "state": state,
        "rows": rows,
        "pending": state.pending,
        "instructions": service.get_instructions(conn, plan.id),
        "can_issue": state.pending is None and plan.status == "active",
        "empty_number": state.empty_number,
        "confirmed_instructions": confirmed,
    }


@bp.get("/")
def index():
    return redirect(url_for("main.clerk"))


@bp.get("/healthz")
def healthz():
    return jsonify({"ok": True, "boot_id": current_app.config["BOOT_ID"]})


@bp.get("/clerk")
def clerk():
    conn = get_db()
    active = service.get_active_plan(conn)
    plan = active or service.get_latest_plan(conn)
    context = _plan_context(conn, plan) if plan else None
    return render_template(
        "clerk.html",
        active=active,
        context=context,
        plans=service.list_plans(conn),
    )


@bp.get("/clerk/plans/new")
def new_plan():
    return render_template("new_plan.html", max_exhibits=MAX_EXHIBITS)


def _parse_exhibit_rows(form) -> tuple[list[str], list[int], list[int]]:
    explanations = form.getlist("explanation")
    currents = form.getlist("current_number")
    targets = form.getlist("target_number")
    if not (len(explanations) == len(currents) == len(targets)):
        raise BusinessError("表单内容不完整，请刷新后重试。")
    rows: list[tuple[str, str, str]] = []
    for explanation, current, target in zip(explanations, currents, targets):
        explanation = explanation.strip()
        current = current.strip()
        target = target.strip()
        if not (explanation or current or target):
            continue  # 整行空白，视为未使用
        rows.append((explanation, current, target))
    if not rows:
        raise BusinessError("请至少填写一件展品。")
    if len(rows) > MAX_EXHIBITS:
        raise BusinessError(f"最多只能录入 {MAX_EXHIBITS} 件展品。")

    clean_explanations: list[str] = []
    clean_currents: list[int] = []
    clean_targets: list[int] = []
    for index, (explanation, current, target) in enumerate(rows, start=1):
        if not explanation:
            raise BusinessError(f"第 {index} 行缺少讲解词。")
        if not current.isdigit() or not target.isdigit():
            raise BusinessError(f"第 {index} 行的现号和目标号都必须是正整数。")
        clean_explanations.append(explanation)
        clean_currents.append(int(current))
        clean_targets.append(int(target))
    return clean_explanations, clean_currents, clean_targets


@bp.post("/clerk/plans")
def create_plan():
    conn = get_db()
    try:
        explanations, currents, targets = _parse_exhibit_rows(request.form)
        temp_raw = request.form.get("temp_number", "").strip()
        if not temp_raw.isdigit():
            raise BusinessError("临时号必须是正整数。")
        plan = service.create_plan(
            conn,
            explanations=explanations,
            current_numbers=currents,
            target_numbers=targets,
            temp_number=int(temp_raw),
        )
    except BusinessError as exc:
        flash(str(exc), "error")
        return (
            render_template(
                "new_plan.html",
                max_exhibits=MAX_EXHIBITS,
                form=request.form,
            ),
            400,
        )

    flash(
        f"方案 #{plan.id} 已创建：共 {plan.total_steps} 次换牌（最少步数），临时号 {plan.temp_number}。",
        "success",
    )
    return redirect(url_for("main.plan_detail", plan_id=plan.id))


@bp.get("/clerk/plans/<int:plan_id>")
def plan_detail(plan_id: int):
    conn = get_db()
    plan = service.get_plan(conn, plan_id)
    if plan is None:
        return render_template("not_found.html", message="方案不存在。"), 404
    context = _plan_context(conn, plan)
    return render_template("plan.html", **context)


@bp.post("/clerk/plans/<int:plan_id>/instructions")
def issue_instruction(plan_id: int):
    conn = get_db()
    try:
        instruction, created = service.issue_next_instruction(conn, plan_id)
    except BusinessError as exc:
        if _wants_json():
            return jsonify({"ok": False, "error": str(exc)}), 409
        flash(str(exc), "error")
        return redirect(url_for("main.plan_detail", plan_id=plan_id))

    if instruction is None:
        payload = {
            "ok": True,
            "created": False,
            "instruction": None,
            "message": "方案已完成，没有更多指令。",
        }
        if _wants_json():
            return jsonify(payload)
        flash(payload["message"], "info")
        return redirect(url_for("main.plan_detail", plan_id=plan_id))

    if _wants_json():
        return (
            jsonify(
                {
                    "ok": True,
                    "created": created,
                    "instruction": {
                        "id": int(instruction["id"]),
                        "step_index": int(instruction["step_index"]),
                        "from_number": int(instruction["from_number"]),
                        "to_number": int(instruction["to_number"]),
                        "status": instruction["status"],
                    },
                    "message": (
                        "已发出新指令。"
                        if created
                        else "已有待核对指令，未重复发出。"
                    ),
                }
            ),
            201 if created else 200,
        )
    flash(
        "已发出新指令，请现场换牌并核对。"
        if created
        else "已有待核对指令，请先完成核对。",
        "info",
    )
    return redirect(url_for("main.instruction_detail", instruction_id=int(instruction["id"])))


@bp.post("/clerk/plans/<int:plan_id>/publish")
def publish_explanation(plan_id: int):
    """馆员在方案页选定展品、贴上讲解稿、选择印稿所用的换牌进度并发布。"""
    conn = get_db()
    plan = service.get_plan(conn, plan_id)
    if plan is None:
        message = "方案不存在。"
        if _wants_json():
            return jsonify({"ok": False, "error": message}), 404
        return render_template("not_found.html", message=message), 404

    form = request.get_json(silent=True) if request.is_json else request.form
    if form is None:
        form = {}
    exhibit_id_raw = str(form.get("exhibit_id") or "").strip()
    if not exhibit_id_raw.isdigit():
        message = "请选择要发布讲解的展品。"
        if _wants_json():
            return jsonify({"ok": False, "error": message}), 400
        flash(message, "error")
        return redirect(url_for("main.plan_detail", plan_id=plan_id))

    # 表单用一个下拉框：initial 或 instruction:<id>；JSON 也可分开传。
    basis_raw = str(form.get("basis") or "").strip()
    if basis_raw:
        if basis_raw == "initial":
            basis_kind, basis_instruction_raw = "initial", ""
        elif basis_raw.startswith("instruction:"):
            basis_kind = "instruction"
            basis_instruction_raw = basis_raw.split(":", 1)[1]
        else:
            message = "换牌进度选择无效。"
            if _wants_json():
                return jsonify({"ok": False, "error": message}), 400
            flash(message, "error")
            return redirect(url_for("main.plan_detail", plan_id=plan_id))
    else:
        basis_kind = str(form.get("basis_kind") or "").strip()
        basis_instruction_raw = str(form.get("basis_instruction_id") or "").strip()
    basis_instruction_id = (
        int(basis_instruction_raw) if basis_instruction_raw.isdigit() else None
    )
    try:
        publication = service.publish_explanation(
            conn,
            plan_id,
            int(exhibit_id_raw),
            form.get("text", ""),
            basis_kind=basis_kind,
            basis_instruction_id=basis_instruction_id,
        )
        if _wants_json():
            references = service.get_references(conn, int(publication["id"]))
            return jsonify(
                {
                    "ok": True,
                    "publication": {
                        "id": int(publication["id"]),
                        "exhibit_id": int(publication["exhibit_id"]),
                        "basis_kind": publication["basis_kind"],
                        "basis_instruction_id": publication[
                            "basis_instruction_id"
                        ],
                        "references": [
                            {
                                "ordinal": int(ref["ordinal"]),
                                "raw": ref["raw_text"],
                                "target_number": int(ref["target_number"]),
                                "target_exhibit_id": int(ref["target_exhibit_id"]),
                            }
                            for ref in references
                        ],
                    },
                }
            )
    except service.PublicationError as exc:
        if _wants_json():
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": str(exc),
                        "problems": exc.problems,
                    }
                ),
                400,
            )
        flash(str(exc), "error")
        return (
            render_template(
                "plan.html",
                **_plan_context(conn, plan),
                publish_error={"message": str(exc), "problems": exc.problems},
                publish_form={
                    "exhibit_id": exhibit_id_raw,
                    "basis": basis_raw or basis_kind,
                    "text": form.get("text", ""),
                },
            ),
            400,
        )
    except BusinessError as exc:
        if _wants_json():
            return jsonify({"ok": False, "error": str(exc)}), 400
        flash(str(exc), "error")
        return redirect(url_for("main.plan_detail", plan_id=plan_id))

    flash("讲解稿已发布，稿中的号码引用已绑定到发布时的展品。", "success")
    return redirect(url_for("main.plan_detail", plan_id=plan_id))


@bp.get("/clerk/instructions/<int:instruction_id>")
def instruction_detail(instruction_id: int):
    conn = get_db()
    instruction = conn.execute(
        """SELECT i.*, e.explanation, e.position, e.target_number
             FROM instructions i JOIN exhibits e ON e.id = i.exhibit_id
            WHERE i.id = ?""",
        (instruction_id,),
    ).fetchone()
    if instruction is None:
        return render_template("not_found.html", message="指令不存在。"), 404
    plan = service.get_plan(conn, int(instruction["plan_id"]))
    reports = service.get_reports(conn, instruction_id)
    return render_template(
        "instruction.html",
        instruction=instruction,
        plan=plan,
        reports=reports,
    )


@bp.post("/clerk/instructions/<int:instruction_id>/report")
def report_instruction(instruction_id: int):
    conn = get_db()
    if request.is_json:
        payload = request.get_json(silent=True) or {}
        text = str(payload.get("number", ""))
    else:
        text = request.form.get("number", "")
    try:
        result = service.report_instruction(conn, instruction_id, text)
    except BusinessError as exc:
        if _wants_json():
            return jsonify({"ok": False, "error": str(exc)}), 404
        flash(str(exc), "error")
        return redirect(url_for("main.clerk"))

    if _wants_json():
        return jsonify({"ok": True, **result})

    flash(result["message"], _flash_category(result["result"]))
    return redirect(
        url_for("main.instruction_detail", instruction_id=instruction_id)
    )


def _flash_category(result: str) -> str:
    if result in {"confirmed", "withdrawn"}:
        return "success"
    if result == "already_finalized":
        return "info"
    return "error"


@bp.get("/gallery")
def gallery():
    conn = get_db()
    try:
        plan_id = int(request.args["plan"]) if request.args.get("plan") else None
    except ValueError:
        plan_id = None
    plan = service.resolve_lookup_plan(conn, plan_id)
    if plan is None:
        return render_template("gallery.html", plan=None, numbers=[], result=None)
    numbers = service.gallery_numbers(conn, plan)
    return render_template(
        "gallery.html",
        plan=plan,
        numbers=numbers,
        result=None,
        query=None,
    )


@bp.get("/gallery/exhibit/<int:exhibit_id>")
def gallery_exhibit(exhibit_id: int):
    """按展品身份打开讲解（旧稿引用的稳定链接）。

    号码可能已经换给别的展品，但这里始终解析到原稿指向的那件展品；
    若它正在换牌（待核对），只提示稍候。
    """
    conn = get_db()
    plan_id_raw = request.args.get("plan", "").strip()
    plan = service.resolve_lookup_plan(
        conn, int(plan_id_raw) if plan_id_raw.isdigit() else None
    )
    if plan is None:
        return render_template(
            "gallery.html", plan=None, numbers=[], result=None, query=None,
            explanation=None,
        ), 404

    exhibits = service.get_exhibits(conn, plan.id)
    exhibit = next((e for e in exhibits if int(e["id"]) == exhibit_id), None)
    if exhibit is None:
        return render_template("not_found.html", message="讲解指向的展品不存在。"), 404

    state = service.compute_state(conn, plan)
    current = state.exhibit_numbers.get(exhibit_id)
    swapping = set()
    if state.pending is not None:
        swapping = {
            int(state.pending["from_number"]),
            int(state.pending["to_number"]),
        }

    numbers = service.gallery_numbers(conn, plan)
    if current is None or current in swapping:
        result = service.LookupResult(
            query=current if current is not None else 0, kind="swapping", exhibit=exhibit
        )
        return render_template(
            "gallery.html",
            plan=plan,
            numbers=numbers,
            result=result,
            query=str(current) if current is not None else "",
            explanation=None,
            aimed_at_exhibit=True,
        )

    result = service.LookupResult(query=current, kind="found", exhibit=exhibit)
    explanation = service.explain_exhibit(conn, plan, exhibit, state)
    return render_template(
        "gallery.html",
        plan=plan,
        numbers=numbers,
        result=result,
        query=str(current),
        explanation=explanation,
        aimed_at_exhibit=True,
    )


@bp.get("/gallery/lookup")
def gallery_lookup():
    conn = get_db()
    raw = request.args.get("number", "").strip()
    plan_id_raw = request.args.get("plan", "").strip()
    plan = service.resolve_lookup_plan(
        conn, int(plan_id_raw) if plan_id_raw.isdigit() else None
    )
    if plan is None:
        return render_template(
            "gallery.html", plan=None, numbers=[], result=None, query=raw
        )
    numbers = service.gallery_numbers(conn, plan)

    if not raw.isdigit():
        return (
            render_template(
                "gallery.html",
                plan=plan,
                numbers=numbers,
                result=None,
                query=raw,
                explanation=None,
                error="请输入墙上的号码（纯数字）。",
            ),
            400,
        )

    state = service.compute_state(conn, plan)
    result = service.lookup(conn, plan, int(raw), state)
    explanation = None
    if result.kind == "found":
        explanation = service.explain_exhibit(conn, plan, result.exhibit, state)
    return render_template(
        "gallery.html",
        plan=plan,
        numbers=numbers,
        result=result,
        query=raw,
        explanation=explanation,
    )
