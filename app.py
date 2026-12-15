from flask import Flask, jsonify, render_template, request
from collections import Counter
from datetime import datetime, timedelta
from math import comb, sqrt
from zoneinfo import ZoneInfo
import hashlib
import os
import time
import requests

VERSION = "6.5.0"
REQUIRED_DRAWS = 20   # Block 2 / Block 3 use the latest 20 draws.
DISPLAY_DRAWS = 10    # Block 1 shows full 01-80 boards for the latest 10.

app = Flask(__name__)
# 瀏覽器送回的台彩歷史資料（最多 4 天）上限，避免異常大的請求。
app.config["MAX_CONTENT_LENGTH"] = 4 * 1024 * 1024

# 台灣彩券官方 API（由台彩官網前端使用）
OFFICIAL_PAGE = "https://www.taiwanlottery.com/lotto/result/bingo_bingo/"
API_BASE = "https://api.taiwanlottery.com/TLCAPIWeB/Lottery/"
LATEST_API = API_BASE + "LatestBingoResult"
HISTORY_API = API_BASE + "BingoResult"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; BingoBingoStats/6.2.1; +https://www.taiwanlottery.com/)",
    "Accept": "application/json",
    "Referer": OFFICIAL_PAGE,
}
SESSION = requests.Session()
CACHE = {"updated": 0.0, "draws": []}
# Block 3 is locked per target term: the same next draw always returns the
# same 20 numbers, no matter how often the page is refreshed within the
# 5-minute cycle. The algorithm is also deterministic, so a restarted
# process recomputes the identical result from the same official data.
RECOMMENDATION_CACHE = {}
CACHE_SECONDS = 60
TAIPEI = ZoneInfo("Asia/Taipei")


class LotteryAPIError(RuntimeError):
    """Official API or response-format error."""


import urllib.parse


def _content_from_payload(payload):
    """Validate an official API payload and return its content dict."""
    if (
        isinstance(payload, dict)
        and payload.get("rtCode") == 0
        and isinstance(payload.get("content"), dict)
    ):
        return payload["content"]
    rt_msg = payload.get("rtMsg") if isinstance(payload, dict) else None
    rt_code = payload.get("rtCode") if isinstance(payload, dict) else None
    raise LotteryAPIError(f"台灣彩券官方 API 回傳異常（{rt_msg or rt_code}）")


def _request_json(url, params=None):
    """Server-side fetch. Only works when this host's IP is in Taiwan
    (e.g. running locally); overseas hosts such as Render get HTTP 403,
    which is why the browser normally fetches the data instead."""
    try:
        response = SESSION.get(url, params=params, headers=HEADERS, timeout=15)
    except Exception as exc:
        raise LotteryAPIError(f"台灣彩券官方 API 連線失敗（{exc}）")
    if response.status_code != 200:
        raise LotteryAPIError(
            f"台灣彩券官方 API 連線失敗（HTTP {response.status_code}）"
        )
    try:
        payload = response.json()
    except ValueError:
        raise LotteryAPIError("台灣彩券官方 API 回傳非 JSON 格式")
    return _content_from_payload(payload)


def _int_number(value, field):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        raise LotteryAPIError(f"官方資料欄位 {field} 不是有效整數。")
    if not 1 <= number <= 80:
        raise LotteryAPIError(f"官方資料欄位 {field} 超出 01–80 範圍。")
    return number


def _normalize_numbers(values, field):
    if not isinstance(values, list) or len(values) != 20:
        raise LotteryAPIError(f"官方資料欄位 {field} 應有20個號碼。")
    numbers = [_int_number(v, field) for v in values]
    if len(set(numbers)) != 20:
        raise LotteryAPIError(f"官方資料欄位 {field} 出現重複號碼。")
    return numbers


