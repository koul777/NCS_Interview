from __future__ import annotations

import json
import os
import base64
import re
import subprocess
import tempfile
import zlib
import uuid
import shutil
from urllib.parse import quote
from collections import Counter
from typing import Any
from xml.etree import ElementTree as ET

import httpx

from app.services.external_api import fetch_ncs
from app.services.ncs import map_ncs
from app.settings import settings


MOJIBAKE_ALIAS: dict[str, str] = {
    "珥앸Т": "총무",
    "珥앸Т?": "총무",
    "?먯궛愿由?": "자산관리",
    "?먯궛愿由": "자산관리",
    "?먯궛": "자산",
    "?뚭퀎쨌媛먯궗": "회계감사",
    "?뚭퀎": "회계",
    "?щТ?됱젙": "사무행정",
    "?щТ": "사무",
    "遺꾨쪟泥닿퀎": "분류체계",
    "?몃텇瑜?": "세분류",
    "?뚮텇瑜?": "소분류",
    "吏곷Т?섑뻾": "직무수행",
    "?λ젰?⑥쐞": "능력단위",
    "?꾩슂吏??": "필요지식",
    "?꾩슂湲곗닠": "필요기술",
    "臾몄꽌": "문서",
    "?됱젙": "행정",
}


def _count_hangul(text: str) -> int:
    return sum(1 for c in text if "\uac00" <= c <= "\ud7a3")


def _safe_tmp_root() -> str:
    root = os.path.join(os.getcwd(), ".tmp")
    os.makedirs(root, exist_ok=True)
    return root


def _safe_tmp_dir() -> str:
    path = os.path.join(_safe_tmp_root(), f"run_{uuid.uuid4().hex}")
    os.makedirs(path, exist_ok=True)
    return path


def _repair_mojibake(text: str) -> str:
    """Try to recover UTF-8 text that was decoded as latin-1/cp1252."""
    if not text:
        return text
    candidates = [text]
    for enc in ("latin-1", "cp1252"):
        try:
            repaired = text.encode(enc, errors="ignore").decode("utf-8", errors="ignore")
            if repaired:
                candidates.append(repaired)
        except Exception:
            pass
    best = max(candidates, key=_count_hangul)
    for broken, fixed in MOJIBAKE_ALIAS.items():
        best = best.replace(broken, fixed)
    return best


def extract_pdf_text(file_bytes: bytes) -> str:
    # 1) Preferred extractor: Python313 + pdfminer.
    py313 = r"C:\Python313\python.exe"
    if os.path.exists(py313):
        helper = (
            "from pdfminer.high_level import extract_text\n"
            "import sys\n"
            "t = extract_text(sys.argv[1]) or ''\n"
            "sys.stdout.buffer.write(t.encode('utf-8', 'ignore'))\n"
        )
        try:
            td = _safe_tmp_dir()
            try:
                pdf_path = os.path.join(td, "in.pdf")
                script_path = os.path.join(td, "extract_pdfminer.py")
                with open(pdf_path, "wb") as f:
                    f.write(file_bytes)
                with open(script_path, "w", encoding="utf-8") as f:
                    f.write(helper)
                p = subprocess.run(
                    [py313, script_path, pdf_path],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="ignore",
                    timeout=40,
                    check=False,
                )
                if p.returncode == 0:
                    text = _repair_mojibake((p.stdout or "").strip())
                    # Even if Korean glyph mapping is partially broken, this output is
                    # usually far better than raw binary stream fallback.
                    if len(text) >= 120:
                        return text
            finally:
                shutil.rmtree(td, ignore_errors=True)
        except Exception:
            pass

    # 2) Best-effort standard-library fallback.
    content = file_bytes
    chunks: list[str] = []
    for match in re.finditer(rb"stream[\r\n]+(.*?)[\r\n]+endstream", content, flags=re.S):
        raw = match.group(1)
        stream_data = raw
        for _ in range(2):
            try:
                stream_data = zlib.decompress(stream_data)
                break
            except Exception:
                pass
        text = stream_data.decode("latin-1", errors="ignore")
        for token in re.findall(r"\(([^()]*)\)\s*T[Jj]", text):
            token = token.replace(r"\n", " ").replace(r"\r", " ").replace(r"\t", " ")
            token = token.replace(r"\(", "(").replace(r"\)", ")")
            if token.strip():
                chunks.append(token.strip())
    merged = _repair_mojibake("\n".join(chunks).strip())
    if merged:
        return merged
    return _repair_mojibake(file_bytes.decode("latin-1", errors="ignore"))


