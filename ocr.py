"""OCR "PHIẾU XIN VISA" cards with Claude vision (via the configured proxy).

Pipeline per uploaded photo:
  1. locate  - one call on the whole photo: bounding box + rotation of every card
  2. crop    - cut each card from the ORIGINAL full-resolution photo (padded), rotate upright
  3. read    - one call per card crop (run in parallel), returns the fields as JSON
"""
import base64
import io
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor

import anthropic
from dotenv import load_dotenv
from PIL import Image, ImageOps

load_dotenv(os.path.join(os.path.dirname(__file__), ".env"))

MODEL = os.environ.get("OCR_MODEL") or os.environ.get("ANTHROPIC_MODEL", "claude-opus-5-5")
LOCATE_MODEL = os.environ.get("OCR_LOCATE_MODEL") or MODEL
MAX_SIDE = 1568  # Claude downsizes anything larger, so sending more only costs upload time
PAD = 0.10       # crop padding, fraction of the box size (boxes tend to clip the card edge)

client = anthropic.Anthropic(
    base_url=os.environ.get("ANTHROPIC_BASE_URL"),
    auth_token=os.environ.get("ANTHROPIC_AUTH_TOKEN"),
    api_key=os.environ.get("ANTHROPIC_API_KEY"),
    timeout=180,
    max_retries=3,
)

FORM_DESC = """Mẫu phiếu "PHIẾU XIN VISA" (in sẵn, học sinh viết tay bằng bút) gồm:
- Tên: họ tên học sinh tiếng Việt có dấu
- Lớp: ví dụ 12A4, 11A1, 12A11 (khối 10/11/12 + chữ cái + số)
- Trường: thường "THPT <tên>", ví dụ "THPT Nguyễn Du", "THPT Nguyễn Văn Trỗi"
- SĐT/Zalo: số điện thoại Việt Nam, thường 10 chữ số bắt đầu bằng 0
- "Bạn đang quan tâm hệ nào?" với 3 ô: "Du học Đại học", "Du học Nghề", "Khác\""""

LOCATE_PROMPT = f"""{FORM_DESC}

Tìm MỌI tờ phiếu trong ảnh có phần chữ viết tay nhìn thấy được (bỏ qua phiếu bị che gần hết hoặc phiếu trắng chưa điền).
Với mỗi phiếu trả:
- bounding box bao TRỌN tờ phiếu, toạ độ chuẩn hoá 0-1000 theo chiều rộng (x) và chiều cao (y) của ảnh
- "rot": số độ cần xoay ảnh THEO CHIỀU KIM ĐỒNG HỒ để tiêu đề "PHIẾU XIN VISA" đọc được bình thường (0, 90, 180 hoặc 270)

Trả về DUY NHẤT JSON: {{"cards":[{{"x0":int,"y0":int,"x1":int,"y1":int,"rot":int}}]}}"""

READ_PROMPT = f"""{FORM_DESC}

Ảnh là MỘT tờ phiếu đã được cắt ra (có thể lẫn mép phiếu khác ở rìa - bỏ qua, chỉ đọc phiếu chính, lớn nhất ở giữa).

Quy tắc:
- Chỉ ghi đúng những gì viết trên phiếu. TUYỆT ĐỐI không bịa. Chữ không đọc được -> null.
- Chữ có thể viết tràn ra ngoài dòng kẻ/ra mép giấy - vẫn đọc.
- SĐT: chỉ giữ chữ số. Đếm kỹ từng chữ số; nếu có số bị gạch bỏ thì bỏ qua số đó. Không tự thêm số cho đủ 10.
- "quan_tam": ô được tick/đánh dấu (kể cả dấu tick lệch ra ngoài ô) -> "dai_hoc" | "nghe" | "khac"; không ô nào -> null.
- "confidence": 0-1 cho từng trường; dưới 0.7 nếu phải đoán bất kỳ ký tự nào.
- "ghi_chu": mô tả ngắn chỗ khó đọc/nghi ngờ (nếu có), ngược lại null.
- Nếu ảnh không phải phiếu hoặc phiếu trống: {{"empty": true}}

Trả về DUY NHẤT JSON:
{{"ten": str|null, "lop": str|null, "truong": str|null, "sdt": str|null, "quan_tam": str|null, "ghi_chu": str|null,
 "confidence": {{"ten": float, "lop": float, "truong": float, "sdt": float, "quan_tam": float}}}}"""


