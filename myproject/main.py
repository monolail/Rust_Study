import hashlib
import json
import math
import re
import time
import uuid
from contextlib import asynccontextmanager
from typing import List, Literal, Optional

import httpx
import redis.asyncio as redis
import yaml
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

with open("config.yaml", "r", encoding="utf-8") as f:
    CONFIG = yaml.safe_load(f)

redis_client = redis.from_url(CONFIG["router"]["redis_url"], decode_responses=True)
AUTO_TIERS: List[dict] = []


def parse_param_size_to_billions(param_str: str, fallback_bytes: int = 0) -> float:
    if param_str:
        m = re.match(r"([\d\.]+)\s*([BMK])", param_str.strip(), re.IGNORECASE)
        if m:
            val, unit = float(m.group(1)), m.group(2).upper()
            if unit == "B":
                return val
            elif unit == "M":
                return val / 1000.0
            elif unit == "K":
                return val / 1_000_000.0
    if fallback_bytes > 0:
        return round((fallback_bytes / (1024 ** 3)) * 1.5, 2)
    return 1.0


def compute_composite_tier_score(params_b: float, cost_per_1m: float) -> float:
    param_component = math.log1p(params_b) * 0.65
    cost_component = math.log1p(cost_per_1m * 10.0) * 0.35
    return round(param_component + cost_component, 4)


async def init_token_quantification_defaults():
    categories = CONFIG.get("token_policy", {}).get("categories", {})
    for cat_name, cat_cfg in categories.items():
        key = f"token_quant:{cat_name}:target"
        if not await redis_client.exists(key):
            await redis_client.set(key, cat_cfg["initial_target_tokens"])
            await redis_client.set(f"token_quant:{cat_name}:satisfied_count", 0)
            await redis_client.set(f"token_quant:{cat_name}:unsatisfied_count", 0)


async def discover_and_build_tiers():
    global AUTO_TIERS
    discovered = []
    registry = CONFIG.get("model_registry_defaults", {})

    async with httpx.AsyncClient(timeout=3.0) as client:
        for node in CONFIG.get("nodes", []):
            base_url = node["base_url"]
            node_name = node["name"]
            base_cost = float(node.get("cost_per_1m_tokens", 0.0))

            try:
                resp = await client.get(f"{base_url}/api/tags")
                data = resp.json()
                for m in data.get("models", []):
                    model_name = m["name"]
                    details = m.get("details", {})
                    param_str = details.get("parameter_size", "")
                    size_bytes = m.get("size", 0)

                    if model_name in registry:
                        params_b = registry[model_name]["params_b"]
                        cost = registry[model_name]["cost_per_1m"]
                    else:
                        params_b = parse_param_size_to_billions(param_str, size_bytes)
                        cost = base_cost

                    composite_score = compute_composite_tier_score(params_b, cost)
                    discovered.append({
                        "node_name": node_name,
                        "base_url": base_url,
                        "model": model_name,
                        "parameter_size_b": params_b,
                        "cost_per_1m_tokens": cost,
                        "composite_index": composite_score,
                    })
            except Exception as e:
                print(f"[WARN] 노드 스캔 실패 ({node_name} - {base_url}): {e}")

    discovered.sort(key=lambda x: x["composite_index"])

    n = len(discovered)
    for idx, item in enumerate(discovered):
        item["tier_id"] = f"tier_{idx + 1}"
        item["max_complexity"] = round((idx + 1) / n, 2) if idx < n - 1 else 1.00

    AUTO_TIERS = discovered
    print(f"=== [Auto-Tiering 완료] 총 {len(AUTO_TIERS)}개 모델 발견 ===")


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_token_quantification_defaults()
    await discover_and_build_tiers()
    yield


app = FastAPI(title="HeteroLLM Router Framework v0.3.1 (Banner Feedback & Token Quantification)", lifespan=lifespan)


