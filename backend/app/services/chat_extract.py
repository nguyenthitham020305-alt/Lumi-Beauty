"""Nhờ Gemini đọc câu hỏi của khách và rút ra tiêu chí tìm kiếm.

VẤN ĐỀ ĐƯỢC GIẢI: trước đây tiêu chí được bóc bằng một từ điển viết tay
(`chat_context.PRODUCT_TYPES` / `SKIN_TYPES`). Từ điển chỉ biết đúng những chữ
đã gõ sẵn nên thua ở ba chỗ:

    "da tôi bị khô và bong tróc"   -> không bắt được gì (mô tả triệu chứng)
    "kem chong nag"                -> mất loại sản phẩm (gõ sai chính tả)
    "serum vitamin C dưới 300k"    -> bỏ mất "vitamin C" (thành phần)

Gemini hiểu tiếng Việt nên xử lý được cả ba. Ở đây nó KHÔNG viết SQL — chỉ trả
về tiêu chí dưới dạng JSON có khuôn cố định, còn câu truy vấn vẫn do code dựng.

AN TOÀN: hàm này không bao giờ ném lỗi ra ngoài. Gemini hỏng, quá tải, hết
quota hay trả về rác thì trả None, và `chatbot.answer` tự lùi về dùng từ điển
cũ — chatbot vẫn chạy đúng như trước khi có file này.
"""
import logging

from flask import current_app
from pydantic import BaseModel, Field

from .chat_context import PRODUCT_TYPES, SKIN_TYPES

log = logging.getLogger(__name__)

# Rút tiêu chí là việc nhẹ hơn nhiều so với viết câu trả lời nên cắt sớm hơn,
# tránh để khách chờ hai lần timeout cộng lại.
TIMEOUT_MS = 10_000
MAX_OUTPUT_TOKENS = 300
# Khong co my pham nao duoi 10.000d. Gia nho hon muc nay chac chan la Gemini
# doc nham con so khac thanh tien - tung thay no bien "20 tuoi" thanh 1 dong.
GIA_TOI_THIEU_HOP_LY = 10_000

_LOAI_SP = sorted(PRODUCT_TYPES)
_LOAI_DA = sorted(SKIN_TYPES)

PROMPT = """Bạn là bộ phân tích câu hỏi của khách tại cửa hàng mỹ phẩm LUMI Beauty.
Đọc hội thoại và rút ra tiêu chí tìm kiếm của câu hỏi MỚI NHẤT. Chỉ trả JSON.

product_type: chọn ĐÚNG MỘT trong danh sách sau, hoặc để trống nếu không rõ:
{loai_sp}

skin_type: chọn ĐÚNG MỘT trong danh sách sau, hoặc để trống:
{loai_da}

concern: vấn đề da khách nêu, viết ngắn bằng tiếng Việt không dấu câu
  (ví dụ: mụn, nám, thâm, bong tróc, lão hoá, lỗ chân lông to, xỉn màu).
  Suy ra từ mô tả triệu chứng: "khô và bong tróc" -> "bong tróc".

ingredient: thành phần khách yêu cầu (ví dụ: vitamin C, niacinamide, tràm trà,
  HA, retinol), hoặc ràng buộc thành phần ("không cồn", "không hương liệu").

brand: tên thương hiệu khách nhắc tới, giữ nguyên cách viết (ví dụ: Innisfree,
  Cerave, La Roche-Posay).

budget_min / budget_max: khoảng giá tính bằng ĐỒNG. "dưới 300k" -> budget_max
  300000. "tầm 500k" -> 350000 đến 650000. Không nêu giá thì để trống.

is_off_topic: true nếu câu hỏi KHÔNG liên quan tới mỹ phẩm, làm đẹp, chăm sóc
  da hay việc mua hàng tại cửa hàng. Câu chào hỏi xã giao để false.

QUY TẮC QUAN TRỌNG:
- Trả về tiêu chí ĐANG CÓ HIỆU LỰC cho câu cuối, tính cả tiêu chí khách nêu ở
  lượt TRƯỚC mà chưa thay đổi. Khách hỏi "kem chống nắng" rồi nhắn "cho da khô"
  thì vẫn là product_type "kem chống nắng" + skin_type "da khô".
- Khách đổi sang loại sản phẩm khác thì bỏ các tiêu chí không còn hợp:
  hỏi "son CLIO" sau khi hỏi kem chống nắng cho da dầu thì KHÔNG giữ "da dầu".
- Sửa lỗi chính tả giúp khách: "kem chong nag" là "kem chống nắng".
- Không tự suy diễn tiêu chí khách chưa hề nói. Khách nói trống không ("kem gì
  đó", "sản phẩm nào") thì để product_type trống, ĐỪNG đoán.
  Ví dụ: "kem trị nám" -> product_type TRỐNG (chữ "kem" chưa cho biết là kem
  dưỡng, kem chống nắng hay kem mắt), concern = "nám".
- budget chỉ điền khi khách nói về TIỀN. Tuổi, số lượng, dung tích, chỉ số SPF
  đều KHÔNG phải giá: "mình 20 tuổi" không có ngân sách nào cả."""