def _parse_bingo_item(item, draw_date, draw_time=""):
    if not isinstance(item, dict):
        raise LotteryAPIError("歷史開獎資料項目不是物件。")

    term = item.get("drawTerm")
    if term is None:
        raise LotteryAPIError("歷史開獎資料缺少 drawTerm。")

    sorted_numbers = _normalize_numbers(item.get("bigShowOrder"), "bigShowOrder")
    draw_order = _normalize_numbers(item.get("openShowOrder"), "openShowOrder")

    if set(sorted_numbers) != set(draw_order):
        raise LotteryAPIError("bigShowOrder 與 openShowOrder 的號碼集合不一致。")

    # 台彩資料中超級獎號為第20個開出的號碼。
    super_number = item.get("bullEyeTop")
    if super_number is not None:
        super_number = _int_number(super_number, "bullEyeTop")
        if super_number != draw_order[-1]:
            raise LotteryAPIError("官方資料的 bullEyeTop 與第20個開出號碼不一致。")

    return {
        "term": str(term),
        "date": draw_date,
        "time": draw_time or str(item.get("drawTime") or ""),
        "numbers": sorted(sorted_numbers),
        "draw_order": draw_order,
        "super_number": super_number,
    }


def fetch_latest_draw(content=None):
    if content is None:
        content = _request_json(LATEST_API)
    post = content.get("lotteryBingoLatestPost")
    if not isinstance(post, dict):
        raise LotteryAPIError("最新開獎 API 缺少 lotteryBingoLatestPost。")

    date_time = post.get("dDate")
    if not isinstance(date_time, str) or len(date_time) < 16:
        raise LotteryAPIError("最新開獎 API 的 dDate 日期時間格式不正確。")

    prize_num = post.get("prizeNum") or {}
    latest_item = {
        "drawTerm": post.get("drawTerm"),
        "bigShowOrder": post.get("bigShowOrder"),
        "openShowOrder": post.get("openShowOrder"),
        "bullEyeTop": prize_num.get("bullEye") if isinstance(prize_num, dict) else None,
    }
    return _parse_bingo_item(
        latest_item,
        draw_date=date_time[:10],
        draw_time=date_time[11:16],
    )


def draws_from_contents(latest_content, history_entries, required=REQUIRED_DRAWS):
    """Build the latest `required` draws from official API contents.

    history_entries is a list of (query_date, content) pairs, newest first.
    Used both for server-side fetching and for payloads the visitor's
    browser fetched from Taiwan and posted to /api/analyze.
    """
    latest = fetch_latest_draw(latest_content)
    latest_term = int(latest["term"])
    latest_dt = datetime.strptime(f"{latest['date']} {latest['time']}", "%Y-%m-%d %H:%M")

    by_term = {latest["term"]: latest}
    for query_date, content in history_entries:
        if len(by_term) >= required:
            break
        items = content.get("bingoQueryResult")
        if items is None:
            items = []
        if not isinstance(items, list):
            raise LotteryAPIError("歷史 API 的 bingoQueryResult 不是陣列。")

        for item in items:
            draw = _parse_bingo_item(item, draw_date=query_date)
            term_int = int(draw["term"])
            # 避免沒有時間的歷史項目覆蓋掉已有完整時間的最新一期
            if term_int < latest_term:
                if not draw["time"]:
                    est_dt = latest_dt - timedelta(minutes=(latest_term - term_int) * 5)
                    if est_dt.strftime("%Y-%m-%d") == draw["date"]:
                        draw["time"] = est_dt.strftime("%H:%M")
                by_term[draw["term"]] = draw

    draws = sorted(by_term.values(), key=lambda d: int(d["term"]), reverse=True)[:required]
    if len(draws) != required:
        raise LotteryAPIError(
            f"官方歷史 API 目前只回傳 {len(draws)} 期有效開獎資料，尚不足{required}期；"
            "系統不會使用其他網站或虛構資料補齊。"
        )

    for draw in draws:
        if len(draw["numbers"]) != 20 or len(set(draw["numbers"])) != 20:
            raise LotteryAPIError(f"第 {draw['term']} 期號碼驗證失敗。")
    return draws


