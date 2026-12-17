"""算力定价引擎"""
from decimal import Decimal, ROUND_CEILING
from sqlalchemy.orm import Session

from app.models import ModelPricing


def calculate_cost_cents(model_name: str, prompt_tokens: int, completion_tokens: int, db: Session) -> int:
    """计算一次 LLM 调用应该扣多少分（向上取整，最少 1 分）

    返回 0 表示定价未配置或模型禁用
    """
    pricing: ModelPricing | None = db.query(ModelPricing).filter_by(model_name=model_name).first()
    if not pricing or not pricing.enabled:
        return 0

    # 每 1k token 的单价（分）
    input_cost = (Decimal(prompt_tokens) / Decimal(1000)) * Decimal(pricing.input_price_cents)
    output_cost = (Decimal(completion_tokens) / Decimal(1000)) * Decimal(pricing.output_price_cents)
    total = input_cost + output_cost

    # 向上取整 + 至少 1 分
    cents = int(total.to_integral_value(rounding=ROUND_CEILING))
    return max(cents, 1) if total > 0 else 0