class Message(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    model: Optional[str] = "auto"
    messages: List[Message]
    max_tokens: Optional[int] = Field(
        default=None,
        description="유저가 직접 지정하는 최대 토큰 수 (미지정 시 피드백으로 정량화된 토큰 자동 적용)"
    )
    token_mode: Literal["auto", "concise", "balanced", "detailed"] = Field(
        default="auto",
        description="auto(피드백 학습값), concise(0.7배 간결), balanced(1.0배 기본), detailed(1.5배 상세)"
    )


class FeedbackRequest(BaseModel):
    request_id: str = Field(..., description="/v1/chat/completions 응답의 router_meta.request_id 값")
    satisfied: bool = Field(..., description="배너 클릭: True(👍 좋아요), False(👎 싫어요)")
    reason: Optional[str] = Field(
        default="",
        description="(선택 사항) 비워두어도 되며, 원할 경우 '너무 짧음', '너무 김' 등 한 줄 이유를 적을 수 있습니다."
    )


def parse_korean_feedback_reason(reason_text: Optional[str]) -> dict:
    """
    유저가 이유를 안 적고(빈칸) 그냥 [👎 싫어요]만 눌렀을 때가 95%이므로:
    - 이유 미입력 시 기본값: 토큰 예산 증량(+35%) + 다음 요청 시 상위 티어 모델로 승격!
    - 이유를 적었을 때만 키워드에 맞춰 세밀하게 분기
    """
    text = (reason_text or "").strip().lower()
    if not text:
        return {"is_short": True, "is_long": False, "is_low_qual": True, "is_empty_click": True}

    too_short_kw = [r"짧", r"부족", r"끊", r"짤", r"잘렸", r"더\s*자세", r"길게", r"덜\s*끝", r"생략", r"short"]
    too_long_kw = [r"길어", r"긴", r"장황", r"요약", r"간결", r"줄여", r"핵심만", r"사족", r"long"]
    low_qual_kw = [r"이상", r"틀", r"멍청", r"수준", r"품질", r"엉뚱", r"환각", r"헛소리", r"어색", r"못", r"별로", r"다시", r"quality"]

    is_short = any(re.search(kw, text) for kw in too_short_kw)
    is_long = any(re.search(kw, text) for kw in too_long_kw)
    is_low_qual = any(re.search(kw, text) for kw in low_qual_kw)

    if not (is_short or is_long or is_low_qual):
        is_short = True
        is_low_qual = True

    return {"is_short": is_short, "is_long": is_long, "is_low_qual": is_low_qual, "is_empty_click": False}


def analyze_query_complexity(prompt: str) -> dict:
    start_t = time.perf_counter()
    length = len(prompt)

    heavy_patterns = [
        r"리팩토링", r"refactor", r"데드락", r"deadlock", r"알고리즘", r"아키텍처",
        r"구현", r"코드", r"설계", r"분석", r"증명", r"최적화", r"비동기", r"동시성",
        r"```", r"def ", r"class ", r"function", r"SELECT ", r"복잡도", r"논문"
    ]
    medium_patterns = [
        r"요약", r"번역", r"설명", r"정리", r"작성", r"이메일", r"차이", r"비교",
        r"왜\s", r"어떻게", r"무엇", r"장단점", r"예시", r"방법", r"이유"
    ]
    multi_step_markers = len(re.findall(r"(\?|,|그리고|또한|하지만|만약|경우|첫째|둘째)", prompt))

    heavy_hits = sum(1 for kw in heavy_patterns if re.search(kw, prompt, re.IGNORECASE))
    medium_hits = sum(1 for kw in medium_patterns if re.search(kw, prompt, re.IGNORECASE))

    score = 0.10
    score += min(length / 400.0, 0.30)
    score += heavy_hits * 0.25
    score += medium_hits * 0.18
    score += min(multi_step_markers * 0.05, 0.15)
    score = round(min(score, 1.0), 3)

    if heavy_hits > 0 or score >= 0.70:
        category = "code_reasoning"
    elif medium_hits > 0 or score >= 0.35:
        category = "explanation"
    else:
        category = "short_qa"

    analysis_ms = round((time.perf_counter() - start_t) * 1000, 3)
    return {
        "complexity_score": score,
        "category": category,
        "length": length,
        "analysis_ms": analysis_ms,
    }


async def compute_adaptive_token_budget(category: str, req: ChatRequest, prompt_hash: str) -> tuple[int, int, str]:
    policy = CONFIG["token_policy"]
    cat_cfg = policy["categories"][category]
    style_guide = cat_cfg["style_guide"]

    if req.max_tokens is not None and req.max_tokens > 0:
        target = req.max_tokens
        return target, target, style_guide

    # 1) 특정 질문에 대해 유저가 피드백으로 조정한 개별 토큰 오버라이드가 있는지 먼저 확인!
    prompt_override = await redis_client.get(f"prompt_token_override:{prompt_hash}")
    if prompt_override:
        target = int(float(prompt_override))
    else:
        # 2) 없으면 해당 카테고리의 정량화된 목표 토큰 수 조회
        quant_val = await redis_client.get(f"token_quant:{category}:target")
        target = int(float(quant_val)) if quant_val else cat_cfg["initial_target_tokens"]

    mode_multipliers = {"auto": 1.0, "concise": 0.7, "balanced": 1.0, "detailed": 1.5}
    target = int(target * mode_multipliers.get(req.token_mode, 1.0))
    target = max(policy["min_tokens"], min(target, policy["max_tokens"]))

    hard_limit = min(int(target * policy["safety_buffer_ratio"]), policy["max_tokens"])
    return target, hard_limit, style_guide


async def select_optimal_tier(score: float, prompt_hash: str) -> tuple[dict, int, bool]:
    # 만약 현재 스캔된 티어가 1개뿐이면(그램이 나중에 켜졌을 수 있으므로) 자동 재스캔 시도
    if len(AUTO_TIERS) <= 1:
        await discover_and_build_tiers()

    force_upgrade = await redis_client.get(f"route_upgrade:{prompt_hash}")
    if force_upgrade:
        last_tier = AUTO_TIERS[-1]
        active_q = int(await redis_client.get(f"queue:{last_tier['tier_id']}") or 0)
        return last_tier, active_q, True

    candidates = []
    for t in AUTO_TIERS:
        active_q = int(await redis_client.get(f"queue:{t['tier_id']}") or 0)
        candidates.append((t, active_q))

    for t, active_q in candidates:
        if score <= t["max_complexity"] and active_q < 2:
            return t, active_q, False

    return candidates[-1][0], candidates[-1][1], False


@app.get("/v1/models/tiers")
async def get_auto_tiers():
    if not AUTO_TIERS:
        await discover_and_build_tiers()
    return {"total_tiers": len(AUTO_TIERS), "tiers": AUTO_TIERS}


@app.post("/v1/models/refresh")
async def refresh_tiers():
    await discover_and_build_tiers()
    return {"status": "refreshed", "total_tiers": len(AUTO_TIERS), "tiers": AUTO_TIERS}


@app.get("/v1/tokens/stats")
async def get_token_quantification_stats():
    categories = CONFIG["token_policy"]["categories"]
    stats = {}
    for cat_name, cat_cfg in categories.items():
        curr_target = await redis_client.get(f"token_quant:{cat_name}:target")
        sat_cnt = int(await redis_client.get(f"token_quant:{cat_name}:satisfied_count") or 0)
        unsat_cnt = int(await redis_client.get(f"token_quant:{cat_name}:unsatisfied_count") or 0)
        total = sat_cnt + unsat_cnt
        val = int(float(curr_target or cat_cfg["initial_target_tokens"]))
        stats[cat_name] = {
            "initial_target_tokens": cat_cfg["initial_target_tokens"],
            "quantified_target_tokens": val,
            "hard_limit_with_buffer": int(val * CONFIG["token_policy"]["safety_buffer_ratio"]),
            "satisfied_feedback_count": sat_cnt,
            "unsatisfied_feedback_count": unsat_cnt,
            "satisfaction_rate_percent": round((sat_cnt / total) * 100, 1) if total > 0 else 100.0,
        }
    return {"token_quantification_stats": stats}


@app.post("/v1/feedback")
async def submit_feedback(fb: FeedbackRequest):
    req_raw = await redis_client.get(f"req_log:{fb.request_id}")
    if not req_raw:
        raise HTTPException(status_code=404, detail="해당 request_id 기록을 찾을 수 없습니다.")

    req_info = json.loads(req_raw)
    category = req_info["category"]
    used_tokens = req_info["completion_tokens"]
    applied_target = req_info.get("target_tokens", 120)
    cache_key = req_info["cache_key"]
    prompt_hash = req_info["prompt_hash"]

    policy = CONFIG["token_policy"]
    target_key = f"token_quant:{category}:target"
    curr_target = float(await redis_client.get(target_key) or policy["categories"][category]["initial_target_tokens"])

    if fb.satisfied:
        await redis_client.incr(f"token_quant:{category}:satisfied_count")
        alpha = policy["ema_alpha"]
        # [좋아요 클릭 시] 실제 사용된 토큰 수(used_tokens)를 기준으로 목표 토큰 수를 정량화(수렴)
        sample_base = max(used_tokens, policy["min_tokens"])
        new_target = round((1 - alpha) * curr_target + alpha * sample_base)
        new_target = max(policy["min_tokens"], min(new_target, policy["max_tokens"]))
        await redis_client.set(target_key, new_target)
        await redis_client.setex(f"prompt_token_override:{prompt_hash}", 86400, new_target)
        action_taken = f"[👍 좋아요 반영] '{category}' 카테고리 목표 토큰 정량화 완료 ({int(curr_target)} -> {new_target} 토큰)"
    else:
        await redis_client.incr(f"token_quant:{category}:unsatisfied_count")
        # 1) 불만족 답변 캐시 즉시 삭제
        await redis_client.delete(cache_key)

        parsed = parse_korean_feedback_reason(fb.reason)
        actions = ["기존 캐시 즉시 삭제"]
        base_for_change = max(curr_target, applied_target)
        new_target = int(base_for_change)

        if parsed["is_long"]:
            # '너무 길다'는 이유가 적힌 경우: 토큰 수를 절반(50%) 수준으로 확 줄이고 요약 지시어 활성화!
            new_target = max(int(base_for_change * 0.55), policy["min_tokens"])
            await redis_client.set(target_key, new_target)
            await redis_client.setex(f"prompt_token_override:{prompt_hash}", 86400, new_target)
            await redis_client.setex(f"prompt_style_override:{prompt_hash}", 86400, "이전 답변이 너무 길었습니다. 반드시 1~2문장 이내로 아주 짧고 핵심만 요약해서 답변하세요.")
            actions.append(f"목표 토큰 -45% 대폭 감량 ({int(base_for_change)} -> {new_target} 토큰)")
        elif parsed["is_short"]:
            # 이유 없이 [👎 싫어요]만 눌렀거나 '짧다'고 적은 경우: 토큰 수를 +40% 확 늘리고 상세 답변 지시어 활성화!
            new_target = min(int(base_for_change * 1.40), policy["max_tokens"])
            await redis_client.set(target_key, new_target)
            await redis_client.setex(f"prompt_token_override:{prompt_hash}", 86400, new_target)
            await redis_client.setex(f"prompt_style_override:{prompt_hash}", 86400, "이전 답변이 부족했습니다. 예시와 상세한 설명을 포함하여 훨씬 더 구체적이고 풍부하게 답변하세요.")
            actions.append(f"목표 토큰 +40% 대폭 증량 ({int(base_for_change)} -> {new_target} 토큰)")

        if parsed["is_low_qual"]:
            await redis_client.setex(f"route_upgrade:{prompt_hash}", 86400, "1")
            actions.append("다음 요청 시 최상위 티어 모델로 강제 승격")

        reason_label = "이유 미입력 (기본 싫어요 클릭)" if parsed["is_empty_click"] else fb.reason
        action_taken = f"[👎 싫어요 반영: {reason_label}] " + " + ".join(actions)

    return {
        "status": "feedback_recorded",
        "request_id": fb.request_id,
        "category": category,
        "previous_target_tokens": int(curr_target),
        "updated_target_tokens": int(new_target),
        "action_taken": action_taken,
    }


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest):
    total_start = time.perf_counter()
    user_prompt = req.messages[-1].content.strip()

    normalized = re.sub(r"\s+", " ", user_prompt.lower())
    prompt_hash = hashlib.sha256(normalized.encode()).hexdigest()
    cache_key = f"cache:{prompt_hash}:{req.token_mode}"

    cached_resp = await redis_client.get(cache_key)
    if cached_resp:
        data = json.loads(cached_resp)
        data["router_meta"]["cache_hit"] = True
        data["router_meta"]["total_latency_ms"] = round((time.perf_counter() - total_start) * 1000, 2)
        return data

    analysis = analyze_query_complexity(user_prompt)
    score = analysis["complexity_score"]
    category = analysis["category"]

    target_tokens, hard_limit_tokens, style_guide = await compute_adaptive_token_budget(category, req, prompt_hash)
    custom_style = await redis_client.get(f"prompt_style_override:{prompt_hash}")
    if custom_style:
        style_guide = custom_style

    tier_info, active_q, was_upgraded = await select_optimal_tier(score, prompt_hash)
    tier_id = tier_info["tier_id"]

    outbound_messages = [m.model_dump() for m in req.messages]
    guide_instruction = f"[답변 가이드: 목표 길이 약 {target_tokens}토큰. {style_guide}]"
    if outbound_messages and outbound_messages[0]["role"] == "system":
        outbound_messages[0]["content"] += f"\n{guide_instruction}"
    else:
        outbound_messages.insert(0, {"role": "system", "content": guide_instruction})

    await redis_client.incr(f"queue:{tier_id}")
    fallback_used = False
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            ollama_payload = {
                "model": tier_info["model"],
                "messages": outbound_messages,
                "stream": False,
                "options": {"num_predict": hard_limit_tokens}
            }
            infer_start = time.perf_counter()
            try:
                resp = await client.post(f"{tier_info['base_url']}/api/chat", json=ollama_payload)
                resp.raise_for_status()
                ollama_data = resp.json()
            except Exception:
                fallback_used = True
                tier_info = AUTO_TIERS[0]
                ollama_payload["model"] = tier_info["model"]
                resp = await client.post(f"{tier_info['base_url']}/api/chat", json=ollama_payload)
                ollama_data = resp.json()
            infer_ms = round((time.perf_counter() - infer_start) * 1000, 2)
    finally:
        await redis_client.decr(f"queue:{tier_id}")

    request_id = f"req-{uuid.uuid4().hex[:10]}"
    completion_tokens = ollama_data.get("eval_count", 0)
    prompt_tokens = ollama_data.get("prompt_eval_count", 0)

    result = {
        "id": f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "model": tier_info["model"],
        "choices": [{
            "index": 0,
            "message": ollama_data.get("message", {"role": "assistant", "content": ""}),
            "finish_reason": "stop"
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens
        },
        "router_meta": {
            "request_id": request_id,
            "cache_hit": False,
            "query_category": category,
            "complexity_score": score,
            "routed_tier": tier_info["tier_id"],
            "routed_node_name": tier_info["node_name"],
            "routed_model": tier_info["model"],
            "upgraded_by_feedback": was_upgraded,
            "quantified_target_tokens": target_tokens,
            "applied_hard_limit_tokens": hard_limit_tokens,
            "actual_completion_tokens": completion_tokens,
            "applied_style_guide": style_guide,
            "total_latency_ms": round((time.perf_counter() - total_start) * 1000, 2),
        }
    }

    await redis_client.setex(cache_key, CONFIG["router"]["cache_ttl_seconds"], json.dumps(result, ensure_ascii=False))
    req_log = {
        "category": category,
        "completion_tokens": completion_tokens,
        "target_tokens": target_tokens,
        "cache_key": cache_key,
        "prompt_hash": prompt_hash,
        "routed_tier": tier_info["tier_id"],
    }
    await redis_client.setex(f"req_log:{request_id}", 86400, json.dumps(req_log))
    return result


@app.get("/ui", response_class=HTMLResponse)
async def feedback_banner_demo_ui():
    """유저가 실제로 [👍 좋아요] / [👎 싫어요] 배너를 클릭하고 선택적으로 이유를 적을 수 있는 테스트 UI"""
    return """
<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <title>HeteroLLM 라우터 & 피드백 배너 시연</title>
  <style>
    body { font-family: 'Pretendard', sans-serif; max-width: 820px; margin: 30px auto; background: #0f172a; color: #f8fafc; padding: 0 20px; }
    .card { background: #1e293b; border-radius: 12px; padding: 20px; margin-bottom: 18px; border: 1px solid #334155; }
    input, textarea, button { font-size: 15px; border-radius: 8px; border: 1px solid #475569; padding: 10px 14px; }
    textarea { width: 100%; box-sizing: border-box; background: #0f172a; color: #fff; height: 70px; margin-bottom: 10px; }
    .btn-primary { background: #6366f1; color: white; border: none; cursor: pointer; font-weight: bold; }
    .banner { display: none; background: #0f172a; border: 1px solid #6366f1; border-radius: 10px; padding: 14px; margin-top: 15px; }
    .btn-like { background: #10b981; color: #fff; border: none; cursor: pointer; margin-right: 8px; font-weight: bold; }
    .btn-dislike { background: #ef4444; color: #fff; border: none; cursor: pointer; font-weight: bold; }
    .meta-tag { display: inline-block; background: #334155; padding: 4px 10px; border-radius: 6px; font-size: 13px; margin: 3px; }
    .status-box { margin-top: 10px; color: #38bdf8; font-weight: bold; font-size: 14px; }
  </style>
</head>
<body>
  <h2>🚀 HeteroLLM Router — 토큰 정량화 & 피드백 배너 테스트</h2>
  <div class="card">
    <textarea id="prompt" placeholder="질문을 입력하세요 (예: 클라우드 컴퓨팅이 뭐야?)">클라우드 컴퓨팅이 뭐야?</textarea>
    <button class="btn-primary" onclick="sendChat()">질문 보내기 (Auto Routing)</button>
  </div>

  <div class="card" id="resultCard" style="display:none;">
    <div id="metaBadges"></div>
    <hr style="border-color:#334155; margin: 12px 0;"/>
    <div id="answerText" style="white-space: pre-wrap; line-height: 1.6;"></div>

    <!-- 좋아요 / 싫어요 유도 배너 -->
    <div class="banner" id="feedbackBanner">
      <div style="margin-bottom: 10px; font-weight: bold;">💡 이 답변의 길이와 품질이 만족스러우셨나요? (클릭 시 다음 토큰 수와 라우팅 모델이 실시간 정량화됩니다)</div>
      <input type="text" id="reasonInput" placeholder="(선택사항) 한 줄 이유 입력 — 비워두고 바로 버튼만 눌러도 됩니다!" style="width: 60%; background:#1e293b; color:#fff; margin-right:8px;" />
      <button class="btn-like" onclick="sendFeedback(true)">👍 좋아요</button>
      <button class="btn-dislike" onclick="sendFeedback(false)">👎 싫어요</button>
      <div class="status-box" id="feedbackStatus"></div>
    </div>
  </div>

  <script>
    let currentReqId = "";
    async function sendChat() {
      const prompt = document.getElementById("prompt").value;
      document.getElementById("resultCard").style.display = "block";
      document.getElementById("answerText").innerText = "라우팅 및 추론 중...";
      document.getElementById("feedbackBanner").style.display = "none";
      document.getElementById("feedbackStatus").innerText = "";

      const res = await fetch("/v1/chat/completions", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({model: "auto", messages: [{role: "user", content: prompt}]})
      });
      const data = await res.json();
      const m = data.router_meta;
      currentReqId = m.request_id;

      document.getElementById("metaBadges").innerHTML = `
        <span class="meta-tag">배정 노드: <b>${m.routed_node_name} (${m.routed_model})</b></span>
        <span class="meta-tag">카테고리: <b>${m.query_category}</b></span>
        <span class="meta-tag">목표 토큰: <b>${m.quantified_target_tokens}</b> (최대 ${m.applied_hard_limit_tokens})</span>
        <span class="meta-tag">실제 생성 토큰: <b>${m.actual_completion_tokens}</b></span>
        <span class="meta-tag">캐시 히트: <b>${m.cache_hit}</b></span>
        <span class="meta-tag">피드백 승격 여부: <b>${m.upgraded_by_feedback}</b></span>
      `;
      document.getElementById("answerText").innerText = data.choices[0].message.content;
      document.getElementById("feedbackBanner").style.display = "block";
    }

    async function sendFeedback(satisfied) {
      const reason = document.getElementById("reasonInput").value;
      const res = await fetch("/v1/feedback", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({request_id: currentReqId, satisfied: satisfied, reason: reason})
      });
      const data = await res.json();
      document.getElementById("feedbackStatus").innerText = "✅ " + data.action_taken + " 👉 이제 위에 [질문 보내기]를 다시 눌러 변화를 확인해보세요!";
    }
  </script>
</body>
</html>
"""
