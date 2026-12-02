"""EwhaMarket Flask application. Run: python app.py"""
from flask import jsonify
import csv
import io
import json
import math
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from flask import Flask, Response, abort, flash, g, has_request_context, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash
from database import DBhandler, DuplicateIDError, SharedStoreError, MAX_IMAGE_BYTES

ROOT = Path(__file__).resolve().parent
DB = DBhandler()
app = Flask(__name__, root_path=str(ROOT))
INSTANCE = Path(os.environ.get("OSP_INSTANCE_PATH", ROOT / "instance"))
INSTANCE.mkdir(parents=True, exist_ok=True)
key_file = INSTANCE / "session.key"
if not key_file.exists():
    key_file.write_text(secrets.token_hex(32))
app.secret_key = os.environ.get("OSP_SECRET_KEY") or key_file.read_text().strip()
app.config.update(MAX_CONTENT_LENGTH=10 * 1024 * 1024, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
DB_PATH = INSTANCE / "market.sqlite3"

# 발표 시연용 데모 모드 설정
DEMO_MODE = os.environ.get("OSP_DEMO_MODE", "0") == "1"

UPLOADS = ROOT / "static" / "images" / "uploads"
UPLOADS.mkdir(parents=True, exist_ok=True)
LABELS = {"name": "상품명", "seller_id": "판매자 ID", "price": "가격 (원)", "address": "상품 수령 주소", "status": "상품 상태", "email": "이메일", "start_date": "공동구매 시작일", "end_date": "공동구매 종료일", "pickup_datetime": "상품 수령 일시", "target_amount": "목표 금액 (원)", "target_count": "목표 개수", "manufacturer": "제작 업체", "description": "상품 상세 설명", "category": "카테고리", "chat_url": "문의용 오픈채팅 링크", "buyer_chat_url": "구매자용 오픈채팅 링크", "sizes": "사이즈", "colors": "색상", "custom_option_enabled": "추가 옵션 여부", "custom_option_name": "커스텀 옵션명", "custom_options": "커스텀 옵션"}
STATUS_LABELS = {"new": "새 상품", "lnew": "새것에 가까움", "used": "중고"}
WEEKDAYS = "월화수목금토일"
CATEGORIES = ["생활 · 패션", "식품", "기타"]
RATING_LABELS = {5: "매우 만족", 4: "만족", 3: "보통", 2: "아쉬움", 1: "불만족"}
EMAIL_PATTERN = r"[^\s@]+@[^\s@]+\.[^\s@]+"
CHAT_PATTERN = r"https://open\.kakao\.com/\S+"
KST = timezone(timedelta(hours=9), "KST")
DRAFT_FIELDS = {
    "product": set(LABELS) - {"seller_id", "target_amount"} | {"size_enabled", "color_enabled", "buyer_chat_url"},
    "review": {"product_id", "title", "description", "rating"},
}
HEX_PATTERN = r"#[0-9a-fA-F]{6}"
LIST_SORTS = {"popular": "인기순", "latest": "최신순", "reviews": "리뷰 많은 순", "rating": "평점순"}
QNA_CATEGORIES = ["사이즈·옵션", "수령·배송", "결제", "기타"]
QNA_MAX_LENGTH = 300
REVIEW_RECEIPT_REQUIRED = "공동구매가 마감되고 상품 수령을 확인한 뒤 리뷰를 작성할 수 있습니다."

MANAGE_TABS = {
    "info": "상품 정보",
    "participants": "참여자 관리",
    "orders": "주문·정산 관리",
    "reviews": "리뷰 관리",
    "qna": "문의 관리"
}

def connect():
    db = sqlite3.connect(DB_PATH)
    db.row_factory = sqlite3.Row
    return db

def init_db():
    with connect() as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS products(id INTEGER PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS reviews(id INTEGER PRIMARY KEY, data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
          email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, name TEXT NOT NULL, student_id TEXT UNIQUE, phone TEXT, joined_at TEXT);
        CREATE TABLE IF NOT EXISTS orders(id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL, username TEXT NOT NULL,
          size TEXT, color TEXT, quantity INTEGER NOT NULL, created_at TEXT NOT NULL);
        """)
        # 학번을 선택 항목으로 바꾸기 전에 만들어진 DB를 새 구조로 옮긴다.
        if any(row["name"] == "student_id" and row["notnull"] for row in db.execute("PRAGMA table_info(users)")):
            db.executescript("""
            ALTER TABLE users RENAME TO users_old;
            CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL,
              email TEXT UNIQUE NOT NULL, password_hash TEXT NOT NULL, name TEXT NOT NULL, student_id TEXT UNIQUE, phone TEXT, joined_at TEXT);
            INSERT INTO users(id, username, email, password_hash, name, student_id) SELECT id, username, email, password_hash, name, student_id FROM users_old;
            DROP TABLE users_old;
            """)
        if "nickname" not in {row["name"] for row in db.execute("PRAGMA table_info(users)")}:
            db.execute("ALTER TABLE users ADD COLUMN nickname TEXT NOT NULL DEFAULT ''")
            db.execute("UPDATE users SET nickname=name WHERE nickname=''")
        # No machine-specific sample products are inserted. Firebase is canonical.

init_db()

def shared_products():
    if has_request_context():
        if "shared_products" not in g:
            g.shared_products = DB.get_items()
        return g.shared_products
    return DB.get_items()

@app.context_processor
def inject_user():
    return dict(user=session.get('user'))

def canonical_product_id(value):
    value = str(value or "")
    products = shared_products()
    if any(p["id"] == value for p in products):
        return value
    # Only translate legacy local order/review references by exact product name.
    # Never use a remote local_id: those values can collide between computers.
    if value.isdigit():
        with connect() as db:
            row = db.execute("SELECT data FROM products WHERE id=?", (int(value),)).fetchone()
        if row:
            name = json.loads(row["data"]).get("name")
            matches = [p["id"] for p in products if p["name"] == name]
            if len(matches) == 1:
                return matches[0]
    return None


def records(table):
    if table == "products":
        return shared_products()
    if table == "reviews":
        return DB.get_reviews()
    raise ValueError("지원하지 않는 테이블입니다.")


def product_by_id(product_id):
    shared_id = canonical_product_id(product_id)
    product = next((p for p in shared_products() if p["id"] == shared_id), None)
    if product is None:
        abort(404)
    return product

def save_product(product):
    DB.update_item(product["id"], product)
    if has_request_context():
        g.pop("shared_products", None)

def owned_product(product_id):
    product = product_by_id(product_id)
    if not session.get("user") or product["seller_id"] != session["user"]["username"]:
        abort(403)
    return product


def order_rows(product_id=None, username=None):
    orders = DB.get_orders()
    if product_id is not None:
        orders = [o for o in orders if o["product_id"] == product_id]
    if username is not None:
        orders = [o for o in orders if o["username"] == username]
    return orders



def my_order(order_id):
    if not session.get("user"):
        abort(403)

    order = next(
        (
            o for o in order_rows(
                username=session["user"]["username"]
            )
            if o["id"] == order_id
        ),
        None
    )

    if order is None:
        abort(404)

    return order


def order_option(order):
    return " / ".join(value for value in (order.get("color"), order.get("size"), order.get("custom_option")) if value)

def option_summary(orders):
    summary = {}
    for order in orders:
        entry = summary.setdefault(order_option(order), dict(option=order_option(order) or "옵션 없음", orders=0, quantity=0))
        entry["orders"] += 1
        entry["quantity"] += order["quantity"]
    return sorted(summary.values(), key=lambda entry: entry["quantity"], reverse=True)


def image_upload(field="file_input", required=False, missing_message="상품 사진을 선택해 주십시오."):
    image = request.files.get(field)
    if not image or not image.filename:
        if required:
            raise ValueError(missing_message)
        return "", ""
    content = image.read(MAX_IMAGE_BYTES + 1)
    return DB.upload_image(content, image.filename), image.filename


def image_url(image):
    if not image:
        return ""
    if image.startswith("shared/"):
        return url_for("shared_image", image_id=image.split("/", 1)[1])
    return url_for("static", filename=image)

@app.route("/media/<image_id>")
def shared_image(image_id):
    image = DB.get_image(image_id)
    if image is None:
        abort(404)
    content, content_type = image
    response = Response(content, mimetype=content_type)
    response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.set_etag(image_id)
    return response.make_conditional(request)

@app.context_processor
def shared_context():
    return dict(image_url=image_url, user=session.get("user"), cart_count=sum(int(x["quantity"]) for x in session.get("cart", [])), labels=LABELS, status_labels=STATUS_LABELS, categories=CATEGORIES, rating_labels=RATING_LABELS, demo_mode=DEMO_MODE)

@app.template_filter("won")
def won(value):
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "0"

@app.template_filter("mask_name")
def mask_name(value):
    name = str(value or "").strip()

    if not name:
        return "익명"

    if len(name) == 1:
        return name + "*"

    return name[0] + "*" * (len(name) - 1)

def parse_datetime(value, pattern):
    try:
        return datetime.strptime(value or "", pattern)
    except ValueError:
        return None

def parse_pickup(value):
    pickup = parse_datetime(value, "%Y-%m-%dT%H:%M")
    if pickup or not value:
        return pickup
    match = re.fullmatch(r"(\d{4}-\d{2}-\d{2}) (오전|오후) (0[1-9]|1[0-2]):([0-5]\d)", value)
    if not match:
        return None
    date, period, hour, minute = match.groups()
    hour = int(hour) % 12 + (12 if period == "오후" else 0)
    return parse_datetime(f"{date}T{hour:02d}:{minute}", "%Y-%m-%dT%H:%M")


def chat_links(product):
    if product.get("chat_roles_configured"):
        inquiry = product.get("chat_url", "")
        buyer = product.get("buyer_chat_url", "")
    else:
        # Links saved before the split were intended for participants.
        inquiry = ""
        buyer = product.get("buyer_chat_url") or product.get("chat_url", "")
    if DEMO_MODE:
        return (inquiry or "", buyer or "")
    return tuple(link if re.fullmatch(CHAT_PATTERN, link or "") else "" for link in (inquiry, buyer))


def product_for_form(product):
    pickup = parse_pickup(product.get("pickup_datetime"))
    inquiry, buyer = chat_links(product)
    result = dict(product, chat_url=inquiry, buyer_chat_url=buyer)
    if pickup is not None:
        period = "오전" if pickup.hour < 12 else "오후"
        result["pickup_datetime"] = f"{pickup:%Y-%m-%d} {period} {pickup:%I:%M}"
    return result

def days_left(product):
    end = parse_datetime(product.get("end_date"), "%Y-%m-%d")
    return (end.date() - datetime.now(KST).date()).days if end else None

@app.template_filter("kdate")
def kdate(value):
    parsed = parse_datetime(value, "%Y-%m-%d")
    return f"{parsed:%Y.%m.%d} ({WEEKDAYS[parsed.weekday()]})" if parsed else ""

@app.template_filter("order_number")
def order_number(order):
    return f"EW-{order['created_at'].replace('.', '')}-{str(order['id'])[-6:].upper()}"

@app.template_filter("option")
def option_filter(order):
    return order_option(order)

@app.template_filter("funding")
def funding(product):
    left = days_left(product)
    target = int(product.get("target_count") or 0)
    participants = product.get("participants", 0)

    # 데모 모드에서만 시연용 상태를 반영한다.
    demo = (product.get("demo") or {}) if DEMO_MODE else {}
    closed = bool(demo.get("closed")) or (left is not None and left < 0)

    reached = participants >= target
    pickup = parse_pickup(product.get("pickup_datetime"))
    pickup_passed = bool(demo.get("pickup_passed")) or pickup is None or pickup <= datetime.now(KST).replace(tzinfo=None)

    return dict(
        left=left,
        closed=closed,
        demo=bool(demo),
        target=target,
        participants=participants,
        progress=min(100, participants * 100 // target) if target else 0,
        remaining=max(0, target - participants),
        confirmed=closed and reached,
        cancelled=closed and not reached,
        # 수령 일시가 없으면 공동구매 확정과 동시에 수령한 것으로 본다.
        received=closed and reached and pickup_passed,
        pickup=f"{pickup:%Y.%m.%d}" if pickup else "",
    )

def review_ready(product, order):
    return bool(order.get("received_at")) and funding(product)["received"]


def stages(product, last_step, finished=False, received=None):
    """진행 단계 표시용. 배송 정보는 따로 저장하지 않으므로 수령 일시를 기준으로 나눈다."""
    state = funding(product)
    if state["cancelled"]:
        return None
    start = parse_datetime(product.get("start_date"), "%Y-%m-%d")
    end = parse_datetime(product.get("end_date"), "%Y-%m-%d")
    pickup = parse_pickup(product.get("pickup_datetime"))
    received = state["received"] if received is None else received
    planned = "" if state["closed"] else " 예정"

    # 데모 모드에서 앞당긴 일정을 진행 일정에 반영한다.
    demo = (product.get("demo") or {}) if DEMO_MODE else {}
    demo_closed = parse_datetime((demo.get("closed_at") or "")[:10], "%Y-%m-%d")
    demo_pickup = parse_datetime((demo.get("pickup_at") or "")[:10], "%Y-%m-%d")
    confirmed_on = demo_closed or (end + timedelta(days=1) if end else None)
    pickup_on = demo_pickup or pickup

    steps = [
        ("상품 등록", f"{start:%m.%d}" if start else ""),
        ("모집 진행", f"{start:%m.%d}~{(demo_closed or end):%m.%d}" if start and (demo_closed or end) else (f"~{end:%m.%d}" if end else "")),
        ("구매 확정", f"{confirmed_on:%m.%d}{planned}" if confirmed_on else ""),
        ("수령", f"{pickup_on:%m.%d}{'' if received else ' 예정'}" if pickup_on else "일정 미정"),
        last_step,
    ]
    current = 1 if not state["closed"] else 3 if not received else 5 if finished else 4
    return [dict(label=label, note=note, state="done" if index < current else "cur" if index == current else "") for index, (label, note) in enumerate(steps)]

def review_stats(reviews):
    stats = {}
    for review in reviews:
        stats.setdefault(review["product_id"], []).append(review["rating"])
    return {key: dict(count=len(scores), average=sum(scores) / len(scores)) for key, scores in stats.items()}

def page(template, title, active="", **context):
    return render_template(template, page_title=title, active=active, css_file=template.replace(".html", ".css"), **context)

def product_list_context():
    all_products = records("products")
    items = all_products[:]
    query = request.args.get("q", "").strip()
    category = request.args.get("category", "")
    if query:
        items = [p for p in items if query.casefold() in (p["name"] + " " + p.get("manufacturer", "") + " " + p["seller_id"]).casefold()]
    if category:
        items = [p for p in items if p.get("category") == category]
    status = "closed" if request.args.get("status") == "closed" else "open"
    ranking = sorted((p for p in all_products if not funding(p)["closed"]),
                     key=lambda p: p.get("participants", 0), reverse=True)[:3]
    closed_items = [p for p in items if funding(p)["closed"]]
    open_items = [p for p in items if not funding(p)["closed"]]
    items = closed_items if status == "closed" else open_items
    sort = request.args.get("sort") if request.args.get("sort") in LIST_SORTS else "popular"
    stats = review_stats(records("reviews"))
    # 최신순은 records의 기본 순서를 그대로 쓰고, 나머지는 안정 정렬이라 같은 값이면 최신순이 유지된다.
    if sort == "popular":
        items.sort(key=lambda p: p.get("participants", 0), reverse=True)
    elif sort == "reviews":
        items.sort(key=lambda p: stats.get(p["id"], {}).get("count", 0), reverse=True)
    elif sort == "rating":
        items.sort(key=lambda p: (stats.get(p["id"], {}).get("average", 0), stats.get(p["id"], {}).get("count", 0)), reverse=True)
    pages = max(1, math.ceil(len(items) / 4))
    number = min(max(request.args.get("page", 1, type=int), 1), pages)
    return dict(products=items[(number-1)*4:number*4], product_count=len(items), open_count=len(open_items), closed_count=len(closed_items), status=status, review_stats=stats, ranking=ranking, current_page=number, pages=pages, query=query, category=category, sort=sort, sorts=LIST_SORTS)

@app.route("/")
def hello():
    return page("index.html", "상품 목록", "list", **product_list_context())

@app.route("/list")
def view_list():
    return page("product_list.html", "상품 목록", "list", **product_list_context())

@app.route("/reg_items")
def reg_item():
    if not session.get("user"):
        flash("로그인 후 상품을 등록할 수 있습니다.", "error")
        return redirect(url_for("login", next=url_for("reg_item")))
    return page("product_registration.html", "상품 등록", "registration")

@app.get("/registration")
def resume_registration():
    if request.args.get("kind") == "review":
        return redirect(url_for("reg_review", product_id=request.args.get("product_id")))
    return redirect(url_for("reg_item"))


@app.route("/api/drafts/<kind>", methods=["GET", "PUT", "DELETE"])
def draft(kind):
    user = session.get("user")
    if not user:
        return jsonify(error="로그인이 필요합니다."), 401
    fields = DRAFT_FIELDS.get(kind)
    if fields is None:
        return jsonify(error="지원하지 않는 임시저장 종류입니다."), 404

    username = user["username"]
    try:
        if request.method in ("GET", "HEAD"):
            return jsonify(draft=DB.get_draft(username, kind))
        if request.method == "DELETE":
            if not DB.delete_draft(username, kind, version=request.args.get("version")):
                return jsonify(error="다른 화면에서 임시저장이 변경되었습니다. 목록을 새로고침하십시오."), 409
            return "", 204

        data = request.get_json(silent=True)
        if (not isinstance(data, dict) or not data or set(data) - fields
                or any(type(value) not in (str, bool, int) for value in data.values())
                or len(request.get_data()) > 32768):
            return jsonify(error="임시저장 필드 또는 크기를 확인해 주십시오."), 400
        product_id = data.get("product_id")
        if kind == "review":
            if not isinstance(product_id, str) or not DB.valid_key(product_id):
                return jsonify(error="리뷰 상품을 선택해 주십시오."), 400
            product = next((item for item in shared_products() if item["id"] == product_id), None)
            if product is None:
                return jsonify(error="상품을 찾을 수 없습니다."), 404
            orders = order_rows(product_id=product_id, username=username)
            if not any(review_ready(product, order) for order in orders):
                return jsonify(error=REVIEW_RECEIPT_REQUIRED), 403
        endpoint = "reg_item" if kind == "product" else "reg_review"
        resume_url = url_for(endpoint, product_id=product_id)
        return jsonify(draft=DB.save_draft(username, kind, data, resume_url))
    except SharedStoreError:
        return jsonify(error="Firebase 연결을 확인해 주십시오."), 503


def clear_submitted_draft(kind, version):
    if version:
        try:
            DB.delete_draft(session["user"]["username"], kind, version=version)
        except SharedStoreError:
            app.logger.warning("Could not clear submitted %s draft", kind)


def option_lines(text):
    # 입력 칸은 한 줄에 옵션 하나씩 담아 보낸다. 빈 줄과 중복은 버린다.
    names = []
    for line in text.splitlines():
        line = line.strip()[:40]
        if line and line not in names:
            names.append(line)
    return names[:20]

def read_options(data):
    sizes = option_lines(data.get("sizes", "")) if data.get("size_enabled") else []
    colors = []
    if data.get("color_enabled"):
        for line in option_lines(data.get("colors", "")):
            name, _, hex_code = line.rpartition("|") if "|" in line else (line, "", "")
            name = name.strip()
            if name and name not in [c["name"] for c in colors]:
                colors.append(dict(name=name, hex=hex_code if re.fullmatch(HEX_PATTERN, hex_code) else ""))
    custom_on = data.pop("custom_option_enabled", None)
    custom_name = data.get("custom_option_name", "").strip()
    custom_options = option_lines(data.get("custom_options", "")) if custom_on else []
    data["custom_option_name"] = custom_name if custom_on else ""
    data["custom_options"] = custom_options
    data["sizes"], data["colors"] = sizes, colors
    if custom_on and (not custom_name or len(custom_name) > 40 or not custom_options):
        raise ValueError("기타 옵션 이름(40자 이하)과 선택지를 입력해 주십시오.")
    if data.get("size_enabled") and not sizes:
        raise ValueError("사이즈를 하나 이상 입력하거나 '사이즈 선택 받기'를 꺼 주십시오.")
    if data.get("color_enabled") and not colors:
        raise ValueError("색상을 하나 이상 입력하거나 '색상 선택 받기'를 꺼 주십시오.")

def chosen_options(product, form):
    # 진행자가 등록한 옵션만 받고, 옵션이 없는 상품은 빈 값으로 기록한다.
    size, color = form.get("size", ""), form.get("color", "")
    if product.get("sizes") and size not in product["sizes"]:
        raise ValueError("사이즈를 선택해 주십시오.")
    if product.get("colors") and color not in [c["name"] for c in product["colors"]]:
        raise ValueError("색상을 선택해 주십시오.")
    custom = form.get("custom_option", "")
    if (custom or product.get("custom_options")) and custom not in (product.get("custom_options") or []):
        raise ValueError("등록된 기타 옵션을 선택해 주십시오.")
    return dict(size=size if product.get("sizes") else "",
                color=color if product.get("colors") else "", custom_option=custom)

def validate_product(data, existing=None):
    data["name"] = DB.validate_item_name(data.get("name", ""))
    read_options(data)
    for key in ("name", "seller_id", "price", "address", "status", "email"):
        if not data.get(key, "").strip():
            raise ValueError(f"{LABELS[key]}을 입력해 주십시오.")
    if not data["price"].isdigit() or int(data["price"]) < 0:
        raise ValueError("가격은 0 이상의 정수로 입력해 주십시오.")
    if data["status"] not in STATUS_LABELS:
        raise ValueError("상품 상태를 확인해 주십시오.")
    if data.get("category", CATEGORIES[0]) not in CATEGORIES:
        raise ValueError("카테고리를 확인해 주십시오.")
    if not re.fullmatch(EMAIL_PATTERN, data["email"]):
        raise ValueError("이메일 형식을 확인해 주십시오.")
    data["chat_url"] = data.get("chat_url", "").strip()
    if not data["chat_url"] and (existing is None or chat_links(existing)[0]):
        raise ValueError("문의 오픈채팅 링크를 입력해 주십시오.")
    if "buyer_chat_url" not in data:
        data["buyer_chat_url"] = chat_links(existing or {})[1]
    data["chat_roles_configured"] = True
    for field in ("chat_url", "buyer_chat_url"):
        if field not in data:
            continue
        data[field] = data[field].strip()
        if not DEMO_MODE and data[field] and not re.fullmatch(CHAT_PATTERN, data[field]):
            raise ValueError("오픈채팅 링크는 https://open.kakao.com/ 으로 시작하는 주소로 입력해 주십시오.")
    if data.get("target_count") and (not data["target_count"].isdigit() or int(data["target_count"]) < 1):
        raise ValueError(f"{LABELS['target_count']}를 확인해 주십시오.")
    start = parse_datetime(data.get("start_date"), "%Y-%m-%d")
    end = parse_datetime(data.get("end_date"), "%Y-%m-%d")
    if not start or not end:
        raise ValueError("시작일과 종료일을 올바르게 입력해 주십시오.")
    if start.date() < datetime.now(KST).date() and (
        existing is None or start != parse_datetime(existing.get("start_date"), "%Y-%m-%d")
    ):
        raise ValueError("시작일은 오늘 이후로 지정해 주십시오.")
    if end < start:
        raise ValueError("종료일은 시작일 이후로 지정해 주십시오.")
    if data.get("pickup_datetime"):
        pickup = parse_pickup(data["pickup_datetime"])
        if not pickup or pickup.date() < end.date():
            raise ValueError("수령 일시는 종료일 이후로 올바르게 지정해 주십시오.")
        data["pickup_datetime"] = pickup.isoformat(timespec="minutes")
    data["start_date"] = start.date().isoformat()
    data["end_date"] = end.date().isoformat()
    data["target_amount"] = str(int(data["price"]) * int(data["target_count"])) if data.get("target_count") else ""
    # 켜짐 여부는 다시 그릴 때만 쓰므로 검사가 끝나면 저장하지 않는다.
    data.pop("size_enabled", None)
    data.pop("color_enabled", None)

@app.route("/submit_item_post", methods=["POST"])
def reg_item_submit_post():
    if not session.get("user"):
        flash("로그인 후 상품을 등록할 수 있습니다.", "error")
        return redirect(url_for("login", next=url_for("reg_item")))
    data = request.form.to_dict()
    draft_version = data.pop("draft_version", "")
    data["seller_id"] = session["user"]["username"]
    try:
        validate_product(data)
        image, filename = image_upload(required=True)
        item = dict(data, image=image, participants=0)
        product_id = DB.insert_item(item, img_path=image_url(image))
        g.pop("shared_products", None)
    except ValueError as error:
        return page("error.html", "입력 확인", "registration", message=str(error)), 400
    except SharedStoreError:
        app.logger.exception("Firebase product save failed")
        return page("error.html", "저장 실패", "registration", message="Firebase에 상품을 저장하지 못했습니다. 연결을 확인하고 다시 시도해 주십시오."), 503
    clear_submitted_draft("product", draft_version)
    return page("result.html", "상품 등록 결과", "registration", data=data, original_filename=filename, img_path=image_url(image), product_id=product_id)

@app.route("/products/<product_id>/edit", methods=["GET", "POST"])
def edit_item(product_id):
    product = owned_product(product_id)
    original_start = product.get("start_date")
    if request.method == "POST":
        data = dict(request.form.to_dict(), seller_id=product["seller_id"])
        try:
            validate_product(data, existing=product)
            image, _ = image_upload()
        except ValueError as error:
            flash(str(error), "error")
            return page("product_registration.html", "상품 정보 수정", "account", product=product_for_form(dict(product, chat_roles_configured=True) | data), original_start=product.get("start_date")), 400
        product.update(data)
        if image:
            product["image"] = image
            product["images"] = []
        try:
            save_product(product)
        except ValueError as error:
            flash(str(error), "error")
            return page("product_registration.html", "상품 정보 수정", "account", product=product_for_form(product), original_start=original_start), 400
        except Exception:
            app.logger.exception("Firebase product update failed")
            return page("error.html", "저장 실패", message="Firebase 연결을 확인하고 다시 시도해 주십시오."), 503
        flash("상품 정보를 수정했습니다.", "success")
        return redirect(url_for("manage", product_id=product_id, tab="info"))
    return page("product_registration.html", "상품 정보 수정", "account", product=product_for_form(product), original_start=original_start)

def product_detail_context(product):
    end = parse_datetime(product.get("end_date"), "%Y-%m-%d")
    pickup = parse_pickup(product.get("pickup_datetime"))
    state = funding(product)
    return dict(
        days_left=state["left"],
        deadline=f"{end.month}월 {end.day}일" if end else "",
        pickup_text=f"{pickup:%Y.%m.%d} ({WEEKDAYS[pickup.weekday()]}) {pickup:%H:%M}" if pickup else "일정 미정",
        target=state["target"],
        progress=state["progress"],
        remaining=state["remaining"],
    )

@app.route("/products/<id>")
def product_detail(id):
    product = product_by_id(id)
    tab = "qna" if request.args.get("tab") == "qna" else "info"
    viewer = (session.get("user") or {}).get("username")
    qna_list = [
        q for q in DB.get_qnas(product["id"])
        if not q.get("is_private") or (viewer and viewer in (q.get("author"), product["seller_id"]))
    ]
    review_count = sum(
        1 for r in records("reviews")
        if r["product_id"] == product["id"]
    )

    return page(
        "product_detail.html",
        "상품 상세",
        "list",
        product=product,
        tab=tab,
        inquiry_chat_url=chat_links(product)[0],
        qna_list=qna_list,
        qna_answered=sum(1 for q in qna_list if q.get("answer")),
        qna_waiting=sum(1 for q in qna_list if not q.get("answer")),
        qna_categories=QNA_CATEGORIES,
        qna_max=QNA_MAX_LENGTH,
        review_count=review_count,
        **product_detail_context(product)
    )
@app.route("/products/<id>/qna", methods=["POST"])
def product_qna(id):
    product = product_by_id(id)

    if not session.get("user"):
        flash("로그인 후 문의할 수 있습니다.", "error")
        return redirect(url_for(
            "login",
            next=url_for(
                "product_detail",
                id=product["id"],
                tab="qna"
            )
        ))

    question = request.form.get("question", "").strip()
    category = request.form.get("category", "")

    if category not in QNA_CATEGORIES:
        category = QNA_CATEGORIES[-1]

    if not question or len(question) > QNA_MAX_LENGTH:
        flash(
            f"문의 내용을 {QNA_MAX_LENGTH}자 이내로 입력해 주십시오.",
            "error"
        )
    else:
        user = session["user"]

        DB.insert_qna(product["id"], dict(
            author=user["username"],
            author_name=user.get("nickname") or user.get("name") or user["username"],
            category=category,
            question=question,
            date=datetime.now().strftime("%Y.%m.%d %H:%M"),
        ))

        flash(
            "문의가 등록되었습니다.",
            "success"
        )

    return redirect(url_for(
        "product_detail",
        id=product["id"],
        tab="qna"
    ))
@app.route("/review")
def view_review():
    reviews = records("reviews")
    product_id = request.args.get("product_id")
    product = product_by_id(product_id) if product_id else None
    if product:
        product_id = product["id"]
        reviews = [r for r in reviews if r["product_id"] == product_id]
    review_count = len(reviews)
    average = sum(r["rating"] for r in reviews) / review_count if reviews else 0
    distribution = [(score, sum(r["rating"] == score for r in reviews)) for score in range(5, 0, -1)]

    username = session["user"]["username"] if session.get("user") else None
    orders = order_rows(product_id=product_id, username=username) if product and username else []
    can_review = any(review_ready(product, order) for order in orders)
    my_review = next((r for r in reviews if r.get("author") == username), None) if orders else None
    pending_order = orders[0] if orders and funding(product)["received"] and not can_review else None

    sort = request.args.get("sort", "latest")
    if sort == "rating":
        reviews.sort(key=lambda r: r["rating"], reverse=True)
    elif sort == "photo":
        reviews = [r for r in reviews if r.get("image")]
    products = {p["id"]: p for p in records("products")}
    pages = max(1, math.ceil(len(reviews) / 4))
    number = min(max(request.args.get("page", 1, type=int), 1), pages)
    return page("review_list.html", "리뷰 목록", "review", reviews=reviews[(number-1)*4:number*4], listed_count=len(reviews), products=products, product=product, review_count=review_count, average=average, distribution=distribution, sort=sort, current_page=number, pages=pages, product_id=product_id, joined=bool(orders), can_review=can_review, my_review=my_review, pending_order=pending_order, receipt_required=REVIEW_RECEIPT_REQUIRED)

@app.route("/review_detail")
@app.route("/reviews/<id>")
def review_detail(id=None):
    review_id = id or request.args.get("id", "")

    review = next(
        (r for r in records("reviews") if r["id"] == review_id),
        None
    )

    if not review:
        abort(404)

    return page(
        "review_detail.html",
        "리뷰 상세",
        "review",
        review=review,
        product=product_by_id(review["product_id"])
    )
@app.route("/reg_reviews", methods=["GET", "POST"])
def reg_review():
    if not session.get("user"):
        flash("로그인 후 리뷰를 작성할 수 있습니다.", "error")
        return redirect(url_for("login", next=url_for("reg_review", product_id=request.values.get("product_id"))))
        
    username = session["user"]["username"]
    products = {p["id"]: p for p in records("products")}

    eligible_orders = {}
    joined_ids = set()
    for order in order_rows(username=username):
        product_id = order["product_id"]
        joined_ids.add(product_id)
        if product_id in products and review_ready(products[product_id], order):
            eligible_orders.setdefault(product_id, order)

    product_id = request.values.get("product_id")
    if product_id:
        if product_id not in products:
            abort(404)
        if product_id not in joined_ids:
            abort(403, description="공동구매에 참여한 상품만 리뷰를 작성할 수 있습니다.")
        if product_id not in eligible_orders:
            abort(403, description=REVIEW_RECEIPT_REQUIRED)

    if not eligible_orders:
        if request.method == "POST":
            abort(403, description=REVIEW_RECEIPT_REQUIRED)
        return page("review_writing.html", "리뷰 작성", "writing", product=None,
                    receipt_required=REVIEW_RECEIPT_REQUIRED)

    joined_items = [
        dict(order=order, product=products[eligible_id])
        for eligible_id, order in eligible_orders.items()
    ]
    product_id = product_id or next(iter(eligible_orders))
    order = eligible_orders[product_id]
    product = products[product_id]

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        rating = request.form.get("rating", 5, type=int)

        if not title or not description or rating not in range(1, 6):
            flash("제목, 내용, 1~5점 평점을 입력해 주십시오.", "error")
        else:
            try:
                image, filename = image_upload(
                    required=True,
                    missing_message="리뷰 사진을 선택해 주십시오."
                )

            except ValueError as error:
                flash(str(error), "error")
            else:
                data = dict(
                    product_name=product["name"],
                    image_filename=filename,
                    product_id=product_id,
                    title=title,
                    description=description,
                    rating=rating,
                    author=username,
                    date=datetime.now().strftime("%Y.%m.%d"),
                    image=image,
                    size=order["size"],
                    color=order["color"],
                    custom_option=order.get("custom_option", "")
                )
                review_id = DB.insert_review(data)
                clear_submitted_draft("review", request.form.get("draft_version", ""))
                flash("리뷰가 등록되었습니다.", "success")
                return redirect(url_for("review_detail", id=review_id))

    return page(
        "review_writing.html",
        "리뷰 작성",
        "writing",
        products=list(products.values()),
        product=product,
        order=order,
        joined_items=joined_items
    )

@app.route("/reviews/<id>/edit", methods=["GET", "POST"])
def edit_review(id):
    if not session.get("user"):
        flash("로그인 후 리뷰를 수정할 수 있습니다.", "error")
        return redirect(url_for("login", next=url_for("edit_review", id=id)))

    username = session["user"]["username"]

    review = next(
        (r for r in records("reviews") if r["id"] == id),
        None
    )

    if not review:
        abort(404)

    if review.get("author") != username:
        abort(403)

    product = product_by_id(review["product_id"])

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        rating = request.form.get("rating", type=int)

        form_review = dict(
            review,
            title=title,
            description=description,
            rating=rating or 0
        )

        if not title or not description or rating not in range(1, 6):
            flash("제목, 내용, 1~5점 평점을 입력해 주십시오.", "error")
            return page(
                "review_writing.html",
                "리뷰 수정",
                "review",
                product=product,
                review=form_review,
                order=None,
                joined_items=[]
            ), 400

        try:
            image, filename = image_upload()

            changes = dict(
                title=title,
                description=description,
                rating=rating
            )

            if image:
                changes["image"] = image
                changes["image_filename"] = filename
                changes["images"] = []

            DB.update_review(id, username, changes)

        except ValueError as error:
            flash(str(error), "error")
            return page(
                "review_writing.html",
                "리뷰 수정",
                "review",
                product=product,
                review=form_review,
                order=None,
                joined_items=[]
            ), 400

        except SharedStoreError:
            app.logger.exception("Firebase review update failed")
            return page(
                "error.html",
                "저장 실패",
                message="Firebase 연결을 확인하고 다시 시도해 주십시오."
            ), 503

        flash("리뷰가 수정되었습니다.", "success")
        return redirect(url_for("review_detail", id=id))

    return page(
        "review_writing.html",
        "리뷰 수정",
        "review",
        product=product,
        review=review,
        order=None,
        joined_items=[]
    )

@app.route("/cart")
def cart():
    entries = []
    for item in session.get("cart", []):
        p = product_by_id(item["product_id"])
        entries.append(dict(item, product=p, subtotal=int(p["price"]) * int(item["quantity"])))
    return page("cart.html", "장바구니", "cart", entries=entries, total=sum(x["subtotal"] for x in entries))

@app.route("/cart/add", methods=["POST"])
def cart_add():
    product_id = request.form.get("product_id")
    product = product_by_id(product_id)
    product_id = product["id"]
    if funding(product)["closed"]:
        flash("마감된 공동구매는 장바구니에 담을 수 없습니다.", "error")
        return redirect(url_for("product_detail", id=product_id))
    try:
        options = chosen_options(product, request.form)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("product_detail", id=product_id))
    quantity = max(1, min(request.form.get("quantity", 1, type=int), 99))
    entries = session.get("cart", [])
    match = next((
        entry for entry in entries
        if entry["product_id"] == product_id
        and all(entry.get(key, "") == value for key, value in options.items())
    ), None)
    if match:
        match["quantity"] = min(99, match["quantity"] + quantity)
    else:
        entries.append(dict(product_id=product_id, quantity=quantity, **options))
    session["cart"] = entries
    flash("장바구니에 담았습니다.", "success")
    return redirect(url_for("cart"))

@app.route("/cart/remove", methods=["POST"])
def cart_remove():
    entries = session.get("cart", [])
    index = request.form.get("index", -1, type=int)
    if 0 <= index < len(entries):
        entries.pop(index)
    session["cart"] = entries
    return redirect(url_for("cart"))

@app.route("/participate", methods=["POST"])
def participate():
    single_id = request.form.get("product_id")
    back = url_for("product_detail", id=single_id) if single_id else url_for("cart")
    if not session.get("user"):
        flash("로그인 후 공동구매에 참여할 수 있습니다.", "error")
        return redirect(url_for("login", next=back))
    if single_id:
        try:
            options = chosen_options(product_by_id(single_id), request.form)
        except ValueError as error:
            flash(str(error), "error")
            return redirect(back)
        entries = [dict(product_id=single_id, quantity=max(1, min(request.form.get("quantity", 1, type=int), 99)), **options)]
    else:
        entries = session.get("cart", [])
    if not entries:
        flash("참여할 상품을 먼저 담아 주십시오.", "error")
        return redirect(url_for("cart"))
    products = [product_by_id(entry["product_id"]) for entry in entries]
    closed = [p["name"] for p in products if funding(p)["closed"]]
    if closed:
        flash(f"마감된 공동구매에는 참여할 수 없습니다: {', '.join(closed)}", "error")
        return redirect(back)

    if not single_id:
        try:
            for entry, product in zip(entries, products):
                chosen_options(product, entry)
        except ValueError:
            flash("상품 옵션이 변경되었습니다. 해당 상품을 삭제한 뒤 다시 담으십시오.", "error")
            return redirect(back)

    for entry, p in zip(entries, products):
        order_id = DB.insert_order(dict(
            product_id=p["id"],
            username=session["user"]["username"],
            name=session["user"]["name"],
            size=entry["size"],
            color=entry["color"],
            custom_option=entry.get("custom_option", ""),
            quantity=entry["quantity"],
            created_at=datetime.now().strftime("%Y.%m.%d")
        ))
        DB.add_participants(p["id"], entry["quantity"])
        g.pop("shared_products", None)

    if single_id:
        return redirect(url_for("order_done", order_id=order_id))
    session["cart"] = []
    flash(f"{len(entries)}개 상품의 공동구매 참여가 확정되었습니다.", "success")
    return redirect(url_for("account"))

@app.route("/order_done/<order_id>")
def order_done(order_id):
    order = my_order(order_id)
    product = product_by_id(order["product_id"])
    _, buyer_chat_url = chat_links(product)
    return page("order_done.html", "구매 확정 완료", "", order=order,
                product=product,
                buyer_chat_url=buyer_chat_url, **product_detail_context(product))

@app.post("/joined/<order_id>/receipt")
def confirm_receipt(order_id):
    if not session.get("user"):
        return redirect(url_for("login", next=url_for("joined_detail", order_id=order_id)))
    order = my_order(order_id)
    product = product_by_id(order["product_id"])
    if not funding(product)["received"]:
        abort(403, description="공동구매 마감과 수령 예정 일시 이후에 수령을 확인할 수 있습니다.")
    try:
        DB.confirm_order_receipt(order["id"], order["username"])
    except ValueError:
        abort(404)
    flash("상품 수령을 확인했습니다.", "success")
    return redirect(url_for("joined_detail", order_id=order_id))

@app.post("/demo/<order_id>/<action>")
def demo_action(order_id, action):
    """시연용: 실제 시간이 지나지 않아도 공동구매 마감·수령 일시 도래를 처리한다."""

    if not DEMO_MODE or action not in ("close", "pickup"):
        abort(404)

    if not session.get("user"):
        return redirect(url_for(
            "login",
            next=url_for("joined_detail", order_id=order_id)
        ))

    order = my_order(order_id)
    product = product_by_id(order["product_id"])
    now = datetime.now(KST).isoformat(timespec="minutes")
    state = funding(product)

    if action == "close":
        if state["closed"] or state["participants"] < state["target"]:
            abort(
                403,
                description="목표 수량을 달성한 진행 중 공동구매만 즉시 마감할 수 있습니다."
            )

        values = dict(closed=True, closed_at=now)
        message = "[데모] 공동구매를 즉시 마감했습니다."

    else:
        if not state["confirmed"] or state["received"]:
            abort(
                403,
                description="구매가 확정되고 수령 예정 일시가 지나지 않은 공동구매만 처리할 수 있습니다."
            )

        values = dict(
            closed=True,
            pickup_passed=True,
            pickup_at=now
        )
        message = "[데모] 수령 예정 일시가 지난 것으로 처리했습니다."

    try:
        DB.set_demo(product["id"], values)

    except SharedStoreError:
        app.logger.exception("Firebase demo update failed")
        return page(
            "error.html",
            "저장 실패",
            message="Firebase 연결을 확인하고 다시 시도해 주십시오."
        ), 503

    flash(message, "success")
    return redirect(url_for("joined_detail", order_id=order_id))

@app.route("/joined/<order_id>")
def joined_detail(order_id):
    order = my_order(order_id)
    product = product_by_id(order["product_id"])
    state = funding(product)
    review = next((r for r in records("reviews") if r["product_id"] == product["id"] and r["author"] == order["username"]), None)
    tab = request.args.get("tab") if request.args.get("tab") in ("people", "contact") else "notice"
    received = review_ready(product, order)
    title = "진행 중 상품 상세" if not state["closed"] else "참여 상품 상세"
    _, buyer_chat_url = chat_links(product)
    return page("joined_detail.html", title, "account", order=order,
                product=product, buyer_chat_url=buyer_chat_url, state=state, received=received, review=review, tab=tab, steps=stages(product, ("리뷰 작성", "수령 후"), finished=bool(review), received=received), options=option_summary(order_rows(product_id=product["id"])), **product_detail_context(product))

@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        values = {key: request.form.get(key, "").strip() for key in ("username", "email", "nickname", "name", "student_id", "phone")}
        password = request.form.get("password", "")
        confirmation = request.form.get("password_confirm", "")
        error = None
        if not all(values[key] for key in ("username", "email", "nickname", "name")) or not password or not confirmation:
            error = "모든 필수 항목을 입력해 주십시오."
        elif not re.fullmatch(r"[A-Za-z0-9_]{3,30}", values["username"]):
            error = "ID는 영문, 숫자, 밑줄을 사용해 3~30자로 입력해 주십시오."
        elif len(values["nickname"]) > 30:
            error = "닉네임은 30자 이하로 입력해 주십시오."
        elif not re.fullmatch(EMAIL_PATTERN, values["email"]):
            error = "이메일 형식을 확인해 주십시오."
        elif values["student_id"] and not values["student_id"].isdigit():
            error = "학번은 숫자로 입력해 주십시오."
        elif len(password) < 10 or not all(re.search(pattern, password) for pattern in (r"[A-Z]", r"[a-z]", r"[0-9]")):
            error = "비밀번호는 대문자, 소문자, 숫자를 포함해 10자 이상으로 입력해 주십시오."
        elif password != confirmation:
            error = "비밀번호 확인이 일치하지 않습니다."
        if error:
            flash(error, "error")
        else:
            record = dict(values, password_hash=generate_password_hash(password),
                          student_id=values["student_id"] or None,
                          joined_at=datetime.now().strftime("%Y.%m.%d"))
            try:
                DB.insert_user(record)
            except (sqlite3.IntegrityError, DuplicateIDError):
                flash("이미 등록된 ID, 이메일 또는 학번입니다.", "error")
            except Exception:
                app.logger.exception("Firebase signup failed")
                return page("error.html", "저장 실패", "login", message="Firebase에 회원 정보를 저장하지 못했습니다. 연결을 확인하고 다시 시도해 주십시오."), 503
            else:
                flash("회원가입이 완료되었습니다. 로그인해 주십시오.", "success")
                return redirect(url_for("login"))
    return page("signup.html", "회원가입", "login")

@app.route("/check_id")
def check_id():
    username = request.args.get("username", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_]{3,30}", username):
        return dict(available=False, message="영문, 숫자, 밑줄 3~30자로 입력해 주십시오.")
    with connect() as db:
        local_taken = bool(db.execute("SELECT id FROM users WHERE username=?", (username,)).fetchone())
    try:
        taken = local_taken or DB.get_user(username) is not None
    except Exception:
        app.logger.exception("Firebase ID check failed")
        return dict(available=False, message="중복 확인에 실패했습니다. 잠시 후 다시 시도해 주십시오."), 503
    return dict(available=not taken, message="사용 가능한 아이디입니다." if not taken else "이미 사용 중인 아이디입니다.")

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        user = DB.get_user(username)
        # A verified legacy local-only account is published once, so it can
        # subsequently log in on other computers too. Existing remote users win.
        if user is None:
            with connect() as db:
                legacy = db.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            if legacy and check_password_hash(legacy["password_hash"], password):
                record = dict(legacy)
                record["nickname"] = record.get("nickname") or record["name"]
                try:
                    DB.insert_user(record)
                except DuplicateIDError:
                    pass
                user = DB.get_user(username)
        if user and check_password_hash(user.get("password_hash", ""), password):
            session["user"] = {key: user[key] for key in ("username", "name", "nickname", "email", "student_id")}
            session["id"] = user["username"]
            flash("로그인되었습니다.", "success")
            # 다른 사이트로 넘어가지 않도록 이 사이트 안의 경로만 따른다.
            next_url = request.form.get("next", "")
            if not next_url.startswith("/") or next_url.startswith(("//", "/\\")):
                next_url = url_for("account")
            return redirect(next_url)
        
        flash("ID 또는 비밀번호를 확인해 주십시오.", "login_error")
        return page("login.html", "로그인", "login")
    
    return page("login.html", "로그인", "login")

@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("hello"))

def current_profile():
    if not session.get("user"):
        return None
    return DB.get_user(session["user"]["username"])

@app.route("/account")
def account():
    profile = current_profile()
    if not profile:
        return page("account.html", "계정정보", "account", profile=None)
    products = {p["id"]: p for p in records("products")}
    tab = "hosted" if request.args.get("tab") == "hosted" else "joined"
    if tab == "joined":
        my_reviews = {r["product_id"]: r for r in reversed(records("reviews")) if r["author"] == profile["username"]}
        items = [dict(order, product=products[order["product_id"]], state=funding(products[order["product_id"]]), review=my_reviews.get(order["product_id"])) for order in order_rows(username=profile["username"]) if order["product_id"] in products]
    else:
        stats = review_stats(records("reviews"))
        items = [dict(product=p, state=funding(p), reviews=stats.get(p["id"], {}).get("count", 0)) for p in products.values() if p["seller_id"] == profile["username"]]
    status = request.args.get("status") if request.args.get("status") in ("open", "closed") else "all"
    if status != "all":
        items = [item for item in items if item["state"]["closed"] == (status == "closed")]
    return page("account.html", "마이페이지", "account", profile=profile, tab=tab, items=items, status=status)

@app.route("/account/edit", methods=["GET", "POST"])
def account_edit():
    profile = current_profile()
    if not profile:
        return redirect(url_for("login"))
    if request.method == "POST":
        values = {key: request.form.get(key, "").strip() for key in ("name", "email", "student_id", "phone", "nickname")}
        if not values["name"] or not values["nickname"] or len(values["nickname"]) > 30 or not re.fullmatch(EMAIL_PATTERN, values["email"]):
            flash("이름, 닉네임(30자 이하), 이메일을 확인해 주십시오.", "error")
        elif values["student_id"] and not values["student_id"].isdigit():
            flash("학번은 숫자로 입력해 주십시오.", "error")
        else:
            try:
                DB.update_user(profile["username"], dict(values, student_id=values["student_id"] or None))
            except sqlite3.IntegrityError:
                flash("이미 등록된 이메일 또는 학번입니다.", "error")
            except Exception:
                app.logger.exception("Firebase profile update failed")
                return page("error.html", "저장 실패", message="Firebase 연결을 확인하고 다시 시도해 주십시오."), 503
            else:
                session["user"] = dict(session["user"], name=values["name"], nickname=values["nickname"], email=values["email"], student_id=values["student_id"] or None)
                flash("계정 정보를 수정했습니다.", "success")
                return redirect(url_for("account"))
    return page("account_edit.html", "정보 수정", "account", profile=profile)

@app.route("/manage/<product_id>")
def manage(product_id):
    product = owned_product(product_id)
    product_id = product["id"]

    tab = request.args.get("tab") if request.args.get("tab") in (*MANAGE_TABS, "notice") else "participants"
    orders = order_rows(product_id=product_id)
    query = request.args.get("q", "").strip()

    listed = [
        o for o in orders
        if query.casefold() in f"{o['name'] or ''} {o['username']}".casefold()
    ] if query else orders

    pages = max(1, math.ceil(len(listed) / 5))
    number = min(max(request.args.get("page", 1, type=int), 1), pages)

    reviews = [
        r for r in records("reviews")
        if r["product_id"] == product_id
    ]

    notices = sorted(
        product.get("notices", []),
        key=lambda n: (n["important"], n["id"]),
        reverse=True
    )

    qna_all = DB.get_qnas(product_id)
    qna_waiting = sum(
        1 for q in qna_all
        if not q.get("answer")
    )

    qna_filter = request.args.get("filter") if request.args.get("filter") in ("wait", "done") else "all"

    qna_list = [
        q for q in qna_all
        if qna_filter == "all"
        or bool(q.get("answer")) == (qna_filter == "done")
    ]

    buyers = {o["username"] for o in orders}
    inquiry_chat_url, buyer_chat_url = chat_links(product)

    return page(
        "manage.html",
        "공동구매 관리",
        "account",
        product=product,
        state=funding(product),
        tab=tab,
        tabs=MANAGE_TABS,
        orders=orders,
        qna_list=qna_list,
        qna_total=len(qna_all),
        qna_waiting=qna_waiting,
        qna_filter=qna_filter,
        buyers=buyers,
        inquiry_chat_url=inquiry_chat_url,
        buyer_chat_url=buyer_chat_url,
        qna_max=QNA_MAX_LENGTH,
        listed=listed[(number-1)*5:number*5],
        listed_count=len(listed),
        query=query,
        current_page=number,
        pages=pages,
        options=option_summary(orders),
        quantity=sum(o["quantity"] for o in orders),
        reviews=reviews,
        notices=notices,
        steps=stages(product, ("종료", ""), finished=True),
        **product_detail_context(product)
    )

@app.route("/manage/<product_id>/notices", methods=["POST"])
def manage_notices(product_id):
    product = owned_product(product_id)
    notices = product.get("notices", [])

    delete_id = request.form.get("delete", type=int)
    edit_id = request.form.get("edit_id", type=int)
    title = request.form.get("title", "").strip()
    content = request.form.get("content", "").strip()
    important = bool(request.form.get("important"))

    if delete_id is not None:
        notices = [n for n in notices if n["id"] != delete_id]
        flash("공지사항을 삭제했습니다.", "success")

    elif not title or len(title) > 80:
        flash("공지 제목을 80자 이내로 입력해 주십시오.", "error")

    elif len(content) > 5000:
        flash("공지 본문은 5000자 이내로 입력해 주십시오.", "error")

    elif edit_id is not None:
        notice = next(
            (n for n in notices if n["id"] == edit_id),
            None
        )

        if notice is None:
            abort(404)

        notice["title"] = title
        notice["content"] = content
        notice["important"] = important

        flash("공지사항을 수정했습니다.", "success")

    else:
        notices.append(dict(
            id=max((n["id"] for n in notices), default=0) + 1,
            title=title,
            content=content,
            important=important,
            date=datetime.now().strftime("%Y.%m.%d %H:%M")
        ))

        flash("공지사항을 등록했습니다.", "success")

    product["notices"] = notices
    save_product(product)

    return redirect(url_for("manage", product_id=product_id, tab="notice"))

@app.route("/manage/<product_id>/qna", methods=["POST"])
def manage_qna(product_id):
    product = owned_product(product_id)

    qna_id = request.form.get("qna_id", "")
    answer = request.form.get("answer", "").strip()

    if not answer or len(answer) > QNA_MAX_LENGTH:
        flash(
            f"답변을 {QNA_MAX_LENGTH}자 이내로 입력해 주십시오.",
            "error"
        )
    else:
        try:
            DB.answer_qna(product["id"], qna_id, answer)
        except ValueError as error:
            flash(str(error), "error")
        else:
            flash("답변이 등록되었습니다.", "success")

    return redirect(url_for(
        "manage",
        product_id=product["id"],
        tab="qna",
        filter=request.form.get("filter") or None
    ))
def spreadsheet_safe(value):
    # 엑셀이 수식으로 실행하지 않도록 수식 기호로 시작하는 값 앞에 '를 붙인다.
    text = str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text

@app.route("/manage/<product_id>/orders.csv")
def manage_csv(product_id):
    product = owned_product(product_id)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["주문 번호", "이름", "아이디", "색상", "사이즈", "수량", "금액", "주문일", "기타 옵션"])
    for o in order_rows(product_id=product_id):
        writer.writerow([spreadsheet_safe(v) for v in (order_number(o), o["name"] or "", o["username"], o["color"] or "", o["size"] or "", o["quantity"], int(product["price"]) * o["quantity"], o["created_at"], o.get("custom_option", ""))])
    return Response("﻿" + output.getvalue(), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=orders.csv"})

@app.errorhandler(SharedStoreError)
def shared_store_unavailable(error):
    app.logger.error("Shared Firebase unavailable: %s", error)
    return page("error.html", "연결 확인", message=str(error)), 503

@app.errorhandler(403)
def forbidden(error):
    message = error.description if error.description != type(error).description else "이 화면은 해당 계정으로 로그인해야 볼 수 있습니다."
    return page("error.html", "접근할 수 없습니다", message=message), 403

@app.errorhandler(404)
def not_found(error):
    return page("error.html", "페이지를 찾을 수 없습니다", message="요청한 페이지나 상품이 없습니다. 메뉴에서 다시 선택해 주십시오."), 404

@app.errorhandler(413)
def too_large(error):
    return page("error.html", "파일 크기 확인", message="첨부 파일은 전체 10MB 이내로 선택해 주십시오."), 413


@app.route("/review_like/<review_id>", methods=["GET", "POST"])
def review_like(review_id):
    user = session.get("user")

    if not user:
        return jsonify(error="로그인이 필요합니다."), 401

    try:
        if not any(r["id"] == review_id for r in records("reviews")):
            return jsonify(error="리뷰를 찾을 수 없습니다."), 404

        username = user["username"]

        if request.method == "GET":
            return jsonify(
                liked=DB.get_review_like(review_id, username)
            )

        data = request.get_json(silent=True)

        if not isinstance(data, dict) or type(data.get("liked")) is not bool:
            return jsonify(error="좋아요 값이 올바르지 않습니다."), 400

        saved = DB.set_review_like(
            review_id, username, data["liked"]
        )
        return jsonify(liked=saved)    

    except SharedStoreError:
        return jsonify(error="DB 연결을 확인해 주십시오."), 503

if __name__ == "__main__":
    app.run(debug=True)