from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, File, Form, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse

from app.init_db import init_db
from app.repository import create_posting as repo_create_posting
from app.repository import fetch_posting_for_report, get_posting as repo_get_posting
from app.repository import list_postings as repo_list_postings
from app.repository import recommend_postings as repo_recommend_postings
from app.repository import save_match_result
from app.schemas import AiInterviewRequest, AiInterviewResponse, PostingCreate, ReportCreate, ReportOut
from app.services.ai_strategy import build_strategy_with_openai, rank_postings_with_openai
from app.services.external_api import fetch_ncs, fetch_public_inst, fetch_recruitment
from app.services.jd_strategy import (
    build_notice_context_from_jd,
    build_ncs_context_pack,
    build_strategy_with_openai as build_jd_strategy_with_openai,
    diagnose_ncs_hrdk,
    diagnose_ncs_v18_flow,
    extract_small_categories_from_jd,
    extract_subcategory_text,
    infer_keywords_from_subcategory_ai,
    review_ocr_terms_with_openai,
    extract_pdf_text,
    extract_focus_terms_from_pdf_vision,
    fetch_ncs_units_v18_by_sclass,
    fetch_ncs_units_hrdk_by_sclass_names,
)
from app.services.matcher import (
    build_gap_analysis,
    build_interview_questions,
    build_prep_plan,
    match_requirements,
)
from app.services.ncs import map_ncs
from app.services.openai_service import generate_interview_questions_with_openai
from app.services.parser import extract_requirements
from app.services.auto_runner import start_auto_runner
from app.services.queue_manager import QueueManager
from app.services.sync_workers import sync_ncs_units, sync_public_institutions
from app.settings import settings

app = FastAPI(title="Public Hiring Strategy MVP", version="0.2.0")
queue = QueueManager(max_retries=2)
BASE_DIR = Path(__file__).resolve().parent
UI_INDEX = BASE_DIR / "static" / "index.html"
_ALIO_CACHE: dict[str, dict] = {}


@app.on_event("startup")
def _startup() -> None:
    init_db()
    start_auto_runner()


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "keys": {
            "public_inst": bool(settings.public_inst_key()),
            "ncs": bool(settings.ncs_key()),
            "openai": bool(settings.openai_key()),
        },
    }


@app.get("/")
def ui() -> FileResponse:
    return FileResponse(UI_INDEX)


@app.get("/api/ops/metrics")
def ops_metrics() -> dict:
    return {"queue": queue.stats()}


def _require_admin(x_admin_token: str | None) -> None:
    expected = settings.admin_token()
    if not expected:
        return
    if x_admin_token != expected:
        raise HTTPException(status_code=401, detail="invalid admin token")


@app.post("/api/admin/sync/public-inst")
def admin_sync_public_inst(
    max_pages: int = Query(default=5, ge=1, le=100),
    num_of_rows: int = Query(default=100, ge=1, le=1000),
    x_admin_token: str | None = Header(default=None),
) -> dict:
    _require_admin(x_admin_token)
    try:
        return sync_public_institutions(max_pages=max_pages, num_of_rows=num_of_rows)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"sync failed: {e}") from e


@app.post("/api/admin/sync/ncs")
def admin_sync_ncs(
    path: str = Query(..., description="NCS API relative path for units"),
    pages: int = Query(default=20, ge=1, le=500),
    num_of_rows: int = Query(default=100, ge=1, le=1000),
    x_admin_token: str | None = Header(default=None),
) -> dict:
    _require_admin(x_admin_token)
    try:
        return sync_ncs_units(path=path, pages=pages, num_of_rows=num_of_rows)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"sync failed: {e}") from e


@app.get("/api/integrations/public-inst/{resource}")
def public_inst_proxy(
    resource: str,
    page_no: int = Query(default=1, ge=1),
    num_of_rows: int = Query(default=20, ge=1, le=100),
    data_type: str = Query(default="json", pattern="^(json|xml|JSON|XML)$"),
) -> dict:
    try:
        return fetch_public_inst(resource=resource, page_no=page_no, num_of_rows=num_of_rows, data_type=data_type)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"external call failed: {e}") from e


@app.get("/api/integrations/ncs")
def ncs_proxy(
    path: str = Query(..., description="NCS API relative path"),
    page_no: int | None = Query(default=None, ge=1),
    num_of_rows: int | None = Query(default=None, ge=1, le=1000),
    data_type: str | None = Query(default=None, alias="type"),
    ncs_job_cd: str | None = Query(default=None),
    ncs_cl_cd: str | None = Query(default=None),
) -> dict:
    query: dict = {}
    if page_no is not None:
        query["pageNo"] = page_no
    if num_of_rows is not None:
        query["numOfRows"] = num_of_rows
    if data_type:
        query["type"] = data_type
    if ncs_job_cd:
        query["ncsJobCd"] = ncs_job_cd
    if ncs_cl_cd:
        query["ncsClCd"] = ncs_cl_cd
    try:
        return fetch_ncs(path=path, query=query)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"external call failed: {e}") from e


