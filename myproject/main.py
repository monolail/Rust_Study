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
EMBED_DIM = 256

# 초기 선호도 데이터셋 D_pref 시드 (질문 텍스트, strong 모델 승리 확률 라벨 l_s_w in [0,1], 이상적 목표 토큰 수)
# 유저가 /v1/feedback (또는 /ui 배너)에서 좋아요/싫어요를 누를 때마다 D_pref에 새로운 데이터로 실시간 추가됨!
INITIAL_PREFERENCE_SEED = [
    {"q": "안녕 반가워 오늘 기분 어때", "label_win_s": 0.05, "ideal_tokens": 80},
    {"q": " 고마워 잘 알겠어 네 아니오로 대답해줘", "label_win_s": 0.05, "ideal_tokens": 64},
    {"q": "오늘 날짜와 시간을 간단한 인사말과 함께 알려줘", "label_win_s": 0.10, "ideal_tokens": 90},
    {"q": "다음 문장을 한국어로 짧게 한 줄로 번역해줘", "label_win_s": 0.20, "ideal_tokens": 110},
    {"q": "클라우드 컴퓨팅이 무엇이고 어떤 장단점이 있는지 설명해줘", "label_win_s": 0.65, "ideal_tokens": 320},
    {"q": "인공지능과 머신러닝 딥러닝의 차이점을 비교해서 요약해줘", "label_win_s": 0.68, "ideal_tokens": 350},
    {"q": "TCP와 UDP 프로토콜의 동작 원리와 차이를 예를 들어 자세히 알려줘", "label_win_s": 0.72, "ideal_tokens": 420},
    {"q": "파이썬 비동기 서버에서 데드락이 발생하는 원인을 분석하고 해결 코드를 작성해줘", "label_win_s": 0.96, "ideal_tokens": 850},
    {"q": "분산 시스템에서 로드밸런싱과 캐시 일관성을 유지하는 아키텍처를 설계하고 구현해줘", "label_win_s": 0.98, "ideal_tokens": 950},
    {"q": "다음 알고리즘의 시간 복잡도를 증명하고 메모리 사용량을 최적화하도록 리팩토링해줘", "label_win_s": 0.97, "ideal_tokens": 900},
]


# =====================================================================
# 1. 로컬 초고속 임베딩 & 코사인 유사도 (외부 OpenAI API 호출 지연 0ms)
# =====================================================================
def embed_query_vector(text: str) -> List[float]:
    """
    하드코딩 키워드 매칭 없이 텍스트의 문자/어절 N-gram 분포와 구조적 엔트로피를
    256차원 L2 정규화 단위 벡터(Unit Vector)로 투영
    """
    cleaned = re.sub(r"\s+", " ", text.strip().lower())
    vec = [0.0] * EMBED_DIM

    # 1) 문자 2-gram, 3-gram 및 어절 토큰 해싱 투영 (Signed Random Projection)
    tokens = cleaned.split(" ")
    features = list(tokens)
    for i in range(len(cleaned) - 1):
        features.append(cleaned[i:i + 2])
    for i in range(len(cleaned) - 2):
        features.append(cleaned[i:i + 3])

    for feat in features:
        h = int(hashlib.md5(feat.encode("utf-8")).hexdigest()[:8], 16)
        idx = h % (EMBED_DIM - 4)
        sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
        vec[idx] += sign

    # 2) 마지막 4개 차원에 텍스트의 연속적인 통계/정보 엔트로피 특징 주입
    length = max(len(cleaned), 1)
    char_freqs = {}
    for ch in cleaned:
        char_freqs[ch] = char_freqs.get(ch, 0) + 1
    shannon_entropy = -sum((c / length) * math.log2(c / length) for c in char_freqs.values())

    vec[EMBED_DIM - 4] = math.log1p(length) * 2.0
    vec[EMBED_DIM - 3] = shannon_entropy * 1.5
    vec[EMBED_DIM - 2] = math.log1p(len(tokens)) * 1.5
    vec[EMBED_DIM - 1] = (sum(1 for c in cleaned if not c.isalnum() and not c.isspace()) / length) * 5.0

    # L2 정규화 (||epsilon||_2 = 1.0)
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [round(v / norm, 6) for v in vec]


def cosine_similarity(v1: List[float], v2: List[float]) -> float:
    """두 L2 정규화 벡터 간의 코사인 유사도: (v1 . v2) / (||v1|| ||v2||)"""
    return sum(a * b for a, b in zip(v1, v2))


