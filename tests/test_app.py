import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app as bingo


def make_draw(term):
    nums = list(range(1, 21))
    return {
        "term": str(term),
        "date": "2026-11-04",
        "time": "",
        "numbers": nums,
        "draw_order": nums,
        "super_number": 20,
    }


def test_normalize_api_draw():
    item = {
        "drawTerm": 115062385,
        "bigShowOrder": [f"{n:02d}" for n in range(1, 21)],
        "openShowOrder": [f"{n:02d}" for n in range(1, 21)],
        "bullEyeTop": "20",
    }
    draw = bingo._parse_bingo_item(item, "2026-11-04")
    assert draw["term"] == "115062385"
    assert len(draw["numbers"]) == 20
    assert draw["super_number"] == 20


def test_prediction_requires_twenty_draws():
    assert bingo.predict([make_draw(115062385 - i) for i in range(10)]) == []
    result = bingo.predict([make_draw(115062385 - i) for i in range(20)])
    assert len(result) == 20
    assert all(1 <= item["number"] <= 80 for item in result)


def test_api_error_is_json(monkeypatch):
    monkeypatch.setattr(
        bingo,
        "fetch_draws",
        lambda force=False: (_ for _ in ()).throw(bingo.LotteryAPIError("test error")),
    )
    client = bingo.app.test_client()
    response = client.get("/api/data")
    assert response.status_code == 502
    assert response.is_json
    assert response.get_json()["error"] == "test error"


def test_health_endpoint():
    response = bingo.app.test_client().get("/api/health")
    assert response.status_code == 200
    assert response.get_json()["version"] == "6.5.0"


def test_pattern_analysis_has_rows_columns_and_diagonals():
    draws = [make_draw(115062385 - i) for i in range(20)]
    analysis = bingo.analyze_patterns(draws)
    assert len(analysis["rows"]) == 8
    assert len(analysis["columns"]) == 10
    assert len(analysis["diagonals"]) > 0
    assert len(analysis["top_patterns"]) == 8


def test_prediction_includes_pattern_signals():
    draws = [make_draw(115062385 - i) for i in range(20)]
    result = bingo.predict(draws)
    assert len(result) == 20
    assert all("signals" in item for item in result)


def _official_item(term, offset=0):
    nums = [f"{((n + offset - 1) % 80) + 1:02d}" for n in range(1, 21)]
    return {
        "drawTerm": term,
        "bigShowOrder": sorted(nums, key=int),
        "openShowOrder": nums,
        "bullEyeTop": nums[-1],
    }


def test_analyze_browser_payload():
    latest_term = 115070548
    latest_item = _official_item(latest_term)
    latest = {
        "rtCode": 0,
        "rtMsg": None,
        "content": {
            "lotteryBingoLatestPost": {
                "drawTerm": latest_term,
                "dDate": "2026-12-14T15:55:00",
                "bigShowOrder": latest_item["bigShowOrder"],
                "openShowOrder": latest_item["openShowOrder"],
                "prizeNum": {"bullEye": latest_item["bullEyeTop"]},
            }
        },
    }
    history_items = [
        _official_item(latest_term - i, offset=i) for i in range(1, 25)
    ]
    history = [{
        "date": "2026-12-14",
        "payload": {
            "rtCode": 0,
            "content": {"bingoQueryResult": history_items},
        },
    }]
    client = bingo.app.test_client()
    response = client.post(
        "/api/analyze", json={"latest": latest, "history": history}
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data["ok"] is True
    assert data["sample_size"] == 20
    assert len(data["draws"]) == 20
    assert len(data["display_draws"]) == 10
    assert data["draws"][0]["term"] == str(latest_term)
    assert len(data["prediction"]) == 20
    assert data["statistical_ready"] is True
    assert len(data["statistical"]["numbers"]) == 20
    assert data["statistical"]["target_term"] == str(latest_term + 1)


def test_analyze_rejects_bad_payload():
    client = bingo.app.test_client()
    response = client.post("/api/analyze", json={"latest": {"rtCode": 1}})
    assert response.status_code == 502
    assert response.get_json()["ok"] is False


def test_statistical_recommendation_locked_per_term():
    draws = [make_draw(115070600 - i) for i in range(20)]
    first = bingo.statistical_recommendation(draws)
    second = bingo.statistical_recommendation(draws)
    assert len(first["numbers"]) == 20
    assert [x["number"] for x in first["numbers"]] == [
        x["number"] for x in second["numbers"]
    ]
    assert first["target_term"] == "115070601"
    # A new latest draw produces the next locked set.
    newer = [make_draw(115070601 - i) for i in range(20)]
    third = bingo.statistical_recommendation(newer)
    assert third["target_term"] == "115070602"


def test_hit_probability_is_hypergeometric():
    total = sum(bingo.hit_probability(20, x) for x in range(21))
    assert abs(total - 1.0) < 1e-9
    # Choosing 20 numbers: expected hits = 5.
    mean = sum(x * bingo.hit_probability(20, x) for x in range(21))
    assert abs(mean - 5.0) < 1e-9