def _render_pdf_pages_png_py313(file_bytes: bytes, max_pages: int = 2) -> list[bytes]:
    py313 = r"C:\Python313\python.exe"
    if not os.path.exists(py313):
        return []
    try:
        td = _safe_tmp_dir()
        try:
            pdf_path = os.path.join(td, "in.pdf")
            out_dir = os.path.join(td, "out")
            os.makedirs(out_dir, exist_ok=True)
            with open(pdf_path, "wb") as f:
                f.write(file_bytes)
            script = os.path.join(td, "render_pdf.py")
            code = (
                "import fitz, os, sys\n"
                "pdf_path, out_dir, max_pages = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
                "doc = fitz.open(pdf_path)\n"
                "for i, page in enumerate(doc):\n"
                "    if i >= max_pages:\n"
                "        break\n"
                "    pix = page.get_pixmap(matrix=fitz.Matrix(2.0, 2.0), alpha=False)\n"
                "    pix.save(os.path.join(out_dir, f'page_{i+1}.png'))\n"
            )
            with open(script, "w", encoding="utf-8") as f:
                f.write(code)
            p = subprocess.run(
                [py313, script, pdf_path, out_dir, str(max_pages)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="ignore",
                timeout=45,
                check=False,
            )
            if p.returncode != 0:
                return []
            out: list[bytes] = []
            for name in sorted(os.listdir(out_dir)):
                if not name.lower().endswith(".png"):
                    continue
                with open(os.path.join(out_dir, name), "rb") as f:
                    out.append(f.read())
            return out
        finally:
            shutil.rmtree(td, ignore_errors=True)
    except Exception:
        return []


def extract_focus_terms_from_pdf_vision(file_bytes: bytes, max_pages: int = 2) -> list[str]:
    """
    Use OpenAI vision to extract role keywords when PDF text layer is broken.
    Returns canonical Korean terms suitable for NCS matching.
    """
    api_key = settings.openai_key()
    if not api_key:
        return []
    images = _render_pdf_pages_png_py313(file_bytes=file_bytes, max_pages=max_pages)
    if not images:
        return []

    content: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": (
                "업로드된 직무기술서 이미지에서 직무 분류와 능력단위를 읽고, "
                "NCS 매핑용 핵심 키워드만 JSON으로 추출하세요. "
                "반드시 한국어 명사 키워드만 반환하세요. "
                "예: 총무, 자산관리, 사무행정, 회계감사, 회계처리, 문서관리, 계약관리, 구매관리.\n"
                "형식: {\"focus_terms\":[\"...\"]}"
            ),
        }
    ]
    for img in images:
        data_url = "data:image/png;base64," + base64.b64encode(img).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": data_url}})

    vision_model = os.getenv("OPENAI_VISION_MODEL", "gpt-4o-mini").strip() or "gpt-4o-mini"
    payload = {
        "model": vision_model,
        "messages": [
            {"role": "system", "content": "너는 직무기술서 분석기다. JSON만 출력한다."},
            {"role": "user", "content": content},
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        with httpx.Client(timeout=60.0) as client:
            resp = client.post(f"{settings.openai_base_url}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        obj = json.loads(data["choices"][0]["message"]["content"])
        terms = obj.get("focus_terms", [])
        if not isinstance(terms, list):
            return []
        clean = []
        seen = set()
        for t in terms:
            t = str(t).strip()
            if len(t) < 2:
                continue
            if t not in seen:
                seen.add(t)
                clean.append(t)
        return clean[:20]
    except Exception:
        return []


def _tokenize(text: str) -> list[str]:
    text = _repair_mojibake(text)
    words = re.findall(r"[\uac00-\ud7a3A-Za-z0-9]{2,}", text)
    stop = {
        "및",
        "관련",
        "업무",
        "직무",
        "공공기관",
        "수행",
        "경험",
        "기술",
        "기반",
        "활용",
        "가능",
        "이해",
        "등",
    }
    return [w.lower() for w in words if w.lower() not in stop]


def _extract_focus_terms(jd_text: str) -> list[str]:
    raw_text = jd_text
    jd_text = _repair_mojibake(jd_text)
    lines = [ln.strip() for ln in jd_text.splitlines() if ln.strip()]

    terms: list[str] = []
    focus_labels = ["세분류", "소분류", "능력단위", "직무수행 내용", "필요지식", "필요기술"]
    for ln in lines:
        if any(label in ln for label in focus_labels):
            terms.extend(re.findall(r"[\uac00-\ud7a3]{2,}", ln))

    strong_seeds = [
        "총무",
        "자산관리",
        "사무행정",
        "회계",
        "회계감사",
        "문서관리",
        "행정지원",
        "재무회계",
        "구매",
        "비품",
        "재물조사",
        "전표",
        "결산",
    ]
    low = jd_text.lower()
    for s in strong_seeds:
        if s.lower() in low:
            terms.append(s)

    # Handle broken-text PDFs by direct alias detection.
    for broken, fixed in MOJIBAKE_ALIAS.items():
        if broken in jd_text and len(fixed) >= 2:
            terms.append(fixed)

    # Pattern-level rescue for broken Korean glyph mappings from HWP-origin PDFs.
    rescue_rules = [
        (["珥앸Т"], "총무"),
        (["먯궛", "鍮꾪뭹", "援щℓ", "臾쇳뭹", "재물조사"], "자산관리"),
        (["됱젙", "행정", "?щТ?됱젙"], "사무행정"),
        (["뚭퀎", "회계", "?꾪몴", "결산"], "회계처리"),
        (["媛먯궗", "감사"], "회계감사"),
        (["臾몄꽌", "문서"], "문서관리"),
    ]
    combined = f"{raw_text}\n{jd_text}"
    for needles, fixed in rescue_rules:
        if any(n in combined for n in needles):
            terms.append(fixed)

    dedup: list[str] = []
    seen = set()
    for t in terms:
        t = t.strip()
        if len(t) < 2:
            continue
        if t not in seen:
            dedup.append(t)
            seen.add(t)
    return dedup[:25]


def extract_subcategory_text(jd_text: str) -> str:
    """
    Extract text around '소분류' (preferred) / '세분류' row from JD.
    Works with both normal and partially-broken glyph text.
    """
    src = _repair_mojibake(jd_text)
    lines = [ln.strip() for ln in src.splitlines() if ln.strip()]
    out: list[str] = []
    hit_idx = -1
    for i, ln in enumerate(lines):
        if "소분류" in ln or "?뚮텇瑜?" in ln:
            hit_idx = i
            out.append(ln)
            break
    if hit_idx < 0:
        for i, ln in enumerate(lines):
            if "세분류" in ln or "?몃텇瑜?" in ln:
                hit_idx = i
                out.append(ln)
                break
    if hit_idx < 0:
        for i, ln in enumerate(lines):
            if "분류체계" in ln or "遺꾨쪟泥닿퀎" in ln:
                hit_idx = i
                out.append(ln)
                break
    if hit_idx >= 0:
        for j in range(hit_idx + 1, min(hit_idx + 6, len(lines))):
            out.append(lines[j])
    if not out:
        # Fallback: include 분류체계/소분류/능력단위 lines
        for ln in lines:
            if any(k in ln for k in ["분류체계", "소분류", "능력단위", "직무수행", "세분류", "?뚮텇瑜?", "?몃텇瑜?"]):
                out.append(ln)
    return "\n".join(out)[:1200]


def extract_small_categories_from_jd(jd_text: str) -> list[str]:
    """
    Extract 소분류 labels (e.g., 총무/일반사무/회계) from JD table text.
    """
    src = _repair_mojibake(jd_text)
    lines = [ln.strip() for ln in src.splitlines() if ln.strip()]
    line = ""
    for i, ln in enumerate(lines):
        if "소분류" in ln or "?뚮텇瑜?" in ln:
            # next lines usually contain actual category names
            line = " ".join(lines[i + 1 : min(i + 4, len(lines))])
            break
    if not line:
        line = src
    combined = f"{line}\n{src}"

    # Prefer known labels first.
    known = ["총무", "일반사무", "회계", "인사", "재무회계", "사무행정"]
    out: list[str] = []
    for k in known:
        if k in combined and k not in out:
            out.append(k)

    # Broken glyph fallback aliases.
    alias_hits = {
        "珥앸Т": "총무",
        "?쇰컲?щТ": "일반사무",
        "?뚭퀎": "회계",
    }
    for broken, fixed in alias_hits.items():
        if broken in combined and fixed not in out:
            out.append(fixed)

    # Keep target order for this JD family.
    priority = {"총무": 0, "일반사무": 1, "회계": 2}
    out = sorted(set(out), key=lambda x: priority.get(x, 9))
    return out[:8]


def infer_keywords_from_subcategory_ai(subcategory_text: str, jd_text: str) -> list[str]:
    """
    AI infers canonical Korean keywords from subcategory context.
    """
    combined = _repair_mojibake(f"{subcategory_text}\n{jd_text}")
    deterministic_rules = [
        (["총무", "珥앸Т"], "\uCD1D\uBB34"),
        (["자산관리", "?먯궛愿由?", "자산", "鍮꾪뭹", "재물조사"], "\uC790\uC0B0\uAD00\uB9AC"),
        (["사무행정", "?щТ?됱젙", "행정", "일반사무"], "\uC0AC\uBB34\uD589\uC815"),
        (["회계감사", "?뚭퀎쨌媛먯궗", "감사"], "\uD68C\uACC4\uAC10\uC0AC"),
        (["회계", "?뚭퀎", "전표", "결산"], "\uD68C\uACC4\uCC98\uB9AC"),
    ]
    deterministic: list[str] = []
    for needles, label in deterministic_rules:
        if any(n in combined for n in needles):
            deterministic.append(label)
    if deterministic:
        # 소분류 우선: 총무가 있으면 맨 앞으로
        deterministic = sorted(set(deterministic), key=lambda x: 0 if x == "\uCD1D\uBB34" else 1)
        return deterministic[:12]

    api_key = settings.openai_key()
    if not api_key:
        return []
    prompt = (
        "직무기술서의 소분류(우선)/세분류 텍스트를 보고 NCS 검색용 핵심 단어를 추론하세요.\n"
        "출력 JSON만: {\"keywords\":[\"...\"]}\n"
        "규칙: 한국어 명사만, 중복 제거, 2~10자, 최대 12개.\n"
        "우선순위: 소분류 > 세분류 > 능력단위 > 직무수행.\n"
        f"[소분류/세분류텍스트]\n{subcategory_text}\n"
        f"[직무기술서발췌]\n{jd_text[:3000]}"
    )
    payload = {
        "model": settings.openai_model,
        "messages": [
            {"role": "system", "content": "너는 NCS 키워드 추론기다. JSON만 출력한다."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(f"{settings.openai_base_url}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        obj = json.loads(data["choices"][0]["message"]["content"])
        kws = obj.get("keywords", [])
        if not isinstance(kws, list):
            return []
        out: list[str] = []
        seen = set()
        for k in kws:
            t = str(k).strip()
            if len(t) < 2 or len(t) > 10:
                continue
            if t not in seen:
                seen.add(t)
                out.append(t)
        return out[:12]
    except Exception:
        return []


def review_ocr_terms_with_openai(terms: list[str], jd_text: str) -> list[str]:
    """
    Review OCR/extracted terms with OpenAI and normalize to clean Korean keywords.
    """
    clean_terms = [str(t).strip() for t in (terms or []) if str(t).strip()]
    if not clean_terms:
        return []
    api_key = settings.openai_key()
    if not api_key:
        return clean_terms[:12]

    prompt = (
        "아래 OCR/추출 단어 목록을 검토해 오탈자/깨진단어를 교정하고 "
        "NCS 검색에 적합한 한국어 키워드로 정규화하세요.\n"
        "출력 JSON만: {\"keywords\":[\"...\"]}\n"
        "규칙: 한국어 명사, 중복제거, 최대 12개, 의미가 애매한 단어는 제거.\n"
        f"[추출단어]{json.dumps(clean_terms, ensure_ascii=False)}\n"
        f"[직무기술서발췌]{jd_text[:2500]}"
    )
    payload = {
        "model": settings.openai_model,
        "messages": [
            {"role": "system", "content": "너는 OCR 교정기다. JSON만 출력한다."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.post(f"{settings.openai_base_url}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        obj = json.loads(data["choices"][0]["message"]["content"])
        kws = obj.get("keywords", [])
        if not isinstance(kws, list):
            return clean_terms[:12]
        out: list[str] = []
        seen = set()
        for k in kws:
            v = str(k).strip()
            if len(v) < 2:
                continue
            if v not in seen:
                seen.add(v)
                out.append(v)
        return out[:12] or clean_terms[:12]
    except Exception:
        return clean_terms[:12]


def match_ncs_by_inferred_keywords(
    inferred_keywords: list[str],
    ncs_items: list[dict[str, Any]],
    top_k: int = 5,
) -> list[dict[str, Any]]:
    if not inferred_keywords or not ncs_items:
        return []
    kws = [k.lower() for k in inferred_keywords]
    scored: list[dict[str, Any]] = []
    for it in ncs_items:
        hay = _repair_mojibake(
            " ".join(
                [
                    str(it.get("ncsSubdCdnm", "")),
                    str(it.get("ncsSclasCdnm", "")),
                    str(it.get("compeUnitName", "")),
                    str(it.get("compeUnitDef", "")),
                ]
            )
        ).lower()
        hits = [k for k in kws if k in hay]
        if not hits:
            continue
        score = len(hits) * 1.5
        # emphasize exact subcategory hit
        sub = str(it.get("ncsSubdCdnm", "")).lower()
        score += sum(1.5 for k in kws if k in sub)
        scored.append(
            {
                "ncsClCd": it.get("ncsClCd", ""),
                "compeUnitName": it.get("compeUnitName", ""),
                "compeUnitLevel": it.get("compeUnitLevel", ""),
                "ncsSubdCdnm": it.get("ncsSubdCdnm", ""),
                "score": round(score, 3),
                "matched_keywords": hits[:8],
            }
        )
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:top_k]


def build_notice_context_from_jd(jd_text: str, notice_text: str, max_chars: int = 4000) -> str:
    """
    Keep only notice lines that overlap with JD terms so multi-role notices do not dominate.
    """
    if not notice_text.strip():
        return ""
    jd_terms = _extract_focus_terms(jd_text)
    jd_terms += _tokenize(jd_text)[:20]
    jd_terms = [t for t in jd_terms if len(t) >= 2]
    if not jd_terms:
        return notice_text[:max_chars]

    picked: list[str] = []
    for ln in notice_text.splitlines():
        s = ln.strip()
        if not s:
            continue
        if any(t in s for t in jd_terms):
            picked.append(s)
    if not picked:
        return notice_text[:max_chars]
    return "\n".join(picked)[:max_chars]


def _parse_items(content_type: str, body: str) -> list[dict[str, Any]]:
    if "json" in content_type.lower():
        obj = json.loads(body)
        body_obj = (obj.get("response") or {}).get("body") or {}
        items_obj = (body_obj.get("items") or {})
        # Typical data.go.kr shape
        items = items_obj.get("item")
        if isinstance(items, list):
            return items
        if isinstance(items, dict):
            return [items]
        # Q-Net shape can be response.body.root.items.ncsInfo
        root_obj = body_obj.get("root") or {}
        q_items = (root_obj.get("items") or {}).get("ncsInfo")
        if isinstance(q_items, list):
            return q_items
        if isinstance(q_items, dict):
            return [q_items]
        return []
    root = ET.fromstring(body)
    out = []
    nodes = root.findall(".//item")
    if not nodes:
        nodes = root.findall(".//ncsInfo")
    if not nodes:
        nodes = root.findall(".//row")
    for item in nodes:
        out.append(
            {
                "ncsClCd": (item.findtext("ncsClCd") or item.findtext("compUnitCd") or "").strip(),
                "compeUnitName": (item.findtext("compeUnitName") or item.findtext("compUnitNm") or "").strip(),
                "compeUnitLevel": (item.findtext("compeUnitLevel") or item.findtext("compUnitLevel") or "").strip(),
                "ncsLclasCdnm": (item.findtext("ncsLclasCdnm") or item.findtext("ncsL") or "").strip(),
                "ncsMclasCdnm": (item.findtext("ncsMclasCdnm") or item.findtext("ncsM") or "").strip(),
                "ncsSclasCdnm": (item.findtext("ncsSclasCdnm") or item.findtext("ncsS") or "").strip(),
                "ncsSubdCdnm": (item.findtext("ncsSubdCdnm") or "").strip(),
                "compeUnitDef": (item.findtext("compeUnitDef") or item.findtext("compUnitDef") or "").strip(),
                "ncsJobCd": (item.findtext("ncsJobCd") or item.findtext("dutyCd") or "").strip(),
            }
        )
    return out


def _ncs_base_candidates() -> list[str]:
    custom = os.getenv("NCS_BASE_URLS", "").strip()
    bases: list[str] = []
    if custom:
        for x in custom.split(","):
            b = x.strip()
            if b:
                bases.append(b if b.endswith("/") else f"{b}/")
    bases.append(settings.ncs_base_url if settings.ncs_base_url.endswith("/") else f"{settings.ncs_base_url}/")
    bases.append("https://c.q-net.or.kr/openapi/")
    bases.append("https://www.ncs.go.kr/api/")
    dedup: list[str] = []
    seen = set()
    for b in bases:
        if b not in seen:
            dedup.append(b)
            seen.add(b)
    return dedup


def _ncs_param_variants(page: int, num_of_rows: int, key: str) -> list[dict[str, Any]]:
    enc = quote(key, safe="")
    common = {"pageNo": page, "numOfRows": num_of_rows, "type": "xml"}
    variants = [
        {**common, "serviceKey": key},
        {**common, "ServiceKey": key},
        {**common, "serviceKey": enc},
        {**common, "ServiceKey": enc},
        {"pageNo": page, "numOfRows": num_of_rows, "serviceKey": key},
        {"pageNo": page, "numOfRows": num_of_rows, "ServiceKey": key},
    ]
    return variants


def fetch_ncs_units_for_matching(path: str, max_pages: int = 12, num_of_rows: int = 120) -> list[dict[str, Any]]:
    service_key = settings.ncs_key()
    if not service_key:
        return []
    rel_path = path.strip().lstrip("/") or "Ncs1info/ncsinfo.do"
    path_candidates = [rel_path]
    if rel_path.lower() != "ncs1info/ncsinfo.do":
        path_candidates.append("Ncs1info/ncsinfo.do")

    for base in _ncs_base_candidates():
        for rel in path_candidates:
            all_items: list[dict[str, Any]] = []
            for page in range(1, max_pages + 1):
                page_items: list[dict[str, Any]] = []
                for params in _ncs_param_variants(page=page, num_of_rows=num_of_rows, key=service_key):
                    try:
                        with httpx.Client(timeout=14.0) as client:
                            resp = client.get(f"{base}{rel}", params=params)
                        if resp.status_code >= 400:
                            continue
                        parsed = _parse_items(resp.headers.get("content-type", ""), resp.text)
                        if parsed:
                            page_items = parsed
                            break
                    except Exception:
                        continue
                if not page_items:
                    # If we already got some pages, assume end of pages.
                    if all_items:
                        break
                    # First page empty: this base/path combo likely invalid.
                    all_items = []
                    break
                all_items.extend(page_items)
            if all_items:
                return all_items
    return []


def fetch_ncs_units_v18_by_sclass(sclass_terms: list[str], max_job_codes: int = 6) -> list[dict[str, Any]]:
    """
    V1.8 flow for ncs.go.kr/api:
    1) openapi5.do (분류체계) -> find ncsJobCd by ncsSclasCdnm
    2) openapi3.do (능력단위) -> fetch ncsClCd/compeUnitName by ncsJobCd
    """
    service_key = settings.ncs_key()
    if not service_key:
        return []
    terms = [t.strip() for t in (sclass_terms or []) if t.strip()]
    if not terms:
        return []
    key_variants = [service_key, quote(service_key, safe="")]
    base_variants = ["https://www.ncs.go.kr/api/", "http://www.ncs.go.kr/api/"]

    class_rows: list[dict[str, Any]] = []
    # Step 1: classification rows (openapi5)
    for base in base_variants:
        got = False
        for k in key_variants:
            for key_name in ("serviceKey", "ServiceKey"):
                try:
                    page_rows: list[dict[str, Any]] = []
                    for page in range(1, 31):
                        with httpx.Client(timeout=12.0) as client:
                            r = client.get(
                                f"{base}openapi5.do",
                                params={key_name: k, "returnType": "xml", "pageNo": page, "numOfRows": 300},
                            )
                        if r.status_code != 200:
                            break
                        rows = _parse_items(r.headers.get("content-type", ""), r.text)
                        if not rows:
                            break
                        page_rows.extend(rows)
                    if page_rows:
                        class_rows = page_rows
                        got = True
                        break
                except Exception:
                    continue
            if got:
                break
        if got:
            break
    if not class_rows:
        return []

    def _norm(v: str) -> str:
        return (v or "").replace(" ", "").strip().lower()

    term_norm = {_norm(t) for t in terms}
    job_codes: list[tuple[str, str]] = []
    seen = set()
    for row in class_rows:
        s = _norm(str(row.get("ncsSclasCdnm", "")))
        j = str(row.get("ncsJobCd", "")).strip()
        if not s or not j:
            continue
        if s in term_norm and j not in seen:
            seen.add(j)
            job_codes.append((j, row.get("ncsSclasCdnm", "")))
            if len(job_codes) >= max_job_codes:
                break
    if not job_codes:
        return []

    # Step 2: unit rows by job code
    out: list[dict[str, Any]] = []
    seen_code = set()
    for job_code, sclas_name in job_codes:
        for base in base_variants:
            got = False
            for k in key_variants:
                for key_name in ("serviceKey", "ServiceKey"):
                    try:
                        for job_param in ("ncsJobCd", "dutyCd"):
                            page_rows: list[dict[str, Any]] = []
                            for page in range(1, 16):
                                with httpx.Client(timeout=12.0) as client:
                                    r = client.get(
                                        f"{base}openapi3.do",
                                        params={
                                            key_name: k,
                                            "returnType": "xml",
                                            "pageNo": page,
                                            "numOfRows": 200,
                                            job_param: job_code,
                                        },
                                    )
                                if r.status_code != 200:
                                    break
                                rows = _parse_items(r.headers.get("content-type", ""), r.text)
                                if not rows:
                                    break
                                page_rows.extend(rows)
                            if not page_rows:
                                continue
                            for it in page_rows:
                                c = str(it.get("ncsClCd", "")).strip()
                                if not c or c in seen_code:
                                    continue
                                seen_code.add(c)
                                out.append(
                                    {
                                        "ncsClCd": c,
                                        "compeUnitName": it.get("compeUnitName", ""),
                                        "compeUnitLevel": it.get("compeUnitLevel", ""),
                                        "ncsSclasCdnm": it.get("ncsSclasCdnm", "") or sclas_name,
                                        "ncsSubdCdnm": it.get("ncsSubdCdnm", ""),
                                        "compeUnitDef": it.get("compeUnitDef", ""),
                                        "ncsJobCd": it.get("ncsJobCd", "") or job_code,
                                    }
                                )
                            got = True
                            break
                        if got:
                            break
                    except Exception:
                        continue
                if got:
                    break
            if got:
                break
    return out


def _hrdk_base_url() -> str:
    base = os.getenv("NCS_HRDK_BASE_URL", "https://apis.data.go.kr/B490007/hrdkapi").strip()
    return base.rstrip("/")


def _try_get_json(url: str, params: dict[str, Any], timeout: float = 12.0) -> dict[str, Any] | None:
    try:
        with httpx.Client(timeout=timeout) as client:
            r = client.get(url, params=params)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def _extract_hrdk_items(obj: dict[str, Any]) -> list[dict[str, Any]]:
    # HRDK payload shape:
    # { "response": { "header": {...}, "body": { "items": { "item": [...] }}}}
    body = obj.get("body") or ((obj.get("response") or {}).get("body") or {})
    items = (body.get("items") or {}).get("item")
    if isinstance(items, list):
        return items
    if isinstance(items, dict):
        return [items]
    return []


def _hrdk_call(op: str, extra: dict[str, Any]) -> list[dict[str, Any]]:
    base = _hrdk_base_url()
    key = settings.ncs_key()
    if not key:
        return []
    key_vars = [key, quote(key, safe="")]
    ncs_degr = (os.getenv("NCS_DEGR", "") or "").strip()
    for key_name in ("serviceKey", "ServiceKey"):
        for kval in key_vars:
            common = {"pageNo": "1", "numOfRows": "300", "USG_YN": "Y", key_name: kval}
            if ncs_degr:
                common["NCS_DEGR"] = ncs_degr
            variants = [
                dict(common),
                dict(common, type="json"),
                dict(common, resultType="json"),
                dict(common, returnType="json"),
            ]
            for params in variants:
                params.update(extra)
                obj = _try_get_json(f"{base}/{op}", params=params, timeout=14.0)
                if not obj:
                    continue
                header = obj.get("header") or ((obj.get("response") or {}).get("header") or {})
                rc = str(header.get("resultCode", ""))
                # 03: no data for this parameter; continue other variants/keywords.
                if rc and rc not in {"200", "00", "03"}:
                    continue
                rows = _extract_hrdk_items(obj)
                if rows:
                    return rows
    return []


def fetch_ncs_units_hrdk_by_sclass_names(sclass_names: list[str], max_sclass: int = 6) -> list[dict[str, Any]]:
    """
    HRDK API flow (keyword-first, no full taxonomy crawl):
    1) NCS007 keyword search by 소분류명 후보
    2) exact/partial match on NCS_SCLAS_CDNM
    3) if NCS_CL_CD missing, resolve via NCS005 with code tuple
    """
    terms: list[str] = []
    for t in (sclass_names or []):
        s = str(t).strip()
        if s and s not in terms:
            terms.append(s)
    if not terms:
        return []

    def _norm(v: str) -> str:
        return (v or "").replace(" ", "").strip().lower()

    out: list[dict[str, Any]] = []
    seen = set()
    for term in terms[:max_sclass]:
        t_norm = _norm(term)
        rows: list[dict[str, Any]] = []
        # LVL 값은 제공기관별 해석이 달라 다중 시도로 조회 안정화.
        for lvl in ("3", "4", "5", "2", "1"):
            rows.extend(
                _hrdk_call(
                    "NCS007",
                    {
                        "LVL": lvl,
                        "SWRD": term,
                        "SNUM": "1",
                        "ENUM": "100",
                    },
                )
            )
            if rows:
                break

        for row in rows:
            s_nm = str(row.get("NCS_SCLAS_CDNM", "")).strip()
            s_norm = _norm(s_nm)
            if not s_nm:
                continue
            exact = s_norm == t_norm
            partial = (t_norm in s_norm) or (s_norm in t_norm)
            if not (exact or partial):
                continue

            cl = str(row.get("NCS_CL_CD", "")).strip()
            compe_name = str(row.get("COMPE_UNIT_NAME", "")).strip()
            compe_level = str(row.get("COMPE_UNIT_LEVEL", "")).strip()
            compe_def = str(row.get("COMPE_UNIT_DEF", "")).strip()
            subd_nm = str(row.get("NCS_SUBD_CDNM", "")).strip()
            l_cd = str(row.get("NCS_LCLAS_CD", "")).strip()
            m_cd = str(row.get("NCS_MCLAS_CD", "")).strip()
            s_cd = str(row.get("NCS_SCLAS_CD", "")).strip()
            subd_cd = str(row.get("NCS_SUBD_CD", "")).strip()

            # NCS007에서 능력단위 코드가 비어 있으면 NCS005로 보강.
            if (not cl or not compe_name) and l_cd and m_cd and s_cd and subd_cd:
                units = _hrdk_call(
                    "NCS005",
                    {
                        "NCS_LCLAS_CD": l_cd,
                        "NCS_MCLAS_CD": m_cd,
                        "NCS_SCLAS_CD": s_cd,
                        "NCS_SUBD_CD": subd_cd,
                    },
                )
                if units:
                    u = units[0]
                    cl = cl or str(u.get("NCS_CL_CD", "")).strip()
                    compe_name = compe_name or str(u.get("COMPE_UNIT_NAME", "")).strip()
                    compe_level = compe_level or str(u.get("COMPE_UNIT_LEVEL", "")).strip()
                    compe_def = compe_def or str(u.get("COMPE_UNIT_DEF", "")).strip()

            if not cl:
                continue
            if cl in seen:
                continue
            seen.add(cl)
            out.append(
                {
                    "ncsClCd": cl,
                    "compeUnitName": compe_name,
                    "compeUnitLevel": compe_level,
                    "ncsSclasCdnm": s_nm,
                    "ncsSubdCdnm": subd_nm,
                    "compeUnitDef": compe_def,
                    "score": 1.0 if exact else 0.7,
                    "matched_keywords": [term],
                }
            )

    out.sort(key=lambda x: (float(x.get("score", 0.0)), str(x.get("compeUnitLevel", ""))), reverse=True)
    return out[:50]


def diagnose_ncs_hrdk() -> dict[str, Any]:
    """
    Diagnose HRDK NCS API connectivity with NCS001 first-page call.
    """
    key = settings.ncs_key()
    if not key:
        return {"ok": False, "message": "NCS key is missing.", "endpoint": _hrdk_base_url(), "samples": []}

    base = _hrdk_base_url()
    samples: list[dict[str, Any]] = []
    for key_name in ("serviceKey", "ServiceKey"):
        for kval in (key, quote(key, safe="")):
            params = {"pageNo": "1", "numOfRows": "3", key_name: kval}
            try:
                with httpx.Client(timeout=12.0) as client:
                    r = client.get(f"{base}/NCS001", params=params)
                preview = (r.text or "")[:300]
                row: dict[str, Any] = {"key_name": key_name, "status": r.status_code, "preview": preview}
                if r.status_code == 200:
                    try:
                        obj = r.json()
                    except Exception:
                        obj = {}
                    header = obj.get("header") or ((obj.get("response") or {}).get("header") or {})
                    code = str(header.get("resultCode", ""))
                    msg = str(header.get("resultMsg", ""))
                    items = _extract_hrdk_items(obj) if obj else []
                    row["resultCode"] = code
                    row["resultMsg"] = msg
                    row["count"] = len(items)
                    if code in {"200", "00"} and items:
                        return {
                            "ok": True,
                            "message": "HRDK NCS API is reachable.",
                            "endpoint": base,
                            "sample_count": len(items),
                            "samples": samples + [row],
                        }
                samples.append(row)
            except Exception as e:
                samples.append({"key_name": key_name, "status": None, "error": str(e)})

    return {
        "ok": False,
        "message": "HRDK NCS API call failed. Check service key/encoding/approval scope.",
        "endpoint": base,
        "samples": samples,
    }


def diagnose_ncs_api(path: str) -> str:
    """Return human-readable diagnostic for NCS API first-page call."""
    service_key = settings.ncs_key()
    if not service_key:
        return "NCS 키가 비어 있습니다."
    rel = path.strip().lstrip("/") or "Ncs1info/ncsinfo.do"
    key_candidates = [service_key, quote(service_key, safe="")]
    for base in _ncs_base_candidates():
        url = f"{base}{rel}"
        for key in key_candidates:
            for key_name in ("ServiceKey", "serviceKey"):
                try:
                    with httpx.Client(timeout=12.0) as client:
                        r = client.get(url, params={key_name: key, "type": "xml", "pageNo": 1, "numOfRows": 1})
                    text = r.text or ""
                    if "SERVICE ACCESS DENIED" in text.upper():
                        return "NCS API 서비스 접근 거부(20): 해당 키가 이 서비스에 활용신청/승인되지 않았거나 권한이 없습니다."
                    if "DEADLINE HAS EXPIRED" in text.upper():
                        return "NCS API 키 만료(31) 상태입니다."
                    if "UNREGISTERED IP" in text.upper():
                        return "NCS API 등록되지 않은 IP(32) 오류입니다."
                    items = _parse_items(r.headers.get("content-type", ""), text)
                    if items:
                        return "NCS API 응답은 정상입니다(데이터 수신 확인)."
                except Exception as e:
                    last = str(e)
                    continue
    return "NCS API 연결 실패: 엔드포인트/ServiceKey(인코딩)/권한 상태를 확인하세요."


def diagnose_ncs_v18_flow(sample_job_cd: str = "02020101") -> dict[str, Any]:
    """
    Diagnose ncs.go.kr V1.8 endpoints:
    - openapi5.do (분류체계)
    - openapi3.do (능력단위 by job code)
    """
    service_key = settings.ncs_key()
    if not service_key:
        return {"ok": False, "message": "NCS 키가 없습니다.", "steps": []}

    key_variants = [service_key, quote(service_key, safe="")]
    base_variants = ["https://www.ncs.go.kr/api/", "http://www.ncs.go.kr/api/"]
    steps: list[dict[str, Any]] = []

    def _call(url: str, params: dict[str, Any]) -> tuple[int | None, str]:
        try:
            with httpx.Client(timeout=10.0) as client:
                r = client.get(url, params=params)
            return r.status_code, (r.text or "")
        except Exception as e:
            return None, str(e)

    # Step A: openapi5
    openapi5_ok = False
    for base in base_variants:
        for key_name in ("serviceKey", "ServiceKey"):
            for key in key_variants:
                status, body = _call(
                    f"{base}openapi5.do",
                    {key_name: key, "returnType": "xml", "pageNo": 1, "numOfRows": 3},
                )
                row = {
                    "endpoint": f"{base}openapi5.do",
                    "key_name": key_name,
                    "status": status,
                    "preview": body,
                }
                if status == 200 and "SERVICE ACCESS DENIED" not in body.upper():
                    try:
                        parsed = _parse_items("xml", body)
                    except Exception as e:
                        parsed = []
                        row["parse_error"] = str(e)
                    row["parsed_count"] = len(parsed)
                    if parsed:
                        openapi5_ok = True
                        row["ok"] = True
                        row["preview"] = body[:400]
                        steps.append(row)
                        break
                row["preview"] = body[:400]
                row["ok"] = False
                steps.append(row)
            if openapi5_ok:
                break
        if openapi5_ok:
            break

    # Step B: openapi3
    openapi3_ok = False
    for base in base_variants:
        for key_name in ("serviceKey", "ServiceKey"):
            for key in key_variants:
                for job_param in ("ncsJobCd", "dutyCd"):
                    status, body = _call(
                        f"{base}openapi3.do",
                        {
                            key_name: key,
                            "returnType": "xml",
                            "pageNo": 1,
                            "numOfRows": 3,
                            job_param: sample_job_cd,
                        },
                    )
                    row = {
                        "endpoint": f"{base}openapi3.do",
                        "key_name": key_name,
                        "job_param": job_param,
                        "status": status,
                        "preview": body,
                    }
                    if status == 200 and "SERVICE ACCESS DENIED" not in body.upper():
                        try:
                            parsed = _parse_items("xml", body)
                        except Exception as e:
                            parsed = []
                            row["parse_error"] = str(e)
                        row["parsed_count"] = len(parsed)
                        if parsed:
                            openapi3_ok = True
                            row["ok"] = True
                            row["preview"] = body[:400]
                            steps.append(row)
                            break
                    row["preview"] = body[:400]
                    row["ok"] = False
                    steps.append(row)
                if openapi3_ok:
                    break
            if openapi3_ok:
                break
        if openapi3_ok:
            break

    ok = openapi5_ok and openapi3_ok
    message = "NCS V1.8 연결 정상" if ok else "NCS V1.8 연결 실패(상세 단계 확인 필요)"
    return {"ok": ok, "message": message, "steps": steps}


def match_ncs_by_keywords(jd_text: str, ncs_items: list[dict[str, Any]], top_k: int = 5) -> list[dict[str, Any]]:
    jd_text = _repair_mojibake(jd_text)
    tokens = _tokenize(jd_text)
    if not tokens:
        return []
    tf = Counter(tokens)
    top_tokens = [t for t, _ in tf.most_common(50)]
    focus_terms = [t.lower() for t in _extract_focus_terms(jd_text)]

    scored = []
    for it in ncs_items:
        hay = _repair_mojibake(
            " ".join(
                [
                    str(it.get("ncsSubdCdnm", "")),
                    str(it.get("compeUnitName", "")),
                    str(it.get("compeUnitDef", "")),
                    str(it.get("ncsSclasCdnm", "")),
                    str(it.get("ncsMclasCdnm", "")),
                ]
            )
        ).lower()

        hit_tokens = [t for t in top_tokens if t in hay]
        focus_hits = [t for t in focus_terms if t and t in hay]
        if not hit_tokens and not focus_hits:
            continue

        # Weighted score: force terms from 세분류/능력단위 to dominate.
        score = len(hit_tokens) * 0.7 + len(focus_hits) * 3.0

        name = str(it.get("compeUnitName", ""))
        if any(k in name for k in ["총무", "자산", "사무", "행정", "회계", "감사"]):
            score += 0.8

        scored.append(
            {
                "ncsClCd": it.get("ncsClCd", ""),
                "compeUnitName": it.get("compeUnitName", ""),
                "compeUnitLevel": it.get("compeUnitLevel", ""),
                "ncsSubdCdnm": it.get("ncsSubdCdnm", ""),
                "score": round(score, 3),
                "matched_keywords": (focus_hits[:6] + hit_tokens[:6]),
            }
        )
    scored.sort(key=lambda x: x["score"], reverse=True)
    return scored[:top_k]


def ai_select_ncs_from_api_items(
    jd_text: str,
    notice_text: str,
    ncs_items: list[dict[str, Any]],
    top_k: int = 5,
) -> list[dict[str, Any]]:
    """
    Select closest NCS codes from API-provided items using AI reasoning.
    No hardcoded domain fallback codes are used here.
    """
    api_key = settings.openai_key()
    if not api_key or not ncs_items:
        return []

    # Keep prompt size bounded while preserving searchable candidates.
    # Prioritize items that include office/admin/accounting words if present.
    seeded = []
    seed_words = ["총무", "자산", "사무", "행정", "회계", "감사", "문서", "구매", "계약", "전표", "결산"]
    for it in ncs_items:
        hay = " ".join(
            [
                str(it.get("compeUnitName", "")),
                str(it.get("ncsSubdCdnm", "")),
                str(it.get("compeUnitDef", "")),
                str(it.get("ncsSclasCdnm", "")),
            ]
        )
        if any(w in hay for w in seed_words):
            seeded.append(it)
    candidates = (seeded + ncs_items)[:400]

    prompt = (
        "직무기술서와 공고문을 보고, 후보 NCS 목록에서 가장 가까운 능력단위 코드를 고르세요.\n"
        "반드시 후보 목록에 있는 코드만 선택하세요.\n"
        "출력은 JSON만: {\"selected\":[{\"ncsClCd\":\"...\",\"reason\":\"...\",\"score\":0.0}]}\n"
        "score는 0~1.\n"
        f"[직무기술서]{jd_text[:9000]}\n"
        f"[공고문]{notice_text[:4000]}\n"
        f"[후보목록]{json.dumps(candidates, ensure_ascii=False)}"
    )
    payload = {
        "model": settings.openai_model,
        "messages": [
            {"role": "system", "content": "너는 NCS 매핑 엔진이다. 후보 목록 밖 코드는 절대 반환하지 않는다."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    try:
        with httpx.Client(timeout=45.0) as client:
            resp = client.post(f"{settings.openai_base_url}/chat/completions", headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        obj = json.loads(data["choices"][0]["message"]["content"])
        selected = obj.get("selected", [])
        if not isinstance(selected, list):
            return []
    except Exception:
        return []

    by_code = {str(it.get("ncsClCd", "")).strip(): it for it in ncs_items if str(it.get("ncsClCd", "")).strip()}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in selected:
        code = str(row.get("ncsClCd", "")).strip()
        if not code or code in seen or code not in by_code:
            continue
        src = by_code[code]
        try:
            score = float(row.get("score", 0.0))
        except Exception:
            score = 0.0
        out.append(
            {
                "ncsClCd": code,
                "compeUnitName": src.get("compeUnitName", ""),
                "compeUnitLevel": src.get("compeUnitLevel", ""),
                "ncsSubdCdnm": src.get("ncsSubdCdnm", ""),
                "score": round(max(0.0, min(score, 1.0)), 3),
                "matched_keywords": [],
                "ai_reason": str(row.get("reason", ""))[:300],
            }
        )
        seen.add(code)
        if len(out) >= top_k:
            break
    return out


def build_ncs_context_pack(
    jd_text: str,
    notice_text: str,
    ncs_items: list[dict[str, Any]],
    ncs_matches: list[dict[str, Any]],
    sibling_limit: int = 5,
) -> dict[str, Any]:
    domain_text = _repair_mojibake(f"{jd_text}\n{notice_text}").strip().lower()
    matched_codes = {str(m.get("ncsClCd", "")) for m in ncs_matches}
    seed_subcats = {str(m.get("ncsSubdCdnm", "")).strip() for m in ncs_matches if str(m.get("ncsSubdCdnm", "")).strip()}

    by_code: dict[str, dict[str, Any]] = {}
    for it in ncs_items:
        code = str(it.get("ncsClCd", "")).strip()
        if code:
            by_code[code] = it

    matched_detailed: list[dict[str, Any]] = []
    for m in ncs_matches:
        code = str(m.get("ncsClCd", "")).strip()
        src = by_code.get(code, {})
        matched_detailed.append(
            {
                "ncsClCd": code,
                "compeUnitName": src.get("compeUnitName", m.get("compeUnitName", "")),
                "compeUnitLevel": src.get("compeUnitLevel", m.get("compeUnitLevel", "")),
                "ncsSubdCdnm": src.get("ncsSubdCdnm", m.get("ncsSubdCdnm", "")),
                "ncsSclasCdnm": src.get("ncsSclasCdnm", ""),
                "ncsMclasCdnm": src.get("ncsMclasCdnm", ""),
                "ncsLclasCdnm": src.get("ncsLclasCdnm", ""),
                "compeUnitDef": src.get("compeUnitDef", ""),
                "score": m.get("score", 0),
            }
        )

    siblings: list[dict[str, Any]] = []
    for it in ncs_items:
        code = str(it.get("ncsClCd", "")).strip()
        if not code or code in matched_codes:
            continue
        sub = str(it.get("ncsSubdCdnm", "")).strip()
        if seed_subcats and sub not in seed_subcats:
            continue
        name = str(it.get("compeUnitName", "")).lower()
        sub_l = sub.lower()
        if domain_text and not any(x and x in domain_text for x in [name, sub_l]):
            continue
        siblings.append(
            {
                "ncsClCd": code,
                "compeUnitName": it.get("compeUnitName", ""),
                "compeUnitLevel": it.get("compeUnitLevel", ""),
                "ncsSubdCdnm": sub,
                "compeUnitDef": it.get("compeUnitDef", ""),
            }
        )
        if len(siblings) >= sibling_limit:
            break

    return {
        "matched_ncs_detailed": matched_detailed,
        "same_subcategory_units": siblings,
        "seed_subcategories": sorted(seed_subcats),
    }


def map_ncs_fallback(jd_text: str, top_k: int = 5) -> list[dict[str, Any]]:
    text = _repair_mojibake(jd_text).lower()
    office_hint = any(k in text for k in ["총무", "사무행정", "자산", "회계", "감사", "문서", "행정"])
    r6000 = "R6000_OFFICE" if office_hint else "R6000_MANAGEMENT"
    fallback = map_ncs(r6000=r6000, text_blob=jd_text, top_k=top_k)
    out: list[dict[str, Any]] = []
    for item in fallback:
        out.append(
            {
                "ncsClCd": item.get("ncsClCd", ""),
                "compeUnitName": item.get("compeUnitName", ""),
                "compeUnitLevel": item.get("compeUnitLevel", ""),
                "ncsSubdCdnm": "",
                "score": float(item.get("score", 0.0)),
                "matched_keywords": [],
            }
        )
    return out


def build_local_question_pack(jd_text: str, strengths: str, ncs_matches: list[dict[str, Any]]) -> dict[str, Any]:
    keywords = _tokenize(jd_text)[:12]
    ncs_terms = [m.get("compeUnitName", "") for m in ncs_matches[:4] if m.get("compeUnitName")]
    by_comp: list[dict[str, Any]] = []
    for idx, name in enumerate(ncs_terms or ["직무수행", "문제해결", "협업"]):
        code = ncs_matches[idx].get("ncsClCd", "") if idx < len(ncs_matches) else ""
        by_comp.append(
            {
                "competency": name,
                "ncsClCd": code,
                "questions": [
                    {
                        "question": f"{name} 역량을 실제 업무에서 발휘한 사례를 설명해 주세요.",
                        "follow_up": "성과를 수치로 설명해 주세요.",
                        "evaluation_points": ["직무적합성", "성과지향", "구체성"],
                    },
                    {
                        "question": f"{name} 역량이 부족했던 상황에서 어떻게 보완했는지 말해 주세요.",
                        "follow_up": "재발 방지를 위해 만든 기준이 있나요?",
                        "evaluation_points": ["문제해결", "학습민첩성", "개선능력"],
                    },
                ],
            }
        )
    notes = [
        f"NCS 연계 키워드: {', '.join(ncs_terms) if ncs_terms else '핵심 NCS 3개'}",
        f"직무 키워드: {', '.join(keywords[:6]) if keywords else '핵심 키워드 6개'}",
        "면접 답변은 STAR 구조로 60~90초 분량으로 준비",
    ]
    if strengths.strip():
        notes.append("개인 경험 입력 시 각 역량 질문마다 본인 사례 1개 이상 연결")
    return {"interview_by_competency": by_comp, "preparation_notes": notes}


def build_strategy_with_openai(
    jd_text: str,
    notice_text: str,
    strengths: str,
    region: str,
    ncs_matches: list[dict[str, Any]],
    ncs_context: dict[str, Any] | None = None,
    desired_job: str = "",
) -> dict[str, Any]:
    api_key = settings.openai_key()
    if not api_key:
        raise RuntimeError("OPENAI_API_KEY is not set")

    strengths = (strengths or "").strip()
    profile_mode = (
        "개인특성 모드: 개인 강점/경험을 반드시 질문에 반영하세요."
        if strengths
        else "개인특성 모드: 개인 강점 입력이 없으므로 JD/NCS 기준으로만 생성하세요."
    )

    prompt = (
        "JSON만 출력하세요.\n"
        "목표: 면접전형 구조화 질문 생성\n"
        "언어 규칙: 모든 문자열은 반드시 한국어만 사용\n"
        "JD(직무기술서)를 1순위 근거로 사용하고, 공고문은 보조 근거로만 사용\n"
        "공고문에 분야가 여러 개여도 업로드된 JD 분야만 대상으로 질문 생성\n"
        "스키마: {"
        '"interview_by_competency":[{"competency":"...","ncsClCd":"...","questions":[{"question":"...","follow_up":"...","evaluation_points":["..."]}]}],' 
        '"preparation_notes":["..."],' 
        '"ncs_link":[{"ncsClCd":"...","compeUnitName":"...","why":"..."}]'
        "}\n"
        "질문은 역량별로 최소 2개 이상, 꼬리질문 포함\n"
        f"{profile_mode}\n"
        f"[희망직무]{desired_job}\n"
        f"[희망지역]{region}\n"
        f"[개인강점]{strengths}\n"
        f"[공고문]{notice_text[:12000]}\n"
        f"[직무기술서]{jd_text[:12000]}\n"
        f"[매칭NCS]{json.dumps(ncs_matches, ensure_ascii=False)}\n"
        f"[NCS컨텍스트]{json.dumps(ncs_context or {}, ensure_ascii=False)}"
    )

    payload = {
        "model": settings.openai_model,
        "messages": [
            {"role": "system", "content": "너는 공공기관 면접 코치다. 반드시 한국어 JSON만 출력한다."},
            {"role": "user", "content": prompt},
        ],
        "temperature": 0.3,
        "response_format": {"type": "json_object"},
    }
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    with httpx.Client(timeout=40.0) as client:
        resp = client.post(f"{settings.openai_base_url}/chat/completions", headers=headers, json=payload)
        resp.raise_for_status()
        data = resp.json()

    obj = json.loads(data["choices"][0]["message"]["content"])
    obj["ncs_candidates_raw"] = ncs_matches
    obj["ncs_context_used"] = ncs_context or {}

    local = build_local_question_pack(jd_text, strengths, ncs_matches)
    obj.setdefault("interview_by_competency", local["interview_by_competency"])
    obj.setdefault("preparation_notes", local["preparation_notes"])
    return obj