class SearchCriteria(BaseModel):
    """Khuôn JSON ép Gemini trả về đúng cấu trúc."""

    product_type: str = Field(default="", description="Loại sản phẩm, chọn trong danh sách")
    skin_type: str = Field(default="", description="Loại da, chọn trong danh sách")
    concern: str = Field(default="", description="Vấn đề da")
    ingredient: str = Field(default="", description="Thành phần hoặc ràng buộc thành phần")
    brand: str = Field(default="", description="Tên thương hiệu")
    budget_min: int = Field(default=0, description="Giá tối thiểu, đồng")
    budget_max: int = Field(default=0, description="Giá tối đa, đồng")
    is_off_topic: bool = Field(default=False, description="Câu hỏi ngoài chủ đề mỹ phẩm")


def _lam_sach(kq):
    """Bỏ giá trị Gemini bịa ra: loại sản phẩm / loại da phải có thật trong hệ thống."""
    if kq.product_type and kq.product_type not in PRODUCT_TYPES:
        log.info("Gemini tra ve loai san pham la '%s', bo qua", kq.product_type)
        kq.product_type = ""
    if kq.skin_type and kq.skin_type not in SKIN_TYPES:
        log.info("Gemini tra ve loai da la '%s', bo qua", kq.skin_type)
        kq.skin_type = ""
    # Giá âm, hoặc nhỏ tới mức không thể là tiền hàng -> bỏ
    if kq.budget_min < GIA_TOI_THIEU_HOP_LY:
        kq.budget_min = 0
    if 0 < kq.budget_max < GIA_TOI_THIEU_HOP_LY:
        log.info("Gemini tra ve ngan sach toi da %s dong, bo qua", kq.budget_max)
        kq.budget_max = 0
    if kq.budget_min and kq.budget_max and kq.budget_min > kq.budget_max:
        kq.budget_min, kq.budget_max = kq.budget_max, kq.budget_min
    return kq


def rut_tieu_chi(message, history):
    """Trả về SearchCriteria, hoặc None nếu không gọi được Gemini.

    history: list (sender, content) cũ → mới, giống tham số của chatbot.answer.
    """
    api_key = current_app.config.get("GEMINI_API_KEY")
    if not api_key:
        return None

    try:
        from google import genai
        from google.genai import types

        # Chỉ cần vài lượt gần nhất để hiểu câu nối tiếp; gửi cả hội thoại
        # dài vừa tốn token vừa dễ làm Gemini bám vào tiêu chí đã cũ.
        dong = [
            "%s: %s" % ("Khách" if s == "user" else "Lumi", c)
            for s, c in history[-4:]
        ]
        dong.append("Khách: %s" % message)
        noi_dung = "HỘI THOẠI:\n%s\n\nRút tiêu chí của câu cuối cùng." % "\n".join(dong)

        config = types.GenerateContentConfig(
            system_instruction=PROMPT.format(
                loai_sp=", ".join(_LOAI_SP), loai_da=", ".join(_LOAI_DA)
            ),
            response_mime_type="application/json",
            response_schema=SearchCriteria,
            temperature=0,          # rút tiêu chí cần ổn định, không cần sáng tạo
            max_output_tokens=MAX_OUTPUT_TOKENS,
            http_options=types.HttpOptions(timeout=TIMEOUT_MS),
        )
        client = genai.Client(api_key=api_key)
        res = client.models.generate_content(
            model=current_app.config["GEMINI_MODEL"],
            contents=noi_dung,
            config=config,
        )
        kq = res.parsed
        if not isinstance(kq, SearchCriteria):
            kq = SearchCriteria.model_validate_json(res.text)
        return _lam_sach(kq)
    except Exception as e:      # noqa: BLE001 - hỏng kiểu gì cũng lùi về từ điển
        log.warning("Khong rut duoc tieu chi bang Gemini (%s), dung tu dien", type(e).__name__)
        return None


def thanh_slots(kq):
    """Đổi SearchCriteria sang dạng slots mà chat_context đang dùng."""
    slots = {}
    if kq.product_type:
        slots["product_type"] = kq.product_type
    if kq.skin_type:
        slots["skin_type"] = kq.skin_type
    if kq.concern:
        slots["concern"] = kq.concern
    if kq.ingredient:
        slots["ingredient"] = kq.ingredient
    if kq.brand:
        slots["brand"] = kq.brand
    return slots