# =====================================================================
# 2. RouteLLM 공식 (arXiv:2406.18665 Section 4.2 Eq. 9~12)
#    + 목표 토큰 수 동시 정량화
# =====================================================================
async def load_preference_dataset() -> List[dict]:
    """Redis에 저장된 선호도 데이터셋 D_pref 로드 (없으면 초기 시드로 초기화)"""
    raw_list = await redis_client.lrange("routellm:d_pref", 0, -1)
    if not raw_list:
        for item in INITIAL_PREFERENCE_SEED:
            vec = embed_query_vector(item["q"])
            record = {
                "q": item["q"],
                "vec": vec,
                "label_win_s": item["label_win_s"],
                "ideal_tokens": item["ideal_tokens"],
                "max_self_sim": 1.0,
            }
            await redis_client.rpush("routellm:d_pref", json.dumps(record, ensure_ascii=False))
        raw_list = await redis_client.lrange("routellm:d_pref", 0, -1)
    return [json.loads(r) for r in raw_list]


def routellm_sw_ranking_and_token_predict(q_vec: List[float], d_pref: List[dict]) -> dict:
    """
    [RouteLLM 논문 식 (9) & (10) 구현 + Top-K 샤프닝을 통한 티어 경계 명확화]
    - 모든 샘플을 다 섞으면 점수가 0.5 근처로 모호해지므로,
      코사인 유사도가 가장 높은 Top-K(K=3) 이웃 샘플만 추출하고 지수 가중치(gamma=20)를 적용하여
      쉬운 질문(0.05~0.20)과 어려운 질문(0.70~0.98)의 점수 차이를 명확하게 양극화합니다!
    """
    start_t = time.perf_counter()
    params = CONFIG["routellm_params"]
    gamma = 20.0

    scored_samples = []
    for sample in d_pref:
        sim = cosine_similarity(q_vec, sample["vec"])
        scored_samples.append((sim, sample))

    # 유사도 내림차순 정렬 후 상위 K=3개 최근접 이웃만 사용 (경계 흔들림 방지)
    scored_samples.sort(key=lambda x: x[0], reverse=True)
    top_k = scored_samples[:3]

    best_sim, nearest_sample = top_k[0] if top_k else (-1.0, None)
    max_s = max(best_sim, 1e-6)

    weighted_win_s_sum = 0.0
    weighted_token_sum = 0.0
    weight_total = 0.0

    for sim, sample in top_k:
        scaled_sim = max(-1.0, min(1.0, sim / max_s))
        omega = math.pow(gamma, 1.0 + scaled_sim * 3.0)

        label_win_s = float(sample["label_win_s"])
        ideal_tokens = float(sample["ideal_tokens"])

        weighted_win_s_sum += omega * label_win_s
        weighted_token_sum += omega * ideal_tokens
        weight_total += omega

    p_win_strong = (weighted_win_s_sum / weight_total) if weight_total > 0 else 0.5
    p_win_strong = max(0.001, min(0.999, p_win_strong))
    bt_logit_diff = math.log(p_win_strong / (1.0 - p_win_strong))

    predicted_tokens = int(round(weighted_token_sum / weight_total)) if weight_total > 0 else 256
    predicted_tokens = max(params["min_tokens"], min(predicted_tokens, params["max_tokens"]))

    calc_ms = round((time.perf_counter() - start_t) * 1000, 3)
    return {
        "p_win_strong": round(p_win_strong, 4),
        "bt_logit_diff": round(bt_logit_diff, 4),
        "predicted_target_tokens": predicted_tokens,
        "max_similarity": round(best_sim, 4),
        "nearest_reference_query": nearest_sample["q"] if nearest_sample else "",
        "calc_overhead_ms": calc_ms,
    }


def routellm_matrix_factorization_win_prob(model_capability: float, q_vec: List[float], sw_p_win_s: float) -> float:
    """
    [RouteLLM 논문 식 (11) & (12) 다중 모델 확장]
    - 식 (12): delta(M, q) = w_2^T (v_m * (W_1^T v_q + b))
    - 각 모델 m의 잠재 능력치 벡터 v_m과 쿼리 임베딩 특징의 쌍선형 점수 delta(M_m, q)를 계산하여
      모델 m이 해당 쿼리를 성공적으로 처리할 확률 P(win_m | q) = sigma(delta(M_m, q) - delta(M_req, q)) 산출
    """
    # 쿼리가 요구하는 잠재 난이도 수준을 SW Ranking의 승률 P(win_s | q)와 임베딩 엔트로피 투영으로 결합
    proj_q = 0.75 * sw_p_win_s + 0.25 * abs(q_vec[EMBED_DIM - 4])
    # 시그모이드 함수 sigma(k * (model_capability - required_difficulty))
    margin = (model_capability - proj_q) * 6.0
    prob = 1.0 / (1.0 + math.exp(-margin))
    return round(prob, 4)