def fetch_draws(force=False):
    now = time.time()
    if not force and CACHE["draws"] and now - CACHE["updated"] < CACHE_SECONDS:
        return CACHE["draws"], ""

    latest_content = _request_json(LATEST_API)
    latest = fetch_latest_draw(latest_content)
    latest_date = datetime.strptime(latest["date"], "%Y-%m-%d").date()

    history_entries = []
    for day_offset in range(0, 4):
        query_date = (latest_date - timedelta(days=day_offset)).isoformat()
        content = _request_json(
            HISTORY_API,
            params={"openDate": query_date, "pageNum": 1, "pageSize": 250},
        )
        history_entries.append((query_date, content))
        # Stop early once we clearly have enough history items.
        total = sum(
            len(c.get("bingoQueryResult") or []) for _, c in history_entries
        )
        if total >= REQUIRED_DRAWS:
            break

    draws = draws_from_contents(latest_content, history_entries)
    CACHE["updated"] = now
    CACHE["draws"] = draws
    return draws, ""


def _build_grid_lines():
    """Build 8 horizontal rows, 10 vertical columns and 45-degree diagonals."""
    rows = [[r * 10 + c + 1 for c in range(10)] for r in range(8)]
    cols = [[r * 10 + c + 1 for r in range(8)] for c in range(10)]
    diagonals = []

    # Down-right diagonals, starting from the top edge and left edge.
    for start_col in range(10):
        line = []
        r, c = 0, start_col
        while r < 8 and c < 10:
            line.append(r * 10 + c + 1)
            r += 1
            c += 1
        if len(line) >= 4:
            diagonals.append(line)
    for start_row in range(1, 8):
        line = []
        r, c = start_row, 0
        while r < 8 and c < 10:
            line.append(r * 10 + c + 1)
            r += 1
            c += 1
        if len(line) >= 4:
            diagonals.append(line)

    # Down-left diagonals, starting from the top edge and right edge.
    for start_col in range(10):
        line = []
        r, c = 0, start_col
        while r < 8 and c >= 0:
            line.append(r * 10 + c + 1)
            r += 1
            c -= 1
        if len(line) >= 4:
            diagonals.append(line)
    for start_row in range(1, 8):
        line = []
        r, c = start_row, 9
        while r < 8 and c >= 0:
            line.append(r * 10 + c + 1)
            r += 1
            c -= 1
        if len(line) >= 4:
            diagonals.append(line)

    return rows, cols, diagonals


def _recency_weights(count):
    """Linear recency weights: newest draw 1.60, oldest draw 0.80."""
    if count <= 1:
        return [1.60] * count
    step = 0.80 / (count - 1)
    return [1.60 - i * step for i in range(count)]


def analyze_patterns(draws):
    """Measure recent horizontal, vertical and diagonal concentration.

    A Bingo draw is random; this is a descriptive pattern score, not a claim
    that a past line makes the next draw more likely to follow that line.
    """
    if not draws:
        return {"rows": [], "columns": [], "diagonals": [], "top_patterns": []}

    rows, cols, diagonals = _build_grid_lines()
    weights = _recency_weights(len(draws))  # newest draw has most weight
    total_weight = sum(weights)
    weight_sq = sum(w * w for w in weights)

    def score_lines(lines, category, label_prefix):
        results = []
        for idx, line in enumerate(lines, start=1):
            line_set = set(line)
            per_draw = [len(set(draw["numbers"]) & line_set) for draw in draws]
            weighted_hits = sum(hits * weights[i] for i, hits in enumerate(per_draw))
            expected_hits = total_weight * len(line) * 0.25  # 20 of 80 per draw
            ratio = weighted_hits / expected_hits if expected_hits else 1.0
            # Hypergeometric variance of one draw's hits on this line.
            # Ranking by z-score (instead of ratio) stops short 4-number
            # diagonals from dominating just because their denominator is
            # small and their ratio fluctuates more.
            var_one = 20 * (len(line) / 80) * (1 - len(line) / 80) * (60 / 79)
            z_score = (weighted_hits - expected_hits) / sqrt(var_one * weight_sq)
            recent_hits = sum(per_draw[:3])
            results.append({
                "category": category,
                "label": f"{label_prefix}{idx}",
                "numbers": line,
                "length": len(line),
                "total_hits": sum(per_draw),
                "expected_total": round(len(draws) * len(line) * 0.25, 2),
                "weighted_hits": round(weighted_hits, 2),
                "expected_hits": round(expected_hits, 2),
                "ratio": round(ratio, 3),
                "z_score": round(z_score, 3),
                "recent3_hits": recent_hits,
                "hit_counts": per_draw,
            })
        return results

    row_stats = score_lines(rows, "row", "橫列 ")
    col_stats = score_lines(cols, "column", "直行 ")
    diag_stats = score_lines(diagonals, "diagonal", "斜線 ")
    all_stats = row_stats + col_stats + diag_stats
    # Rank by z-score so lines of different lengths are comparable.
    top = sorted(
        all_stats,
        key=lambda x: (x["z_score"], x["ratio"], x["recent3_hits"]),
        reverse=True,
    )[:8]

    def public_line(item):
        return {
            "category": item["category"],
            "label": item["label"],
            "numbers": item["numbers"],
            "length": item["length"],
            "total_hits": item["total_hits"],
            "expected_total": item["expected_total"],
            "ratio": item["ratio"],
            "z_score": item["z_score"],
            "recent3_hits": item["recent3_hits"],
            "hit_counts": item["hit_counts"],
        }

    return {
        "rows": [public_line(x) for x in row_stats],
        "columns": [public_line(x) for x in col_stats],
        "diagonals": [public_line(x) for x in diag_stats],
        "top_patterns": [public_line(x) for x in top],
    }