@app.get("/api/ncs/diagnose")
def ncs_diagnose(sample_job_cd: str = Query(default="02020101")) -> dict:
    try:
        v18 = diagnose_ncs_v18_flow(sample_job_cd=sample_job_cd)
        if v18.get("ok"):
            return {"provider": "ncs_v18", **v18}
        hrdk = diagnose_ncs_hrdk()
        return {"provider": "hrdk", "v18": v18, "hrdk": hrdk, "ok": bool(hrdk.get("ok")), "message": (hrdk.get("message") or v18.get("message") or "diagnose failed")}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"diagnose failed: {e}") from e


def _extract_result_items(data: dict) -> list[dict]:
    if isinstance(data.get("result"), list):
        return data["result"]
    body = (data.get("response") or {}).get("body") or {}
    items = (body.get("items") or {}).get("item")
    if items is None:
        return []
    if isinstance(items, list):
        return items
    return [items]


def _valid_option_text(v: str) -> bool:
    if not v:
        return False
    bad_markers = ["???", "占", "챙"]
    if any(b in v for b in bad_markers):
        return False
    return True


@app.get("/api/alio/recommend")
def alio_recommend(
    desired_job: str = Query(..., min_length=2),
    desired_region: str = Query(default=""),
    strengths: str = Query(..., min_length=5),
    pages: int = Query(default=2, ge=1, le=5),
    per_page: int = Query(default=100, ge=10, le=300),
) -> dict:
    candidates: list[dict] = []
    # 1) Try recruitment API
    try:
        for page in range(1, pages + 1):
            resp = fetch_recruitment("list", page_no=page, num_of_rows=per_page, data_type="json")
            for row in _extract_result_items(resp.get("data", {})):
                pid = str(row.get("recrtPbancTtlPc", "")) + "_" + str(row.get("instCd", ""))
                candidates.append(
                    {
                        "posting_id": pid,
                        "title": row.get("recrtPbancTtl", "") or row.get("title", ""),
                        "institution_name": row.get("instNm", "") or row.get("institutionName", ""),
                        "region": row.get("workRgnNm", "") or row.get("ctpvNm", ""),
                        "r6000": row.get("ncsLclasCd", "") or "R6000_MANAGEMENT",
                        "description": row.get("recrtPbancCn", "") or row.get("dutyCn", ""),
                        "jd_text": row.get("dutyCn", "") or row.get("jobDc", ""),
                    }
                )
            if not _extract_result_items(resp.get("data", {})):
                break
    except Exception:
        candidates = []

    # 2) Fallback to DB postings if recruitment API not available
    if not candidates:
        local = repo_recommend_postings(desired_job=desired_job, desired_region=desired_region, limit=30)
        for p in local:
            details = repo_get_posting(p["posting_id"]) or {}
            req_text = " ".join([r.get("item", "") for r in details.get("requirements_top", [])])
            candidates.append(
                {
                    "posting_id": p["posting_id"],
                    "title": p["title"],
                    "institution_name": p.get("institution_name", ""),
                    "region": p.get("region_code", ""),
                    "r6000": p.get("r6000", "R6000_MANAGEMENT"),
                    "description": req_text,
                    "jd_text": req_text,
                }
            )

    ranked = rank_postings_with_openai(desired_job, desired_region, strengths, candidates)
    result_items = []
    for item in ranked:
        pid = str(item.get("posting_id"))
        src = next((c for c in candidates if str(c.get("posting_id")) == pid), None)
        if src:
            _ALIO_CACHE[pid] = src
        result_items.append(item)
    return {"count": len(result_items), "items": result_items}