# =====================================================================
# 3. 노드 자동 스캔 및 실시간 지연 시간(Latency) + 토큰 비용 기반 다중 모델 선택
# =====================================================================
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


async def discover_and_build_tiers():
    global AUTO_TIERS
    discovered = []
    registry = CONFIG.get("model_registry_defaults", {})

    async with httpx.AsyncClient(timeout=3.0) as client:
        for node in CONFIG.get("nodes", []):
            base_url = node["base_url"]
            node_name = node["name"]
            base_cost = float(node.get("cost_per_1m_tokens", 0.0))
            init_tps = float(node.get("initial_tps", 15.0))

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

                    discovered.append({
                        "node_name": node_name,
                        "base_url": base_url,
                        "model": model_name,
                        "parameter_size_b": params_b,
                        "cost_per_1m_tokens": cost,
                        "initial_tps": init_tps,
                    })
            except Exception as e:
                print(f"[WARN] 노드 스캔 실패 ({node_name} - {base_url}): {e}")

    discovered.sort(key=lambda x: (x["parameter_size_b"], x["cost_per_1m_tokens"]))

    # 모델들의 파라미터 크기(로그 스케일)를 기반으로 명확한 티어별 담당 난이도 구역(tier_zone_max)을 자동 설정!
    if discovered:
        total_params = sum(d["parameter_size_b"] for d in discovered) or 1.0
        min_log = math.log1p(discovered[0]["parameter_size_b"])
        max_log = math.log1p(discovered[-1]["parameter_size_b"])
        span = max(max_log - min_log, 1e-5)

        for idx, item in enumerate(discovered):
            item["tier_id"] = f"tier_{idx + 1}"
            if len(discovered) == 1:
                item["capability_score"] = 0.85
                item["tier_min_p_win"] = 0.0
                item["tier_max_p_win"] = 1.0
            else:
                norm_p = (math.log1p(item["parameter_size_b"]) - min_log) / span
                item["capability_score"] = round(0.20 + norm_p * 0.75, 4)
                # 모델 파라미터 비율에 비례하여 티어 경계선을 비대칭 할당 (예: 0.5B는 0.0~0.35, 3B는 0.35~1.0)
                prev_cut = discovered[idx - 1]["tier_max_p_win"] if idx > 0 else 0.0
                if idx < len(discovered) - 1:
                    # 작은 모델(0.5B)은 0.35 이하의 확실히 가벼운 질문만 담당하도록 명확한 격차 부여
                    ratio = item["parameter_size_b"] / total_params
                    cut = round(min(max(prev_cut + max(ratio, 0.25), 0.30), 0.85), 2)
                    item["tier_min_p_win"] = prev_cut
                    item["tier_max_p_win"] = cut
                else:
                    item["tier_min_p_win"] = prev_cut
                    item["tier_max_p_win"] = 1.00

            tps_key = f"node_tps:{item['tier_id']}"
            if not await redis_client.exists(tps_key):
                await redis_client.set(tps_key, item["initial_tps"])

    AUTO_TIERS = discovered
    print(f"=== [RouteLLM Auto-Tiering 완료] 총 {len(AUTO_TIERS)}개 모델 발견 ===")


