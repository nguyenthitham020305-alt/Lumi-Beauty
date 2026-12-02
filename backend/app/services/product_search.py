"""Tìm sản phẩm liên quan tới câu hỏi của khách để làm ngữ cảnh cho chatbot.

MỌI LẦN GỌI ĐỀU TRUY VẤN THẲNG MySQL — không giữ chỉ mục trong RAM.
Bản trước cache 1.456 sản phẩm một lần rồi dùng mãi, nên sản phẩm admin vừa
thêm/sửa giá/cho hết hàng không bao giờ được chatbot nhìn thấy cho tới khi
khởi động lại Flask. Đó là lỗi, không phải đánh đổi hiệu năng:
bảng chỉ ~1.500 dòng, một câu SELECT có index là đủ nhanh.

Không dùng FULLTEXT của MySQL: parser mặc định bỏ token dưới 3 ký tự, mà
tiếng Việt toàn âm tiết ngắn ("da", "mụn", "dầu") nên gần như không khớp.
Collation utf8mb4_unicode_ci không phân biệt dấu, nên "duong am" vẫn khớp
"Dưỡng Ẩm" — khách gõ không dấu vẫn tìm được.
"""
import re
import unicodedata

from sqlalchemy import case, literal, or_
from sqlalchemy.orm import selectinload

from ..extensions import db
from ..models import Brand, Category, Product, product_categories

# Số sản phẩm gửi cho Gemini. Giữ nhỏ để tiết kiệm token và để AI chọn kỹ.
DEFAULT_LIMIT = 5
# Số dòng tối đa kéo từ DB về chấm điểm; đủ rộng để xếp hạng, đủ nhỏ để nhanh
SQL_FETCH_LIMIT = 120
MAX_TOKENS = 12
# Mô tả chỉ đọc phần đầu: đủ để bắt thành phần, tránh quét cả đoạn dài vô ích
MOTA_MAX_CHARS = 400
# Một từ trúng trong mô tả đáng nửa điểm so với trúng trong tên sản phẩm
DIEM_MOTA = 0.5
# Thưởng cho sản phẩm thuộc đúng danh mục khách hỏi. Là ĐIỂM CỘNG chứ không
# phải tiêu chí xếp trước: trước đây danh mục đè lên tất cả, nên khách hỏi
# "kem trị nám" mà loại sản phẩm bị đoán nhầm là "kem dưỡng ẩm" thì mọi kem
# dưỡng ẩm nhảy lên đầu, đẩy hết sản phẩm trị nám xuống dưới.
DIEM_DUNG_DANH_MUC = 1.0
# Thuong LON cho san pham co dung cum tu loai san pham trong TEN.
# Day moi la tieu chi quan trong nhat: khach hoi serum ma tra ve sua rua mat
# la tra loi SAI, khong phai tra loi kem. Phai manh hon tong diem cua mot
# tieu chi phu nhu "da nhay cam" (3 tu = 3 diem).
DIEM_DUNG_LOAI = 4.0
# Món nào đạt dưới tỉ lệ này so với món đầu bảng thì loại hẳn: thà gợi ý ít mà
# đúng còn hơn độn thêm hàng chẳng liên quan cho đủ số.
TY_LE_DIEM_TOI_THIEU = 0.3

def strip_accents(text):
    """'Dưỡng Ẩm' -> 'duong am'. Bỏ dấu để so khớp không phụ thuộc dấu.

    Bắt buộc phải có: collation MySQL không phân biệt dấu nên SQL tìm ra hàng,
    nhưng khâu chấm điểm bằng Python lại so chuỗi nguyên bản — "duong" không
    bao giờ bằng "dưỡng", nên mọi câu hỏi gõ không dấu đều trả về rỗng.
    """
    text = text.replace("đ", "d").replace("Đ", "D")
    text = unicodedata.normalize("NFD", text)
    return "".join(c for c in text if unicodedata.category(c) != "Mn")


# Từ đệm không mang thông tin sản phẩm. Viết KHÔNG DẤU vì tokens() đã bỏ dấu.
# Cố ý KHÔNG đưa vào: "da" (da mặt), "nen" (kem nền), "goi" (dầu gội),
# "tam" (sữa tắm), "sua" (sữa rửa mặt), "dau" (da dầu, dầu gội, dầu tẩy trang)
# — chúng là từ khóa sản phẩm thật.
#
# CẢNH BÁO khi thêm từ mới: danh sách này so khớp trên chuỗi ĐÃ BỎ DẤU nên hai
# từ khác nghĩa có thể trùng nhau. "đâu" (ở đâu) và "dầu" (da dầu) đều thành
# "dau"; từng loại bỏ "dau" làm mọi câu hỏi "da dầu" bị tìm thành "da".
STOPWORDS = {
    "toi", "minh", "em", "anh", "chi", "ban", "shop", "oi", "nhe", "nha", "voi", "cho",
    "la", "va", "cua", "nao", "gi", "khong", "ko", "muon", "can", "tim", "giup", "duoc",
    "mot", "cac", "nhung", "hay", "thi", "ma", "loai", "mua", "rat", "bi", "hoi",
    "nay", "do", "san", "pham", "tu", "van", "y",
    "duoi", "tren", "khoang", "gia", "tien", "ngan", "sach", "re", "dat",
    # từ đệm của câu nối tiếp: "còn cái nào khác không", "loại nào tốt hơn"
    "con", "cai", "khac", "hon", "nua", "them", "tot", "co", "the", "o", "bao", "nhieu",
}