# ---------- helpers ----------

def load_image(data: bytes) -> Image.Image:
    im = Image.open(io.BytesIO(data))
    return ImageOps.exif_transpose(im).convert("RGB")


def to_jpeg(im: Image.Image, max_side: int = MAX_SIDE, quality: int = 90) -> bytes:
    im = im.copy()
    im.thumbnail((max_side, max_side), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return buf.getvalue()


def _extract_json(text: str) -> dict:
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError(f"Model không trả JSON: {text[:200]}")
    return json.loads(text[start:end + 1])


def _ask(model: str, jpeg: bytes, prompt: str, max_tokens: int) -> tuple[dict, dict]:
    resp = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                         "data": base64.standard_b64encode(jpeg).decode()}},
            {"type": "text", "text": prompt},
        ]}],
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError("Model từ chối xử lý ảnh")
    text = "".join(b.text for b in resp.content if b.type == "text")
    usage = {"in": resp.usage.input_tokens, "out": resp.usage.output_tokens}
    return _extract_json(text), usage


# ---------- pipeline ----------

def locate_cards(im: Image.Image, model: str) -> tuple[list[dict], dict]:
    data, usage = _ask(model, to_jpeg(im), LOCATE_PROMPT, 4000)
    boxes = []
    for c in data.get("cards", []):
        try:
            x0, y0, x1, y1 = (max(0, min(1000, float(c[k]))) for k in ("x0", "y0", "x1", "y1"))
        except (KeyError, TypeError, ValueError):
            continue
        if x1 - x0 < 20 or y1 - y0 < 20:
            continue
        rot = int(c.get("rot") or 0)
        boxes.append({"box": (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)),
                      "rot": rot if rot in (0, 90, 180, 270) else 0})
    return boxes, usage


def crop_card(im: Image.Image, box, rot: int, pad: float = PAD) -> Image.Image:
    W, H = im.size
    x0, y0, x1, y1 = box
    bw, bh = x1 - x0, y1 - y0
    l = max(0, (x0 - bw * pad) * W / 1000)
    t = max(0, (y0 - bh * pad) * H / 1000)
    r = min(W, (x1 + bw * pad) * W / 1000)
    b = min(H, (y1 + bh * pad) * H / 1000)
    crop = im.crop((int(l), int(t), int(r), int(b)))
    if rot:
        crop = crop.rotate(-rot, expand=True)  # PIL rotates counter-clockwise
    # upscale small crops a bit so handwriting gets more vision tokens
    if max(crop.size) < 1200:
        f = 1200 / max(crop.size)
        crop = crop.resize((int(crop.width * f), int(crop.height * f)), Image.LANCZOS)
    return crop


def read_card(crop_jpeg: bytes, model: str) -> tuple[dict | None, dict]:
    data, usage = _ask(model, crop_jpeg, READ_PROMPT, 2000)
    if data.get("empty"):
        return None, usage
    return normalize_card(data), usage