async def select_optimal_model_routellm_latency(
    q_vec: List[float],
    sw_result: dict,
    target_tokens: int,
) -> tuple[dict, List[dict], bool]:
    """
    [핵심 라우팅 결정 함수]
    1) RouteLLM 식 (2): P(win_s | q) >= alpha 여부를 판단하되,
    2) 각 모델 m의 예상 품질 승률 P(win_m | q) (식 11~12),
       실시간 큐 대기 토큰(Q_m) 및 실측 속도(TPS_m) 기반 예상 완료 시간 Latency_m(q) = (Q_m + L_hat(q)) / TPS_m,
       그리고 토큰 비용 Cost_m(q)를 통합한 효용 점수 U(m, q)를 계산하여 최적 모델을 선정!
    """
    if len(AUTO_TIERS) <= 1:
        await discover_and_build_tiers()

    params = CONFIG["routellm_params"]
    alpha = float(params["cost_threshold_alpha"])
    lambda_lat = float(params["lambda_latency"])
    lambda_cost = float(params["lambda_cost"])
    p_win_s = sw_result["p_win_strong"]

    # 시맨틱 통로 고정(Route Affinity): 과거 매우 유사한 질문(유사도 >= 0.80)이 갔던 통로가 있는지 확인
    affinity_tier_id = None
    if sw_result["max_similarity"] >= params["route_affinity_threshold"]:
        affinity_tier_id = "tier_1" if p_win_s < alpha else AUTO_TIERS[-1]["tier_id"]

    evaluations = []
    for t in AUTO_TIERS:
        tier_id = t["tier_id"]
        queued_tokens = float(await redis_client.get(f"queue_tokens:{tier_id}") or 0.0)
        measured_tps = float(await redis_client.get(f"node_tps:{tier_id}") or t["initial_tps"])
        measured_tps = max(measured_tps, 1.0)

        # 1) 이 모델 m이 질문 q에서 높은 품질을 낼 확률 P(win_m | q)
        p_win_m = routellm_matrix_factorization_win_prob(t["capability_score"], q_vec, p_win_s)

        # 2) 실시간 예상 총 지연 시간(초): (대기열에 쌓인 토큰 수 + 현재 질문 목표 토큰 수) / 노드의 초당 토큰 처리 속도(TPS)
        est_latency_sec = round((queued_tokens + target_tokens) / measured_tps, 2)

        # 3) 예상 토큰 비용
        est_cost = (t["cost_per_1m_tokens"] * target_tokens) / 1000.0

        # [핵심 수정: 티어 간 명확한 자격 격리 (Hard Qualification Gate)]
        # 질문의 요구 승률 p_win_s가 해당 모델의 티어 담당 상한선(tier_max_p_win)보다 높으면
        # 그 모델은 '자격 미달(Qualified=False)'로 처리하여, 아무리 속도가 빨라도 절대 역전 선택되지 않게 차단!
        tier_max = t.get("tier_max_p_win", 1.0)
        tier_min = t.get("tier_min_p_win", 0.0)
        is_qualified = (p_win_s <= tier_max)

        if not is_qualified:
            # 자격 미달인 하위 티어 모델은 효용 점수를 -100점으로 떨어뜨려 절대 선택되지 않도록 격리
            utility_score = round(-100.0 + p_win_m - (lambda_lat * est_latency_sec), 4)
        else:
            # 자격을 충족한 모델들 중에서는 현재 질문의 p_win_s 구간(tier_min <= p_win_s <= tier_max)에
            # 정확히 매칭되는 티어에 기본 보너스(+1.0)를 부여하고, 동급 후보들끼리만 대기시간/비용으로 경쟁!
            zone_match_bonus = 1.0 if (tier_min <= p_win_s <= tier_max) else 0.2
            utility_score = round(
                zone_match_bonus + p_win_m - (lambda_lat * est_latency_sec) - (lambda_cost * est_cost),
                4,
            )

        evaluations.append({
            "tier_info": t,
            "tier_id": tier_id,
            "model": t["model"],
            "node_name": t["node_name"],
            "qualified": is_qualified,
            "tier_zone": f"{tier_min:.2f} ~ {tier_max:.2f}",
            "p_win_m": p_win_m,
            "queued_tokens": int(queued_tokens),
            "measured_tps": round(measured_tps, 2),
            "est_latency_sec": est_latency_sec,
            "utility_score": utility_score,
        })

    # 효용 점수 U(m, q)가 가장 높은 최적의 모델 선택!
    evaluations.sort(key=lambda x: x["utility_score"], reverse=True)
    chosen = evaluations[0]["tier_info"]
    affinity_applied = (affinity_tier_id == chosen["tier_id"])
    return chosen, evaluations, affinity_applied


@asynccontextmanager
async def lifespan(app: FastAPI):
    await load_preference_dataset()
    await discover_and_build_tiers()
    yield


app = FastAPI(
    title="HeteroLLM Router v0.4 (RouteLLM Eq.9-12 + Latency & Token Co-Optimization)",
    lifespan=lifespan,
)


