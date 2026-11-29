import base64
from io import BytesIO
import json
import re

from langchain_core.messages import HumanMessage
from PIL import Image, ImageOps
from sqlalchemy import text

from app.agent.graph import build_llm
from app.db import engine
from app.image_location import extract_image_location

_MAX_IMAGE_SIDE = 1024
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)


def list_categories() -> list[dict]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT categories_id, key_name, label, color_code "
                "FROM categories ORDER BY categories_id"
            )
        ).fetchall()
    return [dict(row._mapping) for row in rows]


def _extract_json(text_content: str) -> dict | None:
    cleaned = _THINK_RE.sub("", text_content or "").strip()
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def _prepare_image_data_url(image: str) -> str:
    """縮小過大照片並轉成 JPEG data URL，減少 Vision 模型處理時間。"""
    raw_b64 = image.split(",", 1)[1] if image.startswith("data:") and "," in image else image
    fallback = image if image.startswith("data:") else f"data:image/png;base64,{image}"
    try:
        raw_bytes = base64.b64decode(raw_b64)
        with Image.open(BytesIO(raw_bytes)) as img:
            img = ImageOps.exif_transpose(img)
            if max(img.size) > _MAX_IMAGE_SIDE:
                img.thumbnail((_MAX_IMAGE_SIDE, _MAX_IMAGE_SIDE), Image.Resampling.LANCZOS)
            if img.mode != "RGB":
                img = img.convert("RGB")
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=80, optimize=True)
            encoded = base64.b64encode(buf.getvalue()).decode("ascii")
            return f"data:image/jpeg;base64,{encoded}"
    except Exception:
        return fallback


def analyze_images(images: list[str]) -> dict:
    """直接呼叫多模態 LLM（關閉思考模式、不走 ReAct 工具迴圈）分析照片。"""
    # 先從原圖擷取 EXIF GPS，縮圖後 EXIF 會移除。
    location = extract_image_location(images)
    categories = list_categories()
    cat_hint = ", ".join(
        f"{c['key_name']}({c['label']})" for c in categories
    )

    content = [
        {
            "type": "text",
            "text": (
                "你會看到社區居民拍的問題照片，請把它整理成通報表單欄位。\n"
                f"類別清單（key_name 與中文標籤）：{cat_hint}\n"
                '請回應且只回應一個 JSON 物件，格式為：'
                '{"category":"<key_name>","description":"一句話具體描述照片中的狀況"}。\n'
                '不要輸出任何 JSON 以外的文字，不要 markdown。'
                'category 必須是類別清單中的其中一個 key_name，若無法判斷就選 "other"。'
            ),
        },
        *[
            {"type": "image_url", "image_url": _prepare_image_data_url(image)}
            for image in images
        ],
    ]

    llm = build_llm(reasoning=False)
    response = llm.invoke([HumanMessage(content=content)])

    raw = response.content or ""
    if isinstance(raw, list):
        raw = "".join(
            block.get("text", "")
            for block in raw
            if isinstance(block, dict) and block.get("type") == "text"
        )
    parsed = _extract_json(str(raw))
    if not parsed:
        return {
            "error": "AI 無法解析回覆，請再試一次。",
            "raw": str(raw)[:500],
            "location": location,
        }

    key_name = str(parsed.get("category", "")).strip().lower()
    description = str(parsed.get("description", "")).strip()
    category = next((c for c in categories if c["key_name"].lower() == key_name), None)
    if category is None:
        category = next(c for c in categories if c["key_name"] == "other")

    return {
        "category_id": category["categories_id"],
        "key_name": category["key_name"],
        "label": category["label"],
        "description": description,
        "location": location,
    }