def process_image(data: bytes, model: str | None = None, locate_model: str | None = None,
                  workers: int = 6) -> dict:
    """Returns {"cards": [{..fields.., "crop": jpeg bytes, "box": [...]}, ...], "usage": {...}}."""
    model = model or MODEL
    locate_model = locate_model or LOCATE_MODEL
    im = load_image(data)
    usage = {"calls": 0, "in": 0, "out": 0}

    def add(u):
        usage["calls"] += 1
        usage["in"] += u["in"]
        usage["out"] += u["out"]

    boxes, u = locate_cards(im, locate_model)
    add(u)
    if not boxes:  # fall back to reading the whole photo as one card
        boxes = [{"box": (0, 0, 1000, 1000), "rot": 0}]

    def work(b):
        """Read one card; if the result looks clipped (missing name / bad phone), retry once
        with a much wider crop - the locate step occasionally returns a tight or shifted box."""
        uses = []
        jpeg = to_jpeg(crop_card(im, b["box"], b["rot"]))
        card, u = read_card(jpeg, model)
        uses.append(u)
        if card is None or any(w.startswith(("Thiếu", "SĐT")) for w in card["warnings"]):
            jpeg2 = to_jpeg(crop_card(im, b["box"], b["rot"], pad=0.35))
            card2, u2 = read_card(jpeg2, model)
            uses.append(u2)
            if card2 is not None and (card is None or len(card2["warnings"]) < len(card["warnings"])):
                card, jpeg = card2, jpeg2
        return card, jpeg, uses

    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(work, boxes))

    cards = []
    for b, (card, jpeg, uses) in zip(boxes, results):
        for u in uses:
            add(u)
        if card is None:
            continue
        card["crop"] = jpeg
        card["box"] = list(b["box"])
        cards.append(card)
    return {"cards": cards, "usage": usage, "model": model}


# ---------- normalisation & validation ----------

PHONE_RE = re.compile(r"^0(3|5|7|8|9)\d{8}$")
CLASS_RE = re.compile(r"^(10|11|12)[A-Z]\d{0,2}$")
INTEREST = {"dai_hoc": "Du học Đại học", "nghe": "Du học Nghề", "khac": "Khác"}


def _clean(s):
    if s is None:
        return None
    s = re.sub(r"\s+", " ", str(s)).strip(" .,:;")
    return s or None


def normalize_card(c: dict) -> dict:
    ten = _clean(c.get("ten"))
    if ten:
        ten = " ".join(w[:1].upper() + w[1:].lower() for w in ten.split())
    lop = _clean(c.get("lop"))
    if lop:
        lop = re.sub(r"[\s.\-/]", "", lop).upper()
    truong = _clean(c.get("truong"))
    if truong:
        truong = re.sub(r"^(T\.?\s*H\.?\s*P\.?\s*T\.?)\s*", "THPT ", truong, flags=re.I).strip()
    sdt = re.sub(r"\D", "", str(c.get("sdt") or "")) or None
    if sdt and sdt.startswith("84") and len(sdt) == 11:
        sdt = "0" + sdt[2:]
    qt = c.get("quan_tam")
    qt_keys = [k.strip() for k in str(qt).split(",") if k.strip() in INTEREST] if qt else []

    conf = c.get("confidence") or {}
    conf = {k: float(conf.get(k, 0) or 0) for k in ("ten", "lop", "truong", "sdt", "quan_tam")}

    return {
        "ten": ten, "lop": lop, "truong": truong, "sdt": sdt,
        "quan_tam": ",".join(qt_keys) or None,
        "ghi_chu": _clean(c.get("ghi_chu")),
        "confidence": conf,
        "warnings": validate(ten, lop, sdt, qt_keys, conf),
    }


def validate(ten, lop, sdt, qt_keys, conf=None) -> list[str]:
    w = []
    if not ten:
        w.append("Thiếu tên")
    if not sdt:
        w.append("Thiếu SĐT")
    elif not PHONE_RE.match(sdt):
        w.append(f"SĐT không hợp lệ ({len(sdt)} số)")
    if lop and not CLASS_RE.match(lop):
        w.append("Lớp sai định dạng")
    if len(qt_keys) > 1:
        w.append("Tick nhiều ô")
    if conf:
        low = [k for k, v in conf.items() if v < 0.7]
        if low:
            w.append("Khó đọc: " + ", ".join(low))
    return w


if __name__ == "__main__":
    import sys
    import time

    model = os.environ.get("TEST_MODEL") or MODEL
    for path in sys.argv[1:]:
        t = time.time()
        with open(path, "rb") as f:
            out = process_image(f.read(), model)
        print(f"== {model} | {os.path.basename(path)} | {time.time() - t:.1f}s | {out['usage']}")
        for c in out["cards"]:
            print("  ", c["ten"], "|", c["lop"], "|", c["truong"], "|", c["sdt"], "|", c["quan_tam"],
                  "|", c["warnings"], "|", c["ghi_chu"])