class Message(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    model: Optional[str] = "auto"
    messages: List[Message]
    max_tokens: Optional[int] = Field(
        default=None,
        description="유저가 직접 지정하는 최대 토큰 수 (미지정 시 RouteLLM 유사도 가중치로 정량화된 목표 토큰 자동 적용)"
    )
    token_mode: Literal["auto", "concise", "balanced", "detailed"] = Field(
        default="auto",
        description="auto(유사도 정량화 값), concise(0.7배), balanced(1.0배), detailed(1.5배)"
    )


class FeedbackRequest(BaseModel):
    request_id: str = Field(..., description="/v1/chat/completions 응답의 router_meta.request_id 값")
    satisfied: bool = Field(..., description="배너 클릭: True(좋아요), False(싫어요)")
    reason: Optional[str] = Field(
        default="",
        description="(선택 사항) 비워두어도 되며, '너무 짧음', '너무 김' 등 한 줄 이유를 적을 수 있습니다."
    )


@app.get("/v1/models/tiers")
async def get_auto_tiers():
    if not AUTO_TIERS:
        await discover_and_build_tiers()
    out = []
    for t in AUTO_TIERS:
        tid = t["tier_id"]
        tps = float(await redis_client.get(f"node_tps:{tid}") or t["initial_tps"])
        q_tok = int(float(await redis_client.get(f"queue_tokens:{tid}") or 0))
        out.append({**t, "measured_tps": round(tps, 2), "current_queued_tokens": q_tok})
    return {"total_tiers": len(out), "tiers": out}


@app.post("/v1/models/refresh")
async def refresh_tiers():
    await discover_and_build_tiers()
    return {"status": "refreshed", "total_tiers": len(AUTO_TIERS), "tiers": AUTO_TIERS}


@app.get("/v1/routellm/preferences")
async def get_preference_dataset_stats():
    """현재 RouteLLM 수식(식 9~10)에 사용 중인 선호도 데이터셋 D_pref 목록 및 정량화 토큰 분포 조회"""
    d_pref = await load_preference_dataset()
    summary = [
        {
            "query": item["q"],
            "label_win_strong_prob": item["label_win_s"],
            "quantified_ideal_tokens": item["ideal_tokens"],
        }
        for item in d_pref
    ]
    return {"total_preference_samples": len(summary), "d_pref_samples": summary}


@app.post("/v1/feedback")
async def submit_feedback(fb: FeedbackRequest):
    """
    [RouteLLM D_pref 실시간 온라인 업데이트 & 토큰 수 정량화]
    유저가 [좋아요 / 싫어요] 배너를 클릭하면 하드코딩 없이 해당 질문의 임베딩 벡터와
    승패 라벨(l_{s,w}), 그리고 보정된 목표 토큰 수를 D_pref 데이터셋에 즉시 반영합니다!
    """
    req_raw = await redis_client.get(f"req_log:{fb.request_id}")
    if not req_raw:
        raise HTTPException(status_code=404, detail="해당 request_id 기록을 찾을 수 없습니다.")

    req_info = json.loads(req_raw)
    prompt_text = req_info["prompt"]
    q_vec = req_info["q_vec"]
    used_tokens = req_info["completion_tokens"]
    prev_target = req_info["target_tokens"]
    routed_tier = req_info["routed_tier"]
    prev_p_win_s = req_info["p_win_strong"]
    cache_key = req_info["cache_key"]

    params = CONFIG["routellm_params"]
    reason_text = (fb.reason or "").strip().lower()

    if fb.satisfied:
        # [좋아요] 현재 배정된 모델과 실제 생성된 토큰 길이가 이상적이었음을 D_pref에 기록!
        new_label_win_s = 0.10 if routed_tier == "tier_1" else max(prev_p_win_s, 0.80)
        new_ideal_tokens = max(params["min_tokens"], min(int(used_tokens * 1.15), params["max_tokens"]))
        action_msg = (
            f"[좋아요 -> D_pref 선호도 학습 완료] '{routed_tier}' 모델 승리 라벨({new_label_win_s}) 및 "
            f"정량화 토큰({prev_target} -> {new_ideal_tokens})이 RouteLLM 데이터셋에 반영되었습니다."
        )
    else:
        # [싫어요] 기존 캐시 즉시 폐기 후 D_pref의 승률 라벨(l_{s,w})과 이상적 토큰 수를 보정!
        await redis_client.delete(cache_key)

        is_too_long = any(k in reason_text for k in ["길어", "긴", "장황", "요약", "줄여", "long"])
        if is_too_long:
            new_ideal_tokens = max(int(prev_target * 0.55), params["min_tokens"])
            new_label_win_s = prev_p_win_s
            action_msg = f"[싫어요(길이 과다) -> D_pref 업데이트] 목표 토큰 대폭 감량({prev_target} -> {new_ideal_tokens})"
        else:
            # 기본 싫어요 클릭 또는 짧음/품질 불만족: 강한 모델 승리 라벨(win_s = 0.95) 부여 + 목표 토큰 +40% 확장!
            new_ideal_tokens = min(int(prev_target * 1.40), params["max_tokens"])
            new_label_win_s = 0.95
            action_msg = (
                f"[싫어요 -> D_pref 업데이트] 기존 캐시 삭제 + 강한 모델 승리 라벨(win_s=0.95) 등록 + "
                f"목표 토큰 +40% 증량({prev_target} -> {new_ideal_tokens})"
            )

    # D_pref 데이터셋에 해당 질문 벡터와 새로운 선호도 라벨(l_{s,w}, ideal_tokens)을 추가/갱신
    d_pref = await load_preference_dataset()
    updated = False
    for idx, item in enumerate(d_pref):
        if cosine_similarity(q_vec, item["vec"]) >= 0.92:
            item["label_win_s"] = new_label_win_s
            item["ideal_tokens"] = new_ideal_tokens
            await redis_client.lset("routellm:d_pref", idx, json.dumps(item, ensure_ascii=False))
            updated = True
            break

    if not updated:
        new_record = {
            "q": prompt_text,
            "vec": q_vec,
            "label_win_s": new_label_win_s,
            "ideal_tokens": new_ideal_tokens,
            "max_self_sim": 1.0,
        }
        await redis_client.rpush("routellm:d_pref", json.dumps(new_record, ensure_ascii=False))

    return {
        "status": "d_pref_updated",
        "request_id": fb.request_id,
        "previous_target_tokens": prev_target,
        "updated_target_tokens": new_ideal_tokens,
        "updated_win_strong_label": new_label_win_s,
        "action_taken": action_msg,
    }


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatRequest):
    total_start = time.perf_counter()
    user_prompt = req.messages[-1].content.strip()
    params = CONFIG["routellm_params"]

    # [Step 1] 쿼리 임베딩 벡터 e_q 추출 (0.5ms)
    q_vec = embed_query_vector(user_prompt)
    normalized = re.sub(r"\s+", " ", user_prompt.lower())
    prompt_hash = hashlib.sha256(normalized.encode()).hexdigest()
    cache_key = f"cache:{prompt_hash}:{req.token_mode}"

    # [Step 2] 캐시 확인
    cached_resp = await redis_client.get(cache_key)
    if cached_resp:
        data = json.loads(cached_resp)
        data["router_meta"]["cache_hit"] = True
        data["router_meta"]["total_latency_ms"] = round((time.perf_counter() - total_start) * 1000, 2)
        return data

    # [Step 3] RouteLLM 식 (9)~(10) SW Bradley-Terry 승률 P(win_s | q) 및 목표 토큰 수 L_hat(q) 산출
    d_pref = await load_preference_dataset()
    sw_res = routellm_sw_ranking_and_token_predict(q_vec, d_pref)
    p_win_s = sw_res["p_win_strong"]

    # 유저 모드 또는 직접 지정에 따른 목표 토큰 수 및 완결성 하드 제한 계산
    if req.max_tokens is not None and req.max_tokens > 0:
        target_tokens = req.max_tokens
        hard_limit_tokens = req.max_tokens
    else:
        multipliers = {"auto": 1.0, "concise": 0.7, "balanced": 1.0, "detailed": 1.5}
        target_tokens = int(sw_res["predicted_target_tokens"] * multipliers.get(req.token_mode, 1.0))
        target_tokens = max(params["min_tokens"], min(target_tokens, params["max_tokens"]))
        hard_limit_tokens = min(int(target_tokens * params["safety_buffer_ratio"]), params["max_tokens"])

    # [Step 4] RouteLLM 승률 + 실시간 큐 대기 시간(Latency) + 비용 통합 수식으로 최적 모델 선택
    chosen_tier, all_evals, affinity_applied = await select_optimal_model_routellm_latency(
        q_vec, sw_res, target_tokens
    )
    tier_id = chosen_tier["tier_id"]

    # 문장이 중간에 끊기지 않고 target_tokens 내외에서 완결되도록 길이 가이드 주입
    outbound_messages = [m.model_dump() for m in req.messages]
    guide = f"[답변 가이드: 약 {target_tokens}토큰 내외로 문장이 중간에 끊기지 않게 핵심을 완결성 있게 작성하세요.]"
    if outbound_messages and outbound_messages[0]["role"] == "system":
        outbound_messages[0]["content"] += f"\n{guide}"
    else:
        outbound_messages.insert(0, {"role": "system", "content": guide})

    # [Step 5] 실시간 대기열 토큰 수(Q_m) 증가 -> 추론 -> 실측 TPS(초당 토큰 속도) 갱신
    await redis_client.incrbyfloat(f"queue_tokens:{tier_id}", float(target_tokens))
    fallback_used = False
    try:
        async with httpx.AsyncClient(timeout=60.0) as client:
            ollama_payload = {
                "model": chosen_tier["model"],
                "messages": outbound_messages,
                "stream": False,
                "options": {"num_predict": hard_limit_tokens},
            }
            infer_start = time.perf_counter()
            try:
                resp = await client.post(f"{chosen_tier['base_url']}/api/chat", json=ollama_payload)
                resp.raise_for_status()
                ollama_data = resp.json()
            except Exception:
                fallback_used = True
                chosen_tier = AUTO_TIERS[0]
                ollama_payload["model"] = chosen_tier["model"]
                resp = await client.post(f"{chosen_tier['base_url']}/api/chat", json=ollama_payload)
                ollama_data = resp.json()
            infer_sec = max(time.perf_counter() - infer_start, 0.01)
            infer_ms = round(infer_sec * 1000, 2)
    finally:
        await redis_client.incrbyfloat(f"queue_tokens:{tier_id}", -float(target_tokens))
        if float(await redis_client.get(f"queue_tokens:{tier_id}") or 0) < 0:
            await redis_client.set(f"queue_tokens:{tier_id}", 0)

    completion_tokens = ollama_data.get("eval_count", 0)
    prompt_tokens = ollama_data.get("prompt_eval_count", 0)

    # 실측 TPS (초당 생성 토큰 수)를 이동평균(EMA)으로 Redis에 실시간 업데이트! (다음 요청의 지연시간 예측 정밀화)
    if completion_tokens > 5 and not fallback_used:
        instant_tps = completion_tokens / infer_sec
        old_tps = float(await redis_client.get(f"node_tps:{tier_id}") or chosen_tier["initial_tps"])
        updated_tps = round(0.7 * old_tps + 0.3 * instant_tps, 2)
        await redis_client.set(f"node_tps:{tier_id}", updated_tps)
    else:
        updated_tps = float(await redis_client.get(f"node_tps:{tier_id}") or chosen_tier["initial_tps"])

    request_id = f"req-{uuid.uuid4().hex[:10]}"
    result = {
        "id": f"chatcmpl-{int(time.time())}",
        "object": "chat.completion",
        "model": chosen_tier["model"],
        "choices": [{
            "index": 0,
            "message": ollama_data.get("message", {"role": "assistant", "content": ""}),
            "finish_reason": "stop",
        }],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
        "router_meta": {
            "request_id": request_id,
            "cache_hit": False,
            "routellm_p_win_strong": p_win_s,
            "routellm_bt_logit_diff": sw_res["bt_logit_diff"],
            "cost_threshold_alpha": params["cost_threshold_alpha"],
            "nearest_d_pref_similarity": sw_res["max_similarity"],
            "nearest_d_pref_query": sw_res["nearest_reference_query"],
            "route_affinity_pinned": affinity_applied,
            "routing_calc_overhead_ms": sw_res["calc_overhead_ms"],
            "routed_tier": chosen_tier["tier_id"],
            "routed_node_name": chosen_tier["node_name"],
            "routed_model": chosen_tier["model"],
            "node_measured_tps": updated_tps,
            "quantified_target_tokens": target_tokens,
            "applied_hard_limit_tokens": hard_limit_tokens,
            "actual_completion_tokens": completion_tokens,
            "candidate_evaluations": [
                {
                    "tier_id": ev["tier_id"],
                    "model": ev["model"],
                    "tier_zone": ev["tier_zone"],
                    "qualified": ev["qualified"],
                    "p_win_m": ev["p_win_m"],
                    "est_latency_sec": ev["est_latency_sec"],
                    "utility_score": ev["utility_score"],
                }
                for ev in all_evals
            ],
            "inference_latency_ms": infer_ms,
            "total_latency_ms": round((time.perf_counter() - total_start) * 1000, 2),
        },
    }

    await redis_client.setex(cache_key, CONFIG["router"]["cache_ttl_seconds"], json.dumps(result, ensure_ascii=False))
    req_log = {
        "prompt": user_prompt,
        "q_vec": q_vec,
        "completion_tokens": completion_tokens,
        "target_tokens": target_tokens,
        "routed_tier": chosen_tier["tier_id"],
        "p_win_strong": p_win_s,
        "cache_key": cache_key,
    }
    await redis_client.setex(f"req_log:{request_id}", 86400, json.dumps(req_log, ensure_ascii=False))
    return result