def predict(draws):
    """Block 2: rank 20 candidates from the latest 20 draws.

    Combines recency-weighted frequency with horizontal / vertical /
    diagonal line activity (z-scores). Descriptive only: a hot line does
    not make its numbers objectively more likely next draw.
    """
    if len(draws) != REQUIRED_DRAWS:
        return []

    counts = Counter()
    weighted_frequency = {n: 0.0 for n in range(1, 81)}
    weights = _recency_weights(len(draws))
    for index, draw in enumerate(draws):
        for number in draw["numbers"]:
            counts[number] += 1
            weighted_frequency[number] += weights[index]

    pattern_data = analyze_patterns(draws)
    line_groups = {
        "row": (pattern_data["rows"], 0.18),
        "column": (pattern_data["columns"], 0.18),
        "diagonal": (pattern_data["diagonals"], 0.12),
    }
    pattern_bonus = {n: 0.0 for n in range(1, 81)}
    pattern_signals = {n: [] for n in range(1, 81)}

    for category, (lines, category_weight) in line_groups.items():
        # Each number receives only its strongest line signal in each direction,
        # preventing many overlapping diagonals from dominating the ranking.
        best_for_number = {n: (0.0, None) for n in range(1, 81)}
        for line in lines:
            # Only reward activity above the random baseline, scaled by
            # z-score so short diagonals get no unfair advantage.
            excess = max(0.0, min(3.0, line["z_score"])) / 3.0
            recent_factor = 1.0 + min(line["recent3_hits"], 8) / 20.0
            contribution = excess * recent_factor
            for number in line["numbers"]:
                if contribution > best_for_number[number][0]:
                    best_for_number[number] = (contribution, line)
        for number, (contribution, line) in best_for_number.items():
            pattern_bonus[number] += contribution * category_weight
            if line and contribution > 0:
                pattern_signals[number].append(line["label"])

    # Normalize frequency so the pattern bonus is meaningful but remains secondary.
    mean_frequency = sum(weighted_frequency.values()) / 80.0
    ranked_items = []
    for number in range(1, 81):
        frequency_component = weighted_frequency[number] / mean_frequency if mean_frequency else 0.0
        # Small count tie-break; structure should never overwhelm observed frequency.
        score = frequency_component + pattern_bonus[number]
        ranked_items.append((number, score))

    ranked = sorted(ranked_items, key=lambda item: (item[1], counts[item[0]], -item[0]), reverse=True)
    selected = sorted(number for number, _ in ranked[:20])
    score_map = dict(ranked_items)
    return [
        {
            "number": number,
            "count": counts[number],
            "score": round(score_map[number], 3),
            "signals": pattern_signals[number],
        }
        for number in selected
    ]


def hit_probability(pick_count, hit_count):
    """Hypergeometric P(exactly hit_count of pick_count chosen numbers hit).

    Each draw picks 20 of 80 numbers without replacement, so for a chosen
    set of k numbers: P(X=x) = C(20,x) * C(60,k-x) / C(80,k).
    """
    if not 0 <= hit_count <= pick_count:
        return 0.0
    return comb(20, hit_count) * comb(60, pick_count - hit_count) / comb(80, pick_count)


