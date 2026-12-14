"""确定性中文金融词典与公告事件情绪打分器（纯计算、零 LLM、100% 可复现，严守 R1/R7）。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date

POSITIVE_TERMS: dict[str, float] = {
    "业绩预增": 1.8,
    "大幅增长": 1.5,
    "净利润增长": 1.4,
    "营收增长": 1.2,
    "超预期": 1.5,
    "扭亏为盈": 1.7,
    "股份回购": 1.4,
    "回购": 1.1,
    "股东增持": 1.5,
    "增持": 1.2,
    "高分红": 1.2,
    "现金分红": 1.0,
    "重大中标": 1.5,
    "中标": 1.1,
    "订单增长": 1.3,
    "战略合作": 0.9,
    "产能扩张": 1.0,
    "新产品获批": 1.4,
    "获批": 1.0,
    "上调评级": 1.3,
    "买入评级": 1.1,
    "毛利率提升": 1.3,
    "现金流改善": 1.2,
    "创新高": 1.1,
    "景气度回升": 1.1,
    "利好": 1.0,
    "突破": 0.9,
    "稳健增长": 1.1,
}

NEGATIVE_TERMS: dict[str, float] = {
    "业绩预亏": 1.9,
    "首亏": 1.8,
    "续亏": 1.7,
    "净利润下滑": 1.5,
    "大幅下降": 1.5,
    "不及预期": 1.5,
    "股东减持": 1.5,
    "减持": 1.2,
    "立案调查": 2.0,
    "行政处罚": 1.9,
    "警示函": 1.4,
    "商誉减值": 1.6,
    "资产减值": 1.4,
    "债务违约": 2.0,
    "退市风险": 2.0,
    "ST风险": 1.8,
    "重大诉讼": 1.5,
    "诉讼": 1.0,
    "下调评级": 1.4,
    "毛利率下滑": 1.3,
    "现金流恶化": 1.4,
    "停产": 1.4,
    "亏损": 1.4,
    "利空": 1.1,
    "违规担保": 1.8,
    "质押爆仓": 1.8,
    "监管问询": 1.2,
}

NEGATIONS: tuple[str, ...] = ("不构成", "未发生", "不存在", "并未", "没有", "无", "非", "否定", "未出现")
INTENSIFIERS: dict[str, float] = {
    "大幅": 1.35,
    "显著": 1.25,
    "强劲": 1.25,
    "严重": 1.35,
    "持续": 1.15,
    "略微": 0.7,
    "小幅": 0.75,
}

EVENT_TAG_KEYWORDS: dict[str, tuple[str, ...]] = {
    "earnings_up": ("业绩预增", "扭亏为盈", "净利润增长", "超预期"),
    "earnings_down": ("业绩预亏", "首亏", "续亏", "净利润下滑", "不及预期"),
    "buyback": ("股份回购", "回购"),
    "insider_buy": ("股东增持", "增持"),
    "insider_sell": ("股东减持", "减持"),
    "regulatory_risk": ("立案调查", "行政处罚", "警示函", "监管问询", "退市风险"),
    "impairment": ("商誉减值", "资产减值"),
    "dividend": ("高分红", "现金分红"),
    "contract_win": ("重大中标", "中标", "订单增长"),
}


@dataclass(frozen=True)
class SentimentOutput:
    """单篇文档情绪打分结果（纯数据契约）。"""

    score: float
    confidence: float
    event_tags: tuple[str, ...]
    scorer_id: str = "lexicon_v1"
    uses_llm: bool = False
    knowledge_cutoff: date | None = None


def _score_span(text: str) -> tuple[float, int]:
    """对单段文本计算原始极性累计值与命中词数。"""
    if not text:
        return 0.0, 0
    total = 0.0
    hits = 0

    for term, base_w in POSITIVE_TERMS.items():
        pos = text.find(term)
        while pos != -1:
            window_left = text[max(0, pos - 6) : pos]
            sign = -1.0 if any(neg in window_left for neg in NEGATIONS) else 1.0
            mult = 1.0
            for adv, w in INTENSIFIERS.items():
                if adv in window_left:
                    mult = w
                    break
            total += sign * base_w * mult
            hits += 1
            pos = text.find(term, pos + len(term))

    for term, base_w in NEGATIVE_TERMS.items():
        pos = text.find(term)
        while pos != -1:
            window_left = text[max(0, pos - 6) : pos]
            sign = 1.0 if any(neg in window_left for neg in NEGATIONS) else -1.0
            mult = 1.0
            for adv, w in INTENSIFIERS.items():
                if adv in window_left:
                    mult = w
                    break
            total += sign * base_w * mult
            hits += 1
            pos = text.find(term, pos + len(term))

    return total, hits


class LexiconSentimentScorer:
    """确定性中文金融词典打分器（`lexicon_v1`，零 LLM、零污染）。"""

    scorer_id: str = "lexicon_v1"
    uses_llm: bool = False
    knowledge_cutoff: date | None = None

    def score(self, title: str, body: str = "", *, doc_type: str = "news") -> SentimentOutput:
        """输出标准化至 [-1.0, 1.0] 的情绪得分、置信度与事件标签。"""
        t_raw, t_hits = _score_span(title)
        b_raw, b_hits = _score_span(body)
        ann_boost = 1.15 if doc_type == "announcement" else 1.0
        combined = (0.65 * t_raw + 0.35 * b_raw) * ann_boost
        total_hits = t_hits + b_hits

        if total_hits == 0:
            score = 0.0
            conf = 0.15
        else:
            score = float(math.tanh(combined / 2.2))
            conf = float(min(0.98, 0.35 + 0.15 * min(total_hits, 4) + 0.15 * abs(score)))

        full_text = f"{title}\n{body}"
        tags = tuple(tag for tag, kws in EVENT_TAG_KEYWORDS.items() if any(kw in full_text for kw in kws))
        return SentimentOutput(
            score=round(score, 6),
            confidence=round(conf, 6),
            event_tags=tags,
            scorer_id=self.scorer_id,
            uses_llm=False,
            knowledge_cutoff=None,
        )