@app.get("/api/alio/options")
def alio_options(
    pages: int = Query(default=1, ge=1, le=3),
    per_page: int = Query(default=50, ge=10, le=150),
) -> dict:
    regions: set[str] = set()
    jobs: set[str] = set()

    try:
        for page in range(1, pages + 1):
            resp = fetch_public_inst("list", page_no=page, num_of_rows=per_page, data_type="json", timeout_sec=4.0)
            rows = _extract_result_items(resp.get("data", {}))
            if not rows:
                break
            for r in rows:
                ctpv = str(r.get("ctpvNm", "")).strip()
                if _valid_option_text(ctpv):
                    regions.add(ctpv)
    except Exception:
        pass

    try:
        for page in range(1, pages + 1):
            resp = fetch_recruitment("list", page_no=page, num_of_rows=per_page, data_type="json", timeout_sec=4.0)
            rows = _extract_result_items(resp.get("data", {}))
            if not rows:
                break
            for r in rows:
                title = str(r.get("recrtPbancTtl", "") or r.get("title", "")).strip()
                ncs_name = str(r.get("ncsLclasNm", "")).strip()
                if _valid_option_text(title):
                    jobs.add(title)
                if _valid_option_text(ncs_name):
                    jobs.add(ncs_name)
                region = str(r.get("workRgnNm", "") or r.get("ctpvNm", "")).strip()
                if _valid_option_text(region):
                    regions.add(region)
    except Exception:
        pass

    if not jobs:
        for p in repo_list_postings()[:100]:
            t = str(p.get("title", "")).strip()
            if _valid_option_text(t):
                jobs.add(t)
    if not regions:
        regions.update(["서울", "부산", "대구", "인천", "광주", "대전", "울산", "경기", "강원"])

    return {"jobs": sorted(jobs)[:200], "regions": sorted(regions)[:100]}


@app.post("/api/alio/strategy")
def alio_strategy(payload: dict) -> dict:
    desired_job = str(payload.get("desired_job", "")).strip()
    desired_region = str(payload.get("desired_region", "")).strip()
    strengths = str(payload.get("strengths", "")).strip()
    posting_id = str(payload.get("posting_id", "")).strip()
    if not (desired_job and strengths and posting_id):
        raise HTTPException(status_code=400, detail="desired_job, strengths, posting_id are required")

    posting = _ALIO_CACHE.get(posting_id)
    if not posting:
        # Try local posting id fallback
        try:
            details = repo_get_posting(int(posting_id))
        except Exception:
            details = None
        if not details:
            raise HTTPException(status_code=404, detail="selected posting not found in cache")
        posting = {
            "posting_id": posting_id,
            "title": details.get("title", ""),
            "institution_name": details.get("institution_name", ""),
            "region": details.get("codes", {}).get("R3000", ""),
            "r6000": details.get("codes", {}).get("R6000", "R6000_MANAGEMENT"),
            "jd_text": " ".join([r.get("item", "") for r in details.get("requirements_top", [])]),
        }

    jd_text = posting.get("jd_text") or posting.get("description") or posting.get("title", "")
    strategy = build_strategy_with_openai(
        desired_job=desired_job,
        desired_region=desired_region,
        strengths=strengths,
        posting=posting,
        jd_text=jd_text,
        r6000=posting.get("r6000", "R6000_MANAGEMENT"),
    )
    return {"posting": posting, "strategy": strategy}