def statistical_recommendation(draws):
    """Block 3: one locked statistical recommendation per 5-minute draw.

    Formula (all inputs from the latest 20 official draws):
      1. Number frequency z-score against the fair baseline
         (expected 20/4 = 5 hits in 20 draws, SD = sqrt(20*.25*.75)).
      2. Bayesian shrinkage toward the fair 25% with a Beta(25, 75)
         prior, so 20 draws of noise cannot move the estimate much:
         posterior = (count + 25) / (20 + 100).
      3. Mean of the strongest horizontal / vertical / diagonal line
         z-scores containing the number.
      score = 0.65 * posterior_z + 0.35 * mean_line_z

    The result is locked to the next draw term (latest term + 1):
    refreshing within the same 5-minute cycle returns the identical
    20 numbers, and a new set is produced only when a new draw is
    published. Ties are broken by a deterministic hash of the target
    term, never by randomness, so every visitor sees the same set.

    Honest limit: under fair random draws every number's true next-draw
    probability stays 25%; this ranks recent statistical deviation, it
    does not raise the objective hit probability.
    """
    if len(draws) != REQUIRED_DRAWS:
        return {}

    latest_term = int(draws[0]["term"])
    target_term = latest_term + 1
    cached = RECOMMENDATION_CACHE.get(target_term)
    if cached is not None:
        return cached

    counts = Counter()
    for draw in draws:
        counts.update(draw["numbers"])

    pattern_data = analyze_patterns(draws)
    best_line_z = {n: {} for n in range(1, 81)}
    for category in ("rows", "columns", "diagonals"):
        for line in pattern_data[category]:
            for number in line["numbers"]:
                current = best_line_z[number].get(category)
                if current is None or line["z_score"] > current:
                    best_line_z[number][category] = line["z_score"]

    n = len(draws)
    expected_count = n * 0.25
    count_sd = sqrt(n * 0.25 * 0.75)
    prior_alpha, prior_beta = 25.0, 75.0  # Beta prior, mean 25%
    posterior_sd = sqrt(0.25 * 0.75 / (n + prior_alpha + prior_beta))

    scored = []
    for number in range(1, 81):
        count = counts[number]
        z_freq = (count - expected_count) / count_sd
        posterior = (count + prior_alpha) / (n + prior_alpha + prior_beta)
        posterior_z = (posterior - 0.25) / posterior_sd
        line_z_values = list(best_line_z[number].values())
        mean_line_z = sum(line_z_values) / len(line_z_values) if line_z_values else 0.0
        score = 0.65 * posterior_z + 0.35 * mean_line_z
        # Deterministic per-term tie-break (max 1e-6, never overrides a
        # real score difference): same target term -> same ordering.
        tie = int(hashlib.sha256(f"{target_term}:{number}".encode()).hexdigest()[:8], 16)
        scored.append({
            "number": number,
            "count": count,
            "expected_count": expected_count,
            "z_freq": round(z_freq, 3),
            "posterior_pct": round(posterior * 100, 2),
            "mean_line_z": round(mean_line_z, 3),
            "score": round(score, 4),
            "_sort_key": score + tie / 16**8 * 1e-6,
        })

    ranked = sorted(scored, key=lambda item: item["_sort_key"], reverse=True)
    selected = sorted(ranked[:20], key=lambda item: item["number"])
    for item in selected:
        item.pop("_sort_key", None)

    result = {
        "target_term": str(target_term),
        "based_on_latest_term": str(latest_term),
        "sample_size": n,
        "numbers": selected,
        "formula": (
            "score = 0.65 × 貝氏收縮後頻率 z + 0.35 × "
            "（最強橫列／直行／斜線 z 平均）；"
            "posterior = (近20期次數 + 25) / 120"
        ),
        "expected_hits": 5.0,  # choosing 20 numbers: 20 / 4
        "prob_hit_at_least_5_pct": round(
            sum(hit_probability(20, x) for x in range(5, 21)) * 100, 2
        ),
        "prob_hit_at_least_6_pct": round(
            sum(hit_probability(20, x) for x in range(6, 21)) * 100, 2
        ),
        "lock_policy": (
            "以「下一期期別」鎖定：同一期內重新整理不會改變，"
            "台彩公布新一期後才產生下一組（每 5 分鐘最多一組）。"
        ),
        "generated_at": datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S"),
    }
    # Keep only the newest lock; older target terms are never reused.
    RECOMMENDATION_CACHE.clear()
    RECOMMENDATION_CACHE[target_term] = result
    return result


