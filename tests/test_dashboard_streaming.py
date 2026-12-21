import gc
import hashlib
import json
import tracemalloc

from fastapi.encoders import jsonable_encoder
from starlette.responses import JSONResponse

from app.json_stream import json_chunks, snapshot_json_response


def test_stream_preserves_complete_reports_unicode_nulls_and_card_order():
    payload = {
        "sources": [{"onboarding_id": "ONB-A", "raw_form": {"Descripción": "Línea uno\nLínea dos — España"}}],
        "prospects": [
            {"execution_id": "newer", "lead_status": "Sector propio", "dossier": {"verdict": [
                {"text": "Información íntegra: ñ — 🟡\n" * 4000, "source_url": "https://example.com"}
            ]}},
            {"execution_id": "older", "lead_status": "Nuevo", "dossier": {}, "optional": None},
        ],
        "user": {"assigned": 50, "used": 2, "unlimited": False},
    }
    before = json.dumps(payload, ensure_ascii=False)
    encoded = "".join(json_chunks(payload, chunk_chars=4096))
    assert json.loads(encoded) == payload
    assert json.dumps(payload, ensure_ascii=False) == before
    assert [x["execution_id"] for x in json.loads(encoded)["prospects"]] == ["newer", "older"]
    response = snapshot_json_response(payload)
    assert response.status_code == 200
    assert response.media_type == "application/json"
    assert response.headers["cache-control"] == "no-store"


def measure_encoder_memory():
    # Fictitious reports larger than Excel's text limit. This exercises the
    # actual old FastAPI/Starlette path and the replacement encoder, no providers.
    payload = {"prospects": [
        {"execution_id": f"QA-{i}", "dossier": {"verdict": [{"text": f"Informe {i} — " + "ñ" * 40000}]}}
        for i in range(180)
    ]}
    gc.collect()
    tracemalloc.start()
    original = JSONResponse(jsonable_encoder(payload)).body
    old_peak = tracemalloc.get_traced_memory()[1]
    expected_hash = hashlib.sha256(original).hexdigest()
    expected_bytes = len(original)
    del original
    tracemalloc.stop()
    gc.collect()
    tracemalloc.start()
    digest, size = hashlib.sha256(), 0
    for chunk in json_chunks(payload):
        encoded = chunk.encode("utf-8")
        digest.update(encoded)
        size += len(encoded)
    new_peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert size == expected_bytes
    assert digest.hexdigest() == expected_hash
    return {"old_peak_bytes": old_peak, "stream_peak_bytes": new_peak,
            "response_bytes": size, "same_sha256": True,
            "report_count": len(payload["prospects"])}


def test_large_dashboard_uses_bounded_serialization_memory_with_identical_bytes():
    result = measure_encoder_memory()
    assert result["stream_peak_bytes"] < result["old_peak_bytes"] / 4