@app.post("/api/jd/strategy/upload")
async def jd_strategy_upload(
    jd_file: UploadFile = File(...),
    notice_file: UploadFile | None = File(default=None),
    strengths: str = Form(default=""),
) -> dict:
    async def _read_text(upload: UploadFile | None, label: str) -> tuple[str, bytes, str]:
        if not upload:
            return "", b"", ""
        name = (upload.filename or "").lower()
        data = await upload.read()
        if not data:
            raise HTTPException(status_code=400, detail=f"{label} is empty")
        if name.endswith(".pdf"):
            return extract_pdf_text(data), data, name
        if name.endswith(".txt"):
            return data.decode("utf-8", errors="ignore"), data, name
        raise HTTPException(status_code=400, detail=f"{label} only supports .pdf or .txt")

    jd_text, jd_bytes, jd_name = await _read_text(jd_file, "jd_file")
    notice_text, _, _ = await _read_text(notice_file, "notice_file")

    if not jd_text.strip():
        raise HTTPException(status_code=400, detail="no readable text in jd_file")

    vision_terms: list[str] = []
    if jd_name.endswith(".pdf"):
        vision_terms = extract_focus_terms_from_pdf_vision(jd_bytes, max_pages=2)
    notice_context = build_notice_context_from_jd(jd_text=jd_text, notice_text=notice_text, max_chars=5000)

    ncs_source = "api-hrdk-sclass"
    ncs_error = ""

    jd_for_match = jd_text
    if vision_terms:
        jd_for_match = f"{jd_text}\n" + " ".join(vision_terms)

    subcategory_text = extract_subcategory_text(jd_text)
    small_categories = extract_small_categories_from_jd(jd_text)
    core_small_categories = [x for x in ["총무", "일반사무", "회계"] if x in small_categories] or small_categories[:3]
    inferred_keywords = infer_keywords_from_subcategory_ai(subcategory_text, jd_text)
    reviewed_keywords = review_ocr_terms_with_openai(
        terms=(core_small_categories + inferred_keywords + vision_terms),
        jd_text=jd_text,
    )

    ncs_query_terms: list[str] = []
    for term in (core_small_categories + reviewed_keywords + inferred_keywords):
        t = str(term).strip()
        if t and t not in ncs_query_terms:
            ncs_query_terms.append(t)

    # Provider priority: ncs.go.kr V1.8 (approved) -> HRDK fallback.
    ncs_items = fetch_ncs_units_v18_by_sclass(ncs_query_terms)
    if ncs_items:
        ncs_source = "api-v18"
    else:
        ncs_items = fetch_ncs_units_hrdk_by_sclass_names(ncs_query_terms)
        if ncs_items:
            ncs_source = "api-hrdk-sclass"
        else:
            ncs_source = "unavailable"
            v18_diag = diagnose_ncs_v18_flow(sample_job_cd="02020101")
            hrdk_diag = diagnose_ncs_hrdk()
            ncs_error = f"V1.8: {v18_diag.get('message','fail')} | HRDK: {hrdk_diag.get('message','fail')}"

    ncs_matches = []
    if ncs_items and core_small_categories:
        def _norm(v: str) -> str:
            return (v or "").replace(" ", "").strip().lower()

        soc_norm = {_norm(x) for x in core_small_categories}
        matched = []
        for it in ncs_items:
            sclas = _norm(str(it.get("ncsSclasCdnm", "")))
            if sclas and sclas in soc_norm:
                matched.append(
                    {
                        "ncsClCd": it.get("ncsClCd", ""),
                        "compeUnitName": it.get("compeUnitName", ""),
                        "compeUnitLevel": it.get("compeUnitLevel", ""),
                        "ncsSubdCdnm": it.get("ncsSubdCdnm", ""),
                        "score": 9.999,
                        "matched_keywords": [it.get("ncsSclasCdnm", "")],
                    }
                )
        seen = set()
        dedup = []
        for m in matched:
            code = str(m.get("ncsClCd", "")).strip()
            if not code or code in seen:
                continue
            dedup.append(m)
            seen.add(code)
            if len(dedup) >= 5:
                break
        ncs_matches = dedup
        if ncs_matches:
            ncs_source = "api-soclass"

    if not ncs_matches:
        ncs_source = "unavailable"
        if not ncs_error:
            ncs_error = "소분류명(ncsSclasCdnm) 기준으로 일치하는 NCS 코드가 없습니다."

    ncs_context = build_ncs_context_pack(
        jd_text=jd_for_match,
        notice_text=notice_context,
        ncs_items=ncs_items,
        ncs_matches=ncs_matches,
    )

    try:
        strategy = build_jd_strategy_with_openai(
            jd_text=jd_text,
            notice_text=notice_context,
            strengths=strengths,
            region="",
            ncs_matches=ncs_matches,
            ncs_context=ncs_context,
            desired_job="",
        )
    except Exception as e:
        strategy = {
            "interview_by_competency": [
                {
                    "competency": (ncs_matches[0].get("compeUnitName") if ncs_matches else "직무수행"),
                    "ncsClCd": (ncs_matches[0].get("ncsClCd") if ncs_matches else ""),
                    "questions": [
                        {
                            "question": "해당 역량을 실제 업무에서 어떻게 발휘했는지 사례로 설명해 주세요.",
                            "follow_up": "성과를 수치로 설명해 주세요.",
                            "evaluation_points": ["직무적합성", "성과지향", "논리성"],
                        },
                        {
                            "question": "역량이 부족했던 상황을 어떻게 보완했는지 말씀해 주세요.",
                            "follow_up": "재발 방지를 위해 만든 기준이 있나요?",
                            "evaluation_points": ["문제해결", "학습민첩성", "개선능력"],
                        },
                    ],
                }
            ],
            "preparation_notes": ["OpenAI 호출 실패로 기본 면접 질문 세트를 제공합니다."],
            "ncs_link": ncs_matches[:5],
            "error": str(e),
        }

    return {
        "filename": jd_file.filename,
        "notice_filename": notice_file.filename if notice_file else "",
        "jd_text_preview": jd_text[:1200],
        "notice_text_preview": notice_text[:1200],
        "notice_context_preview": notice_context[:1200],
        "profile_used": bool((strengths or "").strip()),
        "ncs_source": ncs_source,
        "ncs_error": ncs_error,
        "extracted_focus_terms": vision_terms,
        "subcategory_text_preview": subcategory_text[:800],
        "small_categories": small_categories,
        "core_small_categories": core_small_categories,
        "inferred_keywords": inferred_keywords,
        "reviewed_keywords": reviewed_keywords,
        "ncs_matches": ncs_matches,
        "ncs_context": ncs_context,
        "strategy": strategy,
    }