def build_response_from_draws(draws):
    predictions = predict(draws)
    pattern_analysis = analyze_patterns(draws)
    statistical = statistical_recommendation(draws)
    return {
        "ok": True,
        "version": VERSION,
        "source_url": OFFICIAL_PAGE,
        "api_latest": LATEST_API,
        "updated_at": datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S"),
        # Block 1: full 01-80 boards for the latest 10 draws.
        "display_draws": draws[:DISPLAY_DRAWS],
        # All 20 draws used by Block 2 / Block 3.
        "draws": draws,
        # Block 2: frequency + line-trend candidates.
        "prediction": predictions,
        "pattern_analysis": pattern_analysis,
        # Block 3: locked statistical recommendation.
        "statistical": statistical,
        "sample_size": len(draws),
        "display_sample_size": min(len(draws), DISPLAY_DRAWS),
        "prediction_ready": len(predictions) == 20,
        "statistical_ready": len(statistical.get("numbers", [])) == 20,
        "error": "",
    }


def build_response(force=False):
    draws, _ = fetch_draws(force=force)
    return build_response_from_draws(draws)


def _error_response(message, status=502):
    return jsonify({
        "ok": False,
        "source_url": OFFICIAL_PAGE,
        "updated_at": datetime.now(TAIPEI).strftime("%Y-%m-%d %H:%M:%S"),
        "version": VERSION,
        "display_draws": [],
        "draws": [],
        "prediction": [],
        "pattern_analysis": {"rows": [], "columns": [], "diagonals": [], "top_patterns": []},
        "statistical": {},
        "sample_size": 0,
        "display_sample_size": 0,
        "prediction_ready": False,
        "statistical_ready": False,
        "error": message,
    }), status


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/analyze", methods=["POST"])
def api_analyze():
    """Analyze official payloads fetched by the visitor's browser.

    The lottery API blocks overseas server IPs (Render gets HTTP 403) but
    allows cross-origin reads, so a browser in Taiwan fetches
    LatestBingoResult + BingoResult and posts the raw JSON here. All
    validation and analysis still happen server-side, exactly as before.
    Expected body: {"latest": <payload>, "history": [{"date": "YYYY-MM-DD",
    "payload": <payload>}, ...]} with at most 4 history days.
    """
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or "latest" not in body:
        return _error_response("缺少 latest 官方資料。", status=400)
    history = body.get("history") or []
    if not isinstance(history, list) or len(history) > 4:
        return _error_response("history 格式不正確（最多 4 天）。", status=400)
    try:
        latest_content = _content_from_payload(body["latest"])
        history_entries = []
        for entry in history:
            if not isinstance(entry, dict):
                raise LotteryAPIError("history 項目格式不正確。")
            query_date = str(entry.get("date") or "")
            # Validate the date format before trusting it as a draw date.
            datetime.strptime(query_date, "%Y-%m-%d")
            history_entries.append(
                (query_date, _content_from_payload(entry.get("payload")))
            )
        draws = draws_from_contents(latest_content, history_entries)
        return jsonify(build_response_from_draws(draws)), 200
    except Exception as exc:
        app.logger.exception("分析瀏覽器送回的官方資料失敗")
        return _error_response(str(exc), status=502)


@app.route("/api/data", methods=["GET"])
def api_data():
    try:
        return jsonify(build_response(force=False)), 200
    except Exception as exc:
        app.logger.exception("取得官方開獎資料失敗")
        return _error_response(str(exc))


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    try:
        return jsonify(build_response(force=True)), 200
    except Exception as exc:
        app.logger.exception("手動更新官方開獎資料失敗")
        return _error_response(str(exc))


@app.route("/api/health", methods=["GET"])
def api_health():
    return jsonify({
        "ok": True,
        "version": VERSION,
        "message": "Flask API is running",
    }), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 10000)))