_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def tokens(text):
    """Tách từ, bỏ dấu, bỏ từ đệm. Nhờ bỏ dấu nên 'duong am' khớp 'Dưỡng Ẩm'."""
    plain = strip_accents(text).lower()
    return [t for t in _TOKEN_RE.findall(plain) if t not in STOPWORDS and len(t) > 1]


# ---------------------------------------------------------------- ngân sách

_UNITS = {"k": 1_000, "nghin": 1_000, "ngan": 1_000, "ng": 1_000,
          "tr": 1_000_000, "trieu": 1_000_000, "m": 1_000_000}
_NUM = r"(\d+(?:[.,]\d+)?)\s*(k|nghin|ngan|ng|tr|trieu|m)?"

# Mọi biểu thức chạy trên chuỗi ĐÃ BỎ DẤU nên chỉ cần viết một dạng,
# khách gõ "dưới 300k" hay "duoi 300k" đều khớp.
_RANGE_RE = re.compile(rf"(?:tu\s)?\s*{_NUM}\s*(?:-|–|den|toi)\s*{_NUM}", re.IGNORECASE)
_UNDER_RE = re.compile(
    rf"(?:duoi|<|be hon|nho hon|khong qua|toi da|it hon)\s*{_NUM}", re.IGNORECASE
)
_OVER_RE = re.compile(rf"(?:tren|>|lon hon|hon|tu)\s*{_NUM}", re.IGNORECASE)
_AROUND_RE = re.compile(rf"(?:khoang|tam|co|chung)\s*{_NUM}", re.IGNORECASE)


def _to_vnd(number, unit):
    value = float(number.replace(",", "."))
    if unit:
        return int(value * _UNITS[unit.lower()])
    # Không ghi đơn vị: số nhỏ hiểu là "nghìn" (khách hay nói "tầm 300")
    return int(value * 1_000) if value < 1_000 else int(value)


def parse_budget(text):
    """Bóc ngân sách từ câu hỏi. Trả về (min_price, max_price), None nếu không nêu.

    Hiểu: "dưới 300k", "từ 200-500k", "trên 1 triệu", "khoảng 500 nghìn", "tầm 300".
    """
    plain = strip_accents(text).lower()

    m = _RANGE_RE.search(plain)
    if m:
        lo = _to_vnd(m.group(1), m.group(2) or m.group(4))
        hi = _to_vnd(m.group(3), m.group(4) or m.group(2))
        return (min(lo, hi), max(lo, hi))

    m = _UNDER_RE.search(plain)
    if m:
        return (None, _to_vnd(m.group(1), m.group(2)))

    m = _AROUND_RE.search(plain)
    if m:
        target = _to_vnd(m.group(1), m.group(2))
        # "khoảng 500k" = chấp nhận lệch 30% hai phía
        return (int(target * 0.7), int(target * 1.3))

    m = _OVER_RE.search(plain)
    if m:
        return (_to_vnd(m.group(1), m.group(2)), None)

    return (None, None)


# ---------------------------------------------------------------- tìm kiếm

def _bigrams(words):
    return {f"{a} {b}" for a, b in zip(words, words[1:])}


def _escape_like(text):
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# Bỏ qua tên hãng quá ngắn vì bỏ dấu xong nó trùng với từ tiếng Việt thường
# gặp: "son này mắc quá" sẽ thành hãng MAC, "ZA" lọt vào giữa chữ khác.
TEN_HANG_TOI_THIEU = 4
_cache_hang = None


def _bang_thuong_hieu():
    """Danh sách (tên không dấu, tên gốc) đọc một lần rồi giữ lại."""
    global _cache_hang
    if _cache_hang is None:
        ten = db.session.query(Brand.name).all()
        _cache_hang = sorted(
            ((strip_accents(n).lower(), n) for (n,) in ten
             if n and len(n) >= TEN_HANG_TOI_THIEU),
            key=lambda x: -len(x[0]),       # tên dài khớp trước: "Some By Mi" > "Mi"
        )
    return _cache_hang


