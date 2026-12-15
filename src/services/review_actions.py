"""补卡审核动作（看板「补卡待审」页的业务层）。

把「保存编辑 / 校验 / 通过 / 拒绝」从 Streamlit 页面剥离出来，
便于脱 streamlit 单测，也让每个动作的副作用（写文件、改状态、
登记索引待重建）集中在一处、易于审计。

安全边界（再次强调）:
    · 只有 approve() 会写 data/cards，且必须先过 validate_draft()。
    · 写文件用「不存在才写」，避免覆盖已有卡片；amend 模式另存候选文件，
      绝不直接改写老卡——并入老卡由人工决定后手动做，或后续再做。
"""

from pathlib import Path

import yaml
from loguru import logger

from src.infrastructure.review_queue import (
    STATUS_APPROVED,
    STATUS_REJECTED,
    ReviewQueue,
)
from src.services.card_validation import validate_draft

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ReviewActions:
    """审核动作集合。

    Attributes:
        queue: 草稿队列
        cards_dir: 卡片根目录（通过时写这里）
    """

    def __init__(self, queue: ReviewQueue, cards_dir: str | Path = "data/cards"):
        """
        初始化审核动作。

        Args:
            queue: 草稿队列
            cards_dir: 卡片根目录
        """
        self.queue = queue
        self.cards_dir = Path(cards_dir)

    def parse(self, draft: dict) -> dict:
        """
        把草稿的 YAML 文本解析成 dict（去掉注释行）。

        Args:
            draft: 草稿行（含 yaml_content）

        Returns:
            卡片 dict；解析失败抛 ValueError
        """
        text = "\n".join(
            line for line in (draft.get("yaml_content") or "").splitlines()
            if not line.lstrip().startswith("#")
        )
        data = yaml.safe_load(text)
        if not isinstance(data, dict):
            raise ValueError("草稿不是合法的卡结构（顶层应为映射）")
        return data

    def save_edit(self, draft_id: str, yaml_text: str) -> bool:
        """
        保存看板上的编辑。

        Args:
            draft_id: 草稿 ID
            yaml_text: 编辑后的 YAML

        Returns:
            True 表示已保存
        """
        return self.queue.update_yaml(draft_id, yaml_text)

    def validate_text(self, yaml_text: str) -> list[str]:
        """
        校验一段 YAML 草稿文本（「校验」按钮）。

        Args:
            yaml_text: YAML 文本

        Returns:
            错误列表，空表示可入库；YAML 语法错也放进返回列表
        """
        try:
            data = self.parse({"yaml_content": yaml_text})
        except yaml.YAMLError as e:
            return [f"YAML 语法错误：{str(e)[:120]}"]
        except ValueError as e:
            return [str(e)]
        return validate_draft(data)

    def approve(
        self, draft_id: str, reviewer: str = "", answer_mode: str = "keep",
    ) -> tuple[bool, str]:
        """
        校验通过后写卡片文件并标记已通过。

        两种模式：
        - new：新建卡文件（不覆盖已有）。
        - amend：把新问法并入老卡。答案怎么处理由 answer_mode 决定：
            · keep（默认，安全）：只并 anchors/question_patterns，**不动老卡答案**。
              适用于「老卡答案本身是对的，只是没覆盖这种问法」。
            · replace：用本次填的答案**更新老卡正文**（one_liner/body）。
              适用于「老卡答案过时/不全，新答案是更好的版本」。整段替换，
              不做模型融合——业务事实必须是人写定的，不能让模型改写。

        Args:
            draft_id: 草稿 ID
            reviewer: 审核人
            answer_mode: keep（只并问法）/ replace（用新答案替换老卡答案）

        Returns:
            (成功与否, 说明信息)
        """
        draft = self.queue.get(draft_id)
        if draft is None:
            return False, "草稿不存在"
        if draft["status"] != "pending":
            return False, f"草稿状态为 {draft['status']}，不可重复审核"

        try:
            data = self.parse(draft)
        except (yaml.YAMLError, ValueError) as e:
            return False, f"解析失败：{e}"

        is_amend = draft["mode"] == "amend" and bool(draft.get("similar_card"))

        # 校验口径随「答案怎么处理」而变：
        # - 新建卡 / 用新答案替换老卡：答案会被使用，必须严格校验（占位符/字数）。
        # - 只并入问法（keep）：答案原样保留老卡，本次表单里的占位符根本不会被采用，
        #   绝不能因为「没填答案」而拦住——只要求有可并入的问法即可。
        if is_amend and answer_mode == "keep":
            errors = self._validate_merge_terms(data)
        else:
            errors = validate_draft(data)
        if errors:
            return False, "校验未通过：" + "；".join(errors[:5])

        if is_amend:
            ok, msg = self._write_amend_patch(draft, data, answer_mode=answer_mode)
        else:
            ok, msg = self._write_new_card(data)

        if not ok:
            return False, msg

        self.queue.set_status(draft_id, STATUS_APPROVED, reviewer=reviewer)
        logger.info("草稿已通过 | draft={} | mode={} | reviewer={}",
                    draft_id, draft["mode"], reviewer)
        self._sync_eval_case(draft, data, approved=True, reviewer=reviewer)
        return True, msg + "（请到看板点「重建索引」使其生效）"

    def _sync_eval_case(
        self, draft: dict, data: dict, approved: bool, reviewer: str = "", reason: str = "",
    ) -> None:
        """
        把审核结果回填到反馈评测样本（问题清单 #27 闭环）。

        草稿（无论 new 还是 amend）通过时，落地卡即该问题的正确答案：
        - new：用本次新建卡 card_id；
        - amend：用并入的目标卡（merge_target / similar_card）。
        被拒：问题判定为「不该有卡」，样本标记 excluded，避免以后被当缺知识误补。

        异常只记日志：评测库故障不能阻断审核主流程。

        Args:
            draft: 草稿行（含 record_id / similar_card）
            data: 草稿卡片 dict
            approved: True=通过，False=拒绝
            reviewer: 审核人
            reason: 拒绝原因
        """
        record_id = str(draft.get("record_id") or "").strip()
        if not record_id:
            return
        try:
            from src.services.eval_cases import FeedbackEvalStore

            # 用审核队列自己的库文件：评测样本与草稿同库，避免「队列在 A 库、
            # 样本写去 settings 指向的 B 库」导致回填落空（测试/自定义路径常见）。
            store = FeedbackEvalStore(self.queue.db_path)
            if not approved:
                store.exclude(record_id, reason=reason, reviewer=reviewer)
                return
            is_amend = draft.get("mode") == "amend"
            card_id = (
                str(draft.get("similar_card") or "")
                if is_amend else str(data.get("card_id") or "")
            )
            if card_id:
                store.assign_gold(
                    record_id, card_id, reviewer=reviewer,
                    note="草稿通过自动回填",
                )
        except Exception as e:
            logger.warning("评测样本回填失败（不影响审核） | error={}", str(e))

    @staticmethod
    def _validate_merge_terms(data: dict) -> list[str]:
        """
        只并入问法模式下的最小校验：不校验答案，只要求有可并入的问法。

        答案原样保留老卡，本次表单里的 one_liner/body（可能还是【待补】占位符）
        不会被采用，因此不作要求；但至少要有一个问法，否则并入是空操作。

        Args:
            data: 草稿卡片 dict

        Returns:
            错误列表（空 = 可并入）
        """
        anchors = [a for a in (data.get("anchors") or []) if str(a).strip()]
        patterns = [p for p in (data.get("question_patterns") or []) if str(p).strip()]
        if not anchors and not patterns:
            return ["没有可并入的问法（anchors/question_patterns 都为空）"]
        return []

    def reject(self, draft_id: str, reviewer: str = "", reason: str = "") -> bool:
        """
        拒绝草稿并记录原因（拒绝后夜跑不再重复生成同一问题）。

        Args:
            draft_id: 草稿 ID
            reviewer: 审核人
            reason: 拒绝原因

        Returns:
            True 表示已更新
        """
        ok = self.queue.set_status(
            draft_id, STATUS_REJECTED, reviewer=reviewer, reject_reason=reason,
        )
        if ok:
            logger.info("草稿已拒绝 | draft={} | reviewer={} | reason={}",
                        draft_id, reviewer, reason[:40])
            draft = self.queue.get(draft_id) or {}
            self._sync_eval_case(
                draft, {}, approved=False, reviewer=reviewer, reason=reason,
            )
        return ok

    # ── 写盘 ────────────────────────────────────────────
    def _write_new_card(self, data: dict) -> tuple[bool, str]:
        """新卡：写到 data/cards/<module>/<card_id>.yaml，不覆盖已有文件。

        module 为「待定」/空时收纳到 _drafts/ 下，避免产生「data/cards/待定/」
        这类脏目录；提示审核人归档到正确业务目录。
        """
        raw_module = str(data.get("module") or "").strip()
        module = self._safe_segment(raw_module) if raw_module and raw_module != "待定" else "_drafts"
        cid = self._safe_segment(str(data.get("card_id") or ""))
        if not cid:
            return False, "card_id 为空"
        path = self.cards_dir / module / f"{cid}.yaml"
        if path.exists():
            return False, f"目标文件已存在，拒绝覆盖：{path}"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            from src.services.card_form import dump_card_yaml

            path.write_text(
                dump_card_yaml(data),
                encoding="utf-8",
            )
        except OSError as e:
            return False, f"写文件失败：{e}"
        note = ""
        if module == "_drafts":
            note = "（module 未定，已收纳到 _drafts/，请归档到正确业务目录）"
        return True, f"已写入 {self._display(path)}{note}"

    def _write_amend_patch(
        self, draft: dict, data: dict, answer_mode: str = "keep",
    ) -> tuple[bool, str]:
        """改卡：把新内容并入老卡文件。

        并入策略由 answer_mode 决定：
        - keep（默认）：只并 anchors + question_patterns，**不动老卡答案**。
          用途：老卡答案是对的，只是没覆盖这种问法。
        - replace：并问法的同时，用本次的 one_liner/body 替换老卡答案。
          用途：老卡答案过时/不全。整段替换，不做模型融合——保证业务事实
          是人工写定的版本，避免模型改写引入偏差。

        找不到老卡文件时回退到 _amend 建议文件，保证不丢内容。

        Args:
            draft: 草稿行（含 similar_card）
            data: 用户填的表单转成的卡 dict
            answer_mode: keep / replace

        Returns:
            (成功与否, 说明)
        """
        target_id = self._safe_segment(draft.get("similar_card") or data.get("card_id") or "")
        if not target_id:
            return False, "相似卡为空，无法并入"

        target_path = self._find_card_file(target_id)
        new_anchors = [a for a in (data.get("anchors") or []) if a]
        new_patterns = [p for p in (data.get("question_patterns") or []) if p]

        if target_path is None:
            # 老卡文件找不到：回退建议文件，至少把内容留存下来
            return self._write_amend_fallback(
                draft, target_id, new_anchors, new_patterns,
                answer=data if answer_mode == "replace" else None,
            )

        try:
            card = yaml.safe_load(target_path.read_text(encoding="utf-8"))
            if not isinstance(card, dict):
                return False, f"老卡格式异常：{target_path.name}"
            merged_a = list(dict.fromkeys(list(card.get("anchors") or []) + new_anchors))
            merged_p = list(dict.fromkeys(list(card.get("question_patterns") or []) + new_patterns))
            added_a = len(merged_a) - len(card.get("anchors") or [])
            added_p = len(merged_p) - len(card.get("question_patterns") or [])
            card["anchors"] = merged_a
            if merged_p:
                card["question_patterns"] = merged_p

            answer_updated = False
            if answer_mode == "replace":
                # 用新答案整段替换老卡答案（仅动答案字段，其它保留）
                if data.get("one_liner"):
                    card["one_liner"] = data["one_liner"]
                if data.get("body"):
                    card["body"] = data["body"]
                answer_updated = True

            from src.services.card_form import dump_card_yaml

            target_path.write_text(dump_card_yaml(card), encoding="utf-8")
        except (OSError, yaml.YAMLError) as e:
            return False, f"并入老卡失败：{e}"

        ans_note = "，并用新答案更新了老卡答案" if answer_updated else "，老卡答案保持不变"
        return True, (
            f"已并入老卡 {target_id}（新增问法：anchors +{added_a}、"
            f"patterns +{added_p}）{ans_note}。请重建索引使新问法生效"
        )

    def _find_card_file(self, card_id: str) -> Path | None:
        """在卡目录里按 card_id 找到对应文件（card_id 不一定等于文件名）。"""
        for p in self.cards_dir.rglob("*.yaml"):
            # 跳过临时目录（_amend 建议、_drafts 待归档）
            if p.parent.name in ("_amend", "_drafts"):
                continue
            try:
                d = yaml.safe_load(p.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                continue
            if isinstance(d, dict) and str(d.get("card_id") or "") == card_id:
                return p
        return None

    def _write_amend_fallback(
        self, draft: dict, target_id: str, anchors: list, patterns: list,
        answer: dict | None = None,
    ) -> tuple[bool, str]:
        """老卡文件缺失时的回退：把问法（及可选的新答案）写进建议文件。"""
        path = self.cards_dir / "_amend" / f"{target_id}.suggest.yaml"
        patch = {
            "target_card": target_id,
            "source_question": draft.get("question"),
            "suggest_anchors": anchors,
            "suggest_patterns": patterns,
            "note": "未找到老卡文件，请手动把这问法并入",
        }
        if answer:
            patch["suggest_one_liner"] = answer.get("one_liner") or ""
            patch["suggest_body"] = answer.get("body") or ""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                yaml.safe_dump(patch, allow_unicode=True, sort_keys=False), encoding="utf-8",
            )
        except OSError as e:
            return False, f"写改卡建议失败：{e}"
        return True, f"未找到老卡文件，已生成建议 {path.name}，请手动并入 {target_id}"

    @staticmethod
    def _safe_segment(name: str) -> str:
        """把目录/文件名里的危险字符去掉，防路径穿越。"""
        cleaned = name.strip().replace("/", "-").replace("\\", "-").replace("..", "")
        return cleaned

    @staticmethod
    def _display(path: Path) -> str:
        """尽量以相对项目根的路径展示；失败则回退原路径。"""
        try:
            return str(path.resolve().relative_to(_PROJECT_ROOT))
        except (ValueError, OSError):
            return str(path)