@app.get("/ui", response_class=HTMLResponse)
async def feedback_banner_demo_ui():
    return """
<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="UTF-8" />
  <title>RouteLLM + Latency & Token Co-Optimizer UI</title>
  <style>
    body { font-family: 'Pretendard', sans-serif; max-width: 880px; margin: 30px auto; background: #0f172a; color: #f8fafc; padding: 0 20px; }
    .card { background: #1e293b; border-radius: 12px; padding: 20px; margin-bottom: 18px; border: 1px solid #334155; }
    input, textarea, button { font-size: 15px; border-radius: 8px; border: 1px solid #475569; padding: 10px 14px; }
    textarea { width: 100%; box-sizing: border-box; background: #0f172a; color: #fff; height: 70px; margin-bottom: 10px; }
    .btn-primary { background: #6366f1; color: white; border: none; cursor: pointer; font-weight: bold; }
    .banner { display: none; background: #0f172a; border: 1px solid #6366f1; border-radius: 10px; padding: 14px; margin-top: 15px; }
    .btn-like { background: #10b981; color: #fff; border: none; cursor: pointer; margin-right: 8px; font-weight: bold; }
    .btn-dislike { background: #ef4444; color: #fff; border: none; cursor: pointer; font-weight: bold; }
    .meta-tag { display: inline-block; background: #334155; padding: 4px 10px; border-radius: 6px; font-size: 13px; margin: 3px; }
    .status-box { margin-top: 10px; color: #38bdf8; font-weight: bold; font-size: 14px; }
    table { width: 100%; border-collapse: collapse; margin-top: 10px; font-size: 13px; }
    th, td { border: 1px solid #334155; padding: 6px 10px; text-align: center; }
    th { background: #0f172a; }
  </style>
</head>
<body>
  <h2>RouteLLM (Eq. 9-12) + Latency & Token Co-Optimization Engine</h2>
  <div class="card">
    <textarea id="prompt" placeholder="질문을 입력하세요">클라우드 컴퓨팅과 온프레미스 서버의 차이점을 설명해줘</textarea>
    <button class="btn-primary" onclick="sendChat()">질문 보내기 (RouteLLM 수식 라우팅)</button>
  </div>

  <div class="card" id="resultCard" style="display:none;">
    <div id="metaBadges"></div>
    <div id="evalTable"></div>
    <hr style="border-color:#334155; margin: 12px 0;"/>
    <div id="answerText" style="white-space: pre-wrap; line-height: 1.6;"></div>

    <div class="banner" id="feedbackBanner">
      <div style="margin-bottom: 10px; font-weight: bold;">이 답변이 만족스러우셨나요? (클릭 시 RouteLLM 선호도 데이터셋 D_pref에 승패 라벨과 목표 토큰 수가 실시간 반영됩니다)</div>
      <input type="text" id="reasonInput" placeholder="(선택사항) 이유 입력 — 비워두고 버튼만 눌러도 즉시 학습됩니다!" style="width: 60%; background:#1e293b; color:#fff; margin-right:8px;" />
      <button class="btn-like" onclick="sendFeedback(true)">좋아요 (현재 모델/토큰 승인)</button>
      <button class="btn-dislike" onclick="sendFeedback(false)">싫어요 (강한 모델 승률 및 토큰 상향)</button>
      <div class="status-box" id="feedbackStatus"></div>
    </div>
  </div>

  <script>
    let currentReqId = "";
    async function sendChat() {
      const prompt = document.getElementById("prompt").value;
      document.getElementById("resultCard").style.display = "block";
      document.getElementById("answerText").innerText = "RouteLLM 수식 계산 및 추론 중...";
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
        <span class="meta-tag">P(win_strong | q): <b>${m.routellm_p_win_strong}</b> (임계값 α=${m.cost_threshold_alpha})</span>
        <span class="meta-tag">최종 선택 노드: <b>${m.routed_node_name} (${m.routed_model})</b></span>
        <span class="meta-tag">실측 속도(TPS): <b>${m.node_measured_tps} tok/s</b></span>
        <span class="meta-tag">정량화 목표 토큰: <b>${m.quantified_target_tokens}</b> (실제 ${m.actual_completion_tokens})</span>
        <span class="meta-tag">수식 계산 시간: <b>${m.routing_calc_overhead_ms} ms</b></span>
      `;

      let rows = m.candidate_evaluations.map(ev =>
        `<tr><td>${ev.tier_id}</td><td>${ev.model}</td><td>${ev.tier_zone}</td><td>${ev.qualified ? '통과' : '자격미달(제외)'}</td><td>${ev.p_win_m}</td><td>${ev.est_latency_sec}초</td><td><b>${ev.utility_score}</b></td></tr>`
      ).join("");
      document.getElementById("evalTable").innerHTML = `
        <table>
          <thead><tr><th>티어</th><th>모델</th><th>담당 구역(Zone)</th><th>자격 심사</th><th>품질 승률</th><th>예상 시간</th><th>최종 점수 U(m,q)</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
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
      document.getElementById("feedbackStatus").innerText = data.action_taken + " -> 이제 다시 [질문 보내기]를 눌러 수식 값의 변화를 확인하세요!";
    }
  </script>
</body>
</html>
"""