def nhan_dien_thuong_hieu(text):
    """Tìm tên hãng khách nhắc trong câu, trả về tên gốc hoặc None.

    Dùng cho nhánh dự phòng khi không gọi được Gemini: không có hàm này thì
    câu "mua son hãng CLIO" chỉ còn tìm theo chữ "son" và lọt hàng khác vào.
    """
    try:
        plain = strip_accents(text).lower()
        for khong_dau, goc in _bang_thuong_hieu():
            if re.search(rf"\b{re.escape(khong_dau)}\b", plain):
                return goc
    except Exception:       # noqa: BLE001 - thiếu CSDL thì coi như không nhận ra
        pass
    return None


def find_candidates(query, limit=DEFAULT_LIMIT, in_stock_only=False, budget=None,
                    category_hint=None, brand_hint=None, type_phrase=None):
    """Trả về list (Product, score 0..1) xếp giảm dần theo độ liên quan.

    Mỗi lần gọi là một câu SELECT mới -> giá, tồn kho, sản phẩm mới luôn đúng.

    budget: (min, max) truyền sẵn từ ngoài. Người gọi phải tự quyết định lấy
    ngân sách ở tin nhắn nào — nếu để hàm này tự bóc từ `query` đã ghép cả
    lịch sử, regex sẽ bắt trúng con số của tin nhắn CŨ ("dưới 50k") và lọc sai
    cho câu hỏi mới ("dưới 200k").

    category_hint: tên các danh mục khách đang thực sự hỏi. Sản phẩm thuộc
    danh mục đó được xếp lên trước — KHÔNG loại bỏ sản phẩm khác, chỉ đổi thứ
    tự. Cần thiết vì khớp theo từ dễ nhầm: "Kem Chống Nắng ... Anti-Acnes
    Serum" có chữ "Serum" trong tên nên vẫn trúng khi khách hỏi serum.

    brand_hint: tên thương hiệu khách nêu đích danh. Khác category_hint ở chỗ
    đây là LỌC THẬT, không phải xếp hạng: khách hỏi "có hàng Innisfree không"
    mà trả về hãng khác là trả lời sai, không phải trả lời kém.

    type_phrase: cụm từ loại sản phẩm ("serum", "kem chống nắng"). Sản phẩm có
    cụm này trong TÊN được thưởng đậm. Cần thiết vì cách chấm điểm theo số từ
    khớp khiến tiêu chí dài lấn át tiêu chí quan trọng: "da nhạy cảm" góp 3 từ,
    "serum" chỉ 1, nên sữa rửa mặt cho da nhạy cảm từng thắng cả serum thật.
    Dựa vào TÊN chứ không chỉ danh mục, vì danh mục gắn rất thưa (chỉ 40/1456
    sản phẩm được gắn danh mục "Serum").

    Phạm vi tìm gồm cả MÔ TẢ sản phẩm, nhưng mô tả tính điểm thấp hơn tên.
    Thành phần như "vitamin C" hay ràng buộc "không cồn" hầu như chỉ nằm trong
    mô tả; nếu bỏ qua cột này thì mọi câu hỏi về thành phần đều tìm hụt.
    """
    words = tokens(query)[:MAX_TOKENS]
    min_price, max_price = budget if budget is not None else parse_budget(query)

    # --- Lọc ở tầng SQL: trạng thái kinh doanh, giá, tồn kho ---
    stmt = (
        Product.query.options(selectinload(Product.categories))
        .outerjoin(Brand, Brand.brand_id == Product.brand_id)
        .filter(Product.status != "hidden")
    )
    if min_price is not None:
        stmt = stmt.filter(Product.price >= min_price)
    if max_price is not None:
        stmt = stmt.filter(Product.price <= max_price)
    if in_stock_only:
        stmt = stmt.filter(Product.stock > 0)
    if brand_hint:
        stmt = stmt.filter(Brand.name.ilike("%%%s%%" % _escape_like(brand_hint), escape="\\"))

    if words:
        patterns = [f"%{_escape_like(w)}%" for w in words]
        in_category = (
            db.session.query(product_categories.c.product_id)
            .join(Category, Category.category_id == product_categories.c.category_id)
            .filter(or_(*[Category.name.ilike(p, escape="\\") for p in patterns]))
        )
        stmt = stmt.filter(
            or_(
                *[Product.name.ilike(p, escape="\\") for p in patterns],
                *[Brand.name.ilike(p, escape="\\") for p in patterns],
                *[Product.description.ilike(p, escape="\\") for p in patterns],
                Product.product_id.in_(in_category),
            )
        )
        # Phải XẾP THEO ĐỘ LIÊN QUAN NGAY TRONG SQL rồi mới cắt.
        # Âm tiết tiếng Việt rất phổ biến ("da", "dưỡng", "ẩm") nên một từ khóa
        # có thể khớp hàng trăm sản phẩm; nếu xếp theo độ phổ biến trước thì
        # sản phẩm mới (0 đánh giá) bị LIMIT cắt mất dù khớp đủ mọi từ khóa.
        # Ten 2 diem > thuong hieu 1 diem > mo ta 1 diem: mot tu trung trong ten
        # noi len nhieu hon la trung o giua doan mo ta dai.
        relevance = sum(
            (case((Product.name.ilike(p, escape="\\"), 2), else_=0) for p in patterns),
            literal(0),
        ) + sum(
            (case((Brand.name.ilike(p, escape="\\"), 1), else_=0) for p in patterns),
            literal(0),
        ) + sum(
            (case((Product.description.ilike(p, escape="\\"), 1), else_=0) for p in patterns),
            literal(0),
        )
        ordering = (relevance.desc(), (Product.stock > 0).desc(), Product.review_count.desc())
    elif min_price is None and max_price is None:
        # Câu hỏi không có từ khóa lẫn ngân sách -> chưa đủ căn cứ để gợi ý
        return []
    else:
        ordering = ((Product.stock > 0).desc(), Product.review_count.desc(), Product.rating.desc())

    rows = stmt.order_by(*ordering).limit(SQL_FETCH_LIMIT).all()
    if not rows:
        return []

    # --- Xếp hạng trên tập đã lọc (nhỏ) ---
    if not words:
        # Chỉ lọc theo giá: DB đã sắp theo còn hàng + độ phổ biến
        return [(p, 1.0) for p in rows[:limit]]

    hint = {c.lower() for c in (category_hint or ())}
    cum_loai = strip_accents(type_phrase).lower() if type_phrase else None
    q_set, q_bigrams = set(words), _bigrams(words)
    max_score = len(q_set) + 2 * len(q_bigrams)

    # Câu dài mà chỉ trúng đúng một từ thì gần như chắc chắn là trùng ngẫu nhiên:
    # tiếng Việt không dấu khiến "bán" khớp "Ban Ngày", "bay" khớp "Bay Màu"...
    # Đòi ít nhất 2 từ khớp khi khách hỏi từ 3 từ có nghĩa trở lên.
    min_hits = 2 if len(q_set) >= 3 else 1

    scored = []
    for p in rows:
        # Phần CHÍNH: tên, thương hiệu, danh mục. Trúng ở đây tính 1 điểm/từ.
        chinh = " ".join(
            [p.name, p.brand.name if p.brand else "", " ".join(c.name for c in p.categories)]
        ).lower()
        words_chinh = tokens(chinh)      # giữ thứ tự để bigram có nghĩa
        hit_chinh = q_set & set(words_chinh)

        # Phần MÔ TẢ: chỉ tính nửa điểm cho từ KHÔNG trúng ở phần chính.
        # Thành phần ("vitamin C") và ràng buộc ("không cồn") hầu như chỉ nằm
        # trong mô tả, nhưng mô tả dài nên dễ trùng ngẫu nhiên — vì vậy nhẹ hơn.
        hit_mota = set()
        if p.description:
            hit_mota = (q_set & set(tokens(p.description[:MOTA_MAX_CHARS]))) - hit_chinh

        # Ngưỡng tối thiểu vẫn tính trên phần chính để không nới lỏng bộ lọc
        if len(hit_chinh) < min_hits and not (hit_chinh and hit_mota):
            continue

        score = len(hit_chinh) + DIEM_MOTA * len(hit_mota) + 2 * len(q_bigrams & _bigrams(words_chinh))
        if score:
            if hint and any(c.name.lower() in hint for c in p.categories):
                score += DIEM_DUNG_DANH_MUC
            if cum_loai and cum_loai in strip_accents(p.name).lower():
                score += DIEM_DUNG_LOAI
            scored.append((score, p.stock > 0, p.review_count, p))

    if not scored:
        return []
    scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)

    # Bỏ những món điểm thấp hơn hẳn món đầu bảng. Thiếu bước này thì khi kho
    # không đủ hàng khớp, danh sách bị độn cho đủ 5 chỗ: hỏi "son CLIO" mà cửa
    # hàng chỉ có 4 thỏi son CLIO thì chỗ thứ 5 rơi vào chì kẻ viền môi.
    nguong = scored[0][0] * TY_LE_DIEM_TOI_THIEU
    scored = [x for x in scored if x[0] >= nguong]

    max_score += DIEM_DUNG_DANH_MUC + (DIEM_DUNG_LOAI if cum_loai else 0)
    return [(p, round(s / max_score, 4)) for s, _, _, p in scored[:limit]]
